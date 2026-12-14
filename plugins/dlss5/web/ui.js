/* ==========================================================================
   DLSS 5 神经渲染 —— 插件前端

   面板已精简为「一个开关 + 自定义快捷键」，悬浮面板仍可拖拽。
   浏览器里不再做任何画面注入，只负责：

     1) 把开关状态与「真实渲染状态」严格同步：
        - 仅全屏播放时才允许开启；
        - 退出全屏 / 关闭播放器 -> 自动结束引擎，并把开关同步切到关闭；
        - 窗口模式下按 F6 也会被立刻同步回关闭，并给出提示。
     2) POST /api/plugins/dlss5/filter/start|stop|update|status 驱动后端；
     3) 启动后轮询 status 校验「缩放输出窗口真的出现了」才提示成功，
        失败则回滚开关状态，绝不假报成功。

   后端（magpie_engine.py）会把 Magpie 主窗口移到虚拟桌面之外，再用
   UI Automation 的 InvokePattern 点击「延时启用 -> 开始」，因此用户
   全程看不到 Magpie 的任何界面。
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
  var specRef = null;
  var stateRef = null;
  var enabledField = null;

  var filterOn = false;            // 我们认为渲染应该在跑
  var syncing = false;             // 防 sync 重入（enhanceSet 会同步回调 onParamsChange）
  var programmaticSet = false;     // 区分「程序同步开关」与「用户手动 F6 / 点开关」
  var userOff = false;             // 本次全屏会话内，用户是否手动关过（关过就不再自动开）

  var lastMode = '';
  var lastSig = '';
  var timer = null;
  var fullSince = 0;              // 全屏状态连续成立的起始时刻（去抖）
  var FULL_STABLE_MS = 700;
  var lastErrorAt = 0;
  var lastFullHint = '';
  var lastEngineHint = '';
  var retryAfter = 0;

  /* 进入全屏后等画面稳定再启动，避免抓到全屏切换过程的黑帧。 */
  var FS_SETTLE_MS = 1200;
  var startTimer = null;
  var pendingStartAt = 0;

  /* 停机必须确保落地：失败自动重试，直到后端确认引擎已结束。 */
  var stopNeeded = false;
  var stopInFlight = false;
  var lastStopAt = 0;

  /* 启动结果实测校验：只有 status.magpie.scaling === true 才算成功。 */
  var verifyTimer = null;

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
    return { x: Math.round(r.left), y: Math.round(r.top),
             w: Math.round(r.width), h: Math.round(r.height) };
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

  /* 引擎参数已固定，签名只跟开关与标题有关；几何/面板位置变化不再触发
     update，避免前端 300ms 轮询反复重写 Magpie 的 config.json。 */
  function signature(p) {
    var f = p.fields || {};
    return [!!f.enabled, p.title, p.dpr].join('|');
  }

  /* 全屏判据：只认播放器自己的全屏状态，绝不用几何比例兜底。
     早期版本有「stage 尺寸 >= 视口 92%」的兜底，实测会在「打开播放器的
     过渡期」误判：那时 .player-stage 短暂铺满整个窗口，于是窗口模式下也
     发出了 start，随后几何收敛又发 stop，与后端异步启动线程形成竞态，
     最终出现「开关已关但引擎还在跑」的状态不同步。
     .player-overlay.is-cinema 才是本播放器 CSS 全屏的唯一可靠标志；
     document.fullscreenElement 兼顾原生全屏。 */
  function isFullscreenStage(p) {
    if (document.fullscreenElement) return true;
    return !!document.querySelector('.player-overlay.is-cinema');
  }

  /* 手机 / 平板不启用 DLSS 5：移动端全屏使用系统视频播放器，
     Windows 侧滤镜没有意义，也会把桌面端引擎误拉起。桌面窄窗口不受影响。 */
  function isMobileDevice() {
    var ua = navigator.userAgent || '';
    if (/Android|iPhone|iPad|iPod|Mobile/i.test(ua)) return true;
    return (navigator.maxTouchPoints || 0) > 1
      && !!(window.matchMedia && window.matchMedia('(pointer: coarse)').matches);
  }

  function modeOf(p) {
    var cinema = !!document.querySelector('.player-overlay.is-cinema');
    return (isFullscreenStage(p) ? 'fs' : 'win') + (cinema ? '-cinema' : '') + '-' + p.dpr;
  }

  function shouldRun(p) {
    var d = (app && app.dlgPlayer) || {};
    var st = stateRef || { fields: {} };
    return !!(d.visible && st.fields.enabled && isFullscreenStage(p) && !isMobileDevice());
  }

  /* 程序化改开关：借宿主的 enhanceSet，保证 UI、状态、通知链路一起更新。
     幂等，避免与 onParamsChange 形成递归。 */
  function setEnabled(v) {
    if (!app || !specRef || !stateRef) return;
    if (!enabledField) {
      var fs = (specRef.panel && specRef.panel.fields) || [];
      for (var i = 0; i < fs.length; i += 1) {
        if (fs[i] && fs[i].key === 'enabled' && fs[i].type === 'switch') { enabledField = fs[i]; break; }
      }
    }
    if (!enabledField) return;
    var cur = !!(stateRef.fields && stateRef.fields.enabled);
    if (cur === !!v) return;
    programmaticSet = true;
    try { app.enhanceSet(specRef, enabledField, !!v); }
    catch (e) { report('同步开关状态失败', e); }
    finally { programmaticSet = false; }
  }

  function cancelPendingStart() {
    if (startTimer) { clearTimeout(startTimer); startTimer = null; }
    pendingStartAt = 0;
  }

  function cancelVerify() {
    if (verifyTimer) { clearInterval(verifyTimer); verifyTimer = null; }
  }

  function requestStop() {
    stopNeeded = true;
    sendStop();
  }

  function sendStop() {
    if (!stopNeeded || stopInFlight) return;
    if (Date.now() - lastStopAt < 1200) return;   // 失败退避，避免刷请求
    lastStopAt = Date.now();
    stopInFlight = true;
    post('stop', {}).then(function (j) {
      stopInFlight = false;
      if (j && j.ok) stopNeeded = false;
      // 失败：下一轮 300ms watcher 会自动重试，直到引擎确实结束
    });
  }

  /* 页面被关掉时兜底停机：keepalive 让请求在卸载后仍能发出去。 */
  function emergencyStop() {
    if (!filterOn && !stopNeeded) return;
    try {
      fetch(API + 'stop', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: '{}', keepalive: true,
      });
    } catch (e) { /* 卸载期间失败也无法补救 */ }
  }

  function failStart(reason) {
    cancelVerify();
    filterOn = false;
    lastSig = '';
    setEnabled(false);
    requestStop();
    if (lastEngineHint !== reason) {
      lastEngineHint = reason;
      toast('DLSS 5 启动失败：' + reason, 'error');
    }
    retryAfter = Date.now() + 8000;
  }

  /* 启动后必须实测：后端 start 是异步的（重启引擎 + UIA 触发 + 3 秒倒计时
     + NGX 初始化约 8~12 秒），只有 status.magpie.scaling 为真才提示成功。 */
  function verifyStart() {
    cancelVerify();
    var tries = 0;
    verifyTimer = setInterval(function () {
      tries += 1;
      post('status', {}).then(function (s) {
        if (!filterOn) { cancelVerify(); return; }   // 期间已退出全屏 / 手动关闭
        var mg = s && s.magpie;
        if (s && s.ok === false && !mg) {
          failStart(s.error || '插件钩子不可用');
          return;
        }
        if (mg && mg.scaling) {
          cancelVerify();
          lastEngineHint = '';
          retryAfter = 0;
          toast('DLSS 5 神经渲染已生效（引擎界面不显示）；退出全屏或按 F6 关闭', 'success');
          return;
        }
        var lr = mg && mg.last_result;
        if (lr && lr.ok === false) {
          failStart(lr.error || '引擎未能启动缩放');
          return;
        }
        if (tries >= 40) failStart('等待缩放输出窗口超时（约 20 秒）');
      });
    }, 500);
  }

  function doStart() {
    if (!filterOn && !startTimer) return;
    startTimer = null;
    pendingStartAt = 0;
    var p = buildPayload();
    if (!shouldRun(p)) return;           // 延时期间用户又退出了全屏
    filterOn = true;
    stopNeeded = false;
    lastSig = signature(p);
    lastMode = modeOf(p);
    post('start', p).then(function (j) {
      if (j && j.needs_manual_exit) {
        if (lastEngineHint !== 'manual-exit') {
          lastEngineHint = 'manual-exit';
          toast(j.error || '请从托盘完全退出 Magpie 一次，插件会自动接管', 'warning');
        }
        retryAfter = Date.now() + 15000;
        filterOn = false;
        setEnabled(false);
        requestStop();
        return;
      }
      if (!j || !j.ok) {
        failStart((j && j.error) || '无法拉起内嵌 DLSSNR 引擎');
        return;
      }
      lastEngineHint = '';
      retryAfter = 0;
      verifyStart();                     // 不立即报成功，等实测结果
    });
  }

  function sync(force) {
    if (!app || syncing) return;
    syncing = true;
    try { syncImpl(force); } finally { syncing = false; }
  }

  function syncImpl(force) {
    var d = app.dlgPlayer || {};
    var st = stateRef || { fields: {} };
    var p = buildPayload();
    if (isMobileDevice()) {
      // 移动端全屏不启动 Windows 滤镜，也不弹「仅全屏生效」提示
      userOff = false;
      cancelPendingStart();
      cancelVerify();
      lastMode = '';
      lastSig = '';
      if (st.fields && st.fields.enabled) setEnabled(false);
      if (filterOn) { filterOn = false; requestStop(); }
      return;
    }
    var full = isFullscreenStage(p);
    var now = Date.now();
    if (full) { if (!fullSince) fullSince = now; } else { fullSince = 0; }
    // 双保险：只有全屏状态连续稳定 700ms 才允许开启，杜绝打开播放器 /
    // 切换全屏过程中的瞬时误判；退出全屏则立刻生效，不做任何延迟。
    var stableFull = full && (now - fullSince >= FULL_STABLE_MS);

    /* ---- 状态同步（最高优先级，用户要求「严格一致、不要有任何 bug」）----
       ① 播放器不可见 / 不在全屏：开关必须切到关闭，并重置「手动关闭」标记，
          这样下次进入全屏又会默认自动开启。
       ② 全屏且用户没手动关过：默认自动开启。
       ③ 全屏中用户按 F6 / 点开关关闭：userOff=true，不再自动重开，尊重用户。
       窗口模式下按 F6 是无效操作，不会被记成「手动干预」（否则之后进全屏
       反而不自动开启了）。 */
    if (!d.visible || !full) {
      userOff = false;
      if (st.fields.enabled) setEnabled(false);
    } else if (!userOff && !st.fields.enabled) {
      setEnabled(true);
    }

    var want = !!(d.visible && st.fields.enabled && stableFull);
    var sig = signature(p);

    // 只在状态翻转时提示一次，避免 300ms 轮询把 toast 刷屏
    if (d.visible && st.fields.enabled && !full && lastFullHint !== 'need') {
      lastFullHint = 'need';
      toast('DLSS 5 仅在视频全屏播放时生效（点播放器「全屏」或按 F）', 'info');
    } else if (full && lastFullHint !== 'ok') {
      lastFullHint = 'ok';
    }

    if (!want) {
      cancelPendingStart();
      cancelVerify();
      lastMode = '';
      lastSig = '';
      if (filterOn) {
        filterOn = false;
        requestStop();
      }
      return;
    }

    if (!filterOn && !startTimer) {
      if (Date.now() < retryAfter) return;   // 启动失败退避窗口内不重试
      pendingStartAt = Date.now() + FS_SETTLE_MS;
      startTimer = setTimeout(doStart, FS_SETTLE_MS);
      lastSig = sig;
      return;
    }
    if (!filterOn) return;                  // 启动计时中，先什么都不做

    lastMode = modeOf(p);
    if (force || sig !== lastSig) {
      lastSig = sig;
      post('update', p);
    }
  }

  function installWatchers() {
    if (timer) return;
    timer = setInterval(function () { sendStop(); sync(false); }, 300);
    window.addEventListener('resize', function () { sync(true); });
    document.addEventListener('fullscreenchange', function () { sync(true); });
    document.addEventListener('visibilitychange', function () { if (!document.hidden) sync(true); });
    window.addEventListener('focus', function () { sync(true); });
    window.addEventListener('pagehide', emergencyStop);
    window.addEventListener('beforeunload', emergencyStop);
  }

  HUB.register('dlss5', {
    onReady: function (ctx) {
      app = (ctx && ctx.app) || window.__gscdApp || null;
      specRef = (ctx && ctx.spec) || null;
      stateRef = (ctx && ctx.state) || null;
      enabledField = null;
      installWatchers();
      sync(true);
    },

    onAction: function () { return false; },   // 「重启滤镜」按钮已移除

    onParamsChange: function (ctx) {
      if (ctx && ctx.state) stateRef = ctx.state;
      // 只有「全屏中的手动操作」才改变自动开启策略；窗口模式下的 F6 是
      // 无效操作（开关会被立刻同步回关闭），不能污染 userOff。
      if (!programmaticSet && isFullscreenStage(buildPayload())) {
        userOff = !(stateRef && stateRef.fields && stateRef.fields.enabled);
      }
      sync(true);
    },

    onPlayerReady: function () {
      userOff = false;                           // 每次打开播放器默认自动开启
      retryAfter = 0;
      lastEngineHint = '';
      sync(true);
    },

    onPlayerClose: function () {
      userOff = false;
      cancelPendingStart();
      cancelVerify();
      lastMode = '';
      lastSig = '';
      filterOn = false;
      setEnabled(false);
      requestStop();
    },
  });
})();
