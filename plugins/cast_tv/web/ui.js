/* ==========================================================================
   投屏 TV 插件前端（v1.63.2）

   宿主只提供「控制条按钮 + 向上菜单」，点「投屏 TV」后调用本文件的
   onAction(ctx)。ctx.player 带当前视频上下文；本文件负责：
     1) 创建设备选择对话框（挂到 body，z-index 高于播放器 3000）
     2) POST /api/plugins/cast_tv/action/scan 扫描设备（可手填 IP 兜底）
     3) 选中设备后 POST .../play，把当前视频投出去
     4) 轮询 status、停止投屏、播放器关闭时清理会话

   只投视频本身，不调用任何画质增强 / 滤镜接口。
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

  var API = '/api/plugins/cast_tv/action/';
  var app = null;
  var lastCtx = null;
  var devices = [];
  var selectedUdn = '';
  var timer = null;
  var casting = false;
  var castDeviceName = '';
  var currentSession = null;   // 最近一次 action_status 的会话快照（供再次打开对话框时显示）
  var queueRecs = [];          // 与 buildQueue().queue 一一对应的宿主本地记录对象（带 _key）
  var syncedIndex = -1;        // 已同步到宿主「上次播放记录」的队列下标；index 变化时写回

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = String(text);
    return n;
  }

  function toast(msg, type) {
    try { if (app && typeof app.enhanceToast === 'function') app.enhanceToast(msg, type || 'info'); }
    catch (e) { /* ignore */ }
  }

  function post(action, body) {
    return fetch(API + action, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {}),
    }).then(function (r) { return r.json(); }).catch(function (e) {
      return { ok: false, error: (e && e.message) || String(e) };
    });
  }

  function dialog() {
    var old = document.querySelector('.casttv-mask');
    if (old) old.remove();
    var mask = el('div', 'casttv-mask');
    var box = el('div', 'casttv-modal');

    var head = el('div', 'casttv-head');
    head.appendChild(el('span', 'casttv-title', '投屏 TV · 选择设备'));
    var x = el('button', 'casttv-x', '✕');
    x.title = '关闭';
    x.onclick = function () { closeDialog(); };
    head.appendChild(x);
    box.appendChild(head);

    // 「当前投屏」卡片：再次打开对话框时，直接显示已连接的电视并允许一键退出。
    // 由 action_status 驱动，不依赖对话框是否曾在本页面投过屏（服务重启/刷新后仍可查）。
    var current = el('div', 'casttv-current');
    current.id = 'casttv-current';
    current.style.display = 'none';
    var currentName = el('div', 'casttv-current-name', '');
    currentName.id = 'casttv-current-name';
    var currentMeta = el('div', 'casttv-current-meta', '');
    currentMeta.id = 'casttv-current-meta';
    var exitBtn = el('button', 'casttv-btn danger', '退出投屏');
    exitBtn.id = 'casttv-exit';
    exitBtn.onclick = function () { doStop(false); };
    current.appendChild(currentName);
    current.appendChild(currentMeta);
    current.appendChild(exitBtn);
    box.appendChild(current);

    var status = el('div', 'casttv-status', '正在扫描局域网设备（约 6 秒）…');
    box.appendChild(status);

    var queueInfo = el('div', 'casttv-queue', '');
    box.appendChild(queueInfo);

    var manual = el('div', 'casttv-manual');
    var input = el('input', 'casttv-input');
    input.type = 'text';
    input.placeholder = '手动输入电视 IP（自动扫描失败时填写，如 192.168.31.14）';
    var manualBtn = el('button', 'casttv-btn ghost', '按 IP 搜索');
    manualBtn.onclick = function () {
      var ip = (input.value || '').trim();
      if (!ip) { toast('请先输入电视 IP', 'warning'); return; }
      doScan(ip);
    };
    manual.appendChild(input);
    manual.appendChild(manualBtn);
    box.appendChild(manual);

    var list = el('div', 'casttv-list');
    box.appendChild(list);

    var hint = el('div', 'casttv-hint', '请确保电视已开启 DLNA / 投屏接收，且与电脑在同一路由器下；未连接访客 WiFi。');
    box.appendChild(hint);

    var foot = el('div', 'casttv-foot');
    var refresh = el('button', 'casttv-btn ghost', '重新扫描');
    refresh.onclick = function () { doScan(''); };
    var prev = el('button', 'casttv-btn ghost', '上一集');
    prev.id = 'casttv-prev';
    prev.style.display = 'none';
    prev.onclick = function () { doStep('prev'); };
    var next = el('button', 'casttv-btn ghost', '下一集');
    next.id = 'casttv-next';
    next.style.display = 'none';
    next.onclick = function () { doStep('next'); };
    var start = el('button', 'casttv-btn primary', '确定投屏');
    start.id = 'casttv-start';
    start.disabled = true;
    start.onclick = function () { doPlay(); };
    foot.appendChild(refresh);
    foot.appendChild(prev);
    foot.appendChild(next);
    foot.appendChild(start);
    box.appendChild(foot);

    mask.appendChild(box);
    mask.onclick = function (e) { if (e.target === mask) closeDialog(); };
    document.body.appendChild(mask);
    return { mask: mask, status: status, queue: queueInfo, list: list,
             start: start, input: input, prev: prev, next: next,
             current: current, currentName: currentName, currentMeta: currentMeta,
             exitBtn: exitBtn };
  }

  var ui = null;

  function closeDialog() {
    if (ui && ui.mask && ui.mask.parentNode) ui.mask.parentNode.removeChild(ui.mask);
    ui = null;
  }

  function renderDevices() {
    if (!ui) return;
    ui.list.innerHTML = '';
    if (!devices.length) {
      ui.list.appendChild(el('div', 'casttv-empty', '未发现设备。可尝试重新扫描，或手动输入电视 IP。'));
      ui.start.disabled = true;
      return;
    }
    var activeKey = currentDeviceKey();
    devices.forEach(function (d) {
      var isCurrent = !!activeKey && String(d.udn || d.ip || '') === activeKey;
      var row = el('div', 'casttv-device' + (d.udn === selectedUdn ? ' active' : '')
                   + (isCurrent ? ' current-device' : ''));
      row.setAttribute('data-udn', d.udn || '');
      row.onclick = function () {
        selectedUdn = d.udn || '';
        renderDevices();
      };
      var name = el('div', 'casttv-dev-name', (d.is_tv ? '📺 ' : '▣ ') + (d.name || d.ip)
                   + (isCurrent ? '（投屏中）' : ''));
      var sub = el('div', 'casttv-dev-sub', (d.model || d.manufacturer || 'DLNA 设备') + ' · ' + d.ip);
      row.appendChild(name);
      row.appendChild(sub);
      ui.list.appendChild(row);
    });
    ui.start.disabled = false;
  }

  function doScan(ip) {
    if (!ui) return;
    devices = []; selectedUdn = '';
    ui.status.textContent = ip ? ('正在按 IP ' + ip + ' 搜索设备…') : '正在扫描局域网设备（约 6 秒）…';
    ui.status.className = 'casttv-status loading';
    ui.start.disabled = true;
    renderDevices();
    post('scan', { target_ip: ip || '' }).then(function (r) {
      if (!ui) return;
      if (!r.ok) {
        ui.status.textContent = r.error || '扫描失败';
        ui.status.className = 'casttv-status error';
        return;
      }
      devices = r.devices || [];
      // 优先选中当前正在投屏的电视，避免用户误把同网的另一台设备当成目标。
      var key = currentDeviceKey();
      var hit = key ? devices.filter(function (x) { return String(x.udn || x.ip || '') === key; })[0] : null;
      selectedUdn = hit ? (hit.udn || '') : (devices.length && devices[0].udn ? devices[0].udn : '');
      ui.status.textContent = '发现 ' + (r.count || devices.length) + ' 台可投屏设备' + (r.local_ip ? ('（本机 ' + r.local_ip + '）') : '');
      ui.status.className = 'casttv-status ok';
      renderDevices();
    });
  }

  function currentDevice() {
    for (var i = 0; i < devices.length; i++) {
      if ((devices[i].udn || '') === selectedUdn) return devices[i];
    }
    return null;
  }

  var MODE_LABEL = { list: '列表播放', loop_list: '列表循环', loop_one: '单视频循环' };

  /* 从宿主播放器（ctx.app.dlgPlayer）读取当前播放列表，构造纯数据队列。
     宿主已把整个 Vue 实例通过 ctx.app 交给插件，这里只读公开的播放器状态，
     不访问任何网盘凭据 / Cookie。列表播放模式也一并读出，投屏按同一规则切集。 */
  function buildQueue() {
    var d = (app && app.dlgPlayer) || {};
    var p = (lastCtx && lastCtx.player) || {};
    var list = d.list || [];
    var queue = [];
    var recs = [];              // 与 queue 同序同长：每项对应的宿主 rec，供切集时同步播放记录
    var startIndex = 0;
    var curIdx = (typeof app.playerIndex === 'function') ? app.playerIndex() : -1;
    for (var i = 0; i < list.length; i++) {
      var rec = list[i];
      if (!rec || rec.exists === false) continue; // 与本地播放器一致：跳过已丢失文件
      var src = (typeof app.playerSrcUrl === 'function') ? app.playerSrcUrl(rec) : '';
      if (!src) continue;
      if (i === curIdx) startIndex = queue.length;
      queue.push({
        src_url: src,
        name: rec.file || rec.title || '',
        title: rec.title || rec.file || '',
        exists: true,
      });
      recs.push(rec);
    }
    // 兜底：列表为空 / 定位失败时，只投当前这一集
    if (!queue.length && p.srcUrl) {
      queue.push({ src_url: p.srcUrl, name: p.name || '', title: p.title || p.name || '', exists: true });
      recs.push(null);          // 无宿主 rec 对象，单集也不切集，不同步
      startIndex = 0;
    }
    return {
      queue: queue,
      recs: recs,
      play_mode: MODE_LABEL[d.playMode] ? d.playMode : 'list',
      start_index: startIndex,
    };
  }

  /* 投屏切集时同步宿主播放器：列表选中态切到电视当前集（标题 / 高亮跟随），
     但本地 video 保持暂停、不自动加载播放；同时把当前集写回上次播放记录。
     仅 index 真正变化才调用，首次起播不动（不暂停本地、不抹掉原始进度）。 */
  function syncLocalEpisode(idx) {
    if (!(idx >= 0) || idx === syncedIndex) return;
    syncedIndex = idx;
    var rec = queueRecs[idx];
    if (!rec || !app) return;
    try {
      if (typeof app.playerSyncCastEpisode === 'function') app.playerSyncCastEpisode(rec);
      else if (typeof app.playerNoteExternalEpisode === 'function') app.playerNoteExternalEpisode(rec);
    } catch (e) { /* 同步失败不影响投屏 */ }
  }

  function fmtSec(s) {
    if (!(s >= 0)) return '--:--';
    var n = Math.floor(s);
    var m = Math.floor(n / 60);
    return (m < 10 ? '0' : '') + m + ':' + ((n % 60) < 10 ? '0' : '') + (n % 60);
  }

  function renderQueueInfo(r) {
    if (!ui) return;
    if (!r || !r.count) { ui.queue.textContent = ''; ui.queue.style.display = 'none'; return; }
    ui.queue.style.display = '';
    var mode = MODE_LABEL[r.play_mode] || r.play_mode || '列表播放';
    var idx = (typeof r.index === 'number' ? r.index : 0) + 1;
    var prog = '';
    if (r.duration > 0 && r.rel >= 0) prog = ' · ' + fmtSec(r.rel) + '/' + fmtSec(r.duration);
    ui.queue.textContent = '模式：' + mode + '　第 ' + idx + ' / ' + r.count + ' 集' + prog;
  }

  /* 显示/隐藏「当前投屏」卡片。r 来自 action_status，active=false 时整块隐藏。 */
  function renderCurrent(r) {
    currentSession = r || null;
    if (!ui) return;
    var active = !!(r && r.active);
    ui.current.style.display = active ? '' : 'none';
    if (!active) return;
    var dev = r.device || {};
    ui.currentName.textContent = '当前投屏：' + (dev.name || r.device_name || dev.ip || '未知设备');
    var bits = [];
    if (r.title) bits.push(r.title);
    if (r.count) bits.push('第 ' + ((typeof r.index === 'number' ? r.index : 0) + 1) + ' / ' + r.count + ' 集');
    if (r.play_mode && MODE_LABEL[r.play_mode]) bits.push(MODE_LABEL[r.play_mode]);
    if (r.duration > 0 && r.rel >= 0) bits.push(fmtSec(r.rel) + '/' + fmtSec(r.duration));
    ui.currentMeta.textContent = bits.join(' · ');
  }

  function currentDeviceKey() {
    if (!currentSession || !currentSession.active) return '';
    var d = currentSession.device || {};
    return String(d.udn || d.ip || '');
  }

  function doPlay() {
    if (!ui) return;
    var dev = currentDevice();
    if (!dev) { toast('请先选择一台设备', 'warning'); return; }
    var p = (lastCtx && lastCtx.player) || {};
    if (!p.srcUrl) { toast('当前没有可投屏的视频', 'warning'); return; }
    var q = buildQueue();
    queueRecs = q.recs || [];
    syncedIndex = q.start_index;   // 首次起播只记基准，不写记录，保留投屏前原始进度
    ui.start.disabled = true;
    ui.status.textContent = '正在连接 ' + (dev.name || dev.ip) + '…';
    post('play', {
      device: dev,
      origin: window.location.origin,
      src_url: p.srcUrl,
      name: p.name,
      title: p.title,
      queue: q.queue,
      play_mode: q.play_mode,
      start_index: q.start_index,
    }).then(function (r) {
      if (!ui) return;
      if (!r.ok) {
        ui.status.textContent = r.error || '投屏失败';
        ui.status.className = 'casttv-status error';
        ui.start.disabled = false;
        return;
      }
      casting = true;
      castDeviceName = r.device_name || (dev.name || dev.ip);
      renderCurrent({ active: true, device: dev, device_name: castDeviceName,
                      title: r.title, index: r.index, count: r.count,
                      play_mode: r.play_mode, rel: -1, duration: -1 });
      ui.status.textContent = '已投屏至 ' + castDeviceName + (r.warning ? ('：' + r.warning) : '');
      ui.status.className = 'casttv-status ok';
      renderQueueInfo(r);
      ui.start.textContent = '停止投屏';
      ui.start.disabled = false;
      ui.start.onclick = function () { doStop(); };
      ui.prev.style.display = '';
      ui.next.style.display = '';
      startPoll();
      toast('已投屏至 ' + castDeviceName + (r.count > 1 ? ('，将按' + (MODE_LABEL[r.play_mode] || '列表') + '播放 ' + r.count + ' 集') : ''), 'success');
      setTimeout(function () { closeDialog(); }, 1100);
    });
  }

  function doStep(op) {
    post(op, {}).then(function (r) {
      if (!r.ok) { toast(r.error || '切换失败', 'warning'); return; }
      syncLocalEpisode(r.index);   // 手动切集也把当前集写回宿主播放记录
      if (ui) {
        ui.status.textContent = '已切到 ' + (r.title || '') + '（第 ' + r.index + '/' + r.count + ' 集）';
        ui.status.className = 'casttv-status ok';
        renderQueueInfo(r);
      }
      toast('已切换：' + (r.title || ''), 'success');
    });
  }

  /* 退出投屏：先停轮询、清界面，再让后端断岗。后端用 stop_requested + generation
     双闸门保证在途 watch 线程不会把下一集又推上去。 */
  function doStop(silent) {
    casting = false;
    stopPoll();
    renderCurrent(null);
    renderDevices();   // 立即清掉列表里的「（投屏中）」标记，不等下次扫描
    if (ui) {
      ui.status.textContent = '正在退出投屏…';
      ui.status.className = 'casttv-status loading';
      renderQueueInfo(null);
      ui.start.textContent = '确定投屏';
      ui.start.disabled = !(devices && devices.length);
      ui.start.onclick = function () { doPlay(); };
      ui.prev.style.display = 'none';
      ui.next.style.display = 'none';
    }
    return post('stop', {}).then(function (r) {
      var msg = r.ok ? '已退出投屏' : ('退出失败：' + (r.error || ''));
      if (ui) {
        ui.status.textContent = msg;
        ui.status.className = r.ok ? 'casttv-status ok' : 'casttv-status error';
      }
      if (!silent) toast(msg, r.ok ? 'success' : 'warning');
      return r;
    });
  }

  function resetToIdle(r) {
    casting = false;
    renderCurrent(null);
    renderDevices();
    if (ui) {
      ui.status.textContent = r && r.reason ? ('投屏已结束：' + r.reason) : '投屏已结束';
      ui.status.className = 'casttv-status';
      renderQueueInfo(null);
      ui.start.textContent = '确定投屏';
      ui.start.disabled = !(devices && devices.length);
      ui.start.onclick = function () { doPlay(); };
      ui.prev.style.display = 'none';
      ui.next.style.display = 'none';
    }
  }

  function startPoll() {
    stopPoll();
    timer = setInterval(function () {
      post('status', {}).then(function (r) {
        if (!r.ok || !r.active) {
          stopPoll();
          resetToIdle(r);
          toast(r && r.reason ? ('投屏已结束：' + r.reason) : '投屏已结束', 'info');
          return;
        }
        syncLocalEpisode(r.index);   // 自动切集由后端 watch 线程驱动，轮询到新 index 即同步
        renderCurrent(r);
        renderQueueInfo(r);
      });
    }, 2500);
  }

  function stopPoll() {
    if (timer) { clearInterval(timer); timer = null; }
  }

  HUB.register('cast_tv', {
    onReady: function (ctx) {
      app = ctx.app || null;
    },
    onAction: function (ctx) {
      if (!ctx || ctx.action !== 'cast-tv') return false;
      lastCtx = ctx;
      app = ctx.app || app;
      ui = dialog();
      // 先问后端是否已有投屏会话：对话框是重新打开的也要能看到当前设备并退出。
      post('status', {}).then(function (r) {
        if (!ui) return;
        if (r && r.active) {
          casting = true;
          // 对话框重新打开：重建 rec 映射，并把本地列表选中态同步到电视当前集
          // （用户可能在电视端按过上/下一集，本地项要跟上）。随后轮询继续跟踪切集。
          var q = buildQueue();
          queueRecs = q.recs || [];
          var realIndex = (typeof r.index === 'number') ? r.index : q.start_index;
          syncedIndex = -1;              // 强制下面这次同步生效
          syncLocalEpisode(realIndex);
          renderCurrent(r);
          renderQueueInfo(r);
          ui.status.textContent = '检测到当前正在投屏：' + (r.device_name || '');
          ui.status.className = 'casttv-status ok';
          ui.start.textContent = '改投此设备';
          ui.prev.style.display = '';
          ui.next.style.display = '';
          startPoll();
        } else {
          renderCurrent(null);
        }
        doScan('');
      });
      return true;
    },
    onPlayerClose: function () {
      stopPoll();
      closeDialog();
      // 无条件收尾：dialog 可能经其它路径打开过，casting 标志不一定可靠。
      doStop(true);
    },
  });
})();
