/* ==========================================================================
   投屏 TV 插件前端（v1.63.0）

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
             start: start, input: input, prev: prev, next: next };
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
    devices.forEach(function (d) {
      var row = el('div', 'casttv-device' + (d.udn === selectedUdn ? ' active' : ''));
      row.setAttribute('data-udn', d.udn || '');
      row.onclick = function () {
        selectedUdn = d.udn || '';
        renderDevices();
      };
      var name = el('div', 'casttv-dev-name', (d.is_tv ? '📺 ' : '▣ ') + (d.name || d.ip));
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
      selectedUdn = devices.length && devices[0].udn ? devices[0].udn : '';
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
    }
    // 兜底：列表为空 / 定位失败时，只投当前这一集
    if (!queue.length && p.srcUrl) {
      queue.push({ src_url: p.srcUrl, name: p.name || '', title: p.title || p.name || '', exists: true });
      startIndex = 0;
    }
    return {
      queue: queue,
      play_mode: MODE_LABEL[d.playMode] ? d.playMode : 'list',
      start_index: startIndex,
    };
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

  function doPlay() {
    if (!ui) return;
    var dev = currentDevice();
    if (!dev) { toast('请先选择一台设备', 'warning'); return; }
    var p = (lastCtx && lastCtx.player) || {};
    if (!p.srcUrl) { toast('当前没有可投屏的视频', 'warning'); return; }
    var q = buildQueue();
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
      if (ui) {
        ui.status.textContent = '已切到 ' + (r.title || '') + '（第 ' + r.index + '/' + r.count + ' 集）';
        ui.status.className = 'casttv-status ok';
        renderQueueInfo(r);
      }
      toast('已切换：' + (r.title || ''), 'success');
    });
  }

  function doStop(silent) {
    casting = false;
    stopPoll();
    return post('stop', {}).then(function (r) {
      if (!silent) toast(r.ok ? '已停止投屏' : ('停止失败：' + (r.error || '')), r.ok ? 'success' : 'warning');
      return r;
    });
  }

  function startPoll() {
    stopPoll();
    timer = setInterval(function () {
      post('status', {}).then(function (r) {
        if (!r.ok || !r.active) {
          casting = false;
          stopPoll();
          toast(r.reason ? ('投屏已结束：' + r.reason) : '投屏已结束', 'info');
          return;
        }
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
      doScan('');
      return true;
    },
    onPlayerClose: function () {
      stopPoll();
      closeDialog();
      if (casting) doStop(true);
    },
  });
})();
