/* ==========================================================================
   DLSS 5 Windows 屏幕合成滤镜 —— 插件前端（v1.46.0）

   浏览器里不再做任何画面注入。这里只负责三件事：
     1) 实时把「播放画面矩形 / 悬浮面板矩形 / 面板参数 / 窗口标题」上报给后端，
        后端写入共享内存，独立滤镜进程据此裁剪画面并应用滤镜；
     2) 按总开关与播放器显隐启停滤镜进程（POST /api/plugins/dlss5/filter/*）；
     3) 全屏 / 影院模式 / DPI 变化时自动 remount 滤镜（重建捕获与叠加窗口）。

   为什么矩形必须实时上报：滤镜是 Windows 层的置顶窗口，必须精确盖在视频区域上；
   窗口移动、缩放、拖拽面板、切换全屏都会改变它，300ms 轮询 + 事件双保险。
   ========================================================================== */
(function () {
  'use strict';

  var HUB = (window.GSCDPluginUI = window.GSCDPluginUI || { _items: {} });
  if (typeof HUB.register !== 'function') {
    HUB.register = function (id, impl) { if (id) HUB._items[id] = impl || {}; };
  }
  if (typeof HUB.get !== 'function') {
    HUB.get = function (id) { return HUB._items[id] || null; };
  }

  var API = '/api/plugins/dlss5/filter/';
  var app = null;
  var stateRef = null;
  var filterOn = false;
  var lastMode = '';
  var lastSig = '';
  var timer = null;
  var lastErrorAt = 0;
  var lastFullHint = '';
  /* 延时启动 / 延时重挂（与 Magpie「定时缩放」同构）。
     Magpie 抓屏缩放不是按下热键就立刻动手：它先倒数 3 秒，等源窗口把画面
     稳定呈现出来再开始捕获。原因是全屏切换过程中，窗口尺寸、DWM 合成、
     视频解码器都会重建，此时抓屏拿到的是过渡期的黑帧或半成品，滤镜就会
     输出一块黑。这里等同处理：检测到进入全屏后先等画面稳定再启动；
     模式变化（全屏/影院/DPI）也先去抖，避免来回重启进程。 */
  var FS_SETTLE_MS = 1200;
  var startTimer = null;
  var remountTimer = null;
  var pendingStartAt = 0;

  function toast(msg, type) {
    try {
      if (app && typeof app.enhanceToast === 'function') app.enhanceToast(msg, type);
    } catch (e) { /* 提示失败不影响主流程 */ }
  }

  function report(msg, err) {
    var now = Date.now();
    if (now - lastErrorAt < 5000) return;
    lastErrorAt = now;
    var detail = (err && (err.message || String(err))) || '';
    try {
      if (app && typeof app.reportClientError === 'function') {
        app.reportClientError(msg + (detail ? '：' + detail : ''), (err && err.stack) || '', 'dlss5-filter');
      } else if (window.console) {
        console.error('[DLSS5]', msg, err);
      }
    } catch (e) { /* 上报失败不影响播放 */ }
  }

  function post(op, body) {
    // 6 秒超时：后端重建 GPU 资源 / 等进程退出时若卡住，请求不能无限挂着，
    // 否则 300ms 轮询会把请求越积越多，最终刷出一串 Failed to fetch。
    var ctrl = (typeof AbortController === 'function') ? new AbortController() : null;
    var tid = ctrl ? setTimeout(function () { try { ctrl.abort(); } catch (e) {} }, 6000) : 0;
    return fetch(API + op, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {}),
      signal: ctrl ? ctrl.signal : undefined,
    }).then(function (r) { return r.json(); }).catch(function (e) {
      var msg = (e && e.name === 'AbortError') ? '请求超时（后端无响应）' : ((e && e.message) || String(e));
      report('滤镜接口 ' + op + ' 请求失败', e);
      return { ok: false, error: msg };
    }).then(function (r) {
      if (tid) clearTimeout(tid);
      return r;
    });
  }

  function rectOf(el) {
    if (!el) return { x: 0, y: 0, w: 0, h: 0 };
    var r = el.getBoundingClientRect();
    return {
      x: Math.round(r.left), y: Math.round(r.top),
      w: Math.round(r.width), h: Math.round(r.height),
    };
  }

  function buildPayload() {
    var st = stateRef || { fields: {} };
    var d = (app && app.dlgPlayer) || {};
    var stage = document.querySelector('.player-stage');
    var panel = document.querySelector('.plugin-enhance-float');
    var panelVisible = !!(panel && panel.offsetParent !== null && d.visible);
    return {
      dpr: window.devicePixelRatio || 1,
      rect: rectOf(stage),
      panel: panelVisible ? rectOf(panel) : { x: 0, y: 0, w: 0, h: 0 },
      title: document.title || '',
      fields: st.fields || {},
    };
  }

  function signature(p) {
    var r = p.rect, q = p.panel, f = p.fields;
    return [r.x, r.y, r.w, r.h, q.x, q.y, q.w, q.h, p.dpr, p.title,
      f.enabled, f.layers, f.style, f.intensity, f.local_structure, f.local_tone,
      f.skin_structure, f.denoise, f.resolution_percent, f.anti_flicker,
      f.auto_mask, f.ui_correction, f.low_latency, f.compare,
      f.layer1_intensity, f.layer2_intensity, f.layer3_intensity,
      f.layer4_intensity, f.layer5_intensity].join('|');
  }

  /* 全屏判据。
     本播放器的「全屏」是自绘 CSS 全屏（.player-overlay.is-cinema），不是
     HTML5 Fullscreen —— 内置 Chromium 里 requestFullscreen() 会被以
     "not granted" 拒绝，所以不能只看 document.fullscreenElement。
     DLSS 5 按设计要求只对「整块屏幕」做捕获，因此只有全屏时才启动：
     窗口模式下一律不启，避免区域捕获带来的裁切/递归/错位问题。 */
  function isFullscreenStage(p) {
    if (document.fullscreenElement) return true;
    if (document.querySelector('.player-overlay.is-cinema')) return true;
    var vw = window.innerWidth || 0, vh = window.innerHeight || 0;
    return vw > 0 && vh > 0 && p.rect.w >= vw * 0.92 && p.rect.h >= vh * 0.92;
  }

  /* 全屏 / 影院 / DPI 变化：按要求重启滤镜，确保捕获与叠加贴合当前画面 */
  function modeOf(p) {
    var fs = isFullscreenStage(p);
    var cinema = !!document.querySelector('.player-overlay.is-cinema');
    return (fs ? 'fs' : 'win') + (cinema ? '-cinema' : '') + '-' + p.dpr;
  }

  /* 是否应当运行滤镜：播放器可见 + 总开关开 + 已进入全屏。
     整屏捕获只对全屏播放成立，窗口模式下一律不启（区域捕获会裁切/错位）。 */
  function shouldRun(p) {
    var d = (app && app.dlgPlayer) || {};
    var st = stateRef || { fields: {} };
    return !!(d.visible && st.fields.enabled && isFullscreenStage(p));
  }

  function cancelPendingStart() {
    if (startTimer) { clearTimeout(startTimer); startTimer = null; }
    pendingStartAt = 0;
  }

  function cancelPendingRemount() {
    if (remountTimer) { clearTimeout(remountTimer); remountTimer = null; }
  }

  /* 真正发起启动：payload 在触发时刻重新采集（延时期间窗口尺寸已稳定） */
  function doStart() {
    if (!filterOn && !startTimer) return;
    startTimer = null;
    pendingStartAt = 0;
    var p = buildPayload();
    if (!shouldRun(p)) return;           // 延时期间用户又退出了全屏
    filterOn = true;
    lastSig = signature(p);
    lastMode = modeOf(p);
    post('start', p).then(function (j) {
      if (!j || !j.ok) {
        filterOn = false;
        toast('滤镜启动失败：' + ((j && j.error) || 'gscd_filter.exe 未编译'), 'error');
      }
    });
  }

  /* 模式变化后去抖重挂：全屏↔影院↔DPI 变化时窗口几何在几十毫秒内会跳变多次，
     每次都 remount 会把滤镜进程反复杀掉重建，画面一直闪。 */
  function scheduleRemount() {
    if (remountTimer) return;
    remountTimer = setTimeout(function () {
      remountTimer = null;
      if (!filterOn) return;
      var p = buildPayload();
      if (!shouldRun(p)) return;
      lastMode = modeOf(p);
      post('remount', p).then(function (j) {
        if (j && j.ok) toast('画面模式变化，滤镜已重新挂载', 'success');
        else toast('滤镜重启失败：' + ((j && j.error) || '未知原因'), 'error');
      });
    }, FS_SETTLE_MS);
  }

  function checkRemount(p) {
    var mode = modeOf(p);
    if (lastMode && mode !== lastMode && filterOn) scheduleRemount();
    lastMode = mode;
  }

  function sync(force) {
    if (!app) return;
    var d = app.dlgPlayer || {};
    var st = stateRef || { fields: {} };
    var p = buildPayload();
    var full = isFullscreenStage(p);
    var want = !!(d.visible && st.fields.enabled && full);
    var sig = signature(p);

    // 只在状态翻转时提示一次，避免 300ms 轮询把 toast 刷屏
    if (d.visible && st.fields.enabled && !full && lastFullHint !== 'need') {
      lastFullHint = 'need';
      toast('DLSS 5 仅在视频全屏播放时生效（点播放器「全屏」或按 F）', 'info');
    } else if (full && lastFullHint !== 'ok') {
      lastFullHint = 'ok';
    }

    if (!want) {
      // 关掉开关 / 退出全屏 / 关播放器：撤掉还没落地的延时启动与重挂
      cancelPendingStart();
      cancelPendingRemount();
      lastMode = '';
      if (filterOn) {
        filterOn = false;
        post('stop', {});
        lastSig = '';
      }
      return;
    }

    if (!filterOn && !startTimer) {
      // 延时启动：等全屏切换的画面稳定后再抓屏，否则第一帧可能就是黑帧
      pendingStartAt = Date.now() + FS_SETTLE_MS;
      startTimer = setTimeout(doStart, FS_SETTLE_MS);
      lastSig = sig;
      return;
    }
    if (!filterOn) return;               // 启动计时中，先什么都不做

    checkRemount(p);
    if (force || sig !== lastSig) {
      lastSig = sig;
      post('update', p);
    }
  }

  function installWatchers() {
    if (timer) return;
    var tick = function () { sync(false); };
    timer = setInterval(tick, 300);
    window.addEventListener('resize', function () { sync(true); });
    document.addEventListener('fullscreenchange', function () { sync(true); });
    document.addEventListener('visibilitychange', function () { if (!document.hidden) sync(true); });
    window.addEventListener('focus', function () { sync(true); });
  }

  HUB.register('dlss5', {
    onReady: function (ctx) {
      app = (ctx && ctx.app) || window.__gscdApp || null;
      stateRef = (ctx && ctx.state) || null;
      if (stateRef) {
        // 「运行方式」只读字段直接由插件给出，保持面板结构不变
        stateRef.fields.mode = '屏幕合成 · D3D11 多层';
      }
      installWatchers();
      sync(true);
    },

    onAction: function (ctx) {
      var action = (ctx && ctx.action) || '';
      if (action === 'remount-filter') {
        var p = buildPayload();
        post('remount', p).then(function (j) {
          if (j && j.ok) toast('滤镜已重新挂载（捕获与叠加窗口已重建）', 'success');
          else toast('重启失败：' + ((j && j.error) || '未知原因'), 'error');
        });
        return true;
      }
      return false;
    },

    onParamsChange: function (ctx) {
      if (ctx && ctx.state) stateRef = ctx.state;
      sync(true);
    },

    onPlayerReady: function () {
      sync(true);
    },

    onPlayerClose: function () {
      cancelPendingStart();
      cancelPendingRemount();
      lastMode = '';
      if (filterOn) {
        filterOn = false;
        post('stop', {});
      }
    },
  });
})();
