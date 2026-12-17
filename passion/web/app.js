/* GameSaveCloudDisk 前端 SPA：Vue3 + Element Plus（暗色主题） */
const { createApp, computed, h } = Vue;
const RawMessage = ElementPlus.ElMessage;
const RawNotification = ElementPlus.ElNotification;
const TOAST_MS = 10000; // 通知停留时长（毫秒）：到期自动关闭，鼠标悬浮期间暂停

/* 通知包装：10 秒自动消失 + 鼠标悬浮暂停（Element Plus 原生不支持悬浮暂停，自行接管计时） */
function armToastTimer(inst, selector) {
  setTimeout(() => {
    const list = document.querySelectorAll(selector + ':not(.toast-armed)');
    const el = list[list.length - 1];
    if (!el) return;
    el.classList.add('toast-armed');
    let timer = setTimeout(() => { try { inst.close(); } catch (_) { } }, TOAST_MS);
    el.addEventListener('mouseenter', () => clearTimeout(timer));
    el.addEventListener('mouseleave', () => {
      clearTimeout(timer);
      timer = setTimeout(() => { try { inst.close(); } catch (_) { } }, TOAST_MS);
    });
  }, 30);
}

function ElMessage(optionsOrString, extra) {
  const options = typeof optionsOrString === 'string' ? { message: optionsOrString, ...(extra || {}) } : { ...(optionsOrString || {}) };
  options.duration = 0; // 自动关闭由包装器接管（悬浮暂停）
  const inst = RawMessage(options);
  armToastTimer(inst, '.el-message');
  return inst;
}
['success', 'warning', 'info', 'error'].forEach((k) => {
  ElMessage[k] = (msg, extra) => ElMessage(typeof msg === 'string' ? { message: msg, ...(extra || {}) } : { ...msg, type: k, ...(extra || {}) });
});

function ElNotification(options) {
  const opts = { ...(options || {}), duration: 0 }; // 自动关闭由包装器接管（悬浮暂停）
  const inst = RawNotification(opts);
  armToastTimer(inst, '.el-notification');
  return inst;
}

/* v1.37.0：使用密语自动转存专用 Toast —— 5 秒后自动关闭。
   不走上面 10 秒 + 悬浮暂停的通用包装器，直接用 Element Plus 原生 duration，
   保证「自动关闭、5 秒」这一需求精确生效。 */
function showSecretToast(message, type) {
  return RawMessage({
    message: message,
    type: type || 'success',
    duration: 5000,
    showClose: true,
  });
}

const { ElMessageBox } = ElementPlus;
const ElLoading = ElementPlus.ElLoading;   // 选择导出包 / 分析阶段的全屏遮罩，避免大文件期间界面无反馈

/* ================= 工具 ================= */
function fmtBytes(n) {
  if (n === null || n === undefined) return '—';
  if (n < 1024) return n + ' B';
  const units = ['KB', 'MB', 'GB', 'TB'];
  let v = n;
  for (const u of units) { v /= 1024; if (v < 1024) return v.toFixed(v < 10 ? 1 : 0) + ' ' + u; }
  return v.toFixed(0) + ' PB';
}
function fmtTime(ts) {
  if (!ts) return '—';
  const d = ts > 1e11 ? new Date(Number(ts)) : new Date(Number(ts) * 1000);
  if (isNaN(d.getTime())) return '—';
  const p = (x) => String(x).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}
/* 一致性时间戳 → 可读时间：TST_20261125_093223_711 → 2026-11-25 09:32:23（无法解析返回空串） */
function fmtStampTime(stamp) {
  const m = /^TST_(\d{8})_(\d{6})/.exec(stamp || '');
  if (!m) return '';
  const d = m[1], t = m[2];
  return `${d.slice(0, 4)}-${d.slice(4, 6)}-${d.slice(6, 8)} ${t.slice(0, 2)}:${t.slice(2, 4)}:${t.slice(4, 6)}`;
}
/* 比较两个一致性时间戳新旧（TST_ 前缀后的时间字典序即时间序）：a 较新返回 1，b 较新返回 -1，相等/无法比较返回 0 */
function cmpStamp(a, b) {
  if (!a && !b) return 0;
  if (!a) return -1;
  if (!b) return 1;
  if (a === b) return 0;
  return a > b ? 1 : -1;
}
/* v1.38.0 视频轨道纯计算工具（只在 methods 内部调用，不进模板） */
function clampNum(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }
function round2(v) { return Math.round((Number(v) || 0) * 100) / 100; }
function skipNewId() { return 'sk_' + Date.now().toString(36) + '_' + Math.random().toString(36).slice(2, 7); }
/* 跳过区域最短时长（秒）：防止拖拽把区域压成 0 或反转 */
const SKIP_MIN_LEN = 0.5;
/* 判定「末点已贴到视频末尾」的容差（秒） */
const SKIP_TAIL_EPS = 0.25;
/* 自动跳过后的冷却（毫秒）：抵消 seek 后 timeupdate 残差，避免反复跳转死循环 */
const SKIP_SETTLE_MS = 700;
/* v1.39.1 新增跳过区域的默认长度（秒）：起点对齐红线当前位置，不再是固定 10 秒 */
const SKIP_ADD_LEN = 30;
/* 手动定位 / 拖拽红线时距视频末尾保留的余量（秒）：
   currentTime 精确等于 duration 会立即触发 ended，导致列表播放误切下一集（Video.js 同样做了此保护） */
const SCRUB_END_GUARD = 0.05;
/* v1.69.0 非全屏进度条区域无操作自动隐藏延时（毫秒）。
   与全屏影院的 3 秒空闲独立，仅控制 .player-track-panel + .player-controls 的淡出。 */
const PLAYER_CONTROLS_IDLE_MS = 8000;

async function api(method, url, body) {
  const opt = { method, headers: { 'Content-Type': 'application/json' } };
  if (body !== undefined) opt.body = JSON.stringify(body);
  const r = await fetch(url, opt);
  let j = {};
  try { j = await r.json(); } catch (e) { /* ignore */ }
  if (!r.ok) {
    const msg = (j.detail && j.detail.message) || j.message || ('HTTP ' + r.status);
    const err = new Error(msg);
    err.code = (j.detail && j.detail.code) || j.code || '';
    err.status = r.status;
    throw err;
  }
  return j;
}
/* v1.55.0 手动更新：ZIP 以 raw body 流式上传（插件包可达 400MB，
   绝不走 JSON / base64，避免浏览器内存爆掉）；文件名放在 ASCII header 里。 */
async function uploadManualZip(file, kind) {
  const url = kind === 'update' ? '/api/update/manual/upload' : '/api/plugins/manual/upload';
  const r = await fetch(url, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/octet-stream',
      'X-GSCD-Filename': encodeURIComponent(file.name || 'package.zip'),
    },
    body: file,
  });
  let j = {};
  try { j = await r.json(); } catch (e) { /* ignore */ }
  if (!r.ok) {
    const msg = (j.detail && j.detail.message) || j.message || ('HTTP ' + r.status);
    const err = new Error(msg);
    err.code = (j.detail && j.detail.code) || '';
    err.status = r.status;
    throw err;
  }
  return j;
}
const KEY_FIELDS = {
  baidu: { required: ['BDUSS'], optional: ['STOKEN', 'PTOKEN'] },
  quark: { required: ['__pus', '__puus', '__kp'], optional: ['kps', 'sign', 'vcode'] },
  xunlei: { required: ['access_token'], optional: ['refresh_token', 'user_id', 'device_id', 'exp'] },
};
function maskVal(v) {
  if (!v) return '(空)';
  if (v.length <= 10) return v.slice(0, 2) + '***';
  return v.slice(0, 4) + '***' + v.slice(-4);
}
/* 迅雷凭据是网页版 Bearer JWT / JSON，不是 Cookie 串，单独解析以便实时预览字段 */
function parseXunleiFields(raw) {
  const text = (raw || '').trim();
  const fields = {};
  if (text.startsWith('{')) {
    try {
      const obj = JSON.parse(text);
      Object.keys(obj).forEach((k) => {
        const v = obj[k];
        if (v !== null && v !== undefined && String(v).trim()) fields[k.trim()] = String(v).trim();
      });
    } catch (e) { /* 非 JSON 时忽略 */ }
  }
  text.split(';').forEach((part) => {
    const p = part.trim();
    if (!p || !p.includes('=')) return;
    const i = p.indexOf('=');
    const name = p.slice(0, i).trim();
    if (name && name.toLowerCase() !== 'authorization') fields[name] = p.slice(i + 1).trim();
  });
  const m = text.match(/(?:Bearer\s+)?(eyJ[A-Za-z0-9_\-.]+)/);
  if (m) {
    fields.access_token = m[1];
    try {
      let p = m[1].split('.')[1];
      p += '='.repeat((4 - (p.length % 4)) % 4);
      const bin = atob(p.replace(/-/g, '+').replace(/_/g, '/'));
      const json = decodeURIComponent(Array.prototype.map.call(bin, (ch) =>
        '%' + ('0' + ch.charCodeAt(0).toString(16)).slice(-2)).join(''));
      const claims = JSON.parse(json);
      if (claims.sub && !fields.user_id) fields.user_id = String(claims.sub);
      if (claims.exp) fields.exp = String(claims.exp);
    } catch (e) { /* JWT 解析失败不影响保存，后端会再次解析 */ }
  }
  return fields;
}
function parseCookieFields(raw, cloud) {
  if (cloud === 'xunlei') return parseXunleiFields(raw);
  const fields = {};
  (raw || '').split(';').forEach((part) => {
    part = part.trim();
    if (!part || !part.includes('=')) return;
    const i = part.indexOf('=');
    const name = part.slice(0, i).trim();
    if (name) fields[name] = part.slice(i + 1).trim();
  });
  return fields;
}

/* ================= 根组件 ================= */
const AppRoot = {
  data() {
    return {
      projects: [],
      projectDetail: null,
      selectedName: null,
      /* 移动端项目列表抽屉：桌面端不使用，也不影响桌面布局 */
      mobileNavOpen: false,
      activeCloud: 'baidu',
      /* macOS 跨平台：由 /api/app/platform 与浏览器 UA 双重判定，
         Windows 上保持 isMac=false、所有文案与改造前一致 */
      isMac: /Mac|iPhone|iPad/i.test((navigator.platform || '') + ' ' + (navigator.userAgent || '')),
      osPlatform: 'windows',
      osArch: '',
      rootLabel: '此电脑',
      explorerName: 'Windows 资源管理器',
      pathHint: '输入完整路径后回车定位，如 D:\\Games\\Saves',
      cloudIds: ['baidu', 'quark', 'xunlei'],
      cloudNames: { baidu: '百度网盘', quark: '夸克网盘', xunlei: '迅雷云盘' },
      /* v1.36.0 插件扩展：空插件目录时保持全空，界面不出现任何扩展说明 */
      pluginPlatforms: [],
      pluginHosts: {},
      /* 插件声明的「播放器增强」（按钮 / 面板 / 热键 / 列表操作）；
         宿主只按 schema 通用渲染，不认具体插件，未声明时全部为空 */
      pluginEnhancements: [],
      /* 网盘 Web 地址（Cookie 管理对话框「网盘地址」链接） */
      cloudWebUrls: {
        baidu: 'https://pan.baidu.com/disk/main#/index?category=all',
        quark: 'https://pan.quark.cn/list#/list/all',
        xunlei: 'https://pan.xunlei.com/',
      },
      /* v1.59.2 支持开发者对话框的「工具使用教学视频」，只展示文字、不展示 URL */
      toolTutorialUrl: 'https://www.bilibili.com/cheese/play/ss513353063',
      /* v1.59.0 凭证获取教学视频：百度/夸克 = Cookie，迅雷 = Authorization */
      cookieTutorialUrl: 'https://www.bilibili.com/cheese/play/ss513353063',
      authorizationTutorialUrl: 'https://www.bilibili.com/cheese/play/ep3499038',
      caps: {},                     // cloud -> capabilities
      cookies: { baidu: null, quark: null, xunlei: null },     // {list, current}
      accounts: { baidu: null, quark: null, xunlei: null },
      accountError: { baidu: null, quark: null, xunlei: null },
      schedStates: {},              // "project::cloud" -> running/stopped（后端权威）
      schedBusy: { baidu: false, quark: false, xunlei: false },  // 调度启停请求进行中（防连点）
      jobs: {},                     // "project::cloud" -> job（运行中）
      intervalDraft: { baidu: '', quark: '', xunlei: '' },
      syncCheck: { path: null, exists: null, is_dir: null, checking: false },  // 当前项目同步目录存在性
      /* 对话框 */
      dlgCreate: { visible: false, name: '' },
      _toastJobs: {},               // 近期结束任务一次性提示去重（job_id -> true）
      _secretNoticeIds: [],         // v1.37.0 使用密语转存通知去重（刷新页面不重复弹 Toast）
      dlgExplorer: { visible: false, mode: 'sync', path: null, entries: [], drives: [], userDirs: [], selected: null, keyword: '', searching: false, loading: false, pathEditing: false, pathInput: '' },
      dlgExportMode: { visible: false, mode: 'data' },   // 导出模式选择（默认仅数据 / 可选完整版）
      dlgExportProgress: {                              // 导出进度 + 日志
        visible: false, jobId: '', status: '', progress: 0, logs: [],
        file: '', file_name: '', error: '', _timer: null,
      },
      dlgImportProgress: {                              // 导入进度 + 实时日志（v1.32.0）
        visible: false, jobId: '', status: '', progress: 0, logs: [],
        error: '', result: null, _timer: null,
      },
      dlgCloud: { visible: false, cloud: null, stack: [], nodes: [], loading: false, keyword: '', selected: null, deleting: false },
      /* v1.39.2 「同步到其他网盘」前置勾选对话框：默认全部勾选，只同步被勾选的网盘 */
      dlgSyncTarget: { visible: false, source: '', label: '', selected: {}, busy: false },
      cloudQuota: { loading: false, total: 0, used: 0, ok: false },  // v1.36.0 备份目标对话框顶部容量
      dlgCookieMgr: { visible: false, cloud: null, list: [], current: null, checking: null },
      dlgCloudHelp: { visible: false, cloud: null },                    // v1.36.0 凭证获取说明
      dlgCookieEditor: { visible: false, cloud: null, editing: null, alias: '', raw: '', saving: false },
      consistency: { baidu: null, quark: null, xunlei: null },
      dlgSync: { visible: false, busy: false, direction: '', cloud: '' },
      dlgRestore: { visible: false, busy: false, label: '', time: '', info: null },
      scanning: false,
      fileScans: {},
      credOpen: { baidu: true, quark: true, xunlei: true },  // 「凭据」卡片折叠状态（每页签独立，默认展开）
      histDraft: { baidu: { start: null, end: null, alias: '' }, quark: { start: null, end: null, alias: '' }, xunlei: { start: null, end: null, alias: '' } },      // 时间范围 + 别名草稿（点查询才生效）
      histApplied: { baidu: { start: null, end: null, alias: '' }, quark: { start: null, end: null, alias: '' }, xunlei: { start: null, end: null, alias: '' } },    // 已应用的筛选条件
      histPageNo: { baidu: 1, quark: 1, xunlei: 1 },      // 备份历史当前页码（每页签独立）
      histSel: { baidu: [], quark: [], xunlei: [] },      // 备份历史当前页勾选行（每页签独立；翻页/筛选/刷新后清空）
      HIST_PAGE_SIZE: 20,
      /* 批量删除备份历史：二次确认 + 后台任务进度/日志对话框 */
      dlgHistDel: {
        visible: false, jobId: '', status: '', progress: 0, logs: [],
        error: '', result: null, cloud: '', count: 0, _timer: null,
      },
      appVersion: '—',
      /* v1.52.0 粘性上下文条：滚动越过同步目录后切换为「浮动态」样式 */
      stickyPinned: false,
      dlgDonate: { visible: false, mode: 'normal' },   // mode: consent=首次强制同意 / normal=常规查看
      donateQrUrl: '',
      donateQrFailed: false,
      /* v1.36.0 免责声明与首次同意状态 */
      disclaimer: { agreed: false, rejected: false, text: '' },
      dlgDisclaimerBlock: { visible: false },          // 点「不同意」后的全屏锁定遮罩
      /* 自动更新 */
      MANUAL_URL: 'https://www.winvpet.top/shop/tools?category=%E5%B8%B8%E7%94%A8%E5%B7%A5%E5%85%B7',
      updateInfo: { has_update: false, latest_version: '', can_auto_update: false, notes: '' },
      dlgUpdate: { visible: false, latest: '', notes: '', source: 'github', sources: [], loading: false },
      dlgUpd: { visible: false, state: 'idle', percent: 0, downloaded: 0, total: 0, message: '', error: '', applyFailed: false, busy: false, source: 'github', logs: [] },
      /* v1.51.0 插件管理（独立插件包：安装 / 升级 / 重装） */
      dlgPlugin: {
        visible: false, sources: [], source: 'baidu', loading: false,
        items: [], manifestVersion: '', manifestGenerated: '', manifestAvailable: false,
        /* 本机平台（由 /api/plugins/install/sources 的 platform 字段写入，
           默认 windows 与改造前的文案一致）：macOS 不展示 DLSS 5 相关说明 */
        platform: 'windows',
      },
      pluginState: { button_state: 'install', installed_count: 0, upgradable: [], items: [], loading: true },
      dlgPlugRun: {
        visible: false, state: 'idle', percent: 0, downloaded: 0, total: 0, message: '',
        error: '', logs: [], busy: false, source: 'baidu', index: 0, count: 0,
        current: '', done: [], failed: [],
      },
      /* v1.55.0 手动更新：插件批量 / 工具包单选共用一套拖拽导入面板 */
      dlgZipImport: {
        visible: false, kind: 'plugin', single: false,
        files: [], busy: false, dragover: false,
      },
      /* v1.56.0 设置：目前仅一项——UI 窗口所在显示器（默认主显示器） */
      dlgSettings: { visible: false, monitors: [], currentId: '', loading: false, saving: false },
      consistencyChecking: { baidu: false, quark: false, xunlei: false },  // 一致性校验进行中标记
      dragProj: null,               // 项目拖拽中：{ name, starred }
      dropHint: null,               // 拖拽插入位置指示：{ group, idx, after }
      bootId: null,                 // 服务实例标识基线（变化即服务重启过 → 自动刷新页面）
      /* 视频下载器（三个页签相互独立，状态按 cloud 分片） */
      dlPlatforms: [
        { id: 'bilibili', label: '哔哩哔哩', required: ['SESSDATA', 'bili_jct', 'DedeUserID'], optional: ['DedeUserID__ckMd5', 'buvid3', 'buvid4', 'sid'] },
        { id: 'douyin', label: '抖音', required: ['sessionid'], optional: ['sessionid_ss', 'sid_guard', 'ttwid', 'msToken', 'odin_tt', 'sid_tt', 'uid_tt'] },
        { id: 'xiaohongshu', label: '小红书', required: ['web_session'], optional: ['a1', 'webId', 'websectiga'] },
        { id: 'youtube', label: 'YouTube', required: [], optional: [] },
      ],
      dl: {
        urlDraft: { baidu: '', quark: '', xunlei: '' },
        platformSel: { baidu: 'auto', quark: 'auto', xunlei: 'auto' },
        /* 全局下载器：一次下载可上传到多选网盘的备份目录；
           ctxCloud 只用于后端任务/历史接口，默认第一个网盘。 */
        uploadClouds: [],
        ctxCloud: 'baidu',
        credential: { id: '', name: '' },
        settings: {
          baidu: { skip_existing: false, cloud_upload: false, sub_dir: null },
          quark: { skip_existing: false, cloud_upload: false, sub_dir: null },
          xunlei: { skip_existing: false, cloud_upload: false, sub_dir: null },
        },
        listMode: { baidu: false, quark: false, xunlei: false },   // 列表下载勾选框
        listKind: { baidu: 'normal', quark: 'normal', xunlei: 'normal' }, // normal=普通列表 / series=剧集列表
        concurrency: { baidu: 1, quark: 1, xunlei: 1 },            // 并发下载量（1-3，默认 1）
        validation: { baidu: {}, quark: {}, xunlei: {} },           // 开始下载校验失败的字段 → 红框提示
      },
      dlgDlPreview: {              // 「开始下载」后弹出的解析预览对话框
        visible: false, cloud: null,
        mode: 'list',              // list=普通列表 / series=剧集列表 / single=单视频
        stage: '',                 // lines=选线路 / content=已解析内容 / fallback=普通站点
        loading: false, starting: false,
        error: '', errorAllowStart: false,
        kind: '', title: '', context: null, hasMore: false,
        items: [], checked: {}, bulk: 'all', rendered: 50,
        info: null,
        vodMode: false,           // 是否走 VOD 剧集站解析链路
        lineList: [], lineId: '', lineName: '', lineTitle: '',
        seasons: [], seasonChecked: {}, activeSeason: '',
      },
      dlTasks: {},                  // "project::cloud" -> 下载任务概要（轮询维护）
      dlStarting: { baidu: false, quark: false, xunlei: false },
      dlgDlTask: { visible: false, cloud: null, task: null, _timer: null },
      dlgDlCookieMgr: { visible: false, cloud: null, all: [], selectedGlobal: '', selectedName: '', checking: null, _locateTimer: null },
      dlgDlCookieEditor: { visible: false, cloud: null, platform: '', editing: null, name: '', cookie_text: '', saving: false },
      drawerBackupHistory: { visible: false, cloud: null },
      drawerDlHistory: {
        visible: false, cloud: null, tab: 'url',
        history: [], records: [], favorites: [], urlSelection: [], uploading: false,
        recChecked: {},        // 已下载记录勾选状态：key -> bool，默认全部勾选
        recordsBusy: false,    // 删除 / 清理请求进行中
        tableHeight: 520,      // 列表可视高度（打开抽屉时按窗口高度计算）
        /* 下载历史：链接模糊搜索 / 时间范围 / 时间排序 / 分页 */
        histQuery: { keyword: '', start: '', end: '', sort: 'asc', page: 1, pageSize: 50 },
        /* 收藏夹（全局）：别名 + URL 双模糊搜索 / 时间范围 / 时间排序 / 分页 */
        favQuery: { alias: '', url: '', start: '', end: '', sort: 'asc', page: 1, pageSize: 50 },
        /* 加入收藏 / 修改别名 / 移除收藏 共用一个对话框（mode 区分） */
        favDialog: { visible: false, mode: 'add', row: null, alias: '', busy: false, error: '' },
        DL_PAGE_SIZES: [50, 100, 200, 300, 400, 500],
      },
      drawerSchemes: { visible: false, cloud: null, total: 0, groups: [] },
      dlgDlDir: { visible: false, loading: false, dirs: [], selected: null, syncPath: '', newName: '', creating: false, deleting: false },
      dlgDirPicker: {                // 播放器多级目录选择框（本地 / 三家云盘通用）
        visible: false, source: 'local', loading: false, error: '',
        rootChildren: [], selected: '', selectedLabel: '', selectedTrail: [],
      },
      dlgPlayer: {
        visible: false, cloud: null,
        list: [], current: null,
        sort: 'name', timeDir: 'desc', order: [], playMode: 'list',
        ready: false, transcoding: false, progress: 0, stage: '', error: '',
        playing: false, curTime: 0, duration: 0, volume: 0.8,
        listVisible: true,          // 右侧播放列表默认展开
        rate: 1, rates: [0.5, 0.75, 1, 1.25, 1.5, 2],
        cinema: false,              // 浏览器全屏影院模式（只展示视频画面）
        cinemaFallback: false,      // Fullscreen API 被拒绝时的「窗口内影院模式」
        controlMenu: '',            // 当前展开的「插件控制条动作」菜单 key（<插件id>:<动作id>）
        _menuHoverTimer: null,      // 悬浮菜单离开延时关闭计时器（跨按钮与菜单间 8px 间隙）
        castSync: false,            // 当前选中集由投屏同步驱动：本地 video 暂停、不自动加载
        uiVisible: true,            // 影院模式下 UI 是否可见（空闲 3 秒后隐藏）
        _idleTimer: null,           // 影院空闲计时器
        controlsIdle: false,        // v1.69.0 非全屏下进度条区域是否因无操作隐藏（空闲 8 秒）
        _controlsIdleTimer: null,   // v1.69.0 非全屏进度条空闲计时器（与影院 _idleTimer 完全隔离）
        _cinemaExitAt: 0,           // 最近一次退出全屏时间戳（避免 Esc 误关播放器）
        _timer: null, _dragIdx: -1, _overIdx: -1,
        /* 目录 / 来源切换（本地同步目录、三家云盘备份目录） */
        source: 'local',            // local | baidu | quark | xunlei
        sourceDirs: [],             // 兼容旧接口：根目录 + 一级子目录
        sourceDir: '',              // 当前目录 id（本地为相对路径 / 云盘为 trail）
        sourceDirLabel: '',         // 当前目录可读名称
        dirBySource: {},            // 记住每个来源上次选中的目录
        dirError: '', listError: '',
        dirLoading: false, listLoading: false,
        cloudTranscode: false,      // 云盘直链编码不兼容时的 ffmpeg 兜底
        pendingKey: '',             // 打开播放器时希望定位到的记录 key
        _restore: null,             // 上次播放记录恢复状态（运行时，不持久化）
        _pendingTime: 0,            // 待恢复的播放进度（秒），loadedmetadata 时 seek
        _lastSaveAt: 0,             // 播放进度节流保存时间戳
        /* 插件播放器增强的运行时状态：{ <enhanceId>: {open, loading, error, device, fields} }
           device 为能力探测结果，fields 为面板参数当前值（P1 起持久化到插件配置） */
        enhance: {},
        /* v1.38.0 视频轨道 / 跳过区域（播放器内运行时状态，配置本身落后端全局库） */
        skip: {
          regions: [],              // [{id, start, end, to_end, tail_offset}] 当前视频生效的跳过区域
          selectedId: '',           // 当前选中的区域 id（Delete 删除 / 属性面板显示）
          propsVisible: false,      // 右侧属性面板默认隐藏，避免遮挡视频
          propsAutoShown: false,    // 只在首次选中时自动展开一次，之后完全尊重用户显示/隐藏
          configs: [],              // 全局配置清单（GET /api/app/skip-configs 缓存）
          activeId: '',             // 全局「使用中」配置 id
          currentConfigId: '',      // 当前轨道关联的配置 id（决定「保存 / 更新配置」按钮）
          currentConfigName: '',
          dirty: false,             // 相对 currentConfigId 是否已改动（用于提示）
          loaded: false,            // 全局配置是否已加载
          _drag: null,              // 跳过区域拖拽快照（不参与渲染）
          _scrub: null,             // v1.39.1 红线专用矮轨道的拖拽快照（不参与渲染）
          _scrubHoverT: null,       // v1.39.1 矮轨道 hover 位置的时间预览（秒）
          _settleUntil: 0,          // 自动跳过冷却截止时间戳
          _appliedKey: '',          // 已套用配置的视频 key（切视频时重新套用）
          _endGuardAt: 0,           // 贴尾区域触发「本集结束」的防抖时间戳
          _lastSkipAt: 0,           // 上次自动跳过时间（诊断用）
        },
      },
      /* v1.38.0 跳过区域配置对话框 */
      dlgSkipConfigs: {
        visible: false, list: [], selectedId: '', activeId: '', busy: false, deleteTarget: null,
      },
      dlgSkipSave: {
        visible: false, mode: 'save', name: '', error: '', busy: false,
      },
      dlgTag: {
        visible: false, cloud: null, record: null, currentTitle: '',
        tags: [], newName: '', selected: '', saving: false,
        deleteTarget: null, deleting: false,
      },
      /* v1.43.0 前端运行时错误诊断：意外报错时弹窗展示并提供一键复制 */
      dlgError: {
        visible: false, items: [], submitting: false, copied: false,
      },
    };
  },
  computed: {
    /* 插件声明的「播放列表顶部操作」扁平列表（如 DLSS 5 的刷新播放进度）：
       未声明时为空数组，模板据此完全不渲染，界面与旧版一致。 */
    pluginListActions() {
      const out = [];
      (this.pluginEnhancements || []).forEach((e) => {
        (e.list_actions || []).forEach((a) => {
          if ((a.placement || 'playlist_top') !== 'playlist_top') return;
          out.push({
            id: a.id,
            label: a.label,
            title: a.title,
            css_class: a.css_class,
            action: a.action,
            eid: e.id,
            spec: e,
            disabled: !!(this.dlgPlayer.dirLoading || this.dlgPlayer.listLoading),
          });
        });
      });
      return out;
    },
    /* 稳定缓存每个网盘当前页数据，避免勾选触发重渲染时新数组导致表格清空选择 */
    histPageRows() {
      const out = {};
      (this.cloudIds || []).forEach((c) => { out[c] = this.histPage(c); });
      return out;
    },
    histPageBaidu() {
      return this.histPage('baidu');
    },
    histPageQuark() {
      return this.histPage('quark');
    },
    histPageXunlei() {
      return this.histPage('xunlei');
    },
    /* 任务历史抽屉：下载历史 / 收藏夹当前页数据用 computed 稳定缓存。
       直接在模板里写 dlHistPage()/dlFavPage() 会在每次勾选触发重渲染时返回新数组，
       el-table 检测到 data 引用变化后清空 selection，导致「无法勾选、无法删除」。 */
    dlHistPageRows() {
      return this.dlHistPage();
    },
    dlFavPageRows() {
      return this.dlFavPage();
    },
    /* v1.49.0 更新渠道：当前选中渠道 / 是否可用 / 提示文案 */
    currentUpdateSource() {
      return (this.dlgUpdate.sources || []).find((x) => x.source === this.dlgUpdate.source) || null;
    },
    currentSourceReady() {
      return !!(this.currentUpdateSource && this.currentUpdateSource.ready);
    },
    canConfirmUpdate() {
      return this.currentSourceReady && !this.dlgUpdate.loading;
    },
    updateHintText() {
      const s = this.currentUpdateSource;
      if (!s) return '';
      if (s.ready) {
        if (s.source === 'github') return '';
        return '确定后会把官方分享转存到你自己的' + s.name + '根目录，再下载 v' + this.dlgUpdate.latest + ' 升级包；转存要求账号保持登录有效。';
      }
      if (s.source === 'github') return s.reason || 'GitHub 渠道当前不可用';
      if (!s.has_cookie) {
        return s.name + '还没有 Cookie 凭据。网盘更新必须先把它转存到你的网盘，请先在对应网盘页签的「管理 Cookie」中粘贴并选用一条有效凭据。';
      }
      return s.reason || (s.name + '渠道当前不可用');
    },
    /* v1.51.0 插件管理：按钮三态 / 勾选 / 渠道提示 */
    pluginButtonState() {
      return this.pluginState.button_state || 'install';
    },
    pluginButtonLabel() {
      return { install: '插件安装', update: '更新插件', idle: '插件管理' }[this.pluginButtonState] || '插件安装';
    },
    currentPluginSource() {
      return (this.dlgPlugin.sources || []).find((x) => x.source === this.dlgPlugin.source) || null;
    },
    pluginSourceReady() {
      return !!(this.currentPluginSource && this.currentPluginSource.ready);
    },
    pickedPlugins() {
      return (this.dlgPlugin.items || []).filter((p) => p.picked && p.action !== 'external').map((p) => p.id);
    },
    pickedCount() {
      return this.pickedPlugins.length;
    },
    pickedHasAction() {
      return (this.dlgPlugin.items || []).some((p) => p.picked && p.action !== 'external');
    },
    canConfirmPlugin() {
      return this.pluginSourceReady && !this.dlgPlugin.loading && this.pickedCount > 0;
    },
    pluginHintText() {
      const s = this.currentPluginSource;
      if (!s) return '';
      if (!s.ready) {
        if (!s.has_cookie) {
          return s.name + '还没有 Cookie 凭据，无法转存插件包。请先到该网盘的「管理 Cookie」中粘贴并选用一条有效凭据。';
        }
        return s.reason || (s.name + '渠道当前不可用');
      }
      if (!this.pickedCount) return '请至少勾选一个插件。';
      return '确定后会把所选插件包转存到你自己的' + s.name + '根目录（并清理该插件的旧版本包），下载完成后自动安装并生效。安装过程不可中断。';
    },
    zipImportTitle() {
      return this.dlgZipImport.kind === 'update' ? '手动更新 · 工具包' : '手动更新 · 插件';
    },
    zipImportCanConfirm() {
      const z = this.dlgZipImport;
      return !z.busy && z.files.some((f) => f.status !== 'bad');
    },
    /* 下载任务是否进行中：供下载任务对话框 footer 切换「停止 / 关闭」按钮 */
    dlTaskRunning() {
      const t = this.dlgDlTask.task;
      return !!t && t.status === 'running';
    },
    /* v1.59.5 取消中：停止请求已受理（task.cancel=true）但后端仍在中断当前
       下载 / 等待线程收尾。此期间必须展示「正在取消中」loading 并禁用停止
       按钮，直到后端把 status 置为 stopped/failed 等终态为止。 */
    dlTaskCancelling() {
      const t = this.dlgDlTask.task;
      return !!t && t.status === 'running' && t.cancel === true;
    },
    cfg() {
      if (!this.projectDetail) return null;
      return this.projectDetail.clouds[this.activeCloud] || {};
    },
    /* 同步目录已配置但本地不存在 → 警告并禁用网盘区 */
    syncMissing() {
      return !!(this.projectDetail && this.projectDetail.sync_path && this.syncCheck.exists === false);
    },
    /* 本地资源管理器：关键字即时过滤当前目录（回车仍触发递归搜索） */
    expFiltered() {
      const d = this.dlgExplorer;
      const kw = (d.keyword || '').trim().toLowerCase();
      if (d.searching || !kw) return d.entries;
      return d.entries.filter((e) => e.name.toLowerCase().includes(kw));
    },
    /* Cookie 编辑器：解析字段列表 */
    editorFields() {
      const d = this.dlgCookieEditor;
      const fields = parseCookieFields(d.raw, d.cloud);
      const spec = KEY_FIELDS[d.cloud] || { required: [], optional: [] };
      const names = Object.keys(fields);
      const order = [...spec.required, ...spec.optional.filter((x) => names.includes(x)), ...names.filter((n) => !spec.required.includes(n) && !spec.optional.includes(n))];
      return order.map((name) => ({
        name,
        masked: maskVal(fields[name]),
        kind: spec.required.includes(name) ? '必需' : spec.optional.includes(name) ? '可选' : null,
      }));
    },
    editorMissing() {
      const d = this.dlgCookieEditor;
      const spec = KEY_FIELDS[d.cloud] || { required: [] };
      const fields = parseCookieFields(d.raw, d.cloud);
      return spec.required.filter((k) => !(k in fields));
    },
    /* 项目列表分组：收藏置顶组 / 普通组，组内按 sort_no 升序（缺失时按名称兜底） */
    starredProjects() {
      return this.projects.filter((p) => p.starred)
        .sort((a, b) => (a.sort_no || 0) - (b.sort_no || 0) || a.name.localeCompare(b.name));
    },
    normalProjects() {
      return this.projects.filter((p) => !p.starred)
        .sort((a, b) => (a.sort_no || 0) - (b.sort_no || 0) || a.name.localeCompare(b.name));
    },
    /* 下载器凭证页签：优先用插件声明的平台（v1.70.0 起平台能力由插件提供），
       插件未安装时回退内置列表，保证空插件目录仍能管理存量凭证。 */
    dlActivePlatforms() {
      const ps = this.pluginPlatforms || [];
      return ps.length ? ps : this.dlPlatforms;
    },
    /* 全局下载器的后端上下文：优先取多选目标第一项，未选时取当前/默认网盘 */
    dlCtx() {
      const picked = (this.dl.uploadClouds || [])[0];
      return picked || this.dl.ctxCloud || this.activeCloud || (this.cloudIds || [])[0] || 'baidu';
    },
    dlCookiesAll() {
      return this.dlgDlCookieMgr.all || [];
    },
    dlCookieTableHeight() {
      return Math.max(240, Math.min(460, Math.round((window.innerHeight || 900) * 0.52)));
    },
    /* 下载器凭证编辑器：整段 Cookie 解析出的字段列表（掩码 + 必需/可选标签） */
    dlEditorFields() {
      const d = this.dlgDlCookieEditor;
      const fields = this.parseDlCookieText(d.cookie_text);
      const spec = this.dlPlatformSpec(d.platform);
      const names = Object.keys(fields);
      const order = [
        ...spec.required.filter((n) => names.includes(n)),
        ...spec.optional.filter((n) => names.includes(n)),
        ...names.filter((n) => !spec.required.includes(n) && !spec.optional.includes(n)),
      ];
      return order.map((name) => ({
        name,
        masked: maskVal(fields[name]),
        kind: spec.required.includes(name) ? '必需' : spec.optional.includes(name) ? '可选' : null,
      }));
    },
    dlEditorMissing() {
      const d = this.dlgDlCookieEditor;
      const spec = this.dlPlatformSpec(d.platform);
      const fields = this.parseDlCookieText(d.cookie_text);
      return spec.required.filter((k) => !(k in fields));
    },
  },
  methods: {
    /* 迅雷用「凭据」而非「Cookie」，统一文案 */
    credTerm(cloud) { return cloud === 'xunlei' ? '凭据' : 'Cookie'; },
    /* 平台凭证字段规范：优先取插件声明（v1.70.0 起平台能力由插件提供），
       再回退内置默认；插件未安装时仍能用内置 spec 渲染凭证表单。 */
    dlPlatformSpec(id) {
      return (this.pluginPlatforms || []).find((p) => p.id === id)
        || this.dlPlatforms.find((p) => p.id === id)
        || { required: [], optional: [] };
    },

    /* ---------- v1.56.0 设置：UI 窗口显示器 ---------- */
    async openSettings() {
      this.dlgSettings.visible = true;
      this.dlgSettings.loading = true;
      try {
        const j = await api('GET', '/api/app/monitors');
        this.dlgSettings.monitors = j.monitors || [];
        this.dlgSettings.currentId = j.current_id || '';
      } catch (e) {
        this.dlgSettings.monitors = [];
        ElMessage.error('读取显示器信息失败：' + (e.message || e));
      } finally {
        this.dlgSettings.loading = false;
      }
    },
    async saveMonitorSetting() {
      const id = this.dlgSettings.currentId;
      if (!id) { ElMessage.warning('请先选择一个显示器'); return; }
      this.dlgSettings.saving = true;
      try {
        const j = await api('POST', '/api/app/display-settings', { monitor_id: id });
        const m = j.monitor || {};
        ElMessage.success(
          '已将界面窗口设置到「' + (m.name || '所选显示器') + '」' +
          (j.moved ? '，当前窗口已移动过去' : '，下次打开窗口时生效')
        );
        this.dlgSettings.visible = false;
      } catch (e) {
        ElMessage.error('保存设置失败：' + (e.message || e));
      } finally {
        this.dlgSettings.saving = false;
      }
    },
    /* ---------- 移动端判定 ---------- */
    isMobileLayout() {
      return !!(window.matchMedia && window.matchMedia('(max-width: 820px)').matches);
    },
    isMobileDevice() {
      if (!this.isMobileLayout()) return false;
      const ua = navigator.userAgent || '';
      return (navigator.maxTouchPoints || 0) > 0
        || /Android|iPhone|iPad|iPod|Mobile/i.test(ua);
    },

    /* ---------- 项目 ---------- */
    async loadProjects() {
      const j = await api('GET', '/api/projects');
      this.projects = j.projects;
      if (this.selectedName && !this.projects.find((p) => p.name === this.selectedName)) {
        this.selectedName = null;
        this.projectDetail = null;
      }
    },
    /* ---------- 项目列表：移动端「单击即选中」 ----------
       触摸设备没有 hover：删除图标原本只在 .project-item:hover 时才 visible，
       个别浏览器（iOS Safari 尤甚）会把第一次点按当成「悬停揭示」处理并吞掉 click，
       表现为必须点两下才选中。这里用 touchend 兜底选中，浏览器随后补发的合成 click
       用时间戳去重；桌面端 _projTapAt 恒为 0，走的还是原来的 @click，行为不变。 */
    projTouchStart(ev) {
      const t = ev.touches && ev.touches[0];
      this._projTouch = t ? { x: t.clientX, y: t.clientY } : null;
    },
    projTouchEnd(p, ev) {
      const start = this._projTouch;
      this._projTouch = null;
      const t = ev.changedTouches && ev.changedTouches[0];
      if (!start || !t) return;
      // 手指明显滑动 → 视为滚动列表，不选中
      if (Math.abs(t.clientX - start.x) > 10 || Math.abs(t.clientY - start.y) > 10) return;
      // 点在收藏 / 删除按钮上 → 交给按钮自己的 click，避免误选中
      if (ev.target && ev.target.closest && ev.target.closest('.pi-star, .pi-del')) return;
      this._projTapAt = Date.now();
      this.selectProject(p.name);
    },
    projClick(name) {
      // touchend 已处理过同一次点按：忽略浏览器补发的合成 click
      if (Date.now() - (this._projTapAt || 0) < 400) return;
      this.selectProject(name);
    },
    async selectProject(name) {
      // 下载任务运行中禁止切换项目（下载过程锁定，与页签切换拦截一致）
      if (this.selectedName && this.selectedName !== name && this.hasRunningDlForProject()) {
        ElMessage.warning('下载任务进行中：请等待完成或停止下载后再切换项目');
        return;
      }
      this.selectedName = name;
      await this.loadProject();
      // 移动端：选中项目后自动收起左侧项目抽屉
      if (this.isMobileLayout()) this.mobileNavOpen = false;
    },
    async loadProject() {
      if (!this.selectedName) return;
      const j = await api('GET', '/api/projects/' + encodeURIComponent(this.selectedName));
      this.histSel = { baidu: [], quark: [], xunlei: [] };   // 项目数据刷新后旧勾选失效
      this.projectDetail = j.project;
      // v1.52.0：项目切换后粘性条里的项目名会变，重新测量高度与固定态
      this.$nextTick(() => this.setupSticky());
      this.consistency = { baidu: null, quark: null, xunlei: null };
      const c = this.activeCloud;
      // 网盘卡片同时展示全部网盘，凭据/账号状态必须逐盘独立加载，不能只加载当前页签
      const allClouds = this.cloudIds || Object.keys(this.projectDetail.clouds || {});
      for (const id of allClouds) {
        if (this.projectDetail.clouds[id]) {
          this.intervalDraft[id] = this.fmtInterval(this.projectDetail.clouds[id].interval || '00:05:00');
        }
      }
      await Promise.all(allClouds.map((id) => this.loadCookies(id)));
      allClouds.forEach((id) => this.loadAccount(id));
      this.loadDownloader(c);
      this.checkSyncPath();
    },
    /* 页签切换联动：Cookie/账号 + 下载器设置（各页签独立加载） */
    cloudTabChanged(cloud) {
      this.loadCookies(cloud);
      this.loadDownloader(cloud);
    },
    /* 校验同步目录本地是否存在（误删除/移动/改名后给出警告并禁用网盘区） */
    async checkSyncPath() {
      const p = this.projectDetail && this.projectDetail.sync_path;
      if (!p) { this.syncCheck = { path: null, exists: null, is_dir: null, checking: false }; return; }
      this.syncCheck.checking = true;
      try {
        const j = await api('GET', '/api/local/exists?path=' + encodeURIComponent(p));
        // 防竞态：快速切换项目后仅当路径仍匹配时才应用结果
        if (this.projectDetail && this.projectDetail.sync_path === p) {
          this.syncCheck = { path: p, exists: !!j.exists, is_dir: !!j.is_dir, checking: false };
        }
      } catch (e) {
        if (this.projectDetail && this.projectDetail.sync_path === p) {
          this.syncCheck = { path: p, exists: null, is_dir: null, checking: false };
        }
      }
    },
    openCreateProject() {
      this.dlgCreate.name = '';
      this.dlgCreate.visible = true;
    },
    async doCreateProject() {
      const name = this.dlgCreate.name.trim();
      if (!name) { ElMessage.warning('请输入项目名称'); return; }
      try {
        await api('POST', '/api/projects', { name });
        this.dlgCreate.visible = false;
        await this.loadProjects();
        this.selectProject(name);
        ElMessage.success('项目创建成功（备份方式：覆盖上传，云端同名旧内容会先移除再上传，旧版本可在备份历史中还原）');
      } catch (e) { ElMessage.error(e.message); }
    },
    async delProject(name) {
      try {
        await ElMessageBox.confirm(`确定删除项目「${name}」吗？其 save_proj 下的数据目录将一并删除。`, '删除项目', { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' });
      } catch (e) { return; }
      try {
        await api('DELETE', '/api/projects/' + encodeURIComponent(name));
        ElMessage.success('项目已删除');
        this.loadProjects();
      } catch (e) { ElMessage.error(e.message); }
    },

    /* ---------- 项目收藏置顶与组内拖拽排序 ---------- */
    /* 星标开关（样式与备份历史收藏星一致）：收藏后项目固定在顶部收藏组 */
    async toggleStar(p) {
      try {
        const j = await api('PATCH', '/api/projects/' + encodeURIComponent(p.name) + '/star', { starred: !p.starred });
        await this.loadProjects();
        ElMessage({ type: 'success', message: j.project.starred ? '已收藏置顶，可在收藏组内拖拽排序' : '已取消收藏', duration: 6000 });
      } catch (e) { ElMessage.error(e.message); }
    },
    projDragStart(e, p) {
      this.dragProj = { name: p.name, starred: !!p.starred };
      e.dataTransfer.effectAllowed = 'move';
      e.dataTransfer.setData('text/plain', p.name);   // 非空 data：Firefox 等浏览器需要
    },
    /* 仅同组 dragover 才 preventDefault（允许 drop）；跨组放行默认行为 → 禁止光标且 drop 不触发 */
    projDragOver(e, groupStarred) {
      const d = this.dragProj;
      if (!d || d.starred !== groupStarred) return;
      e.preventDefault();
      e.dataTransfer.dropEffect = 'move';
      this.dropHint = { group: groupStarred, ...this._dropPos(e, groupStarred) };
    },
    projDrop(e, groupStarred) {
      const d = this.dragProj;
      this.dropHint = null;
      if (!d || d.starred !== groupStarred) return;
      e.preventDefault();
      const list = groupStarred ? this.starredProjects : this.normalProjects;
      const from = list.findIndex((p) => p.name === d.name);
      if (from < 0) return;
      const { idx, after } = this._dropPos(e, groupStarred);
      let target = idx + (after ? 1 : 0);
      if (target > from) target -= 1;   // 原项先移除，目标索引修正
      if (target === from) return;      // 位置未变化，不落盘
      const names = list.map((p) => p.name);
      names.splice(from, 1);
      names.splice(target, 0, d.name);
      names.forEach((n, i) => {
        const p = this.projects.find((x) => x.name === n);
        if (p) p.sort_no = i + 1;
      });
      this.saveProjectOrder();
    },
    projDragEnd() {
      this.dragProj = null;
      this.dropHint = null;
    },
    /* 指针垂直位置 → 插入位置：上半区插到该项前，下半区插到该项后；空白处插到末尾 */
    _dropPos(e, groupStarred) {
      const items = e.currentTarget.querySelectorAll(':scope > .project-item');
      for (let i = 0; i < items.length; i++) {
        const r = items[i].getBoundingClientRect();
        if (e.clientY < r.top + r.height / 2) return { idx: i, after: false };
      }
      return { idx: Math.max(items.length - 1, 0), after: true };
    },
    isDropTop(groupStarred, i) {
      const h = this.dropHint;
      return !!(h && h.group === groupStarred && h.idx === i && !h.after);
    },
    isDropBottom(groupStarred, i) {
      const h = this.dropHint;
      return !!(h && h.group === groupStarred && h.idx === i && h.after);
    },
    /* 持久化两组顺序：收藏组/普通组全量传回，各组 1..n 重编号；失败回滚为服务端顺序 */
    async saveProjectOrder() {
      try {
        await api('POST', '/api/projects/order', {
          starred: this.starredProjects.map((p) => p.name),
          normal: this.normalProjects.map((p) => p.name),
        });
      } catch (e) {
        ElMessage.error(e.message);
        this.loadProjects();
      }
    },

    /* ---------- 视频下载器（页签独立：设置 / 凭证 / 任务 / 历史） ---------- */
    /* 平台 Cookie 解析（与后端 parse_cookie_text 同规则：保留全部键值对） */
    parseDlCookieText(text) {
      const result = {};
      if (!text) return result;
      let s = String(text).trim();
      if (s.slice(0, 7).toLowerCase() === 'cookie:') s = s.slice(7);
      const chunks = [];
      for (const line of s.replace(/,/g, ';\n').split('\n')) {
        for (const part of line.split(';')) {
          const t = part.trim();
          if (t) chunks.push(t);
        }
      }
      for (const chunk of chunks) {
        const eq = chunk.indexOf('=');
        if (eq <= 0) continue;
        const key = chunk.slice(0, eq).trim().replace(/^:+/, '').trim();
        const value = chunk.slice(eq + 1).trim();
        if (key && value) result[key] = value;
      }
      return result;
    },
    /* URL 平台识别（与后端 PLATFORM_HOSTS 同规则），未命中返回 null（通用） */
    detectDlPlatform(url) {
      let host = '';
      try { host = (new URL(url).hostname || '').toLowerCase().replace(/\.$/, ''); } catch (e) { return null; }
      const hosts = Object.assign({
        'bilibili.com': 'bilibili', 'b23.tv': 'bilibili',
        'douyin.com': 'douyin', 'iesdouyin.com': 'douyin',
        'xiaohongshu.com': 'xiaohongshu', 'xhslink.com': 'xiaohongshu',
        'youtube.com': 'youtube', 'youtu.be': 'youtube',
      }, this.pluginHosts || {});
      for (const [domain, platform] of Object.entries(hosts)) {
        if (host === domain || host.endsWith('.' + domain)) return platform;
      }
      return null;
    },
    dlPlatformLabel(id) {
      const p = this.dlPlatforms.find((x) => x.id === id)
        || (this.pluginPlatforms || []).find((x) => x.id === id);
      return p ? p.label : '';
    },
    /* 下载器校验：字段级错误状态（红框），修正后即时清除 */
    dlFieldError(cloud, field) {
      return ((this.dl.validation || {})[cloud] || {})[field] || '';
    },
    dlClearError(cloud, field) {
      const all = { ...(this.dl.validation || {}) };
      const cur = { ...(all[cloud] || {}) };
      if (!cur[field]) return;
      delete cur[field];
      all[cloud] = cur;
      this.dl.validation = all;
    },
    /* 输入链接时：auto 模式下实时联动识别结果展示（列表解析在预览对话框中进行） */
    onDlInput(cloud) {
      this.dlClearError(cloud, 'url');
    },
    onPlatformChange(cloud) { /* 用户显式选择后以用户为准 */ },
    dlDetectHint(cloud) {
      const url = (this.dl.urlDraft[cloud] || '').trim();
      if (!url) return '';
      const detected = this.detectDlPlatform(url);
      return '识别：' + (detected ? this.dlPlatformLabel(detected) : '通用（无需凭证）');
    },
    async loadDownloader(cloud) {
      if (!this.selectedName) return;
      try {
        const j = await api('GET', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${cloud}/settings`);
        this.dl.settings = { ...this.dl.settings, [cloud]: j.settings };
        this.dl.credSummary = { ...this.dl.credSummary, [cloud]: j.credential_summary };
        this.dl.ffmpeg = { ...this.dl.ffmpeg, [cloud]: j.ffmpeg_available };
        this.dl.credential = { id: j.selected_global || '', name: j.selected_name || '' };
      } catch (e) { /* 项目未加载完成等场景静默 */ }
    },
    /* 多选目标变化会改变下载器上下文（取第一项）：同步加载该网盘的下载设置 */
    onUploadTargetsChange() {
      this.dlClearError(this.dlCtx, 'target');
      this.loadDownloader(this.dlCtx);
    },
    async saveDlSettings(cloud, patch) {
      try {
        const j = await api('PUT', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${cloud}/settings`, patch);
        this.dl.settings = { ...this.dl.settings, [cloud]: j.settings };
      } catch (e) { ElMessage.error(e.message); this.loadDownloader(cloud); }
    },
    async onCloudUploadChange(cloud, v) {
      await this.saveDlSettings(cloud, { cloud_upload: v });
      this.dlClearError(cloud, 'target');
      if (v) {
        if (!(this.dl.uploadClouds || []).length) ElMessage.warning('已开启「下载到网盘」：请先选择要上传到的网盘');
        else ElMessage.success('已开启「下载到网盘」：下载完成后将分别上传到所选网盘的备份目录');
      } else {
        ElMessage.info('已关闭「下载到网盘」：文件将仅下载到本地同步目录');
      }
    },

    /* ---------- 下载子目录选择 ---------- */
    async openDlDirDlg(cloud) {
      const d = this.dlgDlDir;
      d.cloud = cloud;
      d.selected = null;
      d.newName = '';
      d.deleting = false;
      d.syncPath = (this.projectDetail && this.projectDetail.sync_path) || '';
      d.visible = true;
      d.loading = true;
      try {
        const j = await api('GET', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${cloud}/directories`);
        d.dirs = j.dirs || [];
        d.syncPath = j.sync_path || '';
        const cur = (this.dl.settings[cloud] || {}).sub_dir;
        if (cur) d.selected = d.dirs.find((x) => x.name === cur) || null;
      } catch (e) { ElMessage.error(e.message); }
      finally { d.loading = false; }
    },
    async dlDirCreate() {
      const d = this.dlgDlDir;
      const name = (d.newName || '').trim();
      if (!name) { ElMessage.warning('请输入子目录名称'); return; }
      d.creating = true;
      try {
        await api('POST', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${d.cloud}/directories`, { name });
        ElMessage.success('子目录已创建：' + name);
        d.newName = '';
        const j = await api('GET', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${d.cloud}/directories`);
        d.dirs = j.dirs || [];
        d.selected = d.dirs.find((x) => x.name === name) || null;
      } catch (e) { ElMessage.error(e.message); }
      finally { d.creating = false; }
    },
    async dlDirConfirm() {
      const d = this.dlgDlDir;
      if (!d.selected) { ElMessage.warning('请先选中一个子目录'); return; }
      await this.saveDlSettings(d.cloud, { sub_dir: d.selected.name });
      this.dlClearError(d.cloud, 'subdir');
      d.visible = false;
      ElMessage.success('下载子目录已设置：' + d.selected.name);
    },
    /* v1.35.0：显式清空子目录 = 直接下载到同步目录根 / 网盘备份目录根 */
    async dlDirUseRoot() {
      const d = this.dlgDlDir;
      await this.saveDlSettings(d.cloud, { sub_dir: null });
      this.dlClearError(d.cloud, 'subdir');
      d.selected = null;
      d.visible = false;
      ElMessage.success('已改为使用同步目录根目录（不选择子目录）');
    },
    async dlDirDelete(row) {
      const d = this.dlgDlDir;
      if (!row || !row.name || d.deleting) return;
      const tip = `确定删除子目录「${row.name}」吗？该目录下可能存有已下载的视频等本地文件，确认删除会把该目录连同目录内的所有文件、子文件夹一并永久删除且不可恢复（无论目录内是否有文件都会执行删除）。`;
      try {
        await ElMessageBox.confirm(tip, '删除子目录', {
          type: 'warning', confirmButtonText: '确认删除', cancelButtonText: '取消',
          confirmButtonClass: 'el-button--danger',
        });
      } catch (_) { return; }
      d.deleting = true;
      try {
        const j = await api('POST', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${d.cloud}/directories/delete`, { name: row.name });
        ElMessage.success('子目录已删除：' + row.name + (j.cleared_sub_dir ? '（已同步清空当前下载子目录设置）' : ''));
        if (j.cleared_sub_dir) await this.loadDownloader(d.cloud);
        if (d.selected && d.selected.name === row.name) d.selected = null;
        const r = await api('GET', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${d.cloud}/directories`);
        d.dirs = r.dirs || [];
        d.syncPath = r.sync_path || d.syncPath;
      } catch (e) { ElMessage.error(e.message); }
      finally { d.deleting = false; }
    },

    /* ---------- 开始下载 ---------- */
    dlRunningTask(cloud) {
      const job = this.dlTasks[this.selectedName + '::' + cloud];
      return job && job.status === 'running' ? job : null;
    },
    hasRunningDlForProject() {
      return Object.values(this.dlTasks).some((j) => j.project === this.selectedName && j.status === 'running');
    },
    /* 页签切换拦截：当前项目有运行中的下载任务时禁止切换（下载过程不可后台） */
    beforeCloudLeave() {
      if (this.hasRunningDlForProject()) {
        ElMessage.warning('下载任务进行中：请等待完成或停止下载后再切换页签');
        return false;
      }
      return true;
    },
    async dlStart(cloud) {
      const url = (this.dl.urlDraft[cloud] || '').trim();
      const settings = this.dl.settings[cloud] || {};
      const detail = this.projectDetail || {};
      const clouds = detail.clouds || {};
      const errs = {};
      if (!url) errs.url = '请先粘贴视频链接';
      else if (!/^https?:\/\//i.test(url)) errs.url = '请输入有效的 HTTP/HTTPS 视频链接';
      if (!detail.sync_path) errs.sync = '项目尚未选择同步目录：请先在上方为项目选择本地同步目录（下载文件的根目录）';
      else if (this.syncCheck.exists === false) errs.sync = '同步目录不存在：请重新选择有效的本地同步目录';
      // v1.35.0：下载子目录允许为空，不再校验 sub_dir；留空即下载到同步目录根 /
      // 网盘备份目录根，由后端按 sub_dir/group 统一计算目录。
      if (settings.cloud_upload) {
        const targets = this.dl.uploadClouds || [];
        if (!targets.length) errs.target = '已开启「下载到网盘」：请先选择要上传到的网盘';
        else {
          const missing = targets.filter((cid) => !(clouds[cid] || {}).target_dir);
          if (missing.length) {
            errs.target = '所选网盘中有尚未设置备份目录的，请先在对应卡片点击「选择」';
          }
        }
      }
      this.dl.validation = { ...(this.dl.validation || {}), [cloud]: errs };
      if (Object.keys(errs).length) {
        ElMessage.warning(errs.url || errs.sync || errs.target);
        return;
      }
      // 打开解析预览对话框：列表模式解析列表勾选、单视频模式解析视频信息；确认后才真正开始下载
      this.openDlPreview(cloud);
    },

    /* ---------- 下载预览对话框（线路优先 → 列表/剧集/单视频） ---------- */
    dlPreviewUrl() {
      const d = this.dlgDlPreview;
      return (this.dl.urlDraft[d.cloud] || '').trim();
    },
    dlPreviewTitle() {
      const d = this.dlgDlPreview;
      if (d.stage === 'lines') return '选择下载线路 · 线路优先解析';
      if (d.mode === 'series') return '剧集列表下载 · 解析确认';
      if (d.mode === 'list') return '列表下载 · 解析确认';
      return '下载预览 · 解析确认';
    },
    dlPreviewModeText() {
      const d = this.dlgDlPreview;
      if (d.stage === 'lines') return '线路优先（先选线路，再解析该线路列表）';
      if (d.mode === 'series') return '剧集列表（按季分栏，默认全选）';
      if (d.mode === 'list') return '普通列表（勾选要下载的条目，默认全选）';
      return '单视频下载';
    },
    /* 「查看解析方案」抽屉 */
    async openParseSchemes(cloud) {
      const d = this.drawerSchemes;
      d.visible = true; d.cloud = cloud;
      try {
        const j = await api('GET', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${cloud}/parse_schemes`);
        d.total = j.total || 0; d.groups = j.groups || [];
      } catch (e) { ElMessage.error(e.message); }
    },
    openDlPreview(cloud) {
      const d = this.dlgDlPreview;
      d.visible = true; d.cloud = cloud;
      const isList = !!this.dl.listMode[cloud];
      d.mode = isList ? (this.dl.listKind[cloud] === 'series' ? 'series' : 'list') : 'single';
      d.loading = true; d.starting = false;
      d.error = ''; d.errorAllowStart = false;
      d.kind = ''; d.title = ''; d.context = null; d.hasMore = false;
      d.items = []; d.checked = {}; d.bulk = 'all'; d.rendered = 50;
      d.info = null;
      d.stage = ''; d.vodMode = false;
      d.lineList = []; d.lineId = ''; d.lineName = ''; d.lineTitle = '';
      d.seasons = []; d.seasonChecked = {}; d.activeSeason = '';
      // 所有模式统一先做线路优先探测：有线路先让用户选，没有则无缝回退原有解析
      this.dlpProbe();
    },
    dlpRetry() {
      const d = this.dlgDlPreview;
      d.loading = true; d.error = ''; d.errorAllowStart = false;
      d.stage = ''; d.vodMode = false;
      d.lineList = []; d.lineId = ''; d.lineName = ''; d.lineTitle = '';
      d.seasons = []; d.seasonChecked = {}; d.activeSeason = '';
      this.dlpProbe();
    },
    async dlpProbe() {
      const d = this.dlgDlPreview;
      const cloud = d.cloud;
      const url = (this.dl.urlDraft[cloud] || '').trim();
      try {
        const j = await api('POST', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${cloud}/resolve_vod`,
          { url, mode: d.mode });
        const r = j.result || {};
        if (r.stage === 'lines' && (r.lines || []).length) {
          d.stage = 'lines'; d.vodMode = true;
          d.lineList = r.lines;
          d.lineId = r.lines[0].id;          // 默认选中站点排序的第一条线路
          d.lineName = r.lines[0].name;
          d.lineTitle = r.title || '选择线路';
          d.loading = false;
          return;
        }
        // v1.36.0：插件站点无「线路」时直接返回 stage=content（季 / 选集清单），
        // 不再回退到普通解析链路，否则会丢失多季 tab 与季 / 集信息。
        if (r.stage === 'content') {
          d.stage = 'content'; d.vodMode = true;
          d.title = r.title || '';
          d.seasons = r.seasons || [];
          d.seasonChecked = {};
          d.seasons.forEach((s) => { d.seasonChecked[s.key] = true; });
          d.activeSeason = d.seasons.length ? d.seasons[0].key : '';
          d.items = r.videos || [];
          const checked = {};
          d.items.forEach((it) => { checked[it.url] = true; });
          d.checked = checked; d.bulk = 'all'; d.rendered = Math.min(50, d.items.length) || 50;
          d.hasMore = false; d.context = null; d.kind = 'vod_series';
          d.info = d.mode === 'single' ? (r.info || null) : null;
          d.loading = false;
          if (d.mode === 'single' && !d.info) d.error = '未能解析出视频信息';
          else if (d.mode !== 'single' && !d.items.length) d.error = '未解析到任何选集';
          return;
        }
        d.stage = 'fallback'; d.vodMode = false;
      } catch (e) {
        d.stage = 'fallback'; d.vodMode = false;
      }
      // 无线路（或探测失败）：回退到原有 yt-dlp / 平台专用解析链路
      if (d.mode === 'single') this.dlpParseSingle(); else this.dlpParse();
    },
    async dlpUseLine() {
      const d = this.dlgDlPreview;
      if (!d.lineId) { ElMessage.warning('请先选择一条线路'); return; }
      const ln = d.lineList.find((x) => x.id === d.lineId);
      d.lineName = ln ? ln.name : d.lineId;
      d.loading = true; d.error = '';
      try {
        const j = await api('POST', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${d.cloud}/resolve_vod`, {
          url: (this.dl.urlDraft[d.cloud] || '').trim(), mode: d.mode, line_id: d.lineId,
        });
        const r = j.result || {};
        if (r.stage !== 'content') { d.error = '该线路解析失败，请重新选择线路'; d.loading = false; return; }
        d.stage = 'content';
        d.title = r.title || '';
        d.seasons = r.seasons || [];
        d.seasonChecked = {};
        d.seasons.forEach((s) => { d.seasonChecked[s.key] = true; });
        d.activeSeason = d.seasons.length ? d.seasons[0].key : '';
        d.items = r.videos || [];
        const checked = {};
        d.items.forEach((it) => { checked[it.url] = true; });   // 默认全选
        d.checked = checked; d.bulk = 'all'; d.rendered = Math.min(50, d.items.length) || 50;
        d.hasMore = false; d.context = null; d.kind = 'vod_series';
        d.info = d.mode === 'single' ? (r.info || null) : null;
        d.loading = false;
        if (d.mode === 'single' && !d.info) d.error = '未能解析出视频信息';
        else if (d.mode !== 'single' && !d.items.length) d.error = '该线路未解析到任何选集';
      } catch (e) {
        d.loading = false; d.error = e.message;
      }
    },
    async dlpParse() {
      const d = this.dlgDlPreview;
      const cloud = d.cloud;
      const url = (this.dl.urlDraft[cloud] || '').trim();
      try {
        const j = await api('POST', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${cloud}/parse_list`, {
          url, platform: 'auto',
        });
        const r = j.result || {};
        d.kind = r.kind || ''; d.title = r.title || ''; d.context = r.context || null;
        d.hasMore = !!r.has_more; d.items = r.videos || [];
        const checked = {};
        d.items.forEach((it) => { checked[it.url] = true; });   // 默认全选
        d.checked = checked; d.bulk = 'all'; d.rendered = Math.min(50, d.items.length) || 50;
        d.stage = 'content';
        // 剧集模式下若是普通站点（未检测到线路），把解析结果作为「全部剧集」单季展示
        if (d.mode === 'series') {
          d.seasons = [{ key: 's1', label: '全部剧集', episode_count: d.items.length, videos: d.items.slice() }];
          d.seasonChecked = { s1: true };
          d.activeSeason = 's1';
        }
        d.loading = false;
        if (!d.items.length) d.error = '未解析到任何视频条目';
      } catch (e) {
        d.loading = false;
        d.error = e.message;
        d.items = []; d.checked = {};
      }
    },
    async dlpParseMore() {
      const d = this.dlgDlPreview;
      const cloud = d.cloud;
      if (!d.hasMore || d.loadingMore) return;
      d.loadingMore = true;
      try {
        const j = await api('POST', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${cloud}/parse_list_more`, {
          kind: d.kind, context: d.context,
        });
        const r = j.result || {};
        for (const it of (r.videos || [])) {
          if (!d.items.find((x) => x.url === it.url)) {
            d.checked[it.url] = d.bulk !== 'none';   // 新加载条目跟随当前批量勾选状态
            d.items.push(it);
          }
        }
        d.hasMore = !!r.has_more;
        d.context = r.context || d.context;
        if (r.title) d.title = r.title;
        if (d.mode === 'series' && d.seasons.length === 1) {
          d.seasons[0].videos = d.items.slice();
          d.seasons[0].episode_count = d.items.length;
        }
      } catch (e) {
        d.hasMore = false;
        ElMessage.warning('加载更多失败：' + e.message);
      } finally { d.loadingMore = false; }
    },
    async dlpParseSingle() {
      const d = this.dlgDlPreview;
      const cloud = d.cloud;
      const url = (this.dl.urlDraft[cloud] || '').trim();
      try {
        const j = await api('POST', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${cloud}/video_info`, {
          url, platform: 'auto',
        });
        d.info = j.info || null;
        d.loading = false;
        if (!d.info) d.error = '未能解析出视频信息';
      } catch (e) {
        d.loading = false;
        d.error = e.message + '（若该平台为特殊直链，可选择「仍要开始下载」）';
        d.errorAllowStart = true;
        d.info = null;
      }
    },
    dlpToggle(url, v) {
      const d = this.dlgDlPreview;
      d.checked[url] = v;
      if (d.mode === 'series') this.dlpSyncSeasonChecked();
    },
    /* tab 勾选框表示「该季是否全选」：由每季集的勾选状态反推 */
    dlpSyncSeasonChecked() {
      const d = this.dlgDlPreview;
      const sc = {};
      d.seasons.forEach((s) => {
        sc[s.key] = s.videos.length > 0 && s.videos.every((it) => d.checked[it.url] !== false);
      });
      d.seasonChecked = sc;
    },
    dlpToggleSeason(key, v) {
      const d = this.dlgDlPreview;
      const s = d.seasons.find((x) => x.key === key);
      if (s) s.videos.forEach((it) => { d.checked[it.url] = v; });
      this.dlpSyncSeasonChecked();
    },
    dlpActiveSeasonVideos() {
      const d = this.dlgDlPreview;
      const s = d.seasons.find((x) => x.key === d.activeSeason);
      return s ? s.videos : [];
    },
    dlpTotalCount() {
      const d = this.dlgDlPreview;
      return d.items.length || d.seasons.reduce((n, s) => n + (s.videos || []).length, 0);
    },
    dlpCheckAll(all) {
      const d = this.dlgDlPreview;
      const c = {};
      d.items.forEach((it) => { c[it.url] = !!all; });
      d.checked = c; d.bulk = all ? 'all' : 'none';
      if (d.mode === 'series') this.dlpSyncSeasonChecked();
      ElMessage.success(all ? '已全部选中' : '已全部取消：请手动勾选要下载的条目');
    },
    dlpSelectedCount() {
      const d = this.dlgDlPreview;
      return d.items.filter((it) => d.checked[it.url] !== false).length;
    },
    onDlpScroll(e) {
      const el = e.target;
      const d = this.dlgDlPreview;
      if (!d) return;
      if (el.scrollTop + el.clientHeight >= el.scrollHeight - 60) {
        if (d.rendered < d.items.length) d.rendered = Math.min(d.items.length, d.rendered + 50);
        else if (d.hasMore) this.dlpParseMore();
      }
    },
    async copyToClipboard(text) {
      if (!text) return;
      try {
        await navigator.clipboard.writeText(text);
        ElMessage.success('已复制到剪贴板');
        return;
      } catch (_) { /* 非安全上下文走兜底 */ }
      try {
        const ta = document.createElement('textarea');
        ta.value = text;
        ta.style.position = 'fixed'; ta.style.opacity = '0';
        document.body.appendChild(ta);
        ta.select();
        const ok = document.execCommand('copy');
        document.body.removeChild(ta);
        if (ok) ElMessage.success('已复制到剪贴板');
        else ElMessage.error('复制失败，请手动选择复制');
      } catch (_) {
        ElMessage.error('复制失败，请手动选择复制');
      }
    },
    async dlpStart() {
      const d = this.dlgDlPreview;
      const cloud = d.cloud;
      const settings = this.dl.settings[cloud] || {};
      const url = (this.dl.urlDraft[cloud] || '').trim();
      d.starting = true;
      try {
        const vodSingle = d.mode === 'single' && d.vodMode && d.info && d.info.direct_url;
        const body = {
          // 历史记录始终保留用户粘贴的页面地址；剧集站单视频由下方 items 指定真实直链
          url,
          platform: 'auto',
          skip_existing: !!settings.skip_existing,
          cloud_upload: !!settings.cloud_upload,
          upload_clouds: settings.cloud_upload ? [...(this.dl.uploadClouds || [])] : [],
        };
        if (vodSingle) {
          // 选线路后拿到的 m3u8 直链直接下载，并强制用「剧名 + 集数」命名文件，
          // 避免 yt-dlp 对裸 m3u8 解析出 index 之类的通用文件名
          body.items = [{ url: d.info.direct_url, title: d.info.title || url }];
        } else if (d.mode !== 'single') {
          // v1.35.0：解析出多个页签（季 / 部）时，按页签名自动分子文件夹归类。
          // 剧集解析的每个视频带 season 字段，值与 tab 的 label 一致；缺失时按 url 反查所属 tab。
          // 只有多页签才分组，单个「全部剧集」保持原有行为，不额外建文件夹。
          const seasons = d.seasons || [];
          const multiTab = seasons.length > 1;
          const groupOf = (it) => {
            if (it.season) return String(it.season);
            const s = seasons.find((x) => (x.videos || []).some((v) => v.url === it.url));
            return s ? String(s.label || s.key || '') : '';
          };
          const items = d.items.filter((it) => d.checked[it.url] !== false)
            .map((it) => {
              const o = { url: it.url, title: it.title };
              if (multiTab) {
                const g = groupOf(it);
                if (g) o.group = g;
              }
              return o;
            });
          if (!items.length) { ElMessage.warning('当前为反选模式：请至少勾选一个要下载的条目'); return; }
          body.items = items;
          body.concurrency = Math.max(1, Math.min(3, parseInt(this.dl.concurrency[cloud], 10) || 1));
        }
        await api('POST', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${cloud}/start`, body);
        d.visible = false;
        ElMessage.info('下载任务已开始');
        this.openDlTaskDlg(cloud);
        this.poll();
      } catch (e) { ElMessage.error(e.message); }
      finally { d.starting = false; }
    },

    /* ---------- 下载任务对话框（运行中锁定，不可关闭/后台） ---------- */
    openDlTaskDlg(cloud) {
      this.dlgDlTask.cloud = cloud;
      // 打开时先给默认骨架，完整快照由 dlTaskPoll 立即填充
      if (!this.dlgDlTask.task || this.dlgDlTask.cloud !== cloud) {
        this.dlgDlTask.task = {
          status: 'running', phase: 'preparing', message: '正在读取任务状态…',
          items: [], logs: [], total: 0, done: 0,
          download_progress: 0, upload_progress: null, cloud_upload: false,
        };
      }
      this.dlgDlTask.visible = true;
      this.dlTaskPoll();
    },
    async dlTaskPoll() {
      clearTimeout(this.dlgDlTask._timer);
      if (!this.dlgDlTask.visible || !this.dlgDlTask.cloud) return;
      try {
        const j = await api('GET', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${this.dlgDlTask.cloud}/task`);
        if (j.task) {
          this.dlgDlTask.task = j.task;
          this.dlTasks[this.selectedName + '::' + this.dlgDlTask.cloud] = {
            ...(this.dlTasks[this.selectedName + '::' + this.dlgDlTask.cloud] || {}),
            job_id: j.task.job_id, project: j.task.project, cloud: j.task.cloud, status: j.task.status,
          };
          this.$nextTick(() => {
            const box = this.$refs.dlLogBox;
            if (box) box.scrollTop = box.scrollHeight;
          });
        } else if (this.dlgDlTask.task && this.dlgDlTask.task.status === 'running') {
          this.dlgDlTask.task = null;
        }
      } catch (e) { /* 服务瞬时不可用，下一轮重试 */ }
      this.dlgDlTask._timer = setTimeout(() => this.dlTaskPoll(), 1000);
    },
    async stopDlTask() {
      // dlTaskCancelling 是 computed 属性（布尔值），不是方法：必须属性访问，
      // 写成 this.dlTaskCancelling() 会抛 TypeError 并在渲染层报「页面渲染异常」（v1.59.6）
      if (this.dlTaskCancelling) return;   // 已在取消中：不重复发停止请求
      try {
        await ElMessageBox.confirm(
          '停止后：已下载完成的文件保留，未完成的条目终止。确认停止当前下载任务？',
          '停止下载', { confirmButtonText: '确认停止', cancelButtonText: '继续下载', type: 'warning' }
        );
      } catch (_) { return; }
      try {
        await api('POST', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${this.dlgDlTask.cloud}/stop`);
        // v1.59.5 停止请求已受理：立即进入「正在取消中」loading 态（轮询也会带回
        // 后端的 cancel=true，这里先本地置位让按钮状态零延迟切换，不傻等下一轮）
        if (this.dlgDlTask.task) this.dlgDlTask.task.cancel = true;
        ElMessage.info('停止请求已受理，正在取消当前下载任务…');
      } catch (e) { ElMessage.error(e.message); }
    },
    closeDlTaskDlg() {
      this.dlgDlTask.visible = false;
      clearTimeout(this.dlgDlTask._timer);
      this.loadProject();
      if (this.dlgDlTask.cloud) this.loadDownloader(this.dlgDlTask.cloud);
    },
    /* 下载任务对话框内的「视频播放器」入口（v1.33.0）：
       保持下载任务对话框可见与后台轮询，播放器 overlay 层级更高盖在其上；
       关闭播放器后自动回到下载进度页面，边下载边看已下载完的视频。 */
    async openPlayerFromDlTask() {
      const cloud = this.dlgDlTask.cloud;
      if (!cloud) return;
      try {
        await this.openPlayerFromDownloader(cloud);
      } catch (e) { ElMessage.error(e.message || '打开播放器失败'); }
    },
    dlTaskTagType(status) {
      if (status === 'completed') return 'success';
      if (status === 'failed') return 'danger';
      if (status === 'completed_with_errors') return 'warning';
      if (status === 'stopped') return 'info';
      if (status === 'cancelling') return 'warning';   // v1.59.5 取消中
      return 'primary';
    },
    dlTaskStatusText(task) {
      // v1.59.5 取消中优先展示：停止请求已受理但任务尚未真正终止
      if (task.status === 'running' && task.cancel === true) return '正在取消中…';
      const map = {
        running: task.phase === 'uploading' ? '上传中' : task.phase === 'downloading' ? '下载中' : '准备中',
        completed: '已完成', completed_with_errors: '部分失败', failed: '失败', stopped: '已停止',
      };
      return map[task.status] || '进行中';
    },
    dlItemTagType(status) {
      const map = { completed: 'success', skipped: 'info', failed: 'danger', stopped: 'info', uploading: 'warning' };
      return map[status] || 'primary';
    },
    dlItemStatusText(item) {
      const map = {
        queued: '排队中', extracting: '解析中', downloading: '下载中', processing: '处理中',
        uploading: '上传中', completed: item.upload_status === 'failed' ? '上传失败' : '已完成',
        skipped: '已跳过', stopped: '已停止', failed: '失败',
      };
      return map[item.status] || item.status;
    },
    fmtSpeed(bytesPerSec) {
      if (!bytesPerSec) return '—';
      return fmtBytes(bytesPerSec) + '/s';
    },

    /* ---------- 下载器凭证（全局唯一列表，无平台分类） ---------- */
    async openDlCookieMgr(cloud) {
      this.dlgDlCookieMgr.cloud = cloud || this.dlCtx;
      this.dlgDlCookieMgr.visible = true;
      await this.dlCmReload();
    },
    async dlCmReload() {
      if (!this.dlgDlCookieMgr.cloud) return;
      try {
        const j = await api('GET', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${this.dlgDlCookieMgr.cloud}/cookies`);
        this.dlgDlCookieMgr.all = j.all_cookies || [];
        this.dlgDlCookieMgr.selectedGlobal = j.selected_global || '';
        this.dlgDlCookieMgr.selectedName = j.selected_name || '';
        this.dl.credential = { id: j.selected_global || '', name: j.selected_name || '' };
      } catch (e) { ElMessage.error(e.message); }
    },
    dlCmAdd() {
      // 凭证不再分平台：platform 传空，由后端统一存入全局桶。
      this.dlgDlCookieEditor = {
        visible: true, cloud: this.dlgDlCookieMgr.cloud, platform: '',
        editing: null, name: '', cookie_text: '', saving: false,
      };
    },
    dlCmEdit(row) {
      this.dlgDlCookieEditor = {
        visible: true, cloud: this.dlgDlCookieMgr.cloud, platform: row.platform || '',
        editing: row.id, name: row.name, cookie_text: row.cookie_text || '', saving: false,
      };
    },
    async dlCmDelete(row) {
      try {
        await ElMessageBox.confirm(`确定删除凭证「${row.name}」吗？`, '删除凭证', { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' });
      } catch (_) { return; }
      try {
        await api('DELETE', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${this.dlgDlCookieMgr.cloud}/cookies/${row.id}`);
        ElMessage.success('凭证已删除');
        this.dlCmReload();
      } catch (e) { ElMessage.error(e.message); }
    },
    async dlCmSelect(row) {
      try {
        await api('POST', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${this.dlgDlCookieMgr.cloud}/cookies/${row.id}/select`);
        ElMessage.success(`已选用「${row.name}」：下载需要凭证时将自动使用这条`);
        await this.dlCmReload();
        this.dlCmLocateCurrent();
      } catch (e) { ElMessage.error(e.message); }
    },
    async dlCmCheck(row) {
      try {
        const j = await api('POST', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${this.dlgDlCookieMgr.cloud}/cookies/${row.id}/check`);
        if (j.ok === true) ElMessage.success(`登录有效（${j.uname || row.name}）`);
        else if (j.ok === false) ElMessage.error(j.message || 'Cookie 已失效，请重新获取');
        else ElMessage.info(j.message || '暂不支持自动验证，保存后可直接用于下载');
        this.dlCmReload();
      } catch (e) { ElMessage.error(e.message); }
    },
    /* 顶部「当前选用」链接：滚动定位到列表中对应凭证并短暂高亮 */
    dlCmLocateCurrent() {
      const id = this.dlgDlCookieMgr.selectedGlobal;
      if (!id) { ElMessage.info('当前尚未选用凭证'); return; }
      this.$nextTick(() => {
        const el = document.querySelector(`[data-dl-cookie-id="${id}"]`);
        if (!el) return;
        el.scrollIntoView({ block: 'center', behavior: 'smooth' });
        const row = el.closest('.el-table__row') || el;
        row.classList.add('dl-cookie-current-flash');
        clearTimeout(this.dlgDlCookieMgr._locateTimer);
        this.dlgDlCookieMgr._locateTimer = setTimeout(() => row.classList.remove('dl-cookie-current-flash'), 1400);
      });
    },
    async saveDlCookie() {
      const d = this.dlgDlCookieEditor;
      const name = (d.name || '').trim();
      const text = (d.cookie_text || '').trim();
      if (!name) { ElMessage.warning('请输入凭证别名'); return; }
      if (!d.editing && !text) { ElMessage.warning('请粘贴完整的 Cookie 字符串'); return; }
      d.saving = true;
      try {
        if (d.editing) {
          await api('PUT', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${d.cloud}/cookies/${d.editing}`, {
            name, cookie_text: text || undefined,
          });
        } else {
          await api('POST', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${d.cloud}/cookies`, {
            platform: '', name, cookie_text: text,
          });
        }
        ElMessage.success(d.editing ? '凭证已更新' : '凭证已保存');
        d.visible = false;
        await this.dlCmReload();
        this.loadDownloader(d.cloud);
      } catch (e) { ElMessage.error(e.message); }
      finally { d.saving = false; }
    },

    /* ---------- 任务历史（URL 历史 + 已下载记录） ---------- */
    async openDlHistory(cloud) {
      const d = this.drawerDlHistory;
      d.cloud = cloud;
      d.tab = 'url';
      d.urlSelection = [];
      d.recChecked = {};
      d.recordsBusy = false;
      // 列表最高高度贴齐抽屉可视区，超出由表格内部垂直滚动
      d.tableHeight = Math.max(260, (window.innerHeight || 900) - 300);
      d.histQuery.page = 1;
      d.favQuery.page = 1;
      d.favDialog.visible = false;
      d.visible = true;
      try {
        const [h, r, f] = await Promise.all([
          api('GET', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${cloud}/history`),
          api('GET', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${cloud}/records`),
          api('GET', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${cloud}/favorites`),
        ]);
        d.history = h.history || [];
        d.records = (r.records || []);
        d.favorites = f.favorites || [];
        this.dlRecCheckAll(true);   // 已下载记录默认全选
      } catch (e) { ElMessage.error(e.message); }
    },
    /* 「选用」把链接回填到当前可见的下载器 URL 输入框（全局下载器用 dlCtx，不再是旧网盘页签 activeCloud） */
    dlUseUrl(url) {
      const value = String(url || '').trim();
      if (!value) { ElMessage.warning('该记录没有可用链接'); return; }
      const cloud = this.dlCtx;
      this.dl.urlDraft = { ...this.dl.urlDraft, [cloud]: value };
      const detected = this.detectDlPlatform(value);
      if (detected) this.dl.platformSel = { ...this.dl.platformSel, [cloud]: 'auto' };
      this.dlClearError(cloud, 'url');
      this.drawerDlHistory.visible = false;
      ElMessage.success('已把链接回填到下载器 URL 输入框');
    },
    dlHistUse(row) { this.dlUseUrl(row.url); },
    favUse(row) { this.dlUseUrl(row.url); },
    async dlHistDeleteSelected() {
      const sel = this.drawerDlHistory.urlSelection || [];
      if (!sel.length) return;
      try {
        await ElMessageBox.confirm(`确定删除所选 ${sel.length} 条下载历史吗？`, '删除历史', { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' });
      } catch (_) { return; }
      try {
        await api('POST', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${this.drawerDlHistory.cloud}/history/delete`, { ids: sel.map((x) => x.id) });
        ElMessage.success('所选历史已删除');
        const h = await api('GET', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${this.drawerDlHistory.cloud}/history`);
        this.drawerDlHistory.history = h.history || [];
        this.drawerDlHistory.urlSelection = [];
        this.drawerDlHistory.histQuery.page = 1;
      } catch (e) { ElMessage.error(e.message); }
    },

    /* ---------- v1.34.0：下载历史 / 收藏夹的搜索、时间范围、排序、分页 ---------- */
    dlHistFiltered() {
      const q = this.drawerDlHistory.histQuery;
      const kw = (q.keyword || '').trim().toLowerCase();
      const list = (this.drawerDlHistory.history || []).filter((r) => {
        if (kw && !String(r.url || '').toLowerCase().includes(kw)) return false;
        const day = String(r.created_at || '').slice(0, 10);
        if (q.start && day < q.start) return false;
        if (q.end && day > q.end) return false;
        return true;
      });
      list.sort((a, b) => {
        const x = String(a.created_at || ''), y = String(b.created_at || '');
        return q.sort === 'desc' ? y.localeCompare(x) : x.localeCompare(y);
      });
      return list;
    },
    dlHistPage() {
      const q = this.drawerDlHistory.histQuery;
      const list = this.dlHistFiltered();
      const maxPage = Math.max(1, Math.ceil(list.length / q.pageSize));
      const page = Math.min(q.page || 1, maxPage);
      return list.slice((page - 1) * q.pageSize, page * q.pageSize);
    },
    dlHistSizeChange(v) {
      this.drawerDlHistory.histQuery.pageSize = Number(v) || 50;
      this.drawerDlHistory.histQuery.page = 1;
    },
    dlHistResetQuery() {
      const d = this.drawerDlHistory;
      d.histQuery.keyword = ''; d.histQuery.start = ''; d.histQuery.end = '';
      d.histQuery.sort = 'asc'; d.histQuery.page = 1;
    },
    dlFavFiltered() {
      const q = this.drawerDlHistory.favQuery;
      const a = (q.alias || '').trim().toLowerCase();
      const u = (q.url || '').trim().toLowerCase();
      const list = (this.drawerDlHistory.favorites || []).filter((r) => {
        if (a && !String(r.alias || '').toLowerCase().includes(a)) return false;
        if (u && !String(r.url || '').toLowerCase().includes(u)) return false;
        const day = String(r.created_at || '').slice(0, 10);
        if (q.start && day < q.start) return false;
        if (q.end && day > q.end) return false;
        return true;
      });
      list.sort((x, y) => {
        const sx = String(x.created_at || ''), sy = String(y.created_at || '');
        return q.sort === 'desc' ? sy.localeCompare(sx) : sx.localeCompare(sy);
      });
      return list;
    },
    dlFavPage() {
      const q = this.drawerDlHistory.favQuery;
      const list = this.dlFavFiltered();
      const maxPage = Math.max(1, Math.ceil(list.length / q.pageSize));
      const page = Math.min(q.page || 1, maxPage);
      return list.slice((page - 1) * q.pageSize, page * q.pageSize);
    },
    dlFavSizeChange(v) {
      this.drawerDlHistory.favQuery.pageSize = Number(v) || 50;
      this.drawerDlHistory.favQuery.page = 1;
    },
    dlFavResetQuery() {
      const d = this.drawerDlHistory;
      d.favQuery.alias = ''; d.favQuery.url = '';
      d.favQuery.start = ''; d.favQuery.end = '';
      d.favQuery.sort = 'asc'; d.favQuery.page = 1;
    },

    /* ---------- v1.34.0：加入收藏 / 修改别名 / 移除收藏（共用一个对话框） ---------- */
    favDialogOpen(mode, row) {
      const g = this.drawerDlHistory.favDialog;
      g.mode = mode; g.row = row; g.busy = false; g.error = '';
      g.alias = mode === 'rename' ? (row.alias || '') : '';
      g.visible = true;
    },
    favDialogClose() {
      const g = this.drawerDlHistory.favDialog;
      if (g.busy) return;
      g.visible = false; g.row = null; g.error = '';
    },
    favDialogTitle() {
      const m = this.drawerDlHistory.favDialog.mode;
      return m === 'add' ? '加入收藏夹' : m === 'rename' ? '修改别名' : '移除收藏';
    },
    favDialogDesc() {
      const m = this.drawerDlHistory.favDialog.mode;
      if (m === 'add') return '是否把这条下载历史加入到收藏夹？加入后它会从下载历史中移除，并转移到全局收藏夹里。';
      if (m === 'rename') return '修改这条收藏的别名（不能为空，且不可与已有别名重复）。';
      return '是否要移除这条记录？这条下载历史移除后会被还原到原来的项目、原来的网盘下载历史列表中。';
    },
    favDialogConfirmText() {
      const m = this.drawerDlHistory.favDialog.mode;
      return m === 'add' ? '加入收藏' : m === 'rename' ? '保存别名' : '确认移除';
    },
    async favDialogConfirm() {
      const d = this.drawerDlHistory;
      const g = d.favDialog;
      if (g.busy || !g.row) return;
      const mode = g.mode;
      const alias = (g.alias || '').trim();
      if (mode !== 'remove' && !alias) { g.error = '别名不能为空'; return; }
      g.busy = true;
      g.error = '';
      let okMsg = '';
      try {
        const base = `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${d.cloud}`;
        if (mode === 'add') {
          const j = await api('POST', `${base}/favorites`, { history_id: g.row.id, alias });
          d.history = j.history || [];       // 后端已从下载历史删除该条
          d.histQuery.page = 1;
          d.urlSelection = [];
          await this.favReload();
          okMsg = `已加入收藏夹：${alias}`;
        } else if (mode === 'rename') {
          const j = await api('PUT', `${base}/favorites/${encodeURIComponent(g.row.id)}/alias`, { alias });
          const hit = d.favorites.find((f) => f.id === g.row.id);
          if (hit) hit.alias = j.favorite.alias;
          okMsg = '别名已更新';
        } else {
          const j = await api('DELETE', `${base}/favorites/${encodeURIComponent(g.row.id)}`);
          await this.favReload();
          await this.favReloadHistory();
          okMsg = j.message || '已移除收藏';
        }
        // 先关闭高层级遮罩再弹全局提示，避免遮罩盖住 Element Plus 消息
        g.visible = false; g.row = null;
        if (okMsg) ElMessage.success(okMsg);
      } catch (e) {
        // 错误内联展示：遮罩层级高于全局 toast，用 ElMessage 会看不见
        g.error = (e && e.message) || '操作失败，请重试';
      } finally { g.busy = false; }
    },
    async favReload() {
      const d = this.drawerDlHistory;
      try {
        const j = await api('GET', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${d.cloud}/favorites`);
        d.favorites = j.favorites || [];
      } catch (e) { /* 刷新失败静默，保留现有列表 */ }
    },
    async favReloadHistory() {
      const d = this.drawerDlHistory;
      try {
        const j = await api('GET', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${d.cloud}/history`);
        d.history = j.history || [];
      } catch (e) { /* 刷新失败静默 */ }
    },
    async dlRecordsUpload() {
      this.drawerDlHistory.uploading = true;
      try {
        await api('POST', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${this.drawerDlHistory.cloud}/records/upload`);
        ElMessage.success('下载记录 JSON 已上传到网盘备份目录 / 下载子目录');
      } catch (e) { ElMessage.error(e.message); }
      finally { this.drawerDlHistory.uploading = false; }
    },

    /* ---------- 已下载记录：勾选 / 全选反选 / 删除 / 清理无效数据 ---------- */
    dlRecKey(r) { return this.playerKeyOf(r); },   // (sub_dir)/file，与后端唯一键一致
    dlRecCheckAll(v) {
      const d = this.drawerDlHistory;
      const c = {};
      (d.records || []).forEach((r) => { c[this.dlRecKey(r)] = !!v; });
      d.recChecked = c;
    },
    dlRecAllChecked() {
      const d = this.drawerDlHistory;
      const rs = d.records || [];
      return rs.length > 0 && rs.every((r) => d.recChecked[this.dlRecKey(r)] !== false);
    },
    /* 表头勾选框传布尔值；工具栏按钮传鼠标事件，此时按当前状态取反 */
    dlRecToggleAll(v) {
      this.dlRecCheckAll(typeof v === 'boolean' ? v : !this.dlRecAllChecked());
    },
    dlRecToggle(row, v) {
      const d = this.drawerDlHistory;
      d.recChecked = { ...d.recChecked, [this.dlRecKey(row)]: !!v };
    },
    dlRecSelectedRows() {
      const d = this.drawerDlHistory;
      return (d.records || []).filter((r) => d.recChecked[this.dlRecKey(r)] !== false);
    },
    dlRecInvalidRows() {
      return (this.drawerDlHistory.records || []).filter((r) => r.exists === false);
    },
    /* 删除 / 清理后重新拉取记录并恢复默认全选 */
    async dlRecReload() {
      const d = this.drawerDlHistory;
      const j = await api('GET', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${d.cloud}/records`);
      d.records = j.records || [];
      this.dlRecCheckAll(true);
    },
    async dlRecDeleteSelected() {
      const rows = this.dlRecSelectedRows();
      if (!rows.length) return;
      try {
        await ElMessageBox.confirm(
          `确定删除勾选的 ${rows.length} 条已下载记录吗？此操作仅移除列表中的记录，不会删除本地视频文件。`,
          '删除已下载记录',
          { type: 'warning', confirmButtonText: '确定删除', cancelButtonText: '取消' }
        );
      } catch (_) { return; }
      const d = this.drawerDlHistory;
      d.recordsBusy = true;
      try {
        const j = await api('POST', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${d.cloud}/records/delete`, {
          keys: rows.map((r) => ({ sub_dir: r.sub_dir || '', file: r.file || '' })),
        });
        await this.dlRecReload();
        ElMessage.success(`已删除 ${j.removed || 0} 条记录（本地文件保留）`);
      } catch (e) { ElMessage.error(e.message); }
      finally { d.recordsBusy = false; }
    },
    async dlRecCleanupInvalid() {
      const rows = this.dlRecInvalidRows();
      if (!rows.length) { ElMessage.info('当前没有「文件已丢失」的无效记录'); return; }
      try {
        await ElMessageBox.confirm(
          `检测到 ${rows.length} 条「文件已丢失」的无效记录，确定清理吗？此操作仅移除这些列表记录，不会删除本地文件。`,
          '清理无效数据',
          { type: 'warning', confirmButtonText: '确定清理', cancelButtonText: '取消' }
        );
      } catch (_) { return; }
      const d = this.drawerDlHistory;
      d.recordsBusy = true;
      try {
        const j = await api('POST', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${d.cloud}/records/cleanup_invalid`);
        await this.dlRecReload();
        if (j.skipped) ElMessage.warning(j.message || '无法判断文件状态，已跳过清理');
        else ElMessage.success(`已清理 ${j.removed || 0} 条无效记录（本地文件保留）`);
      } catch (e) { ElMessage.error(e.message); }
      finally { d.recordsBusy = false; }
    },

    /* ---------- 已下载记录 / 凭证辅助 ---------- */
    dlIsVideoFile(file) {
      return /\.(mp4|mkv|webm|flv|avi|mov|m4v|ts|m2ts|mts|3gp|wmv|mpg|mpeg|m2v|vob|f4v|asf|ogv|ogm|rmvb|rm|divx|qt)$/i.test(file || '');
    },
    dlCookiePreview(row) {
      const f = row.fields_masked || {};
      return Object.keys(f).map((k) => k + '=' + f[k]).join('  ');
    },

    /* ---------- 视频观看播放器（页面内全屏 + 播放列表） ---------- */
    fmtDur(sec) {
      sec = Math.max(0, Math.floor(Number(sec) || 0));
      const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
      const mm = String(m).padStart(2, '0'), ss = String(s).padStart(2, '0');
      return h > 0 ? h + ':' + mm + ':' + ss : mm + ':' + ss;
    },
    playerKeyOf(r) {
      if (r && r._key) return r._key;
      return ((r && r.sub_dir) || '') + '/' + ((r && r.file) || '');
    },
    playerSortLabel() {
      const base = { name: '按名称', time: '按时间', custom: '自定义拖拽' }[this.dlgPlayer.sort] || '按名称';
      if (this.dlgPlayer.sort !== 'time') return base;
      return base + (this.dlgPlayer.timeDir === 'asc' ? '（正序·最早在前）' : '（倒序·最晚在前）');
    },
    playerApi(path) {
      return `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${this.dlgPlayer.cloud}${path}`;
    },
    /* 下载器区域「视频播放器」按钮：默认打开当前下载子目录 */
    async openPlayerFromDownloader(cloud) {
      const sub = ((this.dl.settings[cloud] || {}).sub_dir) || '';
      await this.openPlayer(cloud, null, { source: 'local', dir: sub });
    },
    async openPlayer(cloud, record, opts = {}) {
      const d = this.dlgPlayer;
      d.visible = true; d.cloud = cloud;
      d.ready = false; d.transcoding = false; d.progress = 0; d.stage = ''; d.error = '';
      d.playing = false; d.curTime = 0; d.duration = 0; d._dragIdx = -1; d._overIdx = -1;
      // 桌面端列表默认展开；移动端先让视频占满画面，点「视频列表」再弹出右侧抽屉
      d.listVisible = !this.isMobileLayout();
      d.rate = 1;   // 每次打开播放器倍速归 1x
      this.mobileNavOpen = false;
      d.cinema = false; d.cinemaFallback = false; d.uiVisible = true; d._cinemaExitAt = 0;
      d._restore = null; d._pendingTime = 0; d._lastSaveAt = Date.now();
      d._externalLastKey = '';   // 外部播放源（如投屏）同步的当前集 key，见 playerNoteExternalEpisode
      d.castSync = false;        // 每次打开播放器重置：投屏同步驱动标记（见 playerSyncCastEpisode）
      /* v1.38.0 视频轨道：每次打开重置运行时状态，属性面板默认隐藏避免遮挡视频；
         全局「使用中」配置在 loadedmetadata 后按当前视频时长自动套用。 */
      this.skipCleanupDrag();
      d.skip.regions = []; d.skip.selectedId = ''; d.skip.propsVisible = false;
      d.skip.propsAutoShown = false;   // 每次打开播放器重新允许「首次选中自动展开一次」
      d.skip.currentConfigId = ''; d.skip.currentConfigName = ''; d.skip.dirty = false;
      d.skip._settleUntil = 0; d.skip._appliedKey = ''; d.skip._endGuardAt = 0;
      this.dlgSkipConfigs.visible = false; this.dlgSkipSave.visible = false;
      // 读取持久化的播放器状态（排序 / 播放模式 / 自定义顺序 / 上次播放记录）
      const st = (this.dl.settings[cloud] || {}).player || null;
      d.sort = (st && st.sort) || 'name';
      d.timeDir = (st && st.time_dir === 'asc') ? 'asc' : 'desc';
      d.playMode = (st && st.play_mode) || 'list';
      d.order = ((st && st.order) || []).slice();
      /* 每个项目独立的「上次播放记录」：随 settings 按「项目 × 网盘」落盘，
         不同项目互不干扰。点击「观看」定位到具体记录时优先该记录，不恢复。 */
      const last = (st && st.last && st.last.key) ? st.last : null;
      const restore = !!last && !record && opts.restore !== false;
      d._restore = restore ? { key: last.key, fallbackTried: false } : null;
      // 来源 / 目录：默认本地 + 当前下载子目录；恢复时以上次记录的来源 / 目录为准
      d.source = restore ? (last.source || 'local') : (opts.source || 'local');
      d.sourceDirs = []; d.dirError = ''; d.listError = '';
      d.dirLoading = false; d.listLoading = false; d.cloudTranscode = false;
      d.sourceDir = restore ? (last.dir || '')
        : (opts.dir !== undefined ? opts.dir : ((record && record.sub_dir) || ''));
      d.sourceDirLabel = '';
      // 恢复场景不预写 dirBySource：交给 playerLoadSource 校验目录有效性后再记住
      if (d.sourceDir && !restore) d.dirBySource[d.source] = d.sourceDir;
      d.pendingKey = restore ? last.key : (record ? this.playerKeyOf(record) : '');
      d._pendingTime = restore ? Math.max(0, Number(last.cur_time) || 0) : 0;
      d.current = null; d.list = [];
      this.playerBindKeys(true);
      this.playerBindCinema(true);
      await this.skipLoadConfigs();   // v1.38.0：先加载全局配置，供首个视频 loadedmetadata 时套用
      await this.playerLoadSource();
    },
    /* 切换来源 / 目录前先停掉当前视频，避免旧流继续占用连接 */
    playerStopVideo() {
      const d = this.dlgPlayer;
      clearTimeout(d._timer);
      const video = this.$refs.playerVideo;
      if (video) { try { video.pause(); } catch (e) { /* ignore */ } video.removeAttribute('src'); try { video.load(); } catch (e) { /* ignore */ } }
      d.ready = false; d.transcoding = false; d.playing = false; d.curTime = 0; d.duration = 0; d.error = '';
    },
    async playerLoadSource(refresh = false) {
      const d = this.dlgPlayer;
      d.dirLoading = true; d.dirError = ''; d.listError = '';
      try {
        const j = await api('GET', this.playerApi(`/player/directories?source=${encodeURIComponent(d.source)}&refresh=${refresh ? 1 : 0}`));
        const dirs = j.dirs || [];
        d.sourceDirs = dirs;
        d.dirError = j.error || '';
        if (!dirs.length) {
          d.sourceDir = ''; d.list = []; d.current = null;
          d._restore = null; d._pendingTime = 0;
          d.listError = j.error || '暂无可切换的目录';
          return;
        }
        // 恢复场景：只按上次记录的目录找，命中不到一律回退根目录；
        // 不能让「当前下载子目录」偏好把根目录记录顶掉。
        const remembered = d.dirBySource[d.source] || '';
        const restoring = !!d._restore;
        const prefer = restoring
          ? d.sourceDir
          : (d.sourceDir || remembered || ((this.dl.settings[d.cloud] || {}).sub_dir || ''));
        const hit = dirs.find((x) => x.id === prefer || x.name === prefer);
        const rememberedHit = (!restoring && remembered)
          ? dirs.find((x) => x.id === remembered || x.name === remembered) : null;
        d.sourceDir = hit ? hit.id : (rememberedHit ? rememberedHit.id : (dirs[0].id || ''));
        if (d.sourceDir) d.dirBySource[d.source] = d.sourceDir;
        const hitLabel = dirs.find((x) => x.id === d.sourceDir);
        if (hitLabel) d.sourceDirLabel = hitLabel.label;
        await this.playerLoadList(refresh);
      } catch (e) {
        d.sourceDirs = []; d.list = []; d.current = null;
        d._restore = null; d._pendingTime = 0;
        d.listError = e.message || '读取目录失败';
      } finally {
        d.dirLoading = false;
      }
    },
    async playerLoadList(refresh = false) {
      const d = this.dlgPlayer;
      d.listLoading = true; d.listError = '';
      try {
        const j = await api('GET', this.playerApi(
          `/player/videos?source=${encodeURIComponent(d.source)}&dir=${encodeURIComponent(d.sourceDir)}&refresh=${refresh ? 1 : 0}`));
        d.listError = j.error || '';
        d.list = (j.items || []).map((it) => Object.assign({}, it, { _key: it._key || this.playerKeyOf(it) }));
        this.playerApplySort();
        if (d.listError || !d.list.length) {
          // 没有视频文件：停在（根）目录，不选中任何视频
          d.current = null; d.ready = false;
          d._restore = null; d._pendingTime = 0;
          return;
        }
        const wanted = d.pendingKey ? d.list.find((x) => x._key === d.pendingKey) : null;
        d.pendingKey = '';
        if (wanted) {
          d.current = wanted;               // 命中上次记录：进度在 playerOnMeta 里恢复
          d._restore = null;
          this.playerStartCurrent();
          return;
        }
        /* 上次记录对应的文件不见了：按需求回退到「根目录第一个视频」。
           当前若不在根目录，先以根目录重新加载一次（只回退一次，避免死循环）。 */
        if (d._restore && !d._restore.fallbackTried && d.sourceDir) {
          d._restore.fallbackTried = true;
          d._pendingTime = 0;
          const rootId = (d.sourceDirs[0] && d.sourceDirs[0].id) || '';
          d.sourceDir = rootId; d.sourceDirLabel = '';
          d.dirBySource[d.source] = rootId;
          await this.playerLoadList();
          return;
        }
        d._restore = null; d._pendingTime = 0;
        d.current = d.list[0];
        this.playerStartCurrent();
      } catch (e) {
        d.list = []; d.current = null; d.listError = e.message || '读取播放列表失败';
        d._restore = null; d._pendingTime = 0;
      } finally {
        d.listLoading = false;
      }
    },
    async playerSwitchDir(e) {
      const d = this.dlgPlayer;
      const next = e.target.value;
      if (next === d.sourceDir) return;
      this.playerStopVideo();
      d.sourceDir = next; d.list = []; d.current = null; d.listError = ''; d.pendingKey = '';
      await this.playerLoadList();
    },
    async playerSwitchSource(e) {
      const d = this.dlgPlayer;
      const next = e.target.value;
      if (next === d.source) return;
      this.playerStopVideo();
      // 保留 sourceDir 作为「同名目录」偏好（本地子目录 → 云盘同名备份子目录）
      d.source = next; d.sourceDirs = []; d.list = []; d.current = null;
      d.dirError = ''; d.listError = ''; d.pendingKey = ''; d.cloudTranscode = false;
      await this.playerLoadSource(true);
    },

    /* ---------- 多级目录选择框：本地 / 百度 / 夸克 / 迅雷通用 ---------- */
    async playerOpenDirPicker() {
      const d = this.dlgPlayer, p = this.dlgDirPicker;
      p.visible = true; p.source = d.source; p.loading = false; p.error = '';
      p.rootChildren = [];
      p.selected = d.sourceDir || '';
      p.selectedLabel = d.sourceDirLabel || (d.sourceDir ? d.sourceDir.split('/').pop() : '根目录');
      p.selectedTrail = d.sourceDir ? [{ id: p.selected, label: p.selectedLabel }] : [];
      try { await this.playerDirLoadChildren(null); }
      catch (e) { p.error = e.message || '读取目录失败'; }
    },
    async playerDirLoadChildren(node) {
      const p = this.dlgDirPicker;
      p.loading = true; p.error = '';
      try {
        const j = await api('GET', this.playerApi(
          `/player/dir/children?source=${encodeURIComponent(p.source)}&dir=${encodeURIComponent(node ? node.id : '')}`));
        if (j.error) p.error = j.error;
        const kids = (j.children || []).map((c) => ({
          id: c.id, label: c.label, has_children: !!c.has_children,
          depth: node ? node.depth + 1 : 0,
          expanded: false, loaded: false, children: [],
          trail: (node ? node.trail : []).concat([{ id: c.id, label: c.label }]),
        }));
        if (node) { node.children = kids; node.loaded = true; node.expanded = true; }
        else p.rootChildren = kids;
      } finally { p.loading = false; }
    },
    async playerDirToggle(node) {
      if (node.expanded) { node.expanded = false; return; }
      if (!node.loaded) await this.playerDirLoadChildren(node);
      else node.expanded = true;
    },
    playerDirVisible() {
      const out = [];
      const walk = (arr) => {
        for (const n of arr || []) {
          out.push(n);
          if (n.expanded && n.children) walk(n.children);
        }
      };
      walk(this.dlgDirPicker.rootChildren);
      return out;
    },
    playerDirPick(item) {
      const p = this.dlgDirPicker;
      p.selected = item ? item.id : '';
      p.selectedLabel = item ? item.label : '根目录';
      p.selectedTrail = item ? (item.trail || []).slice() : [];
    },
    playerDirPickTrail(idx) {
      const p = this.dlgDirPicker;
      if (idx < 0) return this.playerDirPick(null);
      const t = p.selectedTrail[idx];
      if (t) this.playerDirPick({ id: t.id, label: t.label, trail: p.selectedTrail.slice(0, idx + 1) });
    },
    async playerDirRefresh() {
      this.dlgDirPicker.rootChildren = [];
      await this.playerDirLoadChildren(null);
    },
    async playerDirConfirm() {
      const d = this.dlgPlayer, p = this.dlgDirPicker;
      this.playerStopVideo();
      d.sourceDir = p.selected;
      d.sourceDirLabel = p.selectedLabel;
      d.dirBySource[d.source] = p.selected;
      d.list = []; d.current = null; d.listError = ''; d.pendingKey = '';
      p.visible = false;
      await this.playerLoadList();
    },
    async playerRefresh() {
      const d = this.dlgPlayer;
      if (!d.sourceDirs.length) return this.playerLoadSource(true);
      this.playerStopVideo();
      d.list = []; d.current = null; d.listError = ''; d.pendingKey = '';
      await this.playerLoadList(true);
    },
    playerRestartCurrent() {
      if (!this.dlgPlayer.current) return;
      this.playerStopVideo();
      this.playerStartCurrent();
    },
    playerSourceDesc() {
      const d = this.dlgPlayer;
      const dir = d.sourceDirs.find((x) => x.id === d.sourceDir);
      const label = d.sourceDirLabel || (dir ? dir.label : (d.sourceDir ? d.sourceDir : '根目录'));
      const src = d.source === 'local' ? '本地' : (this.cloudNames[d.source] || d.source);
      return `${src} · ${label}`;
    },
    playerEmptyText() {
      const d = this.dlgPlayer;
      if (d.source === 'local') return '当前目录下没有视频文件（支持 mp4 / mkv / webm / flv / avi / mov / ts 等常见格式）';
      return '该云盘目录下没有视频文件，或尚未上传视频到备份目录';
    },
    playerBindKeys(on) {
      if (on) {
        if (this._playerKeyHandler) return;
        this._playerKeyHandler = (ev) => {
          if (!this.dlgPlayer.visible) return;
          const t = ev.target;
          const tag = (t && t.tagName ? t.tagName : '').toLowerCase();
          if (tag === 'input' || tag === 'textarea' || tag === 'select' || (t && t.isContentEditable)) return;
          // 标签 / 跳过区域配置对话框打开时只接管 Esc（关闭对话框），其余按键留给对话框
          const inModal = this.dlgTag.visible || this.dlgSkipConfigs.visible || this.dlgSkipSave.visible;
          if (inModal) {
            if (ev.key === 'Escape') {
              ev.preventDefault();
              this.dlgTag.visible = false;
              this.dlgSkipConfigs.visible = false;
              this.dlgSkipSave.visible = false;
            }
            return;
          }
          // 插件热键（如 DLSS 5 的 F6）：以面板里「当前生效」的快捷键为准（用户可改）
          const enhs = this.pluginEnhancements || [];
          for (let i = 0; i < enhs.length; i += 1) {
            const eh = enhs[i];
            const hk = (eh.hotkeys || [])[0];
            if (!hk) continue;
            const code = this.enhanceHotkeyOf(eh);
            if (!code || (code !== ev.code && code !== ev.key)) continue;
            if (hk.prevent_default !== false) ev.preventDefault();
            this.enhanceAction(eh, hk.action, null);
            return;
          }
          // v1.38.0：选中跳过区域后按 Delete / Backspace 删除（输入框聚焦时上面已 return）
          if (ev.key === 'Delete' || ev.key === 'Backspace') {
            if (this.dlgPlayer.skip.selectedId) {
              ev.preventDefault();
              this.skipDeleteSelected();
            }
            return;
          }
          if (ev.key === 'Escape') {
            ev.preventDefault();
            // 全屏时 Esc 只退出全屏、保留播放器（浏览器全屏 Esc 会同时派发 keydown，
            // 且事件与 fullscreenchange 的先后顺序不固定，故用时间戳做兜底判定）
            const d = this.dlgPlayer;
            const inFs = !!document.fullscreenElement;
            if (inFs) {
              try { document.exitFullscreen(); } catch (e) { /* ignore */ }
              d.uiVisible = true;
              return;
            }
            if (d.cinemaFallback) {
              // 窗口内影院模式：第一次 Esc 先退出影院，播放器保留；再按一次才关闭
              d.cinemaFallback = false; d.cinema = false; d.uiVisible = true;
              clearTimeout(d._idleTimer); d._idleTimer = null;
              return;
            }
            const wasCinema = d.cinema || (Date.now() - (d._cinemaExitAt || 0) < 800);
            if (wasCinema) {
              d.uiVisible = true;
            } else {
              this.closePlayer();
            }
            return;
          }
          if (ev.code === 'Space' || ev.key === ' ') { ev.preventDefault(); this.playerToggle(); return; }
          if (ev.key === 'ArrowLeft') { ev.preventDefault(); this.playerSkip(-5); return; }
          if (ev.key === 'ArrowRight') { ev.preventDefault(); this.playerSkip(5); return; }
          if (ev.key === 'f' || ev.key === 'F') { ev.preventDefault(); this.playerFullscreen(); return; }
        };
        window.addEventListener('keydown', this._playerKeyHandler);
      } else if (this._playerKeyHandler) {
        window.removeEventListener('keydown', this._playerKeyHandler);
        this._playerKeyHandler = null;
      }
    },
    playerSkip(sec) {
      const video = this.$refs.playerVideo;
      if (!video || !isFinite(video.duration)) return;
      video.currentTime = Math.max(0, Math.min(video.duration, (video.currentTime || 0) + sec));
      this.dlgPlayer.curTime = video.currentTime;
    },
    playerSetRate(e) {
      const v = parseFloat(e.target.value);
      if (!isFinite(v) || v <= 0) return;
      this.dlgPlayer.rate = v;
      const video = this.$refs.playerVideo;
      if (video) video.playbackRate = v;
    },
    playerFullscreen() {
      // 手机优先使用原生视频全屏：能隐藏浏览器地址栏、由系统处理横屏与手势，
      // 也避免自定义全屏层在窄屏上把控制条和视频互相挤压。
      if (this.isMobileDevice()) {
        this.playerMobileFullscreen();
        return;
      }
      this.playerOverlayFullscreen();
    },
    playerOverlayFullscreen() {
      const el = document.querySelector('.player-overlay');
      if (!el) return;
      const d = this.dlgPlayer;
      const silent = () => { /* 浏览器策略拒绝全屏时静默，不产生未处理拒绝 */ };
      try {
        if (document.fullscreenElement) {
          const p = document.exitFullscreen();
          if (p && typeof p.catch === 'function') p.catch(silent);
          return;
        }
        if (!el.requestFullscreen) return;
        const p = el.requestFullscreen();
        if (p && typeof p.catch === 'function') {
          p.catch(() => {
            // 受限环境（部分 WebView / kiosk / 无头浏览器）会拒绝 Fullscreen API：
            // 退化为「窗口内影院模式」，仍隐藏所有非视频 UI 并启动 3 秒空闲计时
            if (d.visible && !document.fullscreenElement) {
              d.cinemaFallback = true; d.cinema = true; d.uiVisible = true;
              this.playerCinemaArm();
            }
          });
        }
      } catch (e) { /* 同步异常兜底 */ }
      // 真实全屏的状态由 fullscreenchange 统一同步（进入/退出都走 playerCinemaSync）
    },
    playerMobileFullscreen() {
      const video = this.$refs.playerVideo;
      if (!video) return;
      if (document.fullscreenElement) {
        try {
          const p = document.exitFullscreen();
          if (p && typeof p.catch === 'function') p.catch(() => {});
        } catch (e) { /* ignore */ }
        return;
      }
      const ua = navigator.userAgent || '';
      const isIOS = /iPhone|iPad|iPod/i.test(ua)
        || (navigator.platform === 'MacIntel' && (navigator.maxTouchPoints || 0) > 1);
      const restoreControls = () => {
        if (document.fullscreenElement) return;
        video.controls = false;
        document.removeEventListener('fullscreenchange', restoreControls);
      };
      // iPhone / iPad Safari：只有 video 自带的原生全屏入口，不支持页面元素全屏
      if (isIOS && typeof video.webkitEnterFullscreen === 'function') {
        try {
          video.webkitEnterFullscreen();
          return;
        } catch (e) { /* 继续走标准 Fullscreen API / 窗口内全屏兜底 */ }
      }
      if (typeof video.requestFullscreen === 'function') {
        video.controls = true;
        document.addEventListener('fullscreenchange', restoreControls);
        try {
          const p = video.requestFullscreen({ navigationUI: 'hide' });
          if (p && typeof p.then === 'function') {
            p.then(() => this.playerLockLandscape()).catch(() => {
              video.controls = false;
              document.removeEventListener('fullscreenchange', restoreControls);
              this.playerOverlayFullscreen();
            });
          } else {
            this.playerLockLandscape();
          }
        } catch (e) {
          video.controls = false;
          document.removeEventListener('fullscreenchange', restoreControls);
          this.playerOverlayFullscreen();
        }
        return;
      }
      // 极旧 WebView：退回窗口内影院模式
      this.playerOverlayFullscreen();
    },
    playerLockLandscape() {
      // Android Chrome 等支持 Screen Orientation API；iOS Safari 不支持自动锁定，
      // 原生播放器会按用户旋转方向进入横屏，这里静默忽略即可。
      try {
        const orientation = screen.orientation;
        if (orientation && typeof orientation.lock === 'function') {
          const p = orientation.lock('landscape');
          if (p && typeof p.catch === 'function') p.catch(() => {});
        }
      } catch (e) { /* ignore */ }
    },
    playerUnlockOrientation() {
      try {
        const orientation = screen.orientation;
        if (orientation && typeof orientation.unlock === 'function') orientation.unlock();
      } catch (e) { /* ignore */ }
    },

    /* ---------- 全屏影院模式：3 秒无操作只保留视频画面 ---------- */
    playerBindCinema(on) {
      const d = this.dlgPlayer;
      const events = ['mousemove', 'mousedown', 'touchstart', 'wheel', 'keydown'];
      if (on) {
        if (this._cinemaFsHandler) return;
        this._cinemaFsHandler = () => this.playerCinemaSync();
        // capture 阶段监听两类活动：全屏影院 UI 显隐 + 非全屏进度条区域空闲显隐。
        // 两者走各自的计时器与状态（uiVisible/_idleTimer vs controlsIdle/_controlsIdleTimer），
        // 由 handler 内部按当前是否全屏分流，互不干扰。
        this._cinemaActivityHandler = () => {
          this.playerCinemaActivity();
          this.playerControlsActivity();
        };
        document.addEventListener('fullscreenchange', this._cinemaFsHandler);
        events.forEach((t) => document.addEventListener(t, this._cinemaActivityHandler, true));
      } else {
        if (this._cinemaFsHandler) {
          document.removeEventListener('fullscreenchange', this._cinemaFsHandler);
          events.forEach((t) => document.removeEventListener(t, this._cinemaActivityHandler, true));
          this._cinemaFsHandler = null;
          this._cinemaActivityHandler = null;
        }
        clearTimeout(d._idleTimer);
        d._idleTimer = null; d.cinema = false; d.cinemaFallback = false; d.uiVisible = true;
        clearTimeout(d._controlsIdleTimer);
        d._controlsIdleTimer = null; d.controlsIdle = false;
      }
    },
    playerCinemaSync() {
      const d = this.dlgPlayer;
      if (!d.visible) return;
      const fs = document.fullscreenElement;
      // 精确判断是「本播放器」进入全屏，避免页面其它元素全屏时误触发
      const isOurs = !!(fs && fs.classList && fs.classList.contains('player-overlay'));
      d.cinema = isOurs;
      d.cinemaFallback = false;
      if (isOurs) {
        d.uiVisible = true;
        // v1.69.0：进入全屏时清除非全屏进度条空闲计时，两套显隐逻辑不叠加
        clearTimeout(d._controlsIdleTimer);
        d._controlsIdleTimer = null; d.controlsIdle = false;
        this.playerCinemaArm();
      } else {
        clearTimeout(d._idleTimer);
        d._idleTimer = null; d.uiVisible = true;
        d._cinemaExitAt = Date.now();
        // v1.69.0：回到非全屏状态，重置并重新启动进度条区域 8 秒空闲隐藏计时
        d.controlsIdle = false;
        this.playerControlsArm();
        // 退出原生/自定义全屏后解除横屏锁定，避免影响后续页面浏览
        if (!document.fullscreenElement) this.playerUnlockOrientation();
      }
    },
    playerCinemaActivity() {
      const d = this.dlgPlayer;
      if (!d.cinema || !d.visible) return;
      d.uiVisible = true;
      this.playerCinemaArm();
    },
    playerCinemaArm() {
      const d = this.dlgPlayer;
      clearTimeout(d._idleTimer);
      d._idleTimer = setTimeout(() => {
        if (d.cinema && d.visible) d.uiVisible = false;
      }, 3000);
    },
    /* ---------- v1.69.0 非全屏进度条区域：无操作 8 秒自动隐藏，任意操作立即恢复 ---------- */
    // 与全屏影院 uiVisible 完全隔离：仅非全屏（!cinema && !cinemaFallback）且已就绪时生效。
    // 隐藏的只是 .player-track-panel（跳过轨道）+ .player-controls（播放控制条）这块「进度条区域」，
    // 视频画面、标题栏、视频列表按钮都不动；任何操作由 playerBindCinema 的 capture 监听触发恢复。
    playerControlsActivity() {
      const d = this.dlgPlayer;
      if (!d.visible || d.cinema || d.cinemaFallback) return;
      // 任意操作：立即显示进度条区域，并重新开始 8 秒倒计时
      if (d.controlsIdle) d.controlsIdle = false;
      this.playerControlsArm();
    },
    playerControlsArm() {
      const d = this.dlgPlayer;
      clearTimeout(d._controlsIdleTimer);
      d._controlsIdleTimer = null;
      // 未就绪 / 全屏时不启动非全屏隐藏计时
      if (!d.visible || d.cinema || d.cinemaFallback || !d.ready) return;
      d._controlsIdleTimer = setTimeout(() => {
        if (d.visible && !d.cinema && !d.cinemaFallback && d.ready) d.controlsIdle = true;
      }, PLAYER_CONTROLS_IDLE_MS);
    },
    /* 文件已丢失的条目：列表播放 / 列表循环播放自动跳过 */
    playerPlayable(it) { return !!it && it.exists !== false; },
    playerApplySort() {
      const d = this.dlgPlayer;
      const list = d.list.slice();
      if (d.sort === 'name') {
        list.sort((a, b) => String(a.title || a.file).localeCompare(String(b.title || b.file), 'zh-Hans-CN')
          || String(a.file).localeCompare(String(b.file)));
      } else if (d.sort === 'time') {
        // v1.54.0 时间排序可切换方向：正序=最早下载在前，倒序=最晚下载在前。
        // 没有下载时间的条目统一排在有时间的条目之后，避免空值抢占首位。
        const asc = d.timeDir === 'asc';
        list.sort((a, b) => {
          const ka = String(a.downloaded_at || ''), kb = String(b.downloaded_at || '');
          if (!ka || !kb) return ka === kb ? 0 : (ka ? -1 : 1);
          return asc ? ka.localeCompare(kb) : kb.localeCompare(ka);
        });
      } else {
        const idx = new Map((d.order || []).map((k, i) => [k, i]));
        list.sort((a, b) => (idx.has(a._key) ? idx.get(a._key) : 1e9) - (idx.has(b._key) ? idx.get(b._key) : 1e9));
      }
      d.list = list;
    },
    /* 点击排序页签：名称 / 自定义照常切换；再点已选中的「时间」则在正序 ↔ 倒序间切换。
       注意 el-radio-group 点击已选中项不会触发 update:model-value，因此三个按钮统一
       走 @click 由本方法驱动，:model-value 只用于呈现选中态。 */
    playerSetSort(mode) {
      const d = this.dlgPlayer;
      if (mode === 'time' && d.sort === 'time') {
        d.timeDir = d.timeDir === 'asc' ? 'desc' : 'asc';
      } else if (mode === 'custom' && !(d.order || []).length) {
        d.order = d.list.map((x) => x._key);   // 首次切自定义：以当前顺序为基准
      }
      d.sort = mode;
      this.playerApplySort();
      this.playerPersist();
    },
    playerSetPlayMode(mode) {
      this.dlgPlayer.playMode = mode;
      this.playerPersist();
    },
    async playerPersist() {
      const d = this.dlgPlayer;
      try {
        // 不传 last：后端保存 player 时会沿用已有的「上次播放记录」，避免被抹掉
        await this.saveDlSettings(d.cloud, {
          player: { sort: d.sort, time_dir: d.timeDir, order: d.order, play_mode: d.playMode },
        });
      } catch (e) { /* 持久化失败不影响播放 */ }
    },
    /* 保存「上次播放记录」（v1.33.0）：记录当前视频唯一 key / 文件名、所在目录、
       来源与播放进度，随 downloader settings 按「项目 × 网盘」独立落盘。
       当前没有可观看的视频时不覆盖旧记录（下次仍可恢复到最后一次有效记录）。 */
    async playerSaveLast(rec, curTime, duration) {
      const d = this.dlgPlayer;
      if (!d.cloud || !rec) return;
      const last = {
        source: d.source,
        dir: d.sourceDir || '',
        key: this.playerKeyOf(rec),
        file: rec.file || rec.title || '',
        title: rec.title || rec.file || '',
        cur_time: Math.max(0, Number(curTime) || 0),
        duration: Math.max(0, Number(duration) || 0),
        updated_at: new Date().toISOString(),
      };
      try {
        await this.saveDlSettings(d.cloud, {
          player: {
            sort: d.sort, time_dir: d.timeDir, order: d.order, play_mode: d.playMode,
            last,
          },
        });
      } catch (e) { /* 持久化失败不影响播放器关闭 */ }
    },
    /* 外部播放源（如 TV 投屏）同步「当前在播哪一集」到上次播放记录。
       只记当前集，进度写 0——外部源的秒级进度既不回传也不覆盖本地。
       宿主不感知具体插件：任何扩展点都可调此方法写入外部当前集。 */
    playerNoteExternalEpisode(rec) {
      const d = this.dlgPlayer;
      if (!d.cloud || !rec) return;
      d._externalLastKey = this.playerKeyOf(rec);
      this.playerSaveLast(rec, 0, 0);
    },
    /* 投屏切集同步（待实测，未升版本）：把列表选中态 d.current 切到电视当前在播的那一集，
       标题与高亮跟着走；但本地 video 保持暂停、不加载新 src、不写回进度。
       用户主动点播放按钮时由 playerToggle 接管正常起播（尊重用户操作）。
       note=false 用于投屏首帧：只切选中态并暂停，不覆盖投屏前的原始进度记录。 */
    playerSyncCastEpisode(rec, note = true) {
      const d = this.dlgPlayer;
      if (!d.cloud || !rec) return;
      d.castSync = true;
      d.current = rec;
      d.curTime = 0; d.duration = 0;   // 本地未播这一集，进度归零显示
      const video = this.$refs.playerVideo;
      if (video) { try { video.pause(); } catch (e) { /* ignore */ } }
      if (note !== false) this.playerNoteExternalEpisode(rec);
    },
    /* 外部记录的集与本地 current 不一致，或正处于投屏同步态时，本地自动保存
       （定时 / 关闭）应让位，避免用本地 video 的旧进度覆盖外部源刚写入的当前集。 */
    playerExternalOverrides() {
      const d = this.dlgPlayer;
      if (d.castSync) return true;
      return !!(d._externalLastKey && d.current
                && this.playerKeyOf(d.current) !== d._externalLastKey);
    },
    playerSrcUrl(rec) {
      const d = this.dlgPlayer;
      const base = '/api/projects/' + encodeURIComponent(this.selectedName) + '/downloader/' + d.cloud;
      if (rec && rec.source && rec.source !== 'local') {
        const q = new URLSearchParams({
          source: rec.source,
          dir: rec.dir_id || '',
          id: rec.id || '',
          name: rec.file || '',
        });
        if (d.cloudTranscode) q.set('transcode', '1');
        else {
          // 浏览器 <video> 仅原生支持 mp4/m4v/mov/webm：mkv/avi/ts/flv/rmvb 等
          // 自动请求后端「快速转封装」，无需用户手动勾选，保证能解码播放
          const ext = String(rec.file || '').split('.').pop().toLowerCase();
          if (ext && !['mp4', 'm4v', 'mov', 'webm'].includes(ext)) q.set('transcode', '2');
        }
        return base + '/player/stream?' + q.toString();
      }
      return base + '/media/stream?file=' + encodeURIComponent(this.playerKeyOf(rec));
    },
    async playerStartCurrent() {
      const d = this.dlgPlayer;
      if (!d.current) return;
      d.ready = false; d.transcoding = false; d.progress = 0; d.stage = ''; d.error = '';
      d.curTime = 0; d.duration = 0; d._autoTranscodeTried = false;
      clearTimeout(d._timer);
      this.skipCleanupDrag();   // v1.38.0：切换视频时终止尚未结束的轨道拖拽
      // v1.38.0：防抖 / 冷却都是「单个视频内」的状态，切到下一集必须清零，
      // 否则上一个视频的贴尾结束防抖会拖住下一个视频的开头 / 贴尾跳过约 1.5 秒。
      d.skip._endGuardAt = 0;
      d.skip._settleUntil = 0;
      // 云盘来源走后端直链代理 / ffmpeg 转码流，无需本地编码探测
      if (d.source !== 'local') { d.ready = true; this.playerAttach(); return; }
      await this.playerStatusPoll();
    },
    async playerStatusPoll() {
      const d = this.dlgPlayer;
      if (!d.visible || !d.current || d.source !== 'local') return;
      const key = this.playerKeyOf(d.current);
      try {
        const j = await api('GET', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${d.cloud}/media/status?file=` + encodeURIComponent(key));
        d.error = j.error || '';
        if (j.ready && !j.transcoding) {
          d.transcoding = false;
          d.ready = true;
          this.playerAttach();
          return;
        }
        if (j.transcoding) {
          d.transcoding = true; d.ready = false;
          d.progress = Math.round(j.progress || 0);
          d.stage = j.stage || '';
        } else if (j.error && !j.ready) {
          // 编码不兼容但转码失败/冷却中：回退直连原文件试播（可能无声，但不阻断）
          d.transcoding = false; d.ready = true;
          this.playerAttach();
          return;
        }
      } catch (e) {
        d.error = e.message;
      }
      d._timer = setTimeout(() => this.playerStatusPoll(), 800);
    },
    playerAttach() {
      const video = this.$refs.playerVideo;
      const d = this.dlgPlayer;
      if (!video || !d.current) return;
      const url = this.playerSrcUrl(d.current);
      if (video.getAttribute('src') !== url) video.src = url;
      video.volume = d.volume;
      video.playbackRate = d.rate || 1;
      video.play().catch(() => {});
      // v1.43.1：src 就绪后把画面交给插件渲染器（DLSS 5 GPU 增强在此挂载）
      this.enhanceNotifyPlayerReady();
    },
    playerToggle() {
      const video = this.$refs.playerVideo;
      if (!video) return;
      const d = this.dlgPlayer;
      if (video.paused) {
        // 投屏同步态：本地 video 停在此前的集、src 未对齐选中集。
        // 用户主动点播放即「接管」——清除同步标记，按当前选中集完整起播
        // （与点列表项一致：重置跳过区域、探测转码、加载 src 后播放）。
        if (d.castSync && d.current) {
          d.castSync = false;
          d._externalLastKey = '';
          this.playerStartCurrent();
          return;
        }
        video.play().catch(() => {});
      } else {
        video.pause();
      }
    },
    playerVol(e) {
      const v = parseFloat(e.target.value);
      this.dlgPlayer.volume = v;
      const video = this.$refs.playerVideo;
      if (video) video.volume = v;
    },
    playerOnTime() {
      const video = this.$refs.playerVideo;
      if (!video) return;
      const d = this.dlgPlayer;
      if (video.duration && isFinite(video.duration)) d.duration = video.duration;
      /* v1.39.1：正在拖拽红线时，播放头位置由指针驱动、即时跟手。
         seek 是异步的，timeupdate 会带回旧 currentTime；若此时仍回写 d.curTime，
         红线会明显「回弹 / 抖动」，同时自动跳过会把刚定位的位置弹走。
         因此拖拽期间完全冻结 timeupdate 对 curTime 的回写与自动跳过检查。 */
      if (d.skip._scrub) return;
      d.curTime = video.currentTime || 0;
      this.skipAutoCheck(d.curTime);   // v1.38.0：落入跳过区域则自动跳到末点；贴尾区域按本集结束处理
      // 每 15 秒节流保存一次进度：刷新 / 崩溃也不会丢失（关闭时还会再保存一次）
      const now = Date.now();
      if (now - (d._lastSaveAt || 0) >= 15000) {
        d._lastSaveAt = now;
        // 投屏等外部源已同步当前集时，不用本地 video 的进度污染外部记录
        if (!this.playerExternalOverrides()) this.playerSaveLast(d.current, d.curTime, d.duration);
      }
    },
    playerOnMeta() {
      const video = this.$refs.playerVideo;
      const d = this.dlgPlayer;
      if (video && video.duration && isFinite(video.duration)) d.duration = video.duration;
      // 恢复上次播放进度：必须等元数据就绪后才能安全设置 currentTime
      if (d._pendingTime > 0 && video && video.duration && isFinite(video.duration)) {
        const t = Math.min(d._pendingTime, Math.max(0, video.duration - 1));
        if (t > 0) {
          try { video.currentTime = t; d.curTime = t; } catch (e) { /* 流不支持 seek */ }
        }
      }
      d._pendingTime = 0;
      this.skipOnMetaReady();   // v1.38.0：套用使用中配置 + 开头跳过区域直接从末点起播
      // v1.69.0：视频就绪后启动非全屏进度条区域 8 秒空闲隐藏计时（全屏时 playerControlsArm 内部会跳过）
      d.controlsIdle = false;
      this.playerControlsArm();
    },
    playerOnError() {
      const d = this.dlgPlayer;
      if (!d.ready) return;   // 解码掩码阶段的错误由 status 轮询处理
      if (d.source !== 'local') {
        // 直链首播失败：自动启用「兼容转码」重试一次（覆盖 HEVC / AC3 等编码与
        // 个别 CDN 返回非标准容器的情况），避免用户面对一个看不懂的加载失败。
        if (!d.cloudTranscode && !d._autoTranscodeTried) {
          d._autoTranscodeTried = true;
          d.cloudTranscode = true;
          d.error = '直链播放失败，已自动启用兼容转码重新加载…';
          this.playerRestartCurrent();
          return;
        }
        d.error = '云盘视频加载失败：直链可能已过期或编码不受浏览器支持。请点击「重试」刷新目录，或开启「兼容转码」后再试。';
      } else {
        d.error = '视频加载失败：文件可能已被移动、损坏或编码不受支持';
      }
    },
    playerOnEnded() {
      const d = this.dlgPlayer;
      if (d.playMode === 'loop_one' && !(d.current && d.current.exists === false)) {
        const video = this.$refs.playerVideo;
        if (video) { video.currentTime = 0; video.play().catch(() => {}); }
        return;
      }
      this.playerNext(true);
    },
    playerIndex() {
      const d = this.dlgPlayer;
      return d.list.findIndex((x) => d.current && x._key === d.current._key);
    },
    /* 依次找下一个「本地文件存在」的条目；列表循环播放时从头再找一轮 */
    playerNext(auto) {
      const d = this.dlgPlayer;
      const list = d.list || [];
      const i = this.playerIndex();
      for (let k = i + 1; k < list.length; k++) {
        if (this.playerPlayable(list[k])) { this.playerPlayItem(list[k]); return; }
      }
      if (d.playMode === 'loop_list') {
        for (let k = 0; k <= i && k < list.length; k++) {
          if (this.playerPlayable(list[k])) { this.playerPlayItem(list[k]); return; }
        }
      }
      // 列表播放：后面没有可播放项即停止
    },
    playerNextManual() {
      const d = this.dlgPlayer;
      if (!d.list.length) return;
      const i = this.playerIndex();
      for (let k = i + 1; k < d.list.length; k++) {
        if (this.playerPlayable(d.list[k])) { this.playerPlayItem(d.list[k]); return; }
      }
      if (d.playMode === 'loop_list') {
        const k = d.list.findIndex((x) => this.playerPlayable(x));
        if (k >= 0) { this.playerPlayItem(d.list[k]); return; }
      }
      ElMessage.info('已是列表最后一条（后续文件可能已丢失）');
    },
    playerPrev() {
      const d = this.dlgPlayer;
      if (!d.list.length) return;
      const i = this.playerIndex();
      for (let k = i - 1; k >= 0; k--) {
        if (this.playerPlayable(d.list[k])) { this.playerPlayItem(d.list[k]); return; }
      }
      if (d.playMode === 'loop_list') {
        for (let k = d.list.length - 1; k >= 0; k--) {
          if (this.playerPlayable(d.list[k])) { this.playerPlayItem(d.list[k]); return; }
        }
      }
      ElMessage.info('已是列表第一条');
    },
    playerPlayItem(rec) {
      const d = this.dlgPlayer;
      if (rec && rec.exists === false) {
        ElMessage.warning('本地文件已丢失，无法播放（列表播放会自动跳过）');
        return;
      }
      // 移动端：选中视频后收起播放列表抽屉，回到视频画面
      if (this.isMobileLayout()) d.listVisible = false;
      if (d.current && d.current._key === rec._key && d.ready) {
        const video = this.$refs.playerVideo;
        if (video) video.play().catch(() => {});
        return;
      }
      d.current = rec;
      d._externalLastKey = '';   // 用户回到本地播放：恢复本地进度保存
      d.castSync = false;        // 用户主动选集：退出投屏同步态，正常起播
      this.playerStartCurrent();
    },
    /* 播放列表拖拽排序（拖完自动保存，下次打开保持） */
    playerDragStart(idx) { this.dlgPlayer._dragIdx = idx; },
    playerDrop(idx) {
      const d = this.dlgPlayer;
      const from = d._dragIdx;
      d._dragIdx = -1; d._overIdx = -1;
      if (from < 0 || from === idx) return;
      const list = d.list.slice();
      const moved = list.splice(from, 1)[0];
      list.splice(idx, 0, moved);
      d.list = list;
      d.sort = 'custom';
      d.order = list.map((x) => x._key);
      this.playerPersist();
      ElMessage.success('已自定义排序并保存');
    },
    closePlayer() {
      const d = this.dlgPlayer;
      // playerStopVideo() 会清空 curTime / duration / current，必须先捕获再保存记录。
      // 投屏等外部源已同步了另一集时保留外部记录，不用本地旧 current 覆盖。
      if (!this.playerExternalOverrides()) this.playerSaveLast(d.current, d.curTime, d.duration);
      this.playerStopVideo();
      this.playerBindKeys(false);
      this.enhanceBindHotkeyCapture(false);   // 关闭播放器时结束快捷键录制，避免残留监听
      this.playerBindCinema(false);   // 清理全屏监听与空闲计时器，恢复 UI 状态
      this.skipCleanupDrag();         // v1.38.0：清理轨道拖拽的 window 监听
      d.visible = false;
      d.controlMenu = '';   // v1.63.0：关闭播放器时收起插件控制条菜单
      d._restore = null; d._pendingTime = 0;
      this.dlgTag.visible = false;
      this.dlgTag.deleteTarget = null;
      this.dlgSkipConfigs.visible = false;
      this.dlgSkipSave.visible = false;
      if (document.fullscreenElement) { try { document.exitFullscreen(); } catch (e) { /* ignore */ } }
      this.playerUnlockOrientation();
      // v1.45.0：播放器关闭时通知插件停止 Windows 滤镜进程
      this.enhanceNotifyPlayerClose();
    },

    /* ==================== v1.38.0 视频轨道 / 跳过区域 ==================== */

    /* ---------- 纯展示辅助 ---------- */
    skipDur() { return this.dlgPlayer.duration || 0; },
    skipPct(t) {
      const dur = this.skipDur();
      if (!dur) return '0%';
      return (clampNum(Number(t) || 0, 0, dur) / dur * 100).toFixed(3) + '%';
    },
    skipWidthPct(r) {
      const dur = this.skipDur();
      if (!dur) return '0%';
      const end = r.to_end ? dur : (Number(r.end) || 0);
      return Math.max(0, (end - (Number(r.start) || 0)) / dur * 100).toFixed(3) + '%';
    },
    skipFmt(sec) {
      const v = Math.max(0, Number(sec) || 0);
      const h = Math.floor(v / 3600), m = Math.floor((v % 3600) / 60), s = v % 60;
      const ss = s.toFixed(1).padStart(4, '0');
      const mm = String(m).padStart(2, '0');
      return h > 0 ? h + ':' + mm + ':' + ss : mm + ':' + ss;
    },
    skipSelected() {
      const s = this.dlgPlayer.skip;
      return (s.regions || []).find((r) => r.id === s.selectedId) || null;
    },
    skipSelectedIndex() {
      return (this.dlgPlayer.skip.regions || []).findIndex((r) => r.id === this.dlgPlayer.skip.selectedId);
    },
    /* v1.59.4 属性面板只要处于显示状态，就必须始终有一个选中的跳过区域：
       面板打开 / 区域被删 / 换配置后调用，自动补选第一个区域，
       保证面板内容不塌陷、高度不跳动。 */
    skipEnsureSelection() {
      const s = this.dlgPlayer.skip;
      if (!s.propsVisible) return;
      if (!(s.regions || []).length) { s.selectedId = ''; return; }
      if (!this.skipSelected()) s.selectedId = s.regions[0].id;
    },
    skipToggleProps() {
      const s = this.dlgPlayer.skip;
      s.propsVisible = !s.propsVisible;
      this.skipEnsureSelection();
    },

    /* ---------- 主轨道（跳过区域编辑区） ----------
       v1.39.1 职责分离：主轨道只负责跳过区域的选中 / 编辑，红线定位与拖拽
       全部交给下方专用矮轨道，拖红线与拖区域互不抢占指针、不会互相误触。
       v1.59.4 点击轨道空白不再取消选中——选中只随区域增删 / 换配置变化，
       属性面板一旦显示就始终有内容，高度不会塌陷。 */

    /* ---------- v1.39.1 矮轨道：红线 / 当前播放位置的点选定位 + 按住拖拽 ---------- */
    /* 由指针 x 换算时间；末尾保留余量，避免 currentTime === duration 触发 ended 误切下一集 */
    scrubTimeFromX(clientX, g) {
      if (!g || !g.rectW || !g.dur) return 0;
      const raw = (clientX - g.rectLeft) / g.rectW * g.dur;
      return clampNum(raw, 0, Math.max(0, g.dur - SCRUB_END_GUARD));
    },
    /* 统一 seek 入口：视觉位置即时更新 + 真实 seek + 自动跳过冷却。
       scrubbing=true 用较长冷却，且拖拽全程持续刷新，保证落点不被立刻弹走。 */
    skipSeek(t, scrubbing) {
      const video = this.$refs.playerVideo;
      const d = this.dlgPlayer;
      const dur = this.skipDur();
      const ct = clampNum(Number(t) || 0, 0, Math.max(0, dur - SCRUB_END_GUARD));
      d.curTime = ct;
      if (video) { try { video.currentTime = ct; } catch (e) { /* 流不支持 seek */ } }
      d.skip._settleUntil = Date.now() + (scrubbing ? SKIP_SETTLE_MS : 350);
    },
    /* rAF 节流：红线视觉位置每次 pointermove 都更新（跟手零延迟），
       但真实 seek 每帧最多一次，避免云盘直链 / 高码率视频被密集 seek 请求打爆。 */
    scrubQueueSeek(t) {
      const g = this.dlgPlayer.skip._scrub;
      if (!g) { this.skipSeek(t, false); return; }
      g.pendingT = t;
      if (g.rafCancel) return;
      const fire = () => {
        g.rafCancel = null;
        const tt = g.pendingT;
        g.pendingT = null;
        if (tt != null) this.skipSeek(tt, true);
      };
      if (typeof window !== 'undefined' && typeof window.requestAnimationFrame === 'function') {
        const id = window.requestAnimationFrame(fire);
        g.rafCancel = () => window.cancelAnimationFrame(id);
      } else {
        const id = setTimeout(fire, 16);
        g.rafCancel = () => clearTimeout(id);
      }
    },
    scrubDown(ev) {
      if (ev.pointerType === 'mouse' && ev.button !== 0) return;
      ev.preventDefault(); ev.stopPropagation();
      const d = this.dlgPlayer, s = d.skip;
      const lane = this.$refs.scrubTrack;
      if (!lane || !d.duration) return;
      const rect = lane.getBoundingClientRect();
      if (rect.width <= 0) return;
      this.scrubCleanup();
      s._scrub = {
        pointerId: ev.pointerId,
        rectLeft: rect.left,
        rectW: rect.width,
        dur: d.duration,
        pendingT: null,
        rafCancel: null,
      };
      const t = this.scrubTimeFromX(ev.clientX, s._scrub);
      d.curTime = t;                 // 点选即定位，红线立刻跟上，无需等 seek 完成
      this.skipSeek(t, true);
      // 监听挂在 window：指针移出矮轨道甚至移出播放器仍能继续拖拽（与区域拖拽一致）
      this._scrubMoveHandler = (e) => this.scrubMove(e);
      this._scrubUpHandler = (e) => this.scrubUp(e);
      window.addEventListener('pointermove', this._scrubMoveHandler);
      window.addEventListener('pointerup', this._scrubUpHandler);
      window.addEventListener('pointercancel', this._scrubUpHandler);
    },
    scrubMove(ev) {
      const s = this.dlgPlayer.skip, g = s._scrub;
      if (!g) return;
      if (g.pointerId != null && ev.pointerId != null && ev.pointerId !== g.pointerId) return;
      const t = this.scrubTimeFromX(ev.clientX, g);
      this.dlgPlayer.curTime = t;   // 视觉跟手：不依赖异步的 timeupdate
      this.scrubQueueSeek(t);       // 真实 seek：rAF 节流
    },
    scrubUp(ev) {
      const s = this.dlgPlayer.skip, g = s._scrub;
      if (!g) return;
      // 以最后一次指针位置做一次精确 seek，覆盖 rAF 尚未提交的那一帧
      const t = g.pendingT != null ? g.pendingT : this.dlgPlayer.curTime;
      this.skipSeek(t, true);
      this.scrubCleanup();
    },
    scrubHover(ev) {
      const s = this.dlgPlayer.skip;
      if (s._scrub) return;                 // 拖拽中由 pointermove 驱动，忽略 hover
      const lane = this.$refs.scrubTrack;
      if (!lane || !this.dlgPlayer.duration) return;
      const rect = lane.getBoundingClientRect();
      if (rect.width <= 0) return;
      s._scrubHoverT = this.scrubTimeFromX(ev.clientX, {
        rectLeft: rect.left, rectW: rect.width, dur: this.dlgPlayer.duration,
      });
    },
    scrubLeave() {
      if (!this.dlgPlayer.skip._scrub) this.dlgPlayer.skip._scrubHoverT = null;
    },
    /* 时间气泡：拖拽时取实时 curTime，否则取 hover 预览时间 */
    scrubTipTime() {
      const s = this.dlgPlayer.skip;
      return s._scrub ? this.dlgPlayer.curTime : s._scrubHoverT;
    },
    scrubTipVisible() {
      const s = this.dlgPlayer.skip;
      return !!s._scrub || s._scrubHoverT != null;
    },
    scrubTipPct() { return this.skipPct(this.scrubTipTime() || 0); },
    scrubDragging() { return !!this.dlgPlayer.skip._scrub; },
    scrubHovering() { return this.dlgPlayer.skip._scrubHoverT != null; },
    scrubHoverPct() { return this.skipPct(this.dlgPlayer.skip._scrubHoverT || 0); },
    scrubCleanup() {
      const s = this.dlgPlayer.skip;
      const g = s._scrub;
      if (g && g.rafCancel) { try { g.rafCancel(); } catch (e) { /* ignore */ } }
      s._scrub = null;
      s._scrubHoverT = null;
      if (this._scrubMoveHandler) {
        window.removeEventListener('pointermove', this._scrubMoveHandler);
        window.removeEventListener('pointerup', this._scrubUpHandler);
        window.removeEventListener('pointercancel', this._scrubUpHandler);
        this._scrubMoveHandler = null;
        this._scrubUpHandler = null;
      }
    },
    skipRegionDown(ev, r, mode) {
      if (ev.pointerType === 'mouse' && ev.button !== 0) return;
      ev.preventDefault(); ev.stopPropagation();
      const d = this.dlgPlayer, s = d.skip;
      s.selectedId = r.id;
      // 首次选中自动展开属性面板一次；用户手动关闭后不再自动弹出，完全尊重显示 / 隐藏
      if (!s.propsAutoShown) { s.propsAutoShown = true; s.propsVisible = true; }
      const lane = this.$refs.skipTrack;
      if (!lane || !d.duration) return;
      const rect = lane.getBoundingClientRect();
      if (rect.width <= 0) return;
      this.skipCleanupDrag();
      // 快照：记录按下瞬间的坐标、原始起止与轨道宽度，move 时用 delta 换算，
      // 而不是在上一次结果上累加，彻底避免浮点漂移与「越拖越偏」的 bug。
      s._drag = {
        mode,                          // 'start' | 'end' | 'move'
        id: r.id,
        startX: ev.clientX,
        rectW: rect.width,
        dur: d.duration,
        origStart: Number(r.start) || 0,
        origEnd: r.to_end ? d.duration : (Number(r.end) || 0),
        pointerId: ev.pointerId,
      };
      this._skipMoveHandler = (e) => this.skipDragMove(e);
      this._skipUpHandler = (e) => this.skipDragEnd(e);
      window.addEventListener('pointermove', this._skipMoveHandler);
      window.addEventListener('pointerup', this._skipUpHandler);
      window.addEventListener('pointercancel', this._skipUpHandler);
    },
    skipDragMove(ev) {
      const s = this.dlgPlayer.skip, g = s._drag;
      if (!g) return;
      if (g.pointerId != null && ev.pointerId != null && ev.pointerId !== g.pointerId) return;
      const r = s.regions.find((x) => x.id === g.id);
      if (!r) return;
      const delta = (ev.clientX - g.startX) / g.rectW * g.dur;
      if (g.mode === 'start') {
        // 拖左边缘：只改起点，末点不动；起点不得越过「末点 - 最短时长」
        r.start = round2(clampNum(g.origStart + delta, 0, g.origEnd - SKIP_MIN_LEN));
      } else if (g.mode === 'end') {
        // 拖右边缘：只改末点，起点不动；不得小于「起点 + 最短时长」、不得超出时长
        r.end = round2(clampNum(g.origEnd + delta, g.origStart + SKIP_MIN_LEN, g.dur));
      } else {
        // 拖区域中间：整体平移，宽度严格保持快照值不变
        const w = g.origEnd - g.origStart;
        const ns = clampNum(g.origStart + delta, 0, Math.max(0, g.dur - w));
        r.start = round2(ns);
        r.end = round2(ns + w);
      }
      this.skipRecalcTail(r);
      s.dirty = true;
    },
    skipDragEnd(ev) {
      const s = this.dlgPlayer.skip;
      if (!s._drag) return;
      this.skipCleanupDrag();
      this.skipNormalizeRegions();
    },
    skipCleanupDrag() {
      this.dlgPlayer.skip._drag = null;
      if (this._skipMoveHandler) {
        window.removeEventListener('pointermove', this._skipMoveHandler);
        this._skipMoveHandler = null;
      }
      if (this._skipUpHandler) {
        window.removeEventListener('pointerup', this._skipUpHandler);
        window.removeEventListener('pointercancel', this._skipUpHandler);
        this._skipUpHandler = null;
      }
      // v1.39.1：切视频 / 关播放器 / 重新选区域时，矮轨道的红线拖拽也必须一并收尾
      this.scrubCleanup();
    },

    /* ---------- 区域增删改 ---------- */
    skipRecalcTail(r) {
      const dur = this.skipDur();
      r.to_end = dur > 0 && (Number(r.end) || 0) >= dur - SKIP_TAIL_EPS;
      r.tail_offset = r.to_end ? round2(Math.max(SKIP_MIN_LEN, dur - (Number(r.start) || 0))) : 0;
    },
    skipNormalizeRegions() {
      const s = this.dlgPlayer.skip, dur = this.skipDur();
      for (const r of s.regions) {
        r.start = round2(clampNum(Number(r.start) || 0, 0, Math.max(0, dur - SKIP_MIN_LEN)));
        const minEnd = r.start + SKIP_MIN_LEN;
        r.end = round2(clampNum(Number(r.end) || minEnd, minEnd, dur || Math.max(minEnd, Number(r.end) || minEnd)));
        this.skipRecalcTail(r);
        if (r.to_end && dur > 0) r.end = round2(dur);   // 贴尾锚定：末点精确吸附到视频末尾
      }
      s.regions.sort((a, b) => a.start - b.start);
    },
    skipAddRegion() {
      const d = this.dlgPlayer, s = d.skip;
      if (s.regions.length >= 10) { ElMessage.warning('最多只能添加 10 个跳过区域'); return; }
      const dur = this.skipDur();
      if (!dur) { ElMessage.warning('视频时长尚未就绪，请稍候再试'); return; }
      /* v1.39.1：默认长度 30 秒，起点优先对齐「红线当前播放位置」。
         与已有区域重叠时向后顺延到最近空位（宽度保持 30 秒不变），
         靠近片尾放不下时整体贴尾，保证区域始终完整落在 [0, duration] 内。 */
      /* 短视频放不下 30 秒时按可用长度收缩，并刻意留出大于 SKIP_TAIL_EPS 的尾部余量：
         否则归一化会把这个「自然覆盖到末尾」的区域误判成用户主动拖出的贴尾锚定区，
         播放时会被当成「本集结束」直接切下一集（默认 30 秒后比原来 10 秒更容易触发）。 */
      const want = Math.min(SKIP_ADD_LEN, Math.max(SKIP_MIN_LEN, dur - SKIP_TAIL_EPS - 0.05));
      const anchor = clampNum(Number(d.curTime) || 0, 0, Math.max(0, dur - SKIP_MIN_LEN));
      let start = anchor;
      const sorted = s.regions.slice().sort((a, b) => a.start - b.start);
      for (let pass = 0; pass <= sorted.length; pass++) {
        let moved = false;
        for (const r of sorted) {
          const rs = Number(r.start) || 0, re = Number(r.end) || 0;
          if (start < re + 0.05 && start + want > rs - 0.05) {
            const next = Math.max(start, re + 0.1);
            if (next > start + 0.001) { start = next; moved = true; }
          }
        }
        if (!moved) break;
      }
      if (start + want > dur) start = Math.max(0, dur - want);
      const r = {
        id: skipNewId(), start: round2(start), end: round2(Math.min(dur, start + want)),
        to_end: false, tail_offset: 0,
      };
      s.regions.push(r);
      this.skipNormalizeRegions();
      s.selectedId = r.id;
      // 新增区域同样只在首次自动展开一次，用户手动隐藏后不再强制弹出
      if (!s.propsAutoShown) { s.propsAutoShown = true; s.propsVisible = true; }
      s.dirty = true;
      // 实际落点偏离红线时（避让已有区域 / 靠近片尾）明确告知，避免「点了没反应」的错觉
      const atRed = Math.abs(round2(r.start) - round2(anchor)) < 0.2;
      ElMessage.success(atRed
        ? '已在当前红线位置新增一个 ' + want.toFixed(0) + ' 秒的跳过区域（可拖拽边缘调整）'
        : '已新增一个 ' + want.toFixed(0) + ' 秒的跳过区域，起点 ' + this.skipFmt(r.start) + '（已避开已有区域 / 贴近片尾）');
    },
    skipDeleteSelected() {
      const s = this.dlgPlayer.skip;
      if (!s.selectedId) return;
      const i = s.regions.findIndex((r) => r.id === s.selectedId);
      if (i < 0) return;
      s.regions.splice(i, 1);
      // v1.59.4 删除后自动选中相邻区域（下一个，没有则上一个），
      // 属性面板保持有内容、高度不塌陷；全部删完才允许空
      s.selectedId = ((s.regions[i] || s.regions[i - 1]) || {}).id || '';
      s.dirty = true;
      ElMessage.success('已删除该跳过区域');
    },
    skipLocate(which) {
      const d = this.dlgPlayer, s = d.skip;
      const r = this.skipSelected();
      if (!r) return;
      const dur = this.skipDur();
      if (!dur) { ElMessage.warning('视频时长尚未就绪'); return; }
      // 核心语义：宽度保持不变的整体平移。
      // 「起点定位到播放」→ 起点对齐红线、末点跟着平移；
      // 「末点定位到播放」→ 末点对齐红线、起点跟着平移。
      // 红线无论在区域左侧还是右边缘，都只做平移，绝不出现宽度反转 / 起止倒置。
      const w = Math.max(SKIP_MIN_LEN, round2((Number(r.end) || 0) - (Number(r.start) || 0)));
      const t = clampNum(d.curTime || 0, 0, dur);
      const wasTail = !!r.to_end;
      let start, end;
      if (which === 'start') { start = t; end = t + w; }
      else { end = t; start = t - w; }
      // 触边时整体反向平移（宽度不变），保证区域始终完整落在 [0, duration] 内
      if (start < 0) { start = 0; end = w; }
      if (end > dur) { end = dur; start = Math.max(0, dur - w); }
      r.start = round2(start);
      r.end = round2(end);
      this.skipNormalizeRegions();
      s.dirty = true;
      // 贴尾区域末点锚定在视频末尾，向右平移必然越界；此时保持贴尾并明确告知，
      // 避免用户点了按钮却「看起来没反应」，同时绝不破坏宽度 / 起止顺序。
      if (wasTail && which === 'start' && round2(r.start) !== round2(t) && r.to_end) {
        ElMessage.info('该区域末点已锚定到视频末尾，向右平移会越界；已保持贴尾。可先向左拖动右边缘解除锚定');
        return;
      }
      ElMessage.success(which === 'start'
        ? '起点已定位到当前播放位置（宽度保持不变整体平移）'
        : '末点已定位到当前播放位置（宽度保持不变整体平移）');
    },

    /* ---------- 全局配置：加载 / 选用 / 保存 / 更新 / 删除 ---------- */
    async skipLoadConfigs() {
      try {
        const j = await api('GET', '/api/app/skip-configs');
        const s = this.dlgPlayer.skip;
        s.configs = j.configs || [];
        s.activeId = j.active_id || '';
        s.loaded = true;
      } catch (e) { /* 静默：配置读取失败不影响播放器本身 */ }
    },
    skipRegionsFromConfig(cfg, dur) {
      const out = [];
      for (const r of (cfg.regions || [])) {
        let start = clampNum(Number(r.start) || 0, 0, Math.max(0, dur - SKIP_MIN_LEN));
        let end;
        if (r.to_end) {
          // 贴尾锚定：末点吸附到新视频末尾，起点按「距末尾秒数」回推，
          // 这样片尾跳过区在片长不同的视频上仍保持相同尾部跨度。
          end = dur;
          const tail = Math.max(SKIP_MIN_LEN, Number(r.tail_offset) || (dur - start));
          start = Math.max(0, dur - tail);
        } else {
          end = clampNum(Number(r.end) || (start + SKIP_ADD_LEN), start + SKIP_MIN_LEN, dur || (start + SKIP_ADD_LEN));
        }
        if (end - start < SKIP_MIN_LEN) continue;
        out.push({
          id: r.id || skipNewId(), start: round2(start), end: round2(end),
          to_end: !!r.to_end, tail_offset: r.to_end ? round2(dur - start) : 0,
        });
        if (out.length >= 10) break;
      }
      return out;
    },
    skipApplyActiveConfig() {
      const d = this.dlgPlayer, s = d.skip;
      const cfg = (s.configs || []).find((c) => c.id === s.activeId);
      if (!cfg) { s.currentConfigId = ''; s.currentConfigName = ''; s.regions = []; return; }
      s.currentConfigId = cfg.id;
      s.currentConfigName = cfg.name;
      s.regions = this.skipRegionsFromConfig(cfg, this.skipDur());
      s.selectedId = '';
      this.skipEnsureSelection();   // v1.59.4 面板开着时换配置，自动补选第一个
      s.dirty = false;
    },
    skipSerializeRegions() {
      const d = this.dlgPlayer, dur = this.skipDur();
      return (d.skip.regions || []).map((r) => ({
        id: r.id,
        start: round2(r.start),
        end: round2(r.to_end && dur ? dur : r.end),
        to_end: !!r.to_end,
        tail_offset: r.to_end ? round2(Math.max(SKIP_MIN_LEN, dur - r.start)) : 0,
      }));
    },
    async skipOpenConfigs() {
      await this.skipLoadConfigs();
      const c = this.dlgSkipConfigs, s = this.dlgPlayer.skip;
      c.visible = true; c.busy = false; c.deleteTarget = null;
      c.list = (s.configs || []).slice();
      c.activeId = s.activeId || '';
      c.selectedId = s.activeId || (c.list[0] ? c.list[0].id : '');
    },
    async skipApplyConfig() {
      const c = this.dlgSkipConfigs, d = this.dlgPlayer, s = d.skip;
      const cfg = c.list.find((x) => x.id === c.selectedId);
      if (!cfg) return;
      c.busy = true;
      try {
        const j = await api('POST', '/api/app/skip-configs/active', { id: cfg.id });
        s.activeId = j.active_id;
        c.activeId = j.active_id;
        s.currentConfigId = cfg.id;
        s.currentConfigName = cfg.name;
        s.regions = this.skipRegionsFromConfig(cfg, this.skipDur());
        s.selectedId = '';
        this.skipEnsureSelection();   // v1.59.4 面板开着时换配置，自动补选第一个
        s.dirty = false;
        s._settleUntil = Date.now() + SKIP_SETTLE_MS;
        c.visible = false;
        ElMessage.success('已选用配置「' + cfg.name + '」，之后播放其他视频也会自动套用');
      } catch (e) {
        ElMessage.error(e.message || '选用配置失败');
      } finally { c.busy = false; }
    },
    async skipCancelActive() {
      const c = this.dlgSkipConfigs, s = this.dlgPlayer.skip;
      c.busy = true;
      try {
        const j = await api('POST', '/api/app/skip-configs/active', { id: '' });
        s.activeId = j.active_id;
        c.activeId = j.active_id;
        ElMessage.success('已取消使用中配置（当前轨道上的区域仍保留）');
      } catch (e) {
        ElMessage.error(e.message || '取消使用中失败');
      } finally { c.busy = false; }
    },
    /* v1.69.0「清空配置」：把当前轨道的跳过区域全部移除，相当于选用「没有任何跳过区域」的状态。
       与「取消使用中配置」不同——后者只解除自动套用、轨道区域仍保留；这里连当前区域一并清空。
       持久化走后端 active_id=''（set_active 会落盘）：这样重新打开播放器、切换下一集时，
       skipOnMetaReady → skipApplyActiveConfig 找不到使用中配置，regions 保持空，清空状态得以延续；
       若下次改用某个已有配置，active_id 写回该 id，则照旧自动套用。已有配置本身绝不被删除/修改，
       「保存 / 更新配置」仍要求 regions 非空（见 skipOpenSave），逻辑不变。 */
    async skipClearConfig() {
      const d = this.dlgPlayer, s = d.skip;
      // 1) 立即清空当前轨道运行时状态（先做，确保点击必有反馈，不受网络影响）
      this.skipCleanupDrag();
      s.regions = [];
      s.selectedId = '';
      s.currentConfigId = '';
      s.currentConfigName = '';
      s.dirty = false;
      s.propsVisible = false;
      s._settleUntil = Date.now() + SKIP_SETTLE_MS;
      s._appliedKey = d.current ? this.playerKeyOf(d.current) : '';  // 同一视频不再重复套用
      // 2) 持久化「不使用任何跳过配置」
      try {
        const j = await api('POST', '/api/app/skip-configs/active', { id: '' });
        s.activeId = j.active_id || '';
        this.dlgSkipConfigs.activeId = s.activeId;
        ElMessage.success('已清空跳过区域，之后播放其他视频也不会套用跳过配置');
      } catch (e) {
        // 运行时已清空；持久化失败单独提示，用户下次进同一对话框仍为空
        ElMessage.warning('当前跳过区域已清空，但保存「不使用配置」状态失败：' + (e.message || '未知错误'));
      }
    },
    skipAskDelete(c) {
      this.dlgSkipConfigs.deleteTarget = c;
      this.dlgSkipConfigs.selectedId = c.id;
    },
    async skipDeleteConfig() {
      const c = this.dlgSkipConfigs, s = this.dlgPlayer.skip;
      const t = c.deleteTarget;
      if (!t) return;
      c.busy = true;
      try {
        await api('DELETE', '/api/app/skip-configs/' + encodeURIComponent(t.id));
        await this.skipLoadConfigs();
        c.list = (s.configs || []).slice();
        c.activeId = s.activeId || '';
        if (c.selectedId === t.id) c.selectedId = '';
        if (s.currentConfigId === t.id) { s.currentConfigId = ''; s.currentConfigName = ''; }
        c.deleteTarget = null;
        ElMessage.success('已删除配置「' + t.name + '」');
      } catch (e) {
        ElMessage.error(e.message || '删除配置失败');
      } finally { c.busy = false; }
    },
    async skipOpenSave() {
      const s = this.dlgPlayer.skip, d = this.dlgSkipSave;
      await this.skipLoadConfigs();
      if (!s.regions.length) { ElMessage.warning('轨道上还没有跳过区域，请先添加'); return; }
      d.visible = true; d.busy = false; d.error = ''; d.name = '';
      // 已选用某配置 → 按钮是「更新配置」，弹窗让用户二选一
      d.mode = s.currentConfigId ? 'choice' : 'save';
    },
    skipChooseSaveAs() {
      const d = this.dlgSkipSave;
      d.mode = 'save-as'; d.name = ''; d.error = '';
    },
    skipNameExists(name) {
      const folded = String(name || '').trim().toLowerCase();
      return (this.dlgPlayer.skip.configs || []).some(
        (c) => String(c.name || '').trim().toLowerCase() === folded);
    },
    async skipDoSave() {
      const d = this.dlgSkipSave, s = this.dlgPlayer.skip;
      const name = String(d.name || '').trim();
      if (!name) { d.error = '请输入配置名称'; return; }
      if (this.skipNameExists(name)) { d.error = '配置名称已存在，请换一个不重复的名称'; return; }
      d.busy = true; d.error = '';
      try {
        const j = await api('POST', '/api/app/skip-configs', {
          name, regions: this.skipSerializeRegions(), activate: true,
        });
        await this.skipLoadConfigs();
        s.activeId = j.active_id || j.config.id;
        s.currentConfigId = j.config.id;
        s.currentConfigName = j.config.name;
        s.dirty = false;
        d.visible = false;
        ElMessage.success('已保存配置「' + j.config.name + '」并设为使用中');
      } catch (e) {
        d.error = e.message || '保存失败，请重试';
      } finally { d.busy = false; }
    },
    async skipDoUpdate() {
      const d = this.dlgSkipSave, s = this.dlgPlayer.skip;
      if (!s.currentConfigId) return;
      d.busy = true;
      try {
        const j = await api('PUT', '/api/app/skip-configs/' + encodeURIComponent(s.currentConfigId), {
          regions: this.skipSerializeRegions(),
        });
        await this.skipLoadConfigs();
        s.currentConfigName = j.config.name;
        s.dirty = false;
        d.visible = false;
        ElMessage.success('已更新配置「' + j.config.name + '」');
      } catch (e) {
        ElMessage.error(e.message || '更新配置失败');
      } finally { d.busy = false; }
    },

    /* ---------- 播放时自动跳过 ---------- */
    skipMerged() {
      const d = this.dlgPlayer, dur = this.skipDur();
      const arr = (d.skip.regions || []).map((r) => ({
        start: clampNum(Number(r.start) || 0, 0, dur),
        end: clampNum(r.to_end ? dur : (Number(r.end) || 0), 0, dur),
        toEnd: !!r.to_end,
      })).filter((x) => x.end > x.start).sort((a, b) => a.start - b.start);
      // 合并重叠 / 相邻区间：否则跳到 A 的末点若仍落在 B 里，会连锁反复跳转
      const out = [];
      for (const x of arr) {
        const last = out[out.length - 1];
        if (last && x.start <= last.end + 0.05) {
          last.end = Math.max(last.end, x.end);
          last.toEnd = last.toEnd || x.toEnd;
        } else {
          out.push({ start: x.start, end: x.end, toEnd: x.toEnd });
        }
      }
      return out;
    },
    skipAutoCheck(t) {
      const d = this.dlgPlayer, s = d.skip;
      if (!d.visible || !d.ready || !this.skipDur() || !s.regions.length) return;
      if (s._drag) return;                       // 正在拖拽编辑区域时不自动跳
      if (s._scrub) return;                      // v1.39.1：正在拖拽红线时也不自动跳（双保险）
      if (this.dlgSkipConfigs.visible || this.dlgSkipSave.visible || this.dlgTag.visible) return;
      if (Date.now() < (s._settleUntil || 0)) return;   // seek 后的冷却期
      const seg = this.skipMerged().find((x) => t >= x.start - 0.05 && t < x.end - 0.05);
      if (!seg) return;
      if (seg.toEnd) { this.skipHandleTailEnd(); return; }
      s._settleUntil = Date.now() + SKIP_SETTLE_MS;
      s._lastSkipAt = Date.now();
      const video = this.$refs.playerVideo;
      const target = Math.min(seg.end + 0.02, this.skipDur());
      if (video) { try { video.currentTime = target; } catch (e) { /* 流不支持 seek */ } }
      d.curTime = target;
    },
    skipHandleTailEnd() {
      const d = this.dlgPlayer, s = d.skip;
      const now = Date.now();
      if (now - (s._endGuardAt || 0) < 1500) return;   // 防抖：避免 ended 与跳过重复触发
      s._endGuardAt = now;
      s._settleUntil = now + SKIP_SETTLE_MS;
      const video = this.$refs.playerVideo;
      if (video) { try { video.pause(); } catch (e) { /* ignore */ } }
      // 贴尾跳过区 = 本集播放结束：列表播放 / 列表循环自动切下一个，单视频循环重播
      this.playerOnEnded();
    },
    skipOnMetaReady() {
      const d = this.dlgPlayer, s = d.skip;
      const dur = this.skipDur();
      if (!dur) return;
      // 切换到新视频时重新套用「使用中」配置；同一视频重开（兼容转码）则保留手动编辑
      const key = d.current ? this.playerKeyOf(d.current) : '';
      if (s._appliedKey !== key) {
        s._appliedKey = key;
        this.skipApplyActiveConfig();
      }
      // 开头就有跳过区域：直接从该区域末点开始播放（含恢复进度落在区域内的情况）
      const video = this.$refs.playerVideo;
      const t = d.curTime || (video && video.currentTime) || 0;
      const seg = this.skipMerged().find((x) => t >= x.start - 0.05 && t < x.end - 0.05);
      if (!seg) return;
      if (seg.toEnd) { this.skipHandleTailEnd(); return; }
      const target = Math.min(seg.end + 0.02, dur);
      if (video) { try { video.currentTime = target; } catch (e) { /* ignore */ } }
      d.curTime = target;
      s._settleUntil = Date.now() + SKIP_SETTLE_MS;
    },

    /* ---------- 播放列表标签（书签） ---------- */
    async openTagDialog(rec) {
      const d = this.dlgTag;
      d.visible = true; d.cloud = this.dlgPlayer.cloud;
      d.record = rec;
      d.currentTitle = rec.title || rec.file || '';
      d.newName = ''; d.selected = rec.tag_id || '';
      d.deleteTarget = null; d.deleting = false;
      try {
        const j = await api('GET', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${d.cloud}/tags`);
        d.tags = j.tags || [];
      } catch (e) { d.tags = []; ElMessage.error(e.message); }
    },
    async tagAdd() {
      const d = this.dlgTag;
      const name = (d.newName || '').trim();
      if (!name) { ElMessage.warning('请输入标签名称'); return; }
      try {
        const j = await api('POST', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${d.cloud}/tags`, { name });
        d.tags.push(j.tag);
        d.selected = j.tag.id;
        d.newName = '';
        ElMessage.success('标签已添加：' + j.tag.name);
      } catch (e) { ElMessage.error(e.message); }
    },
    async tagAssign(tagId) {
      const d = this.dlgTag;
      const rec = d.record;
      if (!rec) return;
      try {
        const j = await api('POST', `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${d.cloud}/tags/assign`, {
          sub_dir: rec.sub_dir || '', file: rec.file, tag_id: tagId || '',
        });
        const apply = (r) => {
          if (r && r.file === rec.file && (r.sub_dir || '') === (rec.sub_dir || '')) {
            r.tag_id = j.tag_id || '';
            r.tag_name = j.tag_name || '';
          }
        };
        this.dlgPlayer.list.forEach(apply);
        if (this.dlgPlayer.current) apply(this.dlgPlayer.current);
        (this.drawerDlHistory.records || []).forEach(apply);
      } catch (e) { ElMessage.error(e.message); }
    },
    async tagConfirm() {
      const d = this.dlgTag;
      if (!d.selected) { ElMessage.warning('请先选择一个标签（或在上方添加新标签）'); return; }
      await this.tagAssign(d.selected);
      d.visible = false;
      ElMessage.success('标签已设置');
    },
    async tagClear() {
      await this.tagAssign('');
      this.dlgTag.selected = '';
      this.dlgTag.visible = false;
      ElMessage.success('已清除该视频的标签');
    },
    /* 删除标签（v1.33.0）：自绘内联二次确认，避免 Element Plus 弹窗被播放器 overlay 盖住；
       后端删除标签库记录并级联清理所有绑定，前端同步刷新已展示的记录。 */
    tagAskDelete(t) {
      this.dlgTag.deleteTarget = t;
    },
    async tagDelete() {
      const d = this.dlgTag;
      const target = d.deleteTarget;
      if (!target || d.deleting) return;
      d.deleting = true;
      try {
        const j = await api('DELETE',
          `/api/projects/${encodeURIComponent(this.selectedName)}/downloader/${d.cloud}/tags/${encodeURIComponent(target.id)}`);
        d.tags = d.tags.filter((t) => t.id !== target.id);
        if (d.selected === target.id) d.selected = '';
        d.deleteTarget = null;
        const clear = (r) => {
          if (r && r.tag_id === target.id) { r.tag_id = ''; r.tag_name = ''; }
        };
        this.dlgPlayer.list.forEach(clear);
        if (this.dlgPlayer.current) clear(this.dlgPlayer.current);
        (this.drawerDlHistory.records || []).forEach(clear);
        ElMessage.success(`标签「${j.name || target.name}」已删除${j.cleared ? `，同时清除 ${j.cleared} 处绑定` : ''}`);
      } catch (e) { ElMessage.error(e.message); }
      finally { d.deleting = false; }
    },

    /* ---------- 服务实例心跳 ---------- */
    /* 定时比对 /api/app/boot-id：与基线不一致（服务重启过）→ 自动刷新页面；
       服务离线（重启中）时请求失败静默，恢复后比对自然触发刷新。
       覆盖自动更新重启、手动重启等所有场景，页面始终与服务端版本一致 */
    async watchBootId() {
      try {
        const j = await api('GET', '/api/app/boot-id');
        if (this.bootId === null) { this.bootId = j.boot_id; return; }
        if (this.bootId !== j.boot_id) location.reload();
      } catch (e) { /* 服务离线，等恢复 */ }
    },
    /* 页面标题写入应用名 + 本实例 ID：启动器枚举浏览器窗口按此精确匹配本实例
       页签（其他应用/其他副本的同名页签不会被误认、误聚焦） */
    async applyTitleInstanceId() {
      try {
        const j = await api('GET', '/api/app/identify');
        if (j && j.instance_id) {
          document.title = document.title + ' · ' + j.instance_id;
        }
      } catch (e) { /* 静默：标题保持通用值，仅影响页签精确聚焦 */ }
    },

    /* ---------- 配置保存 ---------- */
    async saveCloudCfg(cloud, patch) {
      if (!this.selectedName) return;
      try {
        await api('PATCH', '/api/projects/' + encodeURIComponent(this.selectedName) + '/config', {
          cloud,
          cloud_patch: patch,
        });
        await this.loadProject();
      } catch (e) { ElMessage.error(e.message); }
    },
    /* v1.36.0：插件声明的界面扩展。空插件目录时 meta 全空，界面保持内置默认，
       不显示任何「插件 / 扩展」说明或空状态。 */
    applyPluginMeta(m) {
      const ps = (m && m.platforms) || [];
      const cs = (m && m.clouds) || [];
      this.pluginPlatforms = ps.map((p) => ({
        id: p.id,
        label: p.label,
        requires_cookie: !!p.requires_cookie,
        required: p.required || [],
        optional: p.optional || [],
      }));
      const hosts = {};
      ps.forEach((p) => (p.hosts || []).forEach((h) => { hosts[h] = p.id; }));
      this.pluginHosts = hosts;
      // 预留槽位：插件声明新网盘 provider 时自动追加页签与按页签分片状态
      cs.forEach((c) => {
        if (!c.id || this.cloudIds.indexOf(c.id) >= 0) return;
        this.cloudIds.push(c.id);
        this.cloudNames[c.id] = c.name || c.id;
        if (c.web_url) this.cloudWebUrls[c.id] = c.web_url;
        this.cookies[c.id] = null; this.accounts[c.id] = null; this.accountError[c.id] = null;
        this.schedBusy[c.id] = false; this.intervalDraft[c.id] = '';
        this.credOpen[c.id] = true;
        this.histDraft[c.id] = { start: null, end: null, alias: '' };
        this.histApplied[c.id] = { start: null, end: null, alias: '' };
        this.histPageNo[c.id] = 1;
        this.histSel[c.id] = [];
        this.consistency[c.id] = null; this.consistencyChecking[c.id] = false;
        this.dl.urlDraft[c.id] = ''; this.dl.platformSel[c.id] = 'auto';
        this.dl.settings[c.id] = { skip_existing: false, cloud_upload: false, sub_dir: null };
        this.dl.listMode[c.id] = false; this.dl.listKind[c.id] = 'normal';
        this.dl.concurrency[c.id] = 1; this.dl.validation[c.id] = {};
        this.dlStarting[c.id] = false;
      });
      /* 播放器增强：初始化运行时状态，并异步加载该插件自己的 css / js。
         加载失败只记警告，不影响播放器本身与其它插件。 */
      const es = (m && m.playerEnhancements) || [];
      this.pluginEnhancements = es;
      es.forEach((e) => this.enhanceInit(e));
      // 插件脚本是异步注入的：若「先开视频、后加载完插件」，等脚本就绪后补挂渲染器，
      // 否则这次播放会一直没有增强效果（用户会遇到「开了 DLSS5 却没反应」）
      if (es.length) setTimeout(() => {
        const d = this.dlgPlayer;
        if (d && d.visible && d.ready) this.enhanceNotifyPlayerReady();
      }, 900);
    },
    /* ==================================================================
       插件「播放器增强」通用运行时（v1.43.0）
       宿主只按 plugin.json 的 schema 渲染，不认识任何具体插件：
       - 按钮 / 面板 / 热键 / 列表操作全部来自 pluginEnhancements
       - 插件专属行为通过 window.GSCDPluginUI 注册的 onAction 参与
       - 未声明增强时数组为空，界面与旧版完全一致
       ================================================================== */
    enhanceBase(e) {
      return (e && e.api_base) || ('/api/plugins/' + ((e && e.plugin) || ''));
    },
    /* 取（必要时创建）某个增强的运行时状态；Vue 3 的 Proxy 保证新增属性可响应 */
    enhanceState(id) {
      const bag = this.dlgPlayer.enhance;
      if (!bag[id]) {
        bag[id] = {
          open: false, loading: false, error: '', hint: '',
          device: null, fields: {}, _inited: false,
          panel: { left: 16, top: 16 },   // 悬浮面板位置（拖拽后持久化）
        };
      }
      return bag[id];
    },
    enhanceInit(e) {
      if (!e || !e.id) return;
      const st = this.enhanceState(e.id);
      if (!st._inited) {
        st._inited = true;
        const fields = (e.panel && e.panel.fields) || [];
        fields.forEach((f) => {
          if (!f || !f.key) return;
          if (f.type === 'divider' || f.type === 'action') return;
          // auto_capability 留给能力探测结果决定，其余直接用声明默认值
          if (f.default !== undefined && f.default !== 'auto_capability') st.fields[f.key] = f.default;
        });
        // 先读用户已保存的参数（例如改过的快捷键），再按硬件能力补「自动」类默认值
        this.enhanceLoadConfig(e).then(() => this.enhanceLoadDevice(e));
      }
      this.enhanceLoadAssets(e);
    },
    /* 字段声明了 session_only: true 时，该字段不参与持久化：
       每次都按插件声明的默认值（例如 DLSS 5 的「总开关」应该每次打开播放器
       都是开启状态，而不是被上一次手动关闭的结果永久记住）。
       这类字段通常是与「本次播放」绑定的开关，记住反而会让用户以为坏掉了。 */
    enhanceSessionOnly(e, key) {
      const list = (e && e.panel && e.panel.fields) || [];
      return !!list.find((f) => f && f.key === key && f.session_only);
    },
    /* 读取插件私有配置（存 %LOCALAPPDATA%\\GameSaveCloudDisk\\plugins\\<id>\\config.json）：
       没有配置或读取失败都沿用声明默认值，不阻断面板使用。 */
    async enhanceLoadConfig(e) {
      const st = this.enhanceState(e.id);
      try {
        const j = await api('GET', this.enhanceBase(e) + '/config');
        const data = (j && j.data) || {};
        Object.keys(data).forEach((k) => {
          if (k.charAt(0) === '_') return;
          if (this.enhanceSessionOnly(e, k)) return;
          if (k === 'panel' && data.panel && typeof data.panel === 'object') {
            st.panel = {
              left: Number(data.panel.left) || 16,
              top: Number(data.panel.top) || 16,
            };
            return;
          }
          st.fields[k] = data[k];
        });
      } catch (err) { /* 首次使用没有配置文件，属正常情况 */ }
      st._cfgLoaded = true;
      this.enhanceNotifyParams(e);
    },
    /* 参数变更后节流保存（300ms 合并连续拖动滑块产生的写请求） */
    enhancePersist(e) {
      const st = this.enhanceState(e.id);
      clearTimeout(st._cfgTimer);
      st._cfgTimer = setTimeout(() => {
        const data = {};
        Object.keys(st.fields).forEach((k) => {
          if (k.charAt(0) === '_') return;
          if (this.enhanceSessionOnly(e, k)) return;   // 本次会话专用开关不落盘
          data[k] = st.fields[k];
        });
        if (st.panel) data.panel = { left: st.panel.left, top: st.panel.top };
        api('PUT', this.enhanceBase(e) + '/config', data).catch((err) => {
          console.warn('[插件] 配置保存失败：' + e.id, err);
        });
      }, 300);
    },
    /* 动态加载插件自己的 css / js：样式失效只影响该插件外观，脚本异常被隔离 */
    enhanceLoadAssets(e) {
      const ui = (e && e.ui) || {};
      const base = this.enhanceBase(e);
      window.__gscdPluginJs = window.__gscdPluginJs || {};
      try {
        if (ui.css) {
          const sel = 'link[data-plugin-ui="' + e.plugin + '"]';
          if (!document.querySelector(sel)) {
            const link = document.createElement('link');
            link.rel = 'stylesheet';
            link.href = base + '/ui.css';
            link.setAttribute('data-plugin-ui', e.plugin);
            link.onerror = () => console.warn('[插件] 样式加载失败：' + e.plugin);
            document.head.appendChild(link);
          }
        }
        if (ui.js && !window.__gscdPluginJs[e.plugin]) {
          window.__gscdPluginJs[e.plugin] = 'loading';
          const s = document.createElement('script');
          s.src = base + '/ui.js';
          s.async = true;
          s.onload = () => {
            window.__gscdPluginJs[e.plugin] = 'ok';
            const impl = window.GSCDPluginUI && typeof window.GSCDPluginUI.get === 'function'
              ? window.GSCDPluginUI.get(e.id) : null;
            if (impl && typeof impl.onReady === 'function') {
              try { impl.onReady({ app: this, spec: e, state: this.enhanceState(e.id) }); }
              catch (err) { console.warn('[插件] onReady 异常：' + e.id, err); }
            }
          };
          s.onerror = () => {
            window.__gscdPluginJs[e.plugin] = 'fail';
            console.warn('[插件] 脚本加载失败：' + e.plugin);
          };
          document.head.appendChild(s);
        }
      } catch (err) {
        console.warn('[插件] 资源加载异常：' + (e && e.plugin), err);
      }
    },
    async enhanceLoadDevice(e) {
      const st = this.enhanceState(e.id);
      st.loading = true; st.error = '';
      try {
        const j = await api('GET', this.enhanceBase(e) + '/capabilities');
        st.device = (j && j.data) || {};
        if (j && j.ok === false) st.error = j.error || '能力探测不可用';
      } catch (err) {
        st.device = {};
        st.error = '能力探测失败：' + ((err && err.message) ? err.message : err);
      } finally {
        st.loading = false;
        this.enhanceApplyDefaults(e);
      }
    },
    /* 能力探测回来后补齐「自动」类默认值：总开关按硬件能力、后端取推荐项 */
    enhanceApplyDefaults(e) {
      const st = this.enhanceState(e.id);
      const dev = st.device || {};
      const fields = (e.panel && e.panel.fields) || [];
      const en = fields.find((f) => f.key === 'enabled' && f.type === 'switch');
      if (en && en.default === 'auto_capability' && st.fields.enabled === undefined) {
        st.fields.enabled = !!dev.default_enabled;
      }
      const be = fields.find((f) => f.key === 'backend');
      if (be && (st.fields.backend === undefined || st.fields.backend === '')) {
        const opts = this.enhanceOptions(e, be);
        const hit = opts.find((o) => o.value === dev.recommended) || opts[0];
        st.fields.backend = hit ? hit.value : 'none';
      }
      if (be) this.enhanceSyncBackendHint(e);
      // 默认值补齐后立即同步给渲染器，保证「一开播放器就是用户上次的参数」
      this.enhanceNotifyParams(e);
    },
    /* 后端不可用时把原因显示在面板底部，用户才知道该放哪个 DLL / 升哪个驱动 */
    enhanceSyncBackendHint(e) {
      const st = this.enhanceState(e.id);
      const be = ((e.panel && e.panel.fields) || []).find((f) => f.key === 'backend');
      if (!be) { st.hint = ''; return; }
      const hit = this.enhanceOptions(e, be).find((o) => String(o.value) === String(st.fields.backend));
      st.hint = (hit && hit.reason) || '';
    },
    enhanceKeyField(e, key) {
      return !!((e && e.panel && e.panel.fields) || []).find((f) => f && f.key === key);
    },
    enhanceVal(e, key) {
      if (!e || !e.id || !key) return undefined;
      if (key === 'gpu') return this.enhanceGpuText(e);
      return this.enhanceState(e.id).fields[key];
    },
    enhanceGpuText(e) {
      const st = this.enhanceState(e.id);
      const dev = st.device || {};
      const g = dev.gpu || {};
      if (!g.name) {
        if (dev.probe === 'placeholder') return '待探测（P1 接入真实显卡信息）';
        return '未检测到可用显卡';
      }
      let s = g.name;
      if (g.driver) s += ' · 驱动 ' + g.driver;
      if (g.cc) s += ' · CC ' + g.cc;
      return s;
    },
    enhanceBackendLabel(b) {
      const map = {
        ngx_official: 'NVIDIA 官方 DLSS NR',
        ngx_community: 'NVIDIA 社区 DLSS NR',
        fsr: 'AMD FSR 超分',
        xess: 'Intel XeSS 超分',
        webgpu: '兼容模式（WebGPU）',
        none: '无',
      };
      return map[(b && b.id) || ''] || (b && (b.name || b.id)) || '未知';
    },
    enhanceOptions(e, f) {
      if (f && f.options_key === 'backends') {
        // 不过滤不可用项：让用户能在下拉里看到「为什么这项不可用」（选中后底部显示原因）
        const list = ((this.enhanceState(e.id).device || {}).backends || []).filter(Boolean);
        if (!list.length) return [{ value: 'none', label: '无（未探测到渲染后端）', reason: '' }];
        return list.map((b) => ({
          value: b.id,
          label: this.enhanceBackendLabel(b) + (b.available === false ? '（不可用）' : ''),
          reason: b.reason || '',
        }));
      }
      return (f && f.options) || [];
    },
    enhanceValText(e, f) {
      if (!f) return '';
      if (f.type === 'readonly' && f.key === 'gpu') return this.enhanceGpuText(e);
      const v = this.enhanceVal(e, f.key);
      if (v === undefined || v === null || v === '') return '—';
      if (f.type === 'slider') {
        const n = Number(v);
        if (!isFinite(n)) return String(v);
        const txt = Math.abs(n - Math.round(n)) < 1e-6 ? String(Math.round(n)) : n.toFixed(2);
        return txt + (f.unit || '');
      }
      if (f.type === 'select') {
        const hit = this.enhanceOptions(e, f).find((o) => String(o.value) === String(v));
        return hit ? hit.label : String(v);
      }
      return String(v);
    },
    enhanceSet(e, f, raw) {
      if (!e || !f) return;
      const st = this.enhanceState(e.id);
      let v = raw;
      if (f.type === 'switch' || f.type === 'checkbox') {
        v = !!raw;
      } else if (f.type === 'slider') {
        v = Number(raw);
        if (!isFinite(v)) return;
      } else if (f.type === 'select') {
        const opts = this.enhanceOptions(e, f);
        const hit = opts.find((o) => String(o.value) === String(raw));
        v = hit ? hit.value : raw;
      } else if (f.type === 'text') {
        v = String(raw);
      }
      st.fields[f.key] = v;
      if (f.key === 'backend') this.enhanceSyncBackendHint(e);
      this.enhanceChanged(e, f, v);
    },
    /* 参数变更钩子：更新内存状态 + 节流落盘（插件私有配置）；
       真正的渲染生效（P2 的桥接进程）通过同名配置在启动时读取。 */
    enhanceChanged(e, f, v) {
      if (window.console && console.debug) {
        console.debug('[插件增强] ' + e.id + ' · ' + f.key + ' = ' + v);
      }
      this.enhancePersist(e);
      // 关键：参数必须立刻推给插件实现（渲染器），否则「调参没反应」
      this.enhanceNotifyParams(e);
    },
    /* ---------- 渲染器桥接（v1.43.1）----------
       插件 ui.js 通过 window.GSCDPluginUI 注册自身实现；宿主只负责「查表 + 调用」。
       任何插件缺失 / 抛错都被兜住，绝不牵连播放器本体。 */
    enhancePluginImpl(id) {
      const hub = window.GSCDPluginUI;
      return (hub && typeof hub.get === 'function') ? hub.get(id) : null;
    },
    enhanceNotifyParams(e) {
      if (!e || !e.id) return;
      const impl = this.enhancePluginImpl(e.id);
      if (!impl || typeof impl.onParamsChange !== 'function') return;
      try {
        impl.onParamsChange({ app: this, spec: e, state: this.enhanceState(e.id) });
      } catch (err) {
        console.warn('[插件] onParamsChange 异常：' + e.id, err);
      }
    },
    /* 播放器已挂上 src：把 video + 画面容器交给插件，渲染器在此初始化/复用 */
    enhanceNotifyPlayerReady() {
      const video = this.$refs.playerVideo;
      const stage = (this.$el && this.$el.querySelector) ? this.$el.querySelector('.player-stage') : null;
      if (!video || !stage) return;
      (this.pluginEnhancements || []).forEach((e) => {
        const impl = this.enhancePluginImpl(e.id);
        if (!impl || typeof impl.onPlayerReady !== 'function') return;
        try {
          impl.onPlayerReady({ app: this, spec: e, state: this.enhanceState(e.id), video, stage });
        } catch (err) {
          console.warn('[插件] onPlayerReady 异常：' + e.id, err);
        }
      });
    },
    /* 停止播放 / 关闭播放器：释放 GPU 资源，避免画布与渲染循环泄漏 */
    enhanceNotifyPlayerClose() {
      (this.pluginEnhancements || []).forEach((e) => {
        const impl = this.enhancePluginImpl(e.id);
        if (!impl || typeof impl.onPlayerClose !== 'function') return;
        try {
          impl.onPlayerClose({ app: this, spec: e, state: this.enhanceState(e.id) });
        } catch (err) {
          console.warn('[插件] onPlayerClose 异常：' + e.id, err);
        }
      });
    },
    /* 悬浮面板独立显隐（v1.43.1 起与右侧属性面板彻底解耦）：
       关掉面板再点插件按钮即可重新打开，拖拽位置保留。 */
    enhancePanelVisible(e) {
      return !!this.enhanceState(e.id).open;
    },
    enhanceTogglePanel(e) {
      const st = this.enhanceState(e.id);
      st.open = !st.open;
      if (!st.open) { this.enhanceCancelHotkey(e); return; }
      if (!st.device && !st.loading) this.enhanceLoadDevice(e);
    },
    enhanceClosePanel(e) {
      const st = this.enhanceState(e.id);
      st.open = false;
      this.enhanceCancelHotkey(e);   // 关闭面板时结束快捷键录制
    },
    /* ---------- 悬浮面板：位置与拖拽 ---------- */
    enhancePanelStyle(e) {
      const st = this.enhanceState(e.id);
      const p = st.panel || {};
      return {
        left: (p.left != null ? p.left : 16) + 'px',
        top: (p.top != null ? p.top : 16) + 'px',
      };
    },
    /* 按住表头拖动：限制在播放画面范围内，松手后持久化到插件配置 */
    enhanceDragStart(ev, e) {
      if (ev.button !== 0) return;
      const stage = this.$el && this.$el.querySelector ? this.$el.querySelector('.player-stage') : null;
      if (!stage) return;
      const box = stage.getBoundingClientRect();
      const panelEl = ev.currentTarget && ev.currentTarget.parentElement;
      if (!panelEl) return;
      const pb = panelEl.getBoundingClientRect();
      const offX = ev.clientX - pb.left;
      const offY = ev.clientY - pb.top;
      const st = this.enhanceState(e.id);
      const clamp = (v, max) => Math.max(0, Math.min(v, Math.max(0, max)));
      const move = (ev2) => {
        const left = clamp(ev2.clientX - box.left - offX, box.width - pb.width);
        const top = clamp(ev2.clientY - box.top - offY, box.height - pb.height);
        st.panel = { left: Math.round(left), top: Math.round(top) };
      };
      const up = () => {
        window.removeEventListener('pointermove', move);
        window.removeEventListener('pointerup', up);
        this.enhanceCancelHotkey(e);
        this.enhancePersist(e);
      };
      window.addEventListener('pointermove', move);
      window.addEventListener('pointerup', up);
      ev.preventDefault();
    },
    /* ---------- 面板字段分组：顶部固定区 / 叠层区 / 滚动区 ---------- */
    enhanceTopFields(e) {
      return ((e && e.panel && e.panel.fields) || []).filter((f) => f && f.group === 'top');
    },
    enhanceLayerField(e) {
      return ((e && e.panel && e.panel.fields) || []).find((f) => f && f.group === 'layers') || null;
    },
    enhanceBodyFields(e) {
      return ((e && e.panel && e.panel.fields) || [])
        .filter((f) => f && f.group !== 'top' && f.group !== 'layers');
    },
    /* ---------- 叠层（1–5 层，每层独立强度） ---------- */
    enhanceLayerCount(e) {
      const n = Number(this.enhanceVal(e, 'layers'));
      if (!isFinite(n)) return 1;
      return Math.max(1, Math.min(5, Math.round(n)));
    },
    /* 默认逐层递减（0.9 / 0.75 / 0.6 …），保证叠加后不会瞬间过曝 */
    enhanceLayerVal(e, n) {
      const st = this.enhanceState(e.id);
      const key = 'layer' + n + '_intensity';
      if (st.fields[key] !== undefined && st.fields[key] !== null && st.fields[key] !== '') {
        return Number(st.fields[key]);
      }
      return Math.max(0.15, Math.round((1 - (n - 1) * 0.18) * 100) / 100);
    },
    enhanceSetLayer(e, n, raw) {
      const v = Number(raw);
      if (!isFinite(v)) return;
      const st = this.enhanceState(e.id);
      st.fields['layer' + n + '_intensity'] = Math.round(v * 100) / 100;
      this.enhanceChanged(e, { key: 'layer' + n + '_intensity' }, v);
    },
    enhanceAction(e, action, field) {
      if (!e || !e.id) return;
      const act = String(action || '');
      if (!act) return;
      const st = this.enhanceState(e.id);
      const ctx = {
        action: act, app: this, spec: e, state: st, field: field || null,
        toast: (msg, type) => this.enhanceToast(msg, type),
      };
      // 1) 插件自己的处理器优先（可完全接管某个 action）
      const impl = (window.GSCDPluginUI && typeof window.GSCDPluginUI.get === 'function')
        ? window.GSCDPluginUI.get(e.id) : null;
      if (impl && typeof impl.onAction === 'function') {
        try {
          if (impl.onAction(ctx) === true) return;
        } catch (err) {
          console.warn('[插件] onAction 异常：' + e.id, err);
        }
      }
      // 2) 宿主内置通用动作
      if (act.indexOf('toggle-field:') === 0) {
        const key = act.slice('toggle-field:'.length);
        const f = ((e.panel && e.panel.fields) || []).find((x) => x && x.key === key);
        if (!f) return;
        this.enhanceSet(e, f, !this.enhanceVal(e, key));
        return;
      }
      if (act === 'toggle-panel') { this.enhanceTogglePanel(e); return; }
      if (act === 'refresh-progress') { this.refreshPlayProgress(); return; }
      this.enhanceToast('该动作尚未实现：' + act, 'warning');
    },
    /* ===== 插件「控制条动作」通用运行时（v1.63.0）=====
       宿主只按 plugin.json 声明渲染按钮 / 向上菜单，并把当前视频上下文交给插件。
       投屏等业务动作完全由插件 ui.js 实现，宿主不认识任何具体设备或协议。 */
    pluginControlToggle(e, ca) {
      const key = e.id + ':' + ca.id;
      this.dlgPlayer.controlMenu = (this.dlgPlayer.controlMenu === key) ? '' : key;
    },
    /* 悬浮显示插件控制条动作菜单：鼠标移入按钮即打开，移出延时关闭。
       延时是为了跨过按钮与向上菜单之间的 8px 间隙——鼠标从按钮移到菜单途中
       会短暂离开按钮，若不延时菜单会在半途消失；移入菜单时再取消关闭。 */
    pluginControlMenuEnter(e, ca) {
      const d = this.dlgPlayer;
      if (d._menuHoverTimer) { clearTimeout(d._menuHoverTimer); d._menuHoverTimer = null; }
      d.controlMenu = e.id + ':' + ca.id;
    },
    pluginControlMenuLeave(e, ca) {
      const d = this.dlgPlayer;
      const key = e.id + ':' + ca.id;
      if (d._menuHoverTimer) clearTimeout(d._menuHoverTimer);
      d._menuHoverTimer = setTimeout(() => {
        if (d.controlMenu === key) d.controlMenu = '';
        d._menuHoverTimer = null;
      }, 220);
    },
    pluginControlRun(e, ca, m) {
      this.dlgPlayer.controlMenu = '';
      const d = this.dlgPlayer;
      const rec = d.current || null;
      const ctx = {
        action: String(m.action || m.id), app: this, spec: e, item: m,
        state: this.enhanceState(e.id),
        // 当前视频上下文（投屏只需要这几项；不传密钥、Cookie 等任何用户数据）
        player: {
          current: rec,
          title: rec ? (rec.title || rec.file || '') : '',
          name: rec ? (rec.file || '') : '',
          srcUrl: rec ? this.playerSrcUrl(rec) : '',
          cloud: d.cloud || '',
          source: d.source || 'local',
          dir: rec ? (rec.dir_id || '') : '',
          id: rec ? (rec.id || '') : '',
        },
        toast: (msg, type) => this.enhanceToast(msg, type),
      };
      const impl = this.enhancePluginImpl(e.id);
      if (impl && typeof impl.onAction === 'function') {
        try {
          if (impl.onAction(ctx) === true) return;
        } catch (err) {
          console.warn('[插件] 控制条动作异常：' + e.id, err);
        }
      }
      this.enhanceToast('该插件动作尚未实现：' + ctx.action, 'warning');
    },
    enhanceToast(msg, type) {
      const fn = type === 'warning' ? 'warning'
        : (type === 'error' ? 'error' : (type === 'success' ? 'success' : 'info'));
      try { ElMessage[fn](msg); } catch (e) { console.log('[插件]', msg); }
    },
    /* 当前生效的快捷键：面板声明了 hotkey 字段时以字段值为准（用户可改、已持久化），
       否则退回 plugin.json 里声明的第一个热键。保证「面板显示 = 实际生效 = 已保存」三者一致。 */
    enhanceHotkeyOf(e) {
      if (!e) return '';
      const st = this.enhanceState(e.id);
      const hk = (e.hotkeys && e.hotkeys[0]) || null;
      if (this.enhanceKeyField(e, 'hotkey')) {
        return String(st.fields.hotkey || (hk && hk.code) || '');
      }
      return hk ? String(hk.code || '') : '';
    },
    /* 快捷键录制：点击「快捷键」按钮后进入监听，按下任意键即绑定（Esc 取消）。
       用捕获阶段监听并 stopPropagation，避免同时触发播放器自身的按键处理。 */
    enhanceStartHotkey(e, f) {
      const st = this.enhanceState(e.id);
      st._hkListening = f.key;
      st._hkField = f;
      this.enhanceBindHotkeyCapture(true);
    },
    enhanceCancelHotkey(e) {
      if (e && e.id) {
        const st = this.enhanceState(e.id);
        st._hkListening = '';
        st._hkField = null;
      }
      this.enhanceBindHotkeyCapture(false);
    },
    enhanceBindHotkeyCapture(on) {
      if (on) {
        if (this._hkCapture) return;
        this._hkCapture = (ev) => {
          ev.preventDefault();
          ev.stopPropagation();
          const target = (this.pluginEnhancements || [])
            .find((x) => this.enhanceState(x.id)._hkListening);
          if (!target) { this.enhanceBindHotkeyCapture(false); return; }
          const st = this.enhanceState(target.id);
          const f = st._hkField;
          if (ev.key === 'Escape') { this.enhanceCancelHotkey(target); return; }
          const code = ev.code || ev.key;
          if (!code || code === 'Unidentified') return;
          this.enhanceSet(target, f, code);
          this.enhanceCancelHotkey(target);
          this.enhanceToast('快捷键已改为 ' + code + '（已保存）', 'success');
        };
        window.addEventListener('keydown', this._hkCapture, true);
      } else if (this._hkCapture) {
        window.removeEventListener('keydown', this._hkCapture, true);
        this._hkCapture = null;
      }
    },
    enhanceStateText(e) {
      if (!this.enhanceKeyField(e, 'enabled')) return '';
      return this.enhanceVal(e, 'enabled') ? '已开启' : '已关闭';
    },
    /* 刷新播放进度（v1.43.0）：重新读取后端最新 player.last（可能是原生播放器
       刚写入的），必要时切换来源 / 目录，再定位到对应视频与进度位置。
       复用播放器原有的「pendingKey + _pendingTime」恢复链路，避免另写一套 seek 逻辑。 */
    async refreshPlayProgress() {
      const d = this.dlgPlayer;
      if (!d.visible) { this.enhanceToast('请先打开播放器', 'warning'); return; }
      if (!this.selectedName || !d.cloud) return;
      if (d.dirLoading || d.listLoading) { this.enhanceToast('正在读取目录，请稍后再试', 'warning'); return; }
      try {
        // 必须重新拉一次 settings：另一个播放器可能刚写了进度，前端缓存是旧的
        await this.loadDownloader(d.cloud);
        const st = (this.dl.settings[d.cloud] || {}).player || null;
        const last = (st && st.last && st.last.key) ? st.last : null;
        if (!last) { this.enhanceToast('该网盘还没有播放记录', 'warning'); return; }

        const t = Math.max(0, Number(last.cur_time) || 0);
        const needSource = !!last.source && last.source !== d.source;
        const needDir = (last.dir || '') !== (d.sourceDir || '');
        const sameVideo = !!(d.current && d.current._key === last.key && this.$refs.playerVideo);

        // 同一个视频正开着：只把播放位置拉过去，不重新加载（避免中断已缓冲的流）
        if (sameVideo && !needSource && !needDir) {
          const v = this.$refs.playerVideo;
          try {
            const dur = isFinite(v.duration) ? v.duration : 0;
            v.currentTime = dur > 0.5 ? Math.min(t, dur - 0.3) : t;
          } catch (e) { /* 元数据未就绪时忽略 */ }
          d.curTime = t;
          this.enhanceToast('已刷新到最近进度 ' + this.fmtDur(t), 'success');
          return;
        }

        if (needSource) {
          d.source = last.source;
          d.sourceDir = last.dir || '';
          d.sourceDirLabel = '';
          d.dirBySource[d.source] = d.sourceDir;
        } else if (needDir) {
          d.sourceDir = last.dir || '';
          d.sourceDirLabel = '';
          d.dirBySource[d.source] = d.sourceDir;
        }

        // 交给原有恢复链路：playerLoadList 命中 pendingKey 后自动播放，并由
        // playerOnMeta 用 _pendingTime 定位进度
        d.pendingKey = last.key;
        d._pendingTime = t;
        await this.playerLoadSource();

        if (d.current && d.current._key === last.key) {
          this.enhanceToast('已刷新到最近进度 ' + this.fmtDur(t), 'success');
        } else {
          this.enhanceToast('播放记录里的视频不在该目录（可能已移动或删除）', 'warning');
        }
      } catch (e) {
        this.enhanceToast('刷新播放进度失败：' + ((e && e.message) ? e.message : e), 'error');
      }
    },
    /* ==================================================================
       前端运行时错误诊断（v1.43.0）
       目标：意外报错必须「看得见、复制得出、事后查得到」
       - 捕获：window error（含资源加载失败）/ unhandledrejection / Vue errorHandler
       - 展示：弹窗列出错误与堆栈，一键复制全部
       - 留存：同时上报后端追加到 save_proj/data/logs/client-errors.log
       ================================================================== */
    installErrorCapture() {
      if (this._errBound) return;
      this._errBound = true;
      const onError = (ev) => {
        // 资源加载失败（link / script / img）没有 message，只有 target
        const target = ev && ev.target;
        if (target && target !== window && target.tagName && target.tagName !== 'DIV') {
          const url = target.src || target.href || '';
          if (ev.type === 'error' && url) {
            this.reportClientError('资源加载失败：' + target.tagName + ' ' + url, '', 'resource');
            return;
          }
        }
        const msg = (ev && ev.message) || '未知脚本错误';
        this.reportClientError(msg, (ev && ev.error && ev.error.stack) || '', 'window', {
          file: (ev && ev.filename) || '',
          line: (ev && ev.lineno) || 0,
          col: (ev && ev.colno) || 0,
        });
      };
      window.addEventListener('error', onError, true);
      window.addEventListener('unhandledrejection', (ev) => {
        const r = ev && ev.reason;
        const msg = (r && (r.message || (typeof r === 'string' ? r : ''))) || '未处理的 Promise 拒绝';
        this.reportClientError(msg, (r && r.stack) || '', 'promise');
      });
      this._errHandler = onError;
    },
    /* 明显无害的噪声：跨域脚本、浏览器扩展、ResizeObserver 提示等一律不上报 */
    isNoiseError(msg) {
      const m = String(msg || '');
      if (!m) return true;
      if (m === 'Script error.' || m === 'Script error') return true;
      if (m.indexOf('ResizeObserver loop') === 0) return true;
      if (m.indexOf('chrome-extension://') >= 0 || m.indexOf('moz-extension://') >= 0) return true;
      if (m.indexOf('Non-Error promise rejection captured') === 0) return true;
      return false;
    },
    reportClientError(message, stack, source, extra) {
      const msg = String(message || '').slice(0, 2000);
      if (this.isNoiseError(msg)) return;
      const src = String(source || 'unknown').slice(0, 60);
      const key = src + '|' + msg;
      const now = Date.now();
      this._errSeen = this._errSeen || {};
      // 同一错误 15 秒内只记一次，避免报错风暴把弹窗刷爆
      if (this._errSeen[key] && now - this._errSeen[key] < 15000) return;
      this._errSeen[key] = now;

      const item = {
        ts: new Date().toLocaleString('zh-CN', { hour12: false }),
        level: 'error',
        source: src,
        message: msg,
        stack: String(stack || '').slice(0, 6000),
        url: (extra && extra.file) || location.pathname,
        line: (extra && extra.line) || 0,
        col: (extra && extra.col) || 0,
        count: 1,
      };
      const arr = this.dlgError.items;
      const same = arr.find((x) => x.source === item.source && x.message === item.message);
      if (same) {
        same.count += 1;
        same.ts = item.ts;
      } else {
        arr.unshift(item);
        if (arr.length > 30) arr.pop();
      }
      this.dlgError.visible = true;
      this.queueClientLog();
    },
    /* 上报节流：5 秒内的多条错误合并成一次请求 */
    queueClientLog() {
      if (this._logTimer) return;
      this._logTimer = setTimeout(() => {
        this._logTimer = null;
        const items = this.dlgError.items.slice(0, 20);
        if (!items.length) return;
        this.dlgError.submitting = true;
        api('POST', '/api/app/client-log', {
          items: items.map((x) => ({
            ts: x.ts, level: x.level, source: x.source,
            message: x.count > 1 ? x.message + '（重复 ' + x.count + ' 次）' : x.message,
            stack: x.stack, url: x.url, line: x.line,
          })),
        }).catch(() => { /* 日志上报失败不影响使用 */ })
          .finally(() => { this.dlgError.submitting = false; });
      }, 5000);
    },
    /* 拼装可读报告：环境信息 + 每条错误的来源 / 位置 / 堆栈 */
    errorReportText() {
      const head = [
        '【DLVPlayer 前端错误报告】',
        '时间：' + new Date().toLocaleString('zh-CN', { hour12: false }),
        '版本：v' + (this.appVersion || '未知'),
        '页面：' + location.pathname,
        'UA：' + (navigator.userAgent || ''),
        '错误数：' + this.dlgError.items.length,
        '----------------------------------------',
      ];
      const body = [];
      this.dlgError.items.forEach((it, i) => {
        body.push('[' + (i + 1) + '] ' + it.ts + ' · ' + it.source + (it.count > 1 ? ' · 重复 ' + it.count + ' 次' : ''));
        body.push('消息：' + it.message);
        if (it.url) body.push('位置：' + it.url + (it.line ? ':' + it.line + (it.col ? ':' + it.col : '') : ''));
        if (it.stack) body.push('堆栈：\n' + it.stack);
        body.push('');
      });
      return head.concat(body).join('\n');
    },
    async copyErrorText() {
      const text = this.errorReportText();
      try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          await navigator.clipboard.writeText(text);
        } else {
          const ta = document.createElement('textarea');
          ta.value = text;
          ta.style.position = 'fixed';
          ta.style.opacity = '0';
          document.body.appendChild(ta);
          ta.select();
          document.execCommand('copy');
          document.body.removeChild(ta);
        }
        this.dlgError.copied = true;
        setTimeout(() => { this.dlgError.copied = false; }, 2000);
        ElMessage.success('错误信息已复制，可直接粘贴反馈');
      } catch (err) {
        ElMessage.error('复制失败，请手动选中文本复制');
      }
    },
    /* v1.36.0：Cookie 管理「网盘地址」旁的灰色信息图标 → 弹出凭证获取说明（点击，非悬浮） */
    openCloudHelp(cloud) { this.dlgCloudHelp.cloud = cloud; this.dlgCloudHelp.visible = true; },
    cloudHelpTitle() {
      return (this.cloudNames[this.dlgCloudHelp.cloud] || '网盘') + ' · 凭证获取说明';
    },
    /* v1.59.0 教学视频：百度/夸克共用 Cookie 教程，迅雷用 Authorization 教程 */
    cloudTutorialUrl(cloud) {
      return cloud === 'xunlei' ? this.authorizationTutorialUrl : this.cookieTutorialUrl;
    },
    cloudTutorialKey(cloud) {
      return cloud === 'xunlei' ? 'authorization_tutorial' : 'cookie_tutorial';
    },
    cloudWebKey(cloud) {
      return cloud === 'baidu' ? 'baidu_web' : (cloud === 'quark' ? 'quark_web' : 'xunlei_web');
    },
    /* v1.59.2：支持开发者对话框的教学视频入口。链接文字由模板写死，
       URL 只作为参数传给后端白名单，界面与状态栏都不会暴露具体地址。 */
    openToolTutorial() {
      return this.openExternalLink('tool_tutorial', this.toolTutorialUrl);
    },
    /* 外链统一走本地后端 webbrowser.open（系统默认浏览器）；失败时退回新页签 */
    async openExternalLink(key, fallbackUrl) {
      try {
        const r = await api('POST', '/api/app/open-external', { key });
        if (r && r.ok) return;
      } catch (e) { /* 后端不可用时退回浏览器新页签 */ }
      if (fallbackUrl) window.open(fallbackUrl, '_blank', 'noopener,noreferrer');
      else ElMessage.error('打开默认浏览器失败，请手动复制地址');
    },
    cloudQuotaPercent() {
      const q = this.cloudQuota || {};
      if (!q.total) return 0;
      return Math.min(100, Math.max(0, Math.round((q.used / q.total) * 100)));
    },
    openDonate() {
      this.donateQrFailed = false;
      this.donateQrUrl = '/api/donate/qr?t=' + Date.now();
      this.dlgDonate.mode = 'normal';       // 常规查看：免责声明下方展示「用户已同意」
      this.dlgDonate.visible = true;
    },
    onDonateClosed() {
      api('POST', '/api/app/first-run').catch(() => {});
    },
    /* v1.36.0 免责声明首次同意：必须点「同意并使用」才能使用工具 */
    async consentAgree() {
      try {
        await api('POST', '/api/app/disclaimer/agree');
        this.disclaimer.agreed = true;
        this.disclaimer.rejected = false;
        this.dlgDisclaimerBlock.visible = false;
        this.dlgDonate.visible = false;
        ElMessage.success('已确认免责声明，开始使用吧');
      } catch (e) { ElMessage.error(e.message); }
    },
    async consentReject() {
      try { await api('POST', '/api/app/disclaimer/reject'); } catch (e) { /* 请求失败也要锁定界面 */ }
      this.disclaimer.agreed = false;
      this.disclaimer.rejected = true;
      this.dlgDonate.visible = false;
      this.dlgDisclaimerBlock.visible = true;   // 全屏提示：必须同意才能使用
    },
    consentReopen() {
      this.dlgDisclaimerBlock.visible = false;
      this.donateQrUrl = '/api/donate/qr?t=' + Date.now();
      this.dlgDonate.mode = 'consent';
      this.dlgDonate.visible = true;
    },
    fmtInterval(v) {
      // 统一显示为 时:分:秒；兼容存量两段格式（05:00 -> 00:05:00）
      const s = (v || '').trim();
      if (/^\d{1,3}:\d{2}:\d{2}$/.test(s)) return s;
      if (/^\d{1,2}:\d{2}$/.test(s)) return '00:' + s.padStart(5, '0');
      return s || '—';
    },
    async saveInterval(cloud) {
      const rollback = () => {
        this.intervalDraft[cloud] = this.fmtInterval((this.projectDetail.clouds[cloud] || {}).interval);
      };
      const raw = (this.intervalDraft[cloud] || '').trim();
      // 兼容直接输入 分:秒，自动补齐时位
      const v = /^\d{1,2}:\d{2}$/.test(raw) ? '00:' + raw.padStart(5, '0') : raw;
      if (!/^\d{1,3}:\d{2}:\d{2}$/.test(v)) {
        ElMessage.warning('间隔格式应为 时:分:秒，如 00:05:00；10 秒即 00:00:10');
        rollback();
        return;
      }
      const [hh, mm, ss] = v.split(':').map(Number);
      const sec = hh * 3600 + mm * 60 + ss;
      if (mm > 59 || ss > 59 || sec > 86400) {
        ElMessage.warning('分/秒不能超过 59，间隔最大 24:00:00');
        rollback();
        return;
      }
      if (sec < 10) {
        ElMessage.warning('间隔至少 10 秒（00:00:10）');
        rollback();
        return;
      }
      await this.saveCloudCfg(cloud, { interval: v });
      this.intervalDraft[cloud] = v;
      ElMessage.success('定时间隔已保存：' + v);
    },

    /* ---------- 调度任务 ---------- */
    schedState(cloud) {
      const key = this.selectedName + '::' + cloud;
      return this.schedStates[key] || (this.cfg && this.cfg.run_state) || 'stopped';
    },
    async startSchedule(cloud) {
      if (this.schedBusy[cloud]) return;  // 请求进行中防连点
      this.schedBusy[cloud] = true;
      try {
        // 界面已移除「定时备份启用」开关：启动任务即视为启用，兼容旧数据里 enabled=false 的配置。
        if (!this.projectDetail.clouds[cloud].enabled) {
          await this.saveCloudCfg(cloud, { enabled: true });
          this.projectDetail.clouds[cloud].enabled = true;
        }
        const r = await api('POST', `/api/projects/${encodeURIComponent(this.selectedName)}/schedule/${cloud}/start`);
        if (r.already_running) ElMessage.info(r.message);  // 其他页面已启动：后端幂等，未重复创建
        else ElMessage.success(r.message || '调度任务已启动（关闭网页不影响运行）');
      } catch (e) { ElMessage.error(e.message); }
      finally {
        this.schedBusy[cloud] = false;
        this.poll();  // 立即以后端权威状态刷新按钮
      }
    },
    async stopSchedule(cloud) {
      if (this.schedBusy[cloud]) return;
      this.schedBusy[cloud] = true;
      try {
        const r = await api('POST', `/api/projects/${encodeURIComponent(this.selectedName)}/schedule/${cloud}/stop`);
        if (r.already_stopped) ElMessage.info(r.message);  // 本就未运行（可能已在其他页面停止）：无需重复停止
        else ElMessage.success(r.message || '调度任务已停止');
      } catch (e) { ElMessage.error(e.message); }
      finally {
        this.schedBusy[cloud] = false;
        this.poll();
      }
    },
    async onEnabledChange(cloud, v) {
      await this.saveCloudCfg(cloud, { enabled: v });
      if (!v) ElMessage.info('定时备份已关闭，运行中的任务已停止');
    },
    /* v1.39.0：备份设置「跳过已有同名文件」（默认关闭，项目 × 网盘独立持久化） */
    async onSkipExistingChange(cloud, v) {
      await this.saveCloudCfg(cloud, { skip_existing: !!v });
      if (v) {
        ElMessage.info('已开启「跳过已有同名文件」：备份时不清空网盘目标目录，同名文件直接跳过；云端已有文件不会被更新');
      } else {
        ElMessage.info('已关闭「跳过已有同名文件」：恢复覆盖上传（先清空网盘目标目录再全量上传）');
      }
    },

    /* ---------- 立即备份 ---------- */
    jobFor(cloud) {
      return this.jobs[this.selectedName + '::' + cloud] || null;
    },
    async backupNow(cloud) {
      const tip = `即将以【覆盖模式】同步到${this.cloudNames[cloud]}：本地同步目录下的所有文件和子文件夹会直接上传到网盘备份目录（不再多一层同名文件夹），目标目录内原有内容会先清空再上传。\n开始前会先刷新本地文件状态，再校验云端与本地一致性：完全一致时自动跳过备份。确认开始同步？`;
      try {
        await ElMessageBox.confirm(tip, '立即备份', { confirmButtonText: '开始备份', cancelButtonText: '取消', type: 'warning' });
      } catch (_) { return; }
      try {
        await api('POST', `/api/projects/${encodeURIComponent(this.selectedName)}/backup`, { cloud });
        ElMessage.info('备份任务已提交');
        this.poll();
      } catch (e) { ElMessage.error(e.message); }
    },
    /* 取消运行中的任务（文件粒度：当前文件完成后中断，已完成部分保留，重跑自动补齐）
       v1.54.0：请求成功后立即从本地 jobs 移除，进度条当场消失；后端也不再下发
       已请求取消的任务，刷新页面 / 切回网盘页签后不会再出现残留进度条。 */
    async cancelJob(jobId) {
      try {
        await ElMessageBox.confirm(
          '取消后本次任务将在当前文件完成后中断，已上传/已下载的部分保留；重新执行时会自动补齐并覆盖为完整版本。确认取消？',
          '取消任务',
          { confirmButtonText: '确认取消', cancelButtonText: '继续任务', type: 'warning' }
        );
      } catch (_) { return; }
      try {
        await api('POST', '/api/backup/cancel', { job_id: jobId });
        const jobs = { ...this.jobs };
        Object.keys(jobs).forEach((key) => {
          if (jobs[key] && jobs[key].job_id === jobId) delete jobs[key];
        });
        this.jobs = jobs;   // 立即隐藏进度条，不等下一次轮询
        ElMessage.info('已取消，进度条已隐藏；后台将在当前文件完成后结束任务');
        this.poll();
      } catch (e) { ElMessage.error(e.message); }
    },

    /* ---------- 文件状态监控（本地变化检测 → 一致性标记刷新） ---------- */
    async openSyncDir() {
      if (!this.selectedName || !this.projectDetail.sync_path) return;
      try {
        await api('POST', `/api/projects/${encodeURIComponent(this.selectedName)}/open-dir`);
        ElMessage.success('已在' + this.explorerName + '中打开同步目录');
      } catch (e) { ElMessage.error(e.message); }
    },

    async refreshFileStates() {
      if (!this.selectedName) return;
      this.scanning = true;
      try {
        const r = await api('POST', `/api/projects/${encodeURIComponent(this.selectedName)}/file-states/refresh`);
        // 结果以右上角通知展示（不自动关闭，由用户手动关闭），不再弹对话框
        if (r.baseline) {
          ElNotification({
            title: '基线已建立', type: 'info', duration: 0,
            message: `已记录当前 ${r.total} 个文件的状态。今后文件有变化时，刷新状态即可检出并自动刷新一致性标记。`,
          });
        } else if (r.stamp_refreshed) {
          this.consistency = { baidu: null, quark: null, xunlei: null }; // 一致性状态已失效，待重新校验
          const listV = (items, label) => h('div', { style: 'margin-top:8px;' }, [
            h('div', { style: 'font-weight:700;margin-bottom:4px;' }, `${label}（${items.length}）`),
            ...items.slice(0, 8).map((n) => h('div', { style: 'font-size:12px;line-height:1.7;word-break:break-all;' }, n)),
            items.length > 8 ? h('div', { style: 'font-size:12px;color:#909399;margin-top:2px;' }, `…等共 ${items.length} 项`) : null,
          ]);
          ElNotification({
            title: '检测到本地文件变化，一致性标记已刷新', type: 'warning', duration: 0, width: 460,
            message: h('div', {}, [
              h('div', {}, '云端数据已落后于本地：请到备份目录点击「同步文件」选择 本地覆盖网盘，或直接立即备份。'),
              (r.changed || []).length ? listV(r.changed, '变化 / 新增文件') : null,
              (r.removed || []).length ? listV(r.removed, '已删除文件') : null,
            ]),
          });
        } else {
          ElNotification({
            title: '无变化', type: 'success', duration: 0,
            message: `共 ${r.total} 个文件，与上次记录完全一致。`,
          });
        }
      } catch (e) {
        ElMessage.error(e.message);
      } finally {
        this.scanning = false;
      }
    },
    fileScanHint() {
      const s = (this.fileScans || {})[this.selectedName];
      if (!s) return '每次备份（手动/定时）前会自动扫描本地文件状态';
      const ls = s.last_scan;
      if (!ls) return '尚未扫描过（每次备份前会自动扫描）';
      const bits = [`上次扫描 ${ls.at.slice(-8)}`];
      if (ls.baseline) bits.push('基线已建立');
      else {
        if (ls.changed) bits.push(`变化 ${ls.changed}`);
        if (ls.removed) bits.push(`删除 ${ls.removed}`);
      }
      return bits.join(' · ');
    },

    /* ---------- 同步文件（一致性不一致时的双向同步） ---------- */
    canSyncFiles(cloud) {      const r = this.consistency[cloud];
      if (!r) return false;
      // 明确不一致，或本地无时间戳而云端有（换机/凭证丢失场景，最需要下载恢复）
      return r.consistent === false || (r.consistent === null && !!r.cloud_stamp && !r.local_stamp);
    },
    openSyncFiles(cloud) {
      this.dlgSync = { visible: true, busy: false, direction: '', cloud };
    },
    jobProgress(cloud) {
      const j = this.jobs[this.selectedName + '::' + cloud] || null;
      const percentBytes = j && j.total_bytes ? Math.min(100, Math.round((j.done_bytes / j.total_bytes) * 100)) : 0;
      return {
        job_id: j ? j.job_id : '',
        progress: j ? (j.progress || 0) : 100,
        current_file: j ? j.current_file : '',
        done_files: j ? j.done_files : 0,
        total_files: j ? j.total_files : 0,
        percent_bytes: percentBytes,
      };
    },
    async syncFromCloud(cloud) {
      try {
        await ElMessageBox.confirm(
          '即将从网盘下载全部文件覆盖到本地同步目录：本地现有内容将被网盘版本替换，本地多余的文件会被删除。确认继续？',
          '网盘覆盖本地',
          { confirmButtonText: '开始下载恢复', cancelButtonText: '取消', type: 'warning' }
        );
      } catch (_) { return; }
      try {
        await api('POST', `/api/projects/${encodeURIComponent(this.selectedName)}/restore`, { cloud });
        this.dlgSync.busy = true;
        this.dlgSync.direction = 'download';
        this.poll();
      } catch (e) { ElMessage.error(e.message); }
    },
    async syncToCloud(cloud) {
      try {
        await ElMessageBox.confirm(
          '即将以【覆盖模式】上传本地内容到网盘：本地同步目录下的所有内容直接上传到网盘备份目录（不再多一层同名文件夹），目标目录内原有内容会先清空再上传。\n开始前会先刷新本地文件状态，再校验云端与本地一致性：完全一致时自动跳过上传。确认继续？',
          '本地覆盖网盘',
          { confirmButtonText: '开始上传', cancelButtonText: '取消', type: 'warning' }
        );
      } catch (_) { return; }
      try {
        await api('POST', `/api/projects/${encodeURIComponent(this.selectedName)}/backup`, { cloud });
        this.dlgSync.busy = true;
        this.dlgSync.direction = 'upload';
        this.poll();
      } catch (e) { ElMessage.error(e.message); }
    },
    _syncWatchDone() {
      // 同步对话框进行中、对应页签任务已结束 → 收尾：刷新 + 重新校验一致性
      if (!this.dlgSync.busy) return;
      if (this.jobFor(this.dlgSync.cloud)) return; // 仍在运行
      this.dlgSync.busy = false;
      this.dlgSync.visible = false;
      ElMessage.success('同步已结束，正在重新校验一致性…');
      this.loadProject();
      this.checkConsistency(this.dlgSync.cloud);
    },

    /* ---------- 备份快照还原 ---------- */
    async openRestoreSnapshot(row) {
      this.dlgRestore = { visible: true, busy: false, label: row.snapshot, time: row.time, info: null };
      try {
        const j = await api('GET', `/api/projects/${encodeURIComponent(this.selectedName)}/snapshot-info?snapshot=${encodeURIComponent(row.snapshot)}`);
        // 防竞态：快速开关对话框后仅当标签仍匹配时才应用
        if (this.dlgRestore.label === row.snapshot) this.dlgRestore.info = j.exists ? j : null;
      } catch (_) { /* 信息接口失败按缺失处理 */ }
    },
    async confirmRestoreSnapshot() {
      try {
        await ElMessageBox.confirm(
          '再次确认：还原会覆盖同步目录现有文件、删除快照中不存在的文件，未备份的修改将丢失且无法找回。',
          '确认还原',
          { confirmButtonText: '仍要还原', cancelButtonText: '取消', type: 'error' }
        );
      } catch (_) { return; }
      try {
        const j = await api('POST', `/api/projects/${encodeURIComponent(this.selectedName)}/snapshot-restore`, { snapshot: this.dlgRestore.label });
        if (j && j.skipped) {
          // 本地与该次备份完全一致：无需还原（后端已先刷新本地文件状态再比对）
          this.dlgRestore.visible = false;
          ElMessage.success(j.message || '备份历史与本地完全一致，无需还原');
          this.loadProject();
          return;
        }
        this.dlgRestore.busy = true;
        this.poll();
      } catch (e) { ElMessage.error(e.message); }
    },
    _restoreWatchDone() {
      // 还原对话框进行中、快照任务已结束 → 收尾关框（结果提示由 poll 的 recent 统一处理）
      if (!this.dlgRestore.busy) return;
      if (this.jobFor('snapshot')) return; // 仍在运行
      this.dlgRestore.busy = false;
      this.dlgRestore.visible = false;
      this.loadProject();
    },
    /* 任务失败：弹出错误详情对话框，提供一键复制（便于把完整错误反馈给开发者） */
    showErrDialog(title, job) {
      const logs = (job.logs || []).join('\n');
      const text = (job.message || '未知错误') + (logs ? '\n\n---- 任务日志（最近 ' + (job.logs || []).length + ' 条）----\n' + logs : '');
      ElMessageBox.alert(
        text,
        title,
        { confirmButtonText: '复制错误信息', type: 'error', customStyle: { maxWidth: '640px' } }
      ).then(() => {
        // 手机经局域网 http://192.168.x.x 打开时属于非安全上下文，
        // navigator.clipboard 为 undefined；直接调会在 then 里抛 TypeError，
        // 既不提示也不复制。这里先判空再降级到 execCommand。
        const write = (navigator.clipboard && navigator.clipboard.writeText)
          ? navigator.clipboard.writeText(text)
          : Promise.reject(new Error('clipboard unavailable'));
        write
          .then(() => ElMessage.success('错误信息已复制，可直接粘贴反馈'))
          .catch(() => {
            try {
              const ta = document.createElement('textarea');
              ta.value = text;
              ta.style.position = 'fixed';
              ta.style.opacity = '0';
              document.body.appendChild(ta);
              ta.select();
              const ok = document.execCommand('copy');
              document.body.removeChild(ta);
              if (ok) { ElMessage.success('错误信息已复制，可直接粘贴反馈'); return; }
            } catch (_) { /* 继续走失败提示 */ }
            ElMessage.warning('复制失败：请手动选择文本复制');
          });
      }).catch(() => { /* 用户直接关闭 */ });
    },

    /* ---------- Cookie ---------- */
    hasCredential(cloud) {
      const list = (this.cookies[cloud] && this.cookies[cloud].list) || [];
      const cfg = this.projectDetail && this.projectDetail.clouds[cloud];
      if (cfg && cfg.credential_alias && list.find((c) => c.alias === cfg.credential_alias)) return true;
      return !!(this.cookies[cloud] && this.cookies[cloud].current);
    },
    effectiveCookieAlias(cloud) {
      // 实际生效的 Cookie 别名：项目级覆盖优先，其次 Cookie 管理中的默认选用
      const cfg = this.projectDetail && this.projectDetail.clouds[cloud];
      if (cfg && cfg.credential_alias) return cfg.credential_alias;
      const ck = this.cookies[cloud];
      return (ck && ck.current) || null;
    },
    async loadCookies(cloud) {
      try {
        const j = await api('GET', `/api/cloud/${cloud}/cookies`);
        this.cookies[cloud] = j;
      } catch (e) { this.cookies[cloud] = null; }
    },
    async loadAccount(cloud) {
      this.accountError[cloud] = null;
      if (!this.hasCredential(cloud)) { this.accounts[cloud] = null; return; }
      try {
        const j = await api('GET', `/api/cloud/${cloud}/account`);
        this.accounts[cloud] = j.account;
      } catch (e) {
        this.accounts[cloud] = null;
        if (e.code === 'CREDENTIAL_EXPIRED') this.accountError[cloud] = 'Cookie 已失效，请在 Cookie 管理中更新';
      }
    },
    openCookieManager(cloud) {
      this.dlgCookieMgr.cloud = cloud;
      this.dlgCookieMgr.visible = true;
      this.cmReload();
    },
    async cmReload() {
      const cloud = this.dlgCookieMgr.cloud;
      try {
        const j = await api('GET', `/api/cloud/${cloud}/cookies`);
        this.dlgCookieMgr.list = j.cookies;
        this.dlgCookieMgr.current = j.current;
        this.cookies[cloud] = j;
        this.loadAccount(cloud);
      } catch (e) { ElMessage.error(e.message); }
    },
    async cmSelect(rec) {
      try {
        await api('POST', `/api/cloud/${this.dlgCookieMgr.cloud}/cookies/${encodeURIComponent(rec.alias)}/select`);
        ElMessage.success(`已选用「${rec.alias}」`);
        this.cmReload();
        this.loadProject();
      } catch (e) { ElMessage.error(e.message); }
    },
    async cmCheck(rec) {
      this.dlgCookieMgr.checking = rec.alias;
      try {
        const j = await api('POST', `/api/cloud/${this.dlgCookieMgr.cloud}/cookies/${encodeURIComponent(rec.alias)}/check`);
        if (j.ok) {
          const a = j.account;
          ElMessage.success(`Cookie 有效${a && a.total ? `（容量 ${fmtBytes(a.used)} / ${fmtBytes(a.total)}）` : ''}`);
          // 迅雷首次检测会自动固化长期 refresh_token，刷新列表以显示「自动续期」状态
          await this.cmReload();
        } else {
          ElNotification({ title: 'Cookie 检测失败', message: j.message, type: 'error', duration: 6000 });
        }
      } catch (e) {
        ElNotification({ title: 'Cookie 检测失败', message: e.message, type: 'error', duration: 6000 });
      } finally { this.dlgCookieMgr.checking = null; }
    },
    async cmDelete(rec) {
      try {
        await ElMessageBox.confirm(`确定删除 Cookie「${rec.alias}」吗？${rec.is_current ? '该记录当前为选用状态，相关调度任务将停止。' : ''}`, '删除 Cookie', { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' });
      } catch (e) { return; }
      try {
        await api('DELETE', `/api/cloud/${this.dlgCookieMgr.cloud}/cookies/${encodeURIComponent(rec.alias)}`);
        ElMessage.success('Cookie 已删除');
        this.cmReload();
        this.loadProject();
      } catch (e) { ElMessage.error(e.message); }
    },
    cmAdd() {
      const d = this.dlgCookieEditor;
      d.cloud = this.dlgCookieMgr.cloud;
      d.editing = null;
      d.alias = '';
      d.raw = '';
      d.visible = true;
    },
    cmEdit(rec) {
      const d = this.dlgCookieEditor;
      d.cloud = this.dlgCookieMgr.cloud;
      d.editing = rec.alias;
      d.alias = rec.alias;
      d.raw = rec.raw;
      d.visible = true;
    },
    async saveCookie() {
      const d = this.dlgCookieEditor;
      const term = this.credTerm(d.cloud);
      if (!d.alias.trim()) { ElMessage.warning(`请输入${term}别名`); return; }
      if (!d.raw.trim()) { ElMessage.warning(d.cloud === 'xunlei'
        ? '请粘贴网页版 Authorization Bearer 令牌' : '请粘贴完整 Cookie 字符串'); return; }
      d.saving = true;
      try {
        if (d.editing) {
          await api('PUT', `/api/cloud/${d.cloud}/cookies/${encodeURIComponent(d.editing)}`, { alias: d.alias.trim(), raw: d.raw.trim() });
        } else {
          await api('POST', `/api/cloud/${d.cloud}/cookies`, { alias: d.alias.trim(), raw: d.raw.trim() });
        }
        ElMessage.success(`${term}已保存`);
        d.visible = false;
        this.cmReload();
        this.loadAccount(d.cloud);
      } catch (e) { ElMessage.error(e.message); } finally { d.saving = false; }
    },

    /* ---------- 平台适配（macOS） ---------- */
    applyPlatform(j) {
      if (!j || !j.ok) return;
      this.osPlatform = j.os || 'windows';
      this.osArch = j.arch || '';
      this.isMac = !!j.is_mac;
      this.rootLabel = this.isMac ? '启动磁盘' : '此电脑';
      this.explorerName = this.isMac ? '访达' : 'Windows 资源管理器';
      this.pathHint = this.isMac
        ? '输入完整路径后回车定位，如 /Users/你的名字/Games/Saves'
        : '输入完整路径后回车定位，如 D:\\Games\\Saves';
    },
    /* 路径分隔符自适应：Windows 盘符保持原 slice(0,3) 语义，macOS 走 POSIX 根 '/' */
    expPathRoot(p) {
      if (!p) return '';
      const win = /^[A-Za-z]:[\\/]/.test(p) || (!p.startsWith('/') && p.includes('\\'));
      return win ? p.slice(0, 3) : '/';
    },
    expPathSep(p) {
      if (!p) return '/';
      return (/^[A-Za-z]:[\\/]/.test(p) || (!p.startsWith('/') && p.includes('\\'))) ? '\\' : '/';
    },
    expPathParts(p) {
      const sep = this.expPathSep(p);
      const root = this.expPathRoot(p);
      const rest = p.slice(root.length).replace(/^[\\/]+/, '');
      return rest ? rest.split(/[\\/]+/).filter(Boolean) : [];
    },
    expParent(p) {
      if (!p) return null;
      const sep = this.expPathSep(p);
      const root = this.expPathRoot(p);
      if (p === root) return null;
      const trimmed = p.replace(/[\\/]+$/, '');
      const idx = Math.max(trimmed.lastIndexOf('/'), trimmed.lastIndexOf('\\'));
      if (idx < root.length) return root;
      return trimmed.slice(0, idx) || root;
    },
    /* ---------- 本地资源管理器 ---------- */
    async openExplorer() {
      const d = this.dlgExplorer;
      d.mode = 'sync';
      d.visible = true;
      d.selected = null;
      d.keyword = '';
      d.searching = false;
      d.pathEditing = false;
      d.pathInput = '';
      if (!d.drives.length) {
        try {
          const j = await api('GET', '/api/local/drives');
          d.drives = j.drives;
          d.userDirs = j.user_dirs;
        } catch (e) { ElMessage.error(e.message); }
      }
      // 打开即定位到当前项目的同步目录（随项目切换而变化）：
      // 目录项目 → 直接进入该目录；文件项目 → 进入其所在文件夹；未设置/已不存在 → 此电脑
      const sp = this.projectDetail && this.projectDetail.sync_path;
      if (sp) {
        try {
          const ex = await api('GET', '/api/local/exists?path=' + encodeURIComponent(sp));
          if (ex.exists && ex.is_dir) { await this.expList(sp); return; }
          if (ex.exists && !ex.is_dir) {
            const parent = this.expParent(sp);
            await this.expList(parent || this.expPathRoot(sp));
            return;
          }
        } catch (e) { /* 检查失败按无路径处理 */ }
      }
      this.expHome();
    },
    /* 导出第一步：选择导出模式（仅数据 / 完整版） */
    openExport() {
      this.dlgExportMode.mode = 'data';
      this.dlgExportMode.visible = true;
    },
    /* 导出第二步：复用本地资源管理器选择目标文件夹 */
    async exportModeConfirm() {
      const d = this.dlgExplorer;
      d.mode = 'export';
      d.visible = true;
      d.selected = null;
      d.keyword = '';
      d.searching = false;
      d.pathEditing = false;
      d.pathInput = '';
      if (!d.drives.length) {
        try {
          const j = await api('GET', '/api/local/drives');
          d.drives = j.drives;
          d.userDirs = j.user_dirs;
        } catch (e) { ElMessage.error(e.message); }
      }
      if (!d.path) this.expHome();
      else this.expList(d.path);
    },
    expHome() {
      const d = this.dlgExplorer;
      d.path = null;
      d.entries = [];
      d.selected = null;
      d.searching = false;
      d.pathEditing = false;
      d.pathInput = '';
    },
    async expList(path) {
      const d = this.dlgExplorer;
      d.loading = true;
      try {
        const j = await api('GET', '/api/local/list?path=' + encodeURIComponent(path));
        d.path = j.path;
        d.entries = j.entries;
        d.selected = null;
        d.searching = false;
        d.keyword = '';
        d.pathEditing = false;
        d.pathInput = '';
      } catch (e) { ElMessage.error(e.message); } finally { d.loading = false; }
    },
    expOpen(entry) {
      if (entry.is_dir) this.expList(entry.path);
      else this.dlgExplorer.selected = entry;
    },
    /* 用 Windows 资源管理器打开当前浏览的目录（导出/同步目录对话框通用） */
    async expOpenDir() {
      const d = this.dlgExplorer;
      if (!d.path) return;
      try {
        await api('POST', '/api/local/open-dir', { path: d.path });
      } catch (e) { ElMessage.error(e.message); }
    },
    expCrumbSegments() {
      const p = this.dlgExplorer.path;
      if (!p) return [];
      const sep = this.expPathSep(p);
      const root = this.expPathRoot(p);
      const segs = [{ label: root, path: root }];
      let acc = root;
      for (const part of this.expPathParts(p)) {
        acc = acc.endsWith(sep) ? acc + part : acc + sep + part;
        segs.push({ label: part, path: acc });
      }
      return segs;
    },
    expUp() {
      const d = this.dlgExplorer;
      if (!d.path) return;
      const parent = this.expParent(d.path);
      if (!parent) this.expHome();
      else this.expList(parent);
    },
    /* ---------- 路径输入定位 ---------- */
    expEditPath() {
      const d = this.dlgExplorer;
      d.pathInput = d.path || '';
      d.pathEditing = true;
      this.$nextTick(() => { const el = this.$refs.pathEditInput; if (el && el.focus) el.focus(); });
    },
    expCancelEdit() {
      this.dlgExplorer.pathEditing = false;
      this.dlgExplorer.pathInput = '';
    },
    async expGoto() {
      const d = this.dlgExplorer;
      // 容错：去掉首尾引号（Windows"复制文件地址"常带引号）与多余空白
      const raw = (d.pathInput || '').trim().replace(/^["']+|["']+$/g, '').trim();
      if (!raw) { this.expCancelEdit(); return; }
      d.loading = true;
      try {
        const j = await api('GET', '/api/local/list?path=' + encodeURIComponent(raw));
        d.path = j.path;
        d.entries = j.entries;
        d.selected = null;
        d.searching = false;
        d.keyword = '';
        d.pathEditing = false;
        d.pathInput = '';
        ElMessage.success('已定位：' + j.path);
      } catch (e) {
        const msg = String(e.message || '');
        if (msg.includes('路径不存在')) {
          ElMessageBox.alert('您输入的路径不存在，请检查是否有误。', '无法定位目录', {
            type: 'error', confirmButtonText: '知道了',
            message: `您输入的路径不存在，请检查是否有误：${raw}`,
          }).catch(() => {});
        } else if (msg.includes('不是目录')) {
          ElMessageBox.alert('您输入的路径是一个文件，不是文件夹，请输入文件夹路径。', '无法定位目录', {
            type: 'warning', confirmButtonText: '知道了',
          }).catch(() => {});
        } else {
          ElMessageBox.alert(msg || '定位失败，请检查路径是否有误。', '无法定位目录', {
            type: 'error', confirmButtonText: '知道了',
          }).catch(() => {});
        }
        // 保持编辑态并保留输入，便于直接修改
      } finally { d.loading = false; }
    },
    async expMkdir() {
      const d = this.dlgExplorer;
      if (!d.path) { ElMessage.warning('请先进入一个目录'); return; }
      try {
        const { value } = await ElMessageBox.prompt('输入新文件夹名称', '新建文件夹', { inputValue: '新建文件夹', confirmButtonText: '创建', cancelButtonText: '取消' });
        if (!value) return;
        await api('POST', '/api/local/mkdir', { parent: d.path, name: value.trim() });
        ElMessage.success('文件夹已创建');
        this.expList(d.path);
      } catch (e) { if (e !== 'cancel' && e.message) ElMessage.error(e.message); }
    },
    /* v1.36.0：在当前目录下创建与当前项目完全同名的文件夹（与备份目标对话框同名按钮一致） */
    async expMkdirProject() {
      const d = this.dlgExplorer;
      if (!d.path) { ElMessage.warning('请先进入一个目录'); return; }
      const name = this.selectedName;
      if (!name) { ElMessage.warning('请先选择项目'); return; }
      try {
        await api('POST', '/api/local/mkdir', { parent: d.path, name });
        ElMessage.success(`文件夹「${name}」已创建`);
        this.expList(d.path);
      } catch (e) {
        // 本地已存在同名文件夹：直接复用，不算失败
        if (e.message && e.message.indexOf('已存在') >= 0) {
          ElMessage.info(`文件夹「${name}」已存在，可直接选用`);
          this.expList(d.path);
        } else if (e !== 'cancel' && e.message) {
          ElMessage.error(e.message);
        }
      }
    },
    async expDelete() {
      const d = this.dlgExplorer;
      if (!d.selected) { ElMessage.warning('请先选中文件或文件夹'); return; }
      try {
        await ElMessageBox.confirm(`确定删除「${d.selected.name}」吗？此操作不可恢复。`, '删除', { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' });
      } catch (e) { return; }
      try {
        await api('POST', '/api/local/delete', { path: d.selected.path });
        ElMessage.success('已删除');
        this.expList(d.path);
      } catch (e) { ElMessage.error(e.message); }
    },
    async expSearch() {
      const d = this.dlgExplorer;
      const kw = d.keyword.trim();
      if (!kw) { d.searching = false; if (d.path) this.expList(d.path); return; }
      if (!d.path) { ElMessage.warning('请先进入一个目录再搜索'); return; }
      d.loading = true;
      try {
        const j = await api('GET', `/api/local/search?root=${encodeURIComponent(d.path)}&keyword=${encodeURIComponent(kw)}`);
        d.entries = j.entries;
        d.selected = null;
        d.searching = true;
      } catch (e) { ElMessage.error(e.message); } finally { d.loading = false; }
    },
    async expConfirm() {
      const d = this.dlgExplorer;
      if (!d.selected) { ElMessage.warning('请先选中一个文件或文件夹'); return; }
      if (d.mode === 'export') {
        // 导出模式：选中项必须是文件夹，作为导出 ZIP 的目标目录
        if (!d.selected.is_dir) { ElMessage.warning('请选中一个文件夹作为导出目录'); return; }
        const dir = d.selected.path;
        const mode = this.dlgExportMode.mode || 'data';
        const label = mode === 'data' ? '仅数据' : '完整版';
        const detail = mode === 'data'
          ? '仅数据导出：不含备份历史与任何实际文件；包含项目目录、本地/网盘目录设置、网盘 Cookie、下载地址记录、下载平台凭证、标签与文件状态。'
          : '完整导出：包含全部项目数据、备份历史快照以及所有相关文件。';
        try {
          await ElMessageBox.confirm(
            `${detail}\n\n导出到：${dir}\n\n导出包含明文 Cookie 凭据，请妥善保管导出文件，避免泄露。`,
            `确认导出（${label}）`, { confirmButtonText: '开始导出', cancelButtonText: '取消', type: 'info' }
          );
        } catch (_) { return; }
        try {
          d.loading = true;
          const j = await api('POST', '/api/data/export', { dir, mode });
          d.visible = false;
          this.exportOpenProgress(j.job_id);
        } catch (e) { ElMessage.error(e.message); }
        finally { d.loading = false; }
        return;
      }
      const patch = { sync_path: d.selected.path, is_file: !d.selected.is_dir };
      try {
        try {
          await api('PATCH', '/api/projects/' + encodeURIComponent(this.selectedName) + '/config', patch);
        } catch (e) {
          if (e.code !== 'STAMP_CONFLICT') throw e;
          try {
            await ElMessageBox.confirm(
              e.message + '\n是否将其改名为 .GameSaveCloudDisk_replaced_时间戳，并创建一致性时间戳文件夹？',
              '检测到命名冲突', { confirmButtonText: '改名并继续', cancelButtonText: '取消', type: 'warning' }
            );
          } catch (_) { return; }
          await api('PATCH', '/api/projects/' + encodeURIComponent(this.selectedName) + '/config', { ...patch, rename_conflict: true });
        }
        ElMessage.success('同步目录已设置，一致性时间戳文件夹已就绪');
        d.visible = false;
        this.loadProject();
      } catch (e) { ElMessage.error(e.message); }
    },

    /* ---------- 导出进度 / 日志 ---------- */
    exportOpenProgress(jobId) {
      const d = this.dlgExportProgress;
      clearTimeout(d._timer);
      d.visible = true; d.jobId = jobId; d.status = 'running';
      d.progress = 0; d.logs = []; d.file = ''; d.file_name = ''; d.error = '';
      this.exportPoll();
    },
    async exportPoll() {
      const d = this.dlgExportProgress;
      if (!d.jobId || !d.visible) return;
      try {
        const j = await api('GET', `/api/data/export/status?job_id=${encodeURIComponent(d.jobId)}`);
        d.status = j.status || 'running';
        d.progress = j.progress || 0;
        d.logs = (j.logs || []).slice(-200);
        d.file = j.file || ''; d.file_name = j.file_name || ''; d.error = j.error || '';
      } catch (e) {
        d.status = 'failed'; d.error = e.message || '读取导出进度失败';
      }
      this.$nextTick(() => {
        const box = this.$refs.exportLogBox;
        if (box) box.scrollTop = box.scrollHeight;
      });
      if (d.status === 'running' && d.visible) d._timer = setTimeout(() => this.exportPoll(), 600);
    },
    exportClose() {
      clearTimeout(this.dlgExportProgress._timer);
      this.dlgExportProgress.visible = false;
    },
    async exportOpenDir() {
      const dir = this.dlgExportProgress.file;
      if (!dir) return;
      const idx = Math.max(dir.lastIndexOf('\\'), dir.lastIndexOf('/'));
      try { await api('POST', '/api/local/open-dir', { path: idx > 0 ? dir.slice(0, idx) : dir }); }
      catch (e) { ElMessage.error(e.message); }
    },

    /* ---------- 全量数据导入 ---------- */
    importData() {
      const input = document.createElement('input');
      input.type = 'file';
      input.accept = '.zip';
      input.onchange = async () => {
        const file = input.files && input.files[0];
        if (!file) return;
        // ① 选到文件立即全屏 loading：覆盖「读取本地文件 + 上传 + 服务端解压分析」全过程。
        //    大包分析可能耗时数秒到数十秒，期间锁定界面，避免用户以为卡死而重复操作。
        const loading = ElLoading.service({
          lock: true, fullscreen: true,
          text: `正在读取并分析导出包「${file.name}」，请稍候…`,
          background: 'rgba(0, 0, 0, 0.55)',
        });
        let j;
        try {
          const buf = await file.arrayBuffer();
          const r = await fetch('/api/data/import/preview', {
            method: 'POST',
            headers: { 'Content-Type': 'application/octet-stream', 'X-Filename': encodeURIComponent(file.name) },
            body: buf,
          });
          j = await r.json();
          if (!r.ok) throw new Error((j.detail && j.detail.message) || j.message || ('HTTP ' + r.status));
        } catch (e) { ElMessage.error(e.message); return; }
        finally { loading.close(); }

        const line = (arr) => arr.map((n) => '「' + n + '」').join('、');
        let detail = `导出包类型：${j.mode_label || '完整版'}\n导出时间：${j.exported_at || '—'}\n共 ${j.projects.length} 个项目\n`;
        if (j.new.length) detail += `新增导入 ${j.new.length} 个：${line(j.new)}\n`;
        if (j.overwrite.length) detail += `覆盖现有 ${j.overwrite.length} 个（同名项目数据将被覆盖）：${line(j.overwrite)}\n`;
        detail += j.snapshots_included
          ? '备份历史快照与相关文件一并导入（同名文件覆盖）\n'
          : '本包为仅数据导出，不含备份历史与文件；项目设置与凭证照常导入\n';
        detail += '现有其他不冲突的项目不受影响、不会被移除\n';
        const cloudNames2 = { baidu: '百度网盘', quark: '夸克网盘', xunlei: '迅雷云盘' };
        const cred = j.credentials || {};
        const credLines = Object.keys(cred)
          .filter((c) => cred[c] && cred[c].total)
          .map((c) => `· ${cloudNames2[c] || c}：Cookie ${cred[c].total} 条（新增 ${(cred[c].new || []).length}、覆盖 ${(cred[c].overwrite || []).length}），默认选用恢复为「${cred[c].current || '无'}」`);
        if (credLines.length) detail += `Cookie 记录合并导入（同名覆盖、异名追加，现有 Cookie 不会被删除）\n${credLines.join('\n')}\n`;
        else detail += '导出包内无 Cookie 记录\n';
        if (j.tags) detail += `标签库：${j.tags} 个标签（按 id 合并导入）\n`;
        // v1.52.0：插件独立分发，导出包不含插件文件；提示用户换机后自行安装
        if (j.plugins && j.plugins.length) {
          const plugLine = j.plugins.map((p) => '「' + (p.name || p.id) + (p.version ? ' v' + p.version : '') + '」').join('、');
          detail += `源机器装过的插件：${plugLine}\n插件文件不在导出包内，导入后请在左栏「插件安装 / 更新插件」重新安装\n`;
        } else {
          detail += '插件文件不随导出包分发；如在新机器使用，请在左栏「插件安装」安装所需插件\n';
        }
        try {
          await ElMessageBox.confirm(h('p', { style: 'white-space:pre-line;line-height:1.7;margin:0' }, detail), '确认导入', {
            confirmButtonText: '开始导入', cancelButtonText: '取消', type: 'warning',
          });
        } catch (_) { return; }

        // ② 点下「开始导入」同步打开进度对话框（不等网络请求），随后启动后台任务并轮询，
        //    大包写入期间进度条 + 实时日志持续可见，不再出现空白等待。
        const d = this.dlgImportProgress;
        clearTimeout(d._timer);
        d.visible = true; d.jobId = ''; d.status = 'running';
        d.progress = 0; d.logs = []; d.error = ''; d.result = null;
        try {
          const r2 = await fetch('/api/data/import/start', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ token: j.token }),
          });
          const j2 = await r2.json();
          if (!r2.ok) throw new Error((j2.detail && j2.detail.message) || j2.message || ('HTTP ' + r2.status));
          d.logs.push('[' + new Date().toLocaleTimeString('zh-CN', { hour12: false }) + '] 导入任务已启动，正在准备…');
          this.importOpenProgress(j2.job_id);
        } catch (e) {
          d.status = 'failed'; d.error = e.message;
          d.logs.push('导入任务启动失败：' + e.message);
        }
      };
      input.click();
    },
    importOpenProgress(jobId) {
      const d = this.dlgImportProgress;
      d.jobId = jobId;
      d.status = 'running';
      this.importPoll();
    },
    async importPoll() {
      const d = this.dlgImportProgress;
      if (!d.jobId || !d.visible) return;
      try {
        const j = await api('GET', `/api/data/import/status?job_id=${encodeURIComponent(d.jobId)}`);
        d.status = j.status || 'running';
        d.progress = j.progress || 0;
        d.logs = (j.logs || []).slice(-200);
        d.error = j.error || '';
        d.result = j.result || null;
        if (d.status === 'success') {
          const r = d.result || {};
          const ck = r.cookies ? `；Cookie 新增 ${r.cookies.added || 0} 条、覆盖 ${r.cookies.overwritten || 0} 条` : '';
          ElMessage.success(`导入完成：新增 ${r.added || 0} 个、覆盖 ${r.overwritten || 0} 个项目${ck}`);
          this.loadProjects();
        } else if (d.status === 'failed') {
          ElMessage.error('导入失败：' + (d.error || '请查看日志'));
        }
      } catch (e) {
        d.status = 'failed'; d.error = e.message || '读取导入进度失败';
      }
      this.$nextTick(() => {
        const box = this.$refs.importLogBox;
        if (box) box.scrollTop = box.scrollHeight;
      });
      if (d.status === 'running' && d.visible) d._timer = setTimeout(() => this.importPoll(), 600);
    },
    importClose() {
      clearTimeout(this.dlgImportProgress._timer);
      this.dlgImportProgress.visible = false;
    },

    /* ---------- 网盘目录浏览器 ---------- */
    async loadCaps(cloud) {
      if (this.caps[cloud]) return;
      try {
        const j = await api('GET', `/api/cloud/${cloud}/capabilities`);
        this.caps[cloud] = j.capabilities;
      } catch (e) { this.caps[cloud] = { search: 'none' }; }
    },
    async openCloudBrowser(cloud) {
      const d = this.dlgCloud;
      d.cloud = cloud;
      d.stack = [{ id: '', name: '网盘根目录' }];
      d.keyword = '';
      d.selected = null;
      d.nodes = [];        // 清空上次列表，避免打开瞬间闪出旧目录内容
      d.loading = true;    // ★ 打开前先置位：对话框渲染的第一帧就是 loading
      d.visible = true;
      // v1.36.0：Cookie 有效时在对话框顶部显示网盘容量（复用现有 account 能力）；
      // 读取失败或平台不提供容量（如迅雷 total=0）时静默不显示，不影响浏览。
      this.cloudQuota = { loading: true, total: 0, used: 0, ok: false };
      api('GET', `/api/cloud/${cloud}/account`).then((j) => {
        const a = j.account || {};
        const total = Number(a.total) || 0;
        const used = Number(a.used) || 0;
        this.cloudQuota = { loading: false, total, used, ok: total > 0 };
      }).catch(() => { this.cloudQuota = { loading: false, total: 0, used: 0, ok: false }; });
      try {
        // loadCaps / 自动定位 / 首屏列目录全部处于 loading 覆盖之下，
        // 不再出现"先显示无 loading、过一会儿才切 loading"的跳变。
        await this.loadCaps(cloud);
        // 自动定位：已选备份目标时按显示路径逐级解析并直接定位过去；未选/解析失败显示根目录
        const cfg = this.projectDetail && this.projectDetail.clouds[cloud];
        const label = cfg && cfg.target_dir_label;
        if (label && cfg.target_dir) {
          try {
            const j = await api('GET', `/api/cloud/${cloud}/resolve?path=${encodeURIComponent(label)}`);
            if (j.chain && j.chain.length) {
              d.stack = [{ id: '', name: '网盘根目录' }, ...j.chain];
              if (!j.found) ElMessage.info('原备份目录在网盘中已不存在，已定位到最近一级存在的目录');
            }
          } catch (e) { /* 解析失败：留在根目录，不影响浏览 */ }
        }
        await this.cloudLoad();  // 内部 finally 在目录数据就绪后解除 loading
      } finally {
        d.loading = false;       // 兜底：任何异常都解除遮罩，绝不卡死
      }
    },
    async cloudLoad() {
      const d = this.dlgCloud;
      d.loading = true;
      try {
        const top = d.stack[d.stack.length - 1];
        const kw = d.keyword.trim();
        const capSearch = this.caps[d.cloud] && this.caps[d.cloud].search;
        let nodes;
        if (kw && capSearch === 'server') {
          nodes = (await api('GET', `/api/cloud/${d.cloud}/search?dir=${encodeURIComponent(top.id)}&keyword=${encodeURIComponent(kw)}`)).nodes;
        } else {
          nodes = (await api('GET', `/api/cloud/${d.cloud}/nodes?dir=${encodeURIComponent(top.id)}`)).nodes;
          if (kw && capSearch === 'client') nodes = nodes.filter((n) => n.name.toLowerCase().includes(kw.toLowerCase()));
        }
        // 过滤一致性时间戳隐藏文件夹，避免被选为备份目标
        d.nodes = nodes.filter((n) => n.name !== '.GameSaveCloudDisk');
        d.selected = null;  // 目录已切换/刷新：清除旧选中，防止删除到不可见节点
      } catch (e) {
        ElMessage.error(e.message);
        if (e.code === 'NEED_CREDENTIAL') d.visible = false;
      } finally { d.loading = false; }
    },
    cloudOpen(node) {
      const d = this.dlgCloud;
      if (node.is_dir) {
        d.stack.push({ id: node.id, name: node.name });
        d.keyword = '';
        this.cloudLoad();
      }
    },
    cloudUp() {
      const d = this.dlgCloud;
      if (d.stack.length > 1) {
        d.stack.pop();
        d.keyword = '';
        this.cloudLoad();
      }
    },
    async cloudMkdir() {
      const d = this.dlgCloud;
      const top = d.stack[d.stack.length - 1];
      try {
        const { value } = await ElMessageBox.prompt('在当前网盘目录下新建文件夹', '新建文件夹', { inputValue: '新建文件夹', confirmButtonText: '创建', cancelButtonText: '取消' });
        if (!value) return;
        const name = value.trim();
        await api('POST', `/api/cloud/${d.cloud}/mkdir`, { parent: top.id, name });
        ElMessage.success('文件夹已创建');
        await this.cloudLoad();
        // 兜底：后端已等待索引可见，极端情况下再延迟刷新一次，确保自动刷新即显示
        if (!this.dlgCloud.nodes.some((n) => n.name === name)) {
          await new Promise((r) => setTimeout(r, 900));
          await this.cloudLoad();
        }
      } catch (e) { if (e !== 'cancel' && e.message) ElMessage.error(e.message); }
    },
    async cloudMkdirProject() {
      // 在当前网盘目录下新建与当前项目完全同名的文件夹（免手动输入；同名时网盘会复用现有文件夹）
      const d = this.dlgCloud;
      const top = d.stack[d.stack.length - 1];
      const name = this.selectedName;
      if (!name) { ElMessage.warning('请先选择项目'); return; }
      try {
        await api('POST', `/api/cloud/${d.cloud}/mkdir`, { parent: top.id, name });
        ElMessage.success(`文件夹「${name}」已就绪（如已存在同名文件夹则复用），双击进入后可设为备份目标`);
        await this.cloudLoad();
        if (!this.dlgCloud.nodes.some((n) => n.name === name)) {
          await new Promise((r) => setTimeout(r, 900));
          await this.cloudLoad();
        }
      } catch (e) { ElMessage.error(e.message); }
    },
    async cloudDelete() {
      // 删除选中的网盘文件或文件夹（文件夹含其全部内容）：二次确认，目标是当前备份目录时额外警示
      const d = this.dlgCloud;
      const sel = d.selected;
      if (!sel) { ElMessage.warning('请先单击选中一个文件或文件夹'); return; }
      const kind = sel.is_dir ? '文件夹' : '文件';
      const isTarget = !!(sel.is_dir && this.cfg && (this.cfg.target_dir === sel.id || this.cfg.target_dir === sel.path));
      const tip = `即将从${this.cloudNames[d.cloud]}删除${kind}「${sel.name}」${sel.is_dir ? '及其全部内容' : ''}，删除后无法恢复。确认删除？`
        + (isTarget ? '\n注意：该文件夹是当前项目的备份目录！' : '');
      try {
        await ElMessageBox.confirm(tip, `删除网盘${kind}`, { confirmButtonText: '确认删除', cancelButtonText: '取消', type: 'error' });
      } catch (_) { return; }
      d.deleting = true;
      try {
        await api('POST', `/api/cloud/${d.cloud}/delete`, { handle: sel.id });
        ElMessage.success(`${kind}已删除：${sel.name}`);
        this.cloudLoad();
      } catch (e) { ElMessage.error(e.message); }
      finally { d.deleting = false; }
    },
    async cloudChoose() {
      const d = this.dlgCloud;
      const sel = d.selected;
      if (!sel || !sel.is_dir) { ElMessage.warning('请先单击选中一个文件夹（文件夹行处于选中状态后才可确定）'); return; }
      // 显示路径 = 面包屑路径 + 选中的文件夹名（跨网盘目录同步依赖 /段1/段2 格式）
      const label = '/' + d.stack.slice(1).map((s) => s.name).concat(sel.name).join('/');
      await this.saveCloudCfg(d.cloud, { target_dir: sel.id, target_dir_label: label });
      ElMessage.success(`备份目标已设置：${label}，正在自动校验一致性…`);
      d.visible = false;
      this.checkConsistency(d.cloud, { autoOpenSync: true });  // 选定目标后自动校验；检出不一致 → 自动弹同步文件对话框
    },
    /* ---------- v1.39.2 同步备份目录到其他网盘：先弹勾选对话框，只同步被勾选的网盘 ---------- */
    syncTargetTint(c) {
      return ({ baidu: '#4a9eff', quark: '#a78bfa', xunlei: '#ff9f66' })[c] || '#6ab2ff';
    },
    syncTargetCount() {
      const d = this.dlgSyncTarget;
      return (this.cloudIds || []).filter((c) => c !== d.source && !!d.selected[c]).length;
    },
    syncTargetAllSelected() {
      const d = this.dlgSyncTarget;
      const opts = (this.cloudIds || []).filter((c) => c !== d.source);
      return opts.length > 0 && opts.every((c) => !!d.selected[c]);
    },
    syncTargetSet(c, v) {
      const d = this.dlgSyncTarget;
      if (d.busy || c === d.source) return;   // 源网盘与同步进行中都不允许改动
      d.selected[c] = !!v;
    },
    syncTargetToggleAll() {
      const d = this.dlgSyncTarget;
      if (d.busy) return;
      const on = !this.syncTargetAllSelected();
      for (const c of (this.cloudIds || [])) {
        if (c === d.source) continue;
        d.selected[c] = on;
      }
    },
    syncTargetToOther(cloud) {
      const d = this.dlgSyncTarget;
      const cfg = (this.projectDetail && this.projectDetail.clouds && this.projectDetail.clouds[cloud]) || {};
      // 与后端 cloud_sync_target 的取值保持一致：普通网盘必须有显示路径；
      // 百度允许用 target_dir（本身即路径）回退，避免前端拿目录 id 冒充显示路径通过校验
      const label = String(cfg.target_dir_label || (cloud === 'baidu' ? cfg.target_dir : '') || '').trim();
      const others = (this.cloudIds || []).filter((c) => c !== cloud);
      if (!others.length) { ElMessage.warning('没有其他网盘可同步'); return; }
      // 与后端同款的快速前置校验：避免逐个网盘调用时重复报同一错误
      if (!label) { ElMessage.error('当前页签备份目标缺少显示名称，请先重新浏览选择一次备份目录'); return; }
      if (label === '网盘根目录') { ElMessage.error('备份目标为网盘根目录，无法同步目录结构'); return; }
      // 每次打开都重置为「全部勾选」；源网盘也置位但会被禁用并在确认时严格排除
      const selected = {};
      for (const c of (this.cloudIds || [])) selected[c] = true;
      d.source = cloud;
      d.label = label;
      d.selected = selected;
      d.busy = false;
      d.visible = true;
    },
    async syncTargetConfirm() {
      const d = this.dlgSyncTarget;
      if (d.busy) return;
      // 只保留「非源网盘 + 已勾选」；源网盘绝不能传给后端
      // （后端 target_cloud == cloud 时会 fallback 到第一个非源网盘，会误同步到错误的网盘）
      const targets = (this.cloudIds || []).filter((c) => c !== d.source && !!d.selected[c]);
      if (!targets.length) { ElMessage.warning('请至少勾选一个需要同步的其他网盘'); return; }
      d.busy = true;
      const ok = [], dup = [], fail = [];
      for (const target of targets) {
        const name = this.cloudNames[target] || target;
        try {
          const j = await api('POST', `/api/projects/${encodeURIComponent(this.selectedName)}/cloud-sync-target`,
            { cloud: d.source, target_cloud: target });
          if (j.already) dup.push(name);
          else ok.push(`${name}（新建 ${j.created.length} 级目录）`);
        } catch (e) {
          fail.push(`${name}：${e.message}`);
        }
      }
      d.busy = false;
      d.visible = false;
      const picked = targets.map((c) => this.cloudNames[c] || c).join('、');
      if (ok.length) ElMessage.success(`同步完成：${ok.join('、')}，已勾选网盘的备份目标已指向该目录`);
      else if (dup.length && !fail.length) ElMessage.info(`已勾选的 ${picked} 均已有同名目录，未做任何改动`);
      if (dup.length && ok.length) ElMessage.info(`${dup.join('、')}已存在同名目录，未做改动`);
      if (fail.length) ElMessage.error(`同步失败：${fail.join('；')}`);
      this.loadProject();
    },
    /* ---------- 一致性校验 ---------- */
    async checkConsistency(cloud, opts) {
      if (!this.selectedName) return;
      const autoOpenSync = !!(opts && opts.autoOpenSync);  // 仅"选定备份目标"触发时检出不一致自动弹同步文件对话框
      this.consistencyChecking[cloud] = true;
      try {
        const j = await api('GET', `/api/projects/${encodeURIComponent(this.selectedName)}/consistency?cloud=${cloud}`);
        this.consistency[cloud] = j;
        if (j.consistent === true) ElMessage.success(`一致性校验通过：${j.local_stamp}`);
        else if (j.consistent === false) ElMessage.error(`不一致：本地 ${j.local_stamp} / 云端 ${j.cloud_stamp}`);
        // 明确不一致（时间戳不等，或本地无凭证而云端有）时引导用户：自动弹出同步文件对话框，
        // 由用户选择"网盘覆盖本地"或"本地覆盖网盘"；一致/无法校验不弹，手动点「检查一致性」也不会弹
        if (autoOpenSync && !this.jobFor(cloud) && this.canSyncFiles(cloud)) {
          this.openSyncFiles(cloud);
        }
      } catch (e) { ElMessage.error(e.message); }
      finally { this.consistencyChecking[cloud] = false; }
    },
    consistencyHint(cloud) {
      const c = this.consistency[cloud];
      if (!c) return '';
      if (c.consistent === true) return `本地与云端时间戳一致（${c.cloud_stamp}）`;
      if (c.consistent === false) return `本地 ${c.local_stamp || '无'} / 云端 ${c.cloud_stamp || '无'} — ${c.reason}`;
      return c.reason || '尚未校验';
    },

    /* ---------- 备份历史：时间范围 + 别名筛选（点查询才应用）+ 分页 + 收藏/别名 ---------- */
    /* 备份历史抽屉：每网盘卡片底部的链接打开，沿用原有筛选/表格/收藏/还原/删除逻辑 */
    openBackupHistory(c) {
      this.activeCloud = c;
      this.drawerBackupHistory.cloud = c;
      this.drawerBackupHistory.visible = true;
    },
    histApplyQuery(c) {
      const d = this.histDraft[c] || {};
      this.histApplied[c] = { start: d.start || null, end: d.end || null, alias: (d.alias || '').trim() };
      this.histPageNo[c] = 1;
      this.histSel[c] = [];   // 筛选变化后勾选集失效，避免误删不在当前页的记录
    },
    histResetQuery(c) {
      this.histDraft[c] = { start: null, end: null, alias: '' };
      this.histApplied[c] = { start: null, end: null, alias: '' };
      this.histPageNo[c] = 1;
      this.histSel[c] = [];
    },
    histFiltered(c) {
      // 开始/结束都空 → 全部；仅开始 → >= 开始（含当天）；仅结束 → <= 结束（含当天）
      // 别名非空 → 模糊匹配（不区分大小写的包含关系）
      const list = ((this.projectDetail && this.projectDetail.clouds[c]) || {}).history || [];
      const f = this.histApplied[c] || {};
      const start = f.start ? f.start + ' 00:00:00' : null;
      const end = f.end ? f.end + ' 23:59:59' : null;
      const kw = (f.alias || '').toLowerCase();
      return list.filter((h) => {
        const t = h.time || '';
        if (start && t < start) return false;
        if (end && t > end) return false;
        if (kw && !String(h.alias || '').toLowerCase().includes(kw)) return false;
        return true;
      });
    },
    histPage(c) {
      const list = this.histFiltered(c);
      const size = this.HIST_PAGE_SIZE;
      const maxPage = Math.max(1, Math.ceil(list.length / size));
      const pageNo = Math.min(this.histPageNo[c] || 1, maxPage);
      return list.slice((pageNo - 1) * size, pageNo * size);
    },

    /* 收藏开关：收藏条目永不被自动裁剪移除 */
    async toggleHistFav(row) {
      try {
        const j = await api('PATCH', '/api/projects/' + encodeURIComponent(this.selectedName) + '/backup/history', {
          cloud: this.activeCloud,
          time: row.time,
          snapshot: row.snapshot || null,
          favorite: !row.favorite,
        });
        row.favorite = j.entry.favorite;
        ElMessage({ type: 'success', message: j.entry.favorite ? '已收藏，该条记录不会被自动清理' : '已取消收藏', duration: 10000 });
      } catch (e) {
        ElMessage({ type: 'error', message: (e && e.message) || '操作失败，请重试', duration: 10000 });
        this.loadProject();
      }
    },

    /* 别名编辑：保存后用于模糊搜索 */
    async editHistAlias(row) {
      try {
        const { value } = await ElMessageBox.prompt('给这条备份记录起一个别名（留空则清除别名），可在筛选区按别名模糊搜索', '编辑别名', {
          inputValue: row.alias || '',
          inputPlaceholder: '例如：通关前存档 / 版本回退点',
          confirmButtonText: '保存',
          cancelButtonText: '取消',
          inputValidator: (v) => String(v || '').trim().length <= 60 || '别名最长 60 字',
        });
        const j = await api('PATCH', '/api/projects/' + encodeURIComponent(this.selectedName) + '/backup/history', {
          cloud: this.activeCloud,
          time: row.time,
          snapshot: row.snapshot || null,
          alias: String(value || '').trim(),
        });
        row.alias = j.entry.alias;
        ElMessage({ type: 'success', message: j.entry.alias ? '别名已保存：' + j.entry.alias : '别名已清除', duration: 10000 });
      } catch (e) {
        if (e === 'cancel' || e === 'close') return;   // 用户主动取消
        ElMessage({ type: 'error', message: (e && e.message) || '操作失败，请重试', duration: 10000 });
        this.loadProject();
      }
    },

    /* ---------- 备份历史批量删除（三网盘统一：勾选 → 二次确认 → 进度/日志） ---------- */
    async histDeleteSelected(c) {
      const sel = (this.histSel[c] || []).slice();
      if (!sel.length) { ElMessage.warning('请先勾选要删除的备份历史记录'); return; }
      const cloudName = this.cloudNames[c] || c;
      const sample = sel.slice(0, 6).map((r) =>
        '· ' + (r.time || '—') + (r.snapshot ? '（本地快照 ' + r.snapshot + '）' : '（无本地快照）')
      ).join('\n');
      const more = sel.length > 6 ? '\n· …… 以及另外 ' + (sel.length - 6) + ' 条' : '';
      const snapCnt = sel.filter((r) => !!r.snapshot).length;
      const body = h('div', { class: 'hist-del-confirm' }, [
        h('div', { class: 'hdc-lead' }, `即将从 ${cloudName} 的备份历史中删除 ${sel.length} 条记录：`),
        h('div', { class: 'hdc-list' }, sample + more),
        h('div', { class: 'hdc-warn-title' }, '删除顺序与影响（不可撤销）：'),
        h('div', { class: 'hdc-warn' }, [
          h('div', '1. 先删除每条记录对应的本地快照文件夹（整个文件夹及其全部子文件、子文件夹）'
            + (snapCnt ? `，共 ${snapCnt} 个文件夹` : '；本次勾选记录均无本地快照')),
          h('div', `2. 文件夹处理成功后，再删除这 ${sel.length} 条备份历史记录`),
          h('div', '3. 删除后无法再还原到这些备份点；云端已上传的文件不受影响'),
          h('div', '4. 若文件被游戏占用导致本地文件夹删除失败，该条记录会保留，可关闭程序后重试'),
        ]),
      ]);
      try {
        await ElMessageBox.confirm(body, '批量删除备份历史', {
          confirmButtonText: `确认删除 ${sel.length} 条`, cancelButtonText: '取消',
          type: 'warning', customClass: 'hist-del-confirm-box', confirmButtonClass: 'el-button--danger',
        });
      } catch (_) { return; }

      const d = this.dlgHistDel;
      clearTimeout(d._timer);
      d.visible = true; d.jobId = ''; d.status = 'running'; d.progress = 0;
      d.logs = []; d.error = ''; d.result = null; d.cloud = c; d.count = sel.length;
      d.logs.push('[' + new Date().toLocaleTimeString('zh-CN', { hour12: false }) + '] 已确认，正在提交批量删除任务…');
      try {
        const j = await api('POST', '/api/projects/' + encodeURIComponent(this.selectedName) + '/backup/history/delete', {
          cloud: c,
          items: sel.map((r) => ({ time: r.time, snapshot: r.snapshot || null })),
        });
        d.jobId = j.job_id;
        this.histDeletePoll();
      } catch (e) {
        d.status = 'failed'; d.error = e.message || '任务启动失败';
        d.logs.push('任务启动失败：' + d.error);
      }
    },
    async histDeletePoll() {
      const d = this.dlgHistDel;
      if (!d.jobId || !d.visible) return;
      try {
        const j = await api('GET', '/api/backup/history/delete/status?job_id=' + encodeURIComponent(d.jobId));
        d.status = j.status || 'running';
        d.progress = j.progress || 0;
        d.logs = (j.logs || []).slice(-200);
        d.error = j.error || '';
        d.result = j.result || null;
        if (d.status === 'success' || d.status === 'partial' || d.status === 'failed') {
          const r = d.result || {};
          if (d.status === 'failed') {
            ElMessage.error('删除失败：' + (d.error || '请查看日志'));
          } else {
            ElMessage.success(
              `删除完成：已删除 ${r.deleted || 0} 条记录、${r.folders_deleted || 0} 个本地快照文件夹`
              + (r.failed ? `；${r.failed} 条失败（记录已保留，可重试）` : '')
            );
          }
          this.histSel[d.cloud] = [];
          this.loadProject();
        }
      } catch (e) {
        d.status = 'failed'; d.error = e.message || '读取删除进度失败';
      }
      this.$nextTick(() => {
        const box = this.$refs.histDelLogBox;
        if (box) box.scrollTop = box.scrollHeight;
      });
      if (d.status === 'running' && d.visible) d._timer = setTimeout(() => this.histDeletePoll(), 600);
    },
    histDelLogClass(line) {
      if (/失败|错误|拒绝|异常/.test(line)) return 'log-err';
      if (/保留|跳过|不存在|警告/.test(line)) return 'log-warn';
      if (/已删除|全部完成|部分完成/.test(line)) return 'log-ok';
      return '';
    },
    histDeleteClose() {
      clearTimeout(this.dlgHistDel._timer);
      this.dlgHistDel.visible = false;
    },

    /* ---------- 自动更新（GitHub Release 检查 / 下载 / 部署） ---------- */
    async checkUpdate(silent) {
      try {
        const j = await api('GET', '/api/update/check');
        this.updateInfo = {
          has_update: !!j.has_update,
          latest_version: j.latest_version || '',
          can_auto_update: !!j.can_auto_update,
          notes: j.notes || '',
        };
        if (!silent && j.offline) ElMessage.warning(j.message || '无法连接 GitHub，请检查网络后重试');
      } catch (e) {
        if (!silent) ElMessage.error(e.message);
      }
    },
    sourceLogo(s) {
      return { github: 'GH', baidu: '百', quark: '夸' }[s] || '?';
    },
    pickUpdateSource(s) {
      if (!s) return;
      this.dlgUpdate.source = s.source;
    },
    /* v1.49.0：打开对话框即拉取三渠道状态（只读本地凭据，不发网络请求） */
    async openUpdateDlg() {
      this.dlgUpdate.latest = this.updateInfo.latest_version;
      this.dlgUpdate.notes = this.updateInfo.notes;
      this.dlgUpdate.visible = true;
      this.dlgUpdate.loading = true;
      try {
        const j = await api('GET', '/api/update/sources');
        this.dlgUpdate.sources = j.sources || [];
        const cur = this.dlgUpdate.sources.find((x) => x.source === this.dlgUpdate.source);
        if (!cur || !cur.ready) {
          // 默认优先 GitHub；不可用时自动选中第一个可用渠道，方便用户直接确定
          const firstReady = this.dlgUpdate.sources.find((x) => x.ready);
          this.dlgUpdate.source = firstReady ? firstReady.source : (cur ? cur.source : 'github');
        }
      } catch (e) {
        this.dlgUpdate.sources = [{
          source: 'github', name: 'GitHub', ready: !!this.updateInfo.can_auto_update,
          has_cookie: true, alias: '', reason: this.updateInfo.can_auto_update ? '' : '开发目录运行不支持自动更新',
          detail: '从 GitHub Release 直接下载',
        }];
        this.dlgUpdate.source = 'github';
      } finally {
        this.dlgUpdate.loading = false;
      }
    },
    /* v1.55.0：手动更新不再直接打开官网新页签，改为与插件手动更新一致的
       「拖拽 / 选择本地 ZIP → 列表预览 → 确定后进度条 + 日志」流程。
       官网下载地址改为对话框顶部的醒目卡片，由用户按需点击前往下载。 */
    goManualUpdate() {
      this.dlgUpdate.visible = false;
      this.dlgUpd.visible = false;
      this.openZipImport('update');
    },
    confirmUpdate() {
      if (!this.canConfirmUpdate) return;
      this.startAutoUpdate(this.dlgUpdate.source);
    },
    gotoCookieForSource() {
      const s = this.dlgUpdate.source;
      this.dlgUpdate.visible = false;
      if (s === 'baidu' || s === 'quark') {
        this.activeCloud = s;
        this.openCookieManager(s);
      }
    },
    async startAutoUpdate(source) {
      if (this.dlgUpd.busy) return;
      const src = source || this.dlgUpdate.source || 'github';
      let info = (this.dlgUpdate.sources || []).find((x) => x.source === src);
      if (!info) {
        info = { source: src, ready: src === 'github' ? !!this.updateInfo.can_auto_update : true, reason: '' };
      }
      if (!info.ready) {
        if (src === 'github' && !this.updateInfo.can_auto_update) {
          ElMessage.warning('开发目录运行不支持自动更新，请通过 Git 拉取源码更新');
        } else {
          ElMessage.warning(info.reason || '当前更新渠道不可用');
        }
        return;
      }
      this.dlgUpdate.visible = false;
      this.dlgUpd = {
        visible: true, state: 'downloading', percent: 0, downloaded: 0, total: 0,
        message: '正在准备更新…', error: '', applyFailed: false, busy: true,
        source: src, logs: [],
      };
      try {
        await api('POST', '/api/update/download', { source: src });
      } catch (e) {
        this.dlgUpd.busy = false;
        this.dlgUpd.state = 'error';
        this.dlgUpd.error = e.message;
        return;
      }
      this.pollUpdate();
    },
    /* 下载/部署进度轮询：ready 自动触发安装；连接失败转入等待服务重启 */
    async pollUpdate() {
      if (!this.dlgUpd.busy) return;
      try {
        const j = await api('GET', '/api/update/download/status');
        this.dlgUpd.percent = j.percent || 0;
        this.dlgUpd.downloaded = j.downloaded || 0;
        this.dlgUpd.total = j.total || 0;
        const prev = this.dlgUpd.state;
        this.dlgUpd.state = j.state;
        this.dlgUpd.message = j.message || '';
        this.dlgUpd.logs = j.logs || [];
        this.$nextTick(() => {
          const box = document.querySelector('.upd-log');
          if (box) box.scrollTop = box.scrollHeight;
        });
        if (j.state === 'ready') {
          if (prev !== 'ready') {
            // 就绪后自动安装（无需用户再点击）
            this.dlgUpd.message = '更新包已就绪，正在自动安装…';
            this.applyUpdateNow();
          }
          return;
        }
        if (j.state === 'error') {
          this.dlgUpd.busy = false;
          this.dlgUpd.error = j.error || '未知错误';
          return;
        }
      } catch (e) {
        // 状态接口失败：先确认服务是否真的已退出（下载阶段的瞬时抖动不应误判为重启）
        try {
          await api('GET', '/api/version');
          setTimeout(() => this.pollUpdate(), 1000); // 服务仍在线：短暂抖动，继续轮询
        } catch (_) {
          this.dlgUpd.state = 'restarting';
          this.dlgUpd.visible = true;
          this.waitRestart();
        }
        return;
      }
      setTimeout(() => this.pollUpdate(), 700);
    },
    async applyUpdateNow() {
      try {
        await api('POST', '/api/update/apply');
        this.dlgUpd.busy = true; // 重试成功：恢复轮询链（此前 apply 失败时已置 false）
        this.dlgUpd.applyFailed = false;
        this.dlgUpd.state = 'deploying';
        this.dlgUpd.message = '正在部署更新，服务即将自动重启…';
        setTimeout(() => this.pollUpdate(), 700);
      } catch (e) {
        // 安装被拒绝（如备份任务进行中）：停止自动链，展示"立即安装"按钮等待用户重试
        this.dlgUpd.applyFailed = true;
        this.dlgUpd.busy = false;
        this.dlgUpd.message = e.message || '安装被拒绝';
        this.dlgUpd.visible = true;
      }
    },
    /* 服务重启等待：每 2 秒探测 /api/version，成功即收尾提示 */
    waitRestart() {
      const t0 = Date.now();
      const tryOnce = async () => {
        try {
          const j = await api('GET', '/api/version');
          this.appVersion = j.version;
          this.dlgUpd.busy = false;
          this.dlgUpd.visible = false;
          this.dlgUpd.state = 'idle';
          if (j.version === this.updateInfo.latest_version) {
            ElMessage.success('已成功更新到 v' + j.version + '，服务已自动重启');
          } else {
            ElMessage.info('服务已重启（当前 v' + j.version + '）');
          }
          this.checkUpdate(true); // 重新检查：更新后应无新版本
        } catch (e) {
          if (Date.now() - t0 > 8 * 60 * 1000) {
            this.dlgUpd.busy = false;
            this.dlgUpd.state = 'error';
            this.dlgUpd.error = this.isMac
              ? '等待服务重启超时，请手动运行「一键启动_mac.command」重新启动服务'
              : '等待服务重启超时，请手动打开「DLVPlayer启动器.exe」重新启动服务';
            return;
          }
          setTimeout(tryOnce, 2000);
        }
      };
      setTimeout(tryOnce, 3000); // 先给服务退出留出时间
    },

    /* ---------- v1.51.0 插件管理（独立插件包批量安装 / 升级） ---------- */
    _applyPluginState(j) {
      this.pluginState = {
        button_state: j.button_state || 'install',
        installed_count: j.installed_count || 0,
        upgradable: j.upgradable || [],
        items: j.items || [],
        loading: false,
      };
      /* 平台标记只用于文案分流（Windows 默认值 = 原文案，不受影响） */
      this.dlgPlugin.platform = j.platform || 'windows';
    },
    /* 启动 / 安装结束后刷新按钮三态：安装 → 更新（高亮） → 管理（灰） */
    async refreshPluginState() {
      try {
        const j = await api('GET', '/api/plugins/install/sources');
        this._applyPluginState(j);
      } catch (e) {
        this.pluginState = { ...this.pluginState, loading: false };
      }
    },
    async openPluginDlg() {
      this.dlgPlugin.visible = true;
      this.dlgPlugin.loading = true;
      try {
        const j = await api('GET', '/api/plugins/install/sources');
        this._applyPluginState(j);
        this.dlgPlugin.sources = j.sources || [];
        this.dlgPlugin.manifestVersion = j.manifest_version || '';
        this.dlgPlugin.manifestGenerated = j.manifest_generated || '';
        this.dlgPlugin.manifestAvailable = !!j.manifest_available;
        // 默认只勾选需要安装 / 升级的插件；已最新的仍可手动勾选做重装
        this.dlgPlugin.items = (j.items || []).map((p) => ({
          ...p,
          picked: p.action === 'install' || p.action === 'upgrade',
        }));
        const cur = this.dlgPlugin.sources.find((x) => x.source === this.dlgPlugin.source);
        if (!cur || !cur.ready) {
          const first = this.dlgPlugin.sources.find((x) => x.ready);
          this.dlgPlugin.source = first ? first.source : (cur ? cur.source : 'baidu');
        }
      } catch (e) {
        this.dlgPlugin.items = [];
        ElMessage.error(e.message || '无法读取插件清单');
      } finally {
        this.dlgPlugin.loading = false;
      }
    },
    pickPluginSource(s) {
      if (s) this.dlgPlugin.source = s.source;
    },
    togglePlugin(p) {
      if (p && p.action !== 'external') p.picked = !p.picked;
    },
    pickUpgradableOnly() {
      (this.dlgPlugin.items || []).forEach((p) => {
        p.picked = p.action === 'install' || p.action === 'upgrade';
      });
    },
    pickAllPlugins() {
      (this.dlgPlugin.items || []).forEach((p) => {
        if (p.action !== 'external') p.picked = true;
      });
    },
    unpickAll() {
      (this.dlgPlugin.items || []).forEach((p) => { p.picked = false; });
    },
    pluginStatusText(p) {
      if (p.action === 'install') return '未安装';
      if (p.action === 'upgrade') return '有新版本';
      if (p.action === 'none') return '已是最新';
      return '本地插件';
    },
    /* ---------- v1.55.0 手动更新：本地 ZIP 拖拽 / 选择 → 预览 → 安装 ---------- */
    openManualPlugin() {
      this.dlgPlugin.visible = false;
      this.openZipImport('plugin');
    },
    openZipImport(kind) {
      this._zipBlob = {};
      this.dlgZipImport = {
        visible: true, kind, single: kind === 'update',
        files: [], busy: false, dragover: false,
      };
    },
    zipImportBack() {
      const kind = this.dlgZipImport.kind;
      this.dlgZipImport.visible = false;
      if (kind === 'plugin') this.openPluginDlg();
      else this.dlgUpdate.visible = true;
    },
    async openManualDownload() {
      await this.openExternalLink('manual_download', this.MANUAL_URL);
    },
    zipImportPick() {
      if (this.dlgZipImport.busy) return;
      const el = this.$refs.zipFileInput;
      if (el) el.click();
    },
    onZipInputChange(e) {
      this.addZipFiles(e.target.files);
      e.target.value = '';   // 允许再次选择同一个文件
    },
    onZipDrop(e) {
      this.dlgZipImport.dragover = false;
      if (this.dlgZipImport.busy) return;
      this.addZipFiles(e.dataTransfer && e.dataTransfer.files);
    },
    addZipFiles(list) {
      const z = this.dlgZipImport;
      if (!list || !list.length) return;
      let arr = Array.from(list);
      if (z.single && arr.length > 1) {
        ElMessage.info('工具包更新只需选择一个 ZIP，已自动保留第一个');
        arr = arr.slice(0, 1);
      }
      const zips = arr.filter((f) => /\.zip$/i.test(f.name || ''));
      const skipped = arr.length - zips.length;
      if (skipped) ElMessage.warning('已忽略 ' + skipped + ' 个非 ZIP 文件');
      if (!zips.length) return;
      this._zipBlob = this._zipBlob || {};
      if (z.single) { z.files = []; this._zipBlob = {}; }
      zips.forEach((f) => {
        const key = (f.name || '') + '::' + f.size;
        if (z.files.some((x) => x.key === key)) return;
        const id = 'zf' + Date.now().toString(36) + Math.random().toString(36).slice(2, 8);
        this._zipBlob[id] = f;   // File 放非响应式容器，避免被 Vue 代理
        z.files.push({ id, key, name: f.name, size: f.size, status: 'pending',
                       token: '', error: '', version: '', plugin_id: '', plugin_name: '' });
      });
    },
    clearZipFiles() {
      if (this.dlgZipImport.busy) return;
      this.dlgZipImport.files = [];
      this._zipBlob = {};
    },
    removeZipFile(i) {
      const z = this.dlgZipImport;
      if (z.busy) return;
      const f = z.files[i];
      if (f && this._zipBlob) delete this._zipBlob[f.id];
      z.files.splice(i, 1);
    },
    zipEsc(s) {
      return String(s == null ? '' : s).replace(/[&<>"']/g,
        (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
    },
    async zipImportConfirm() {
      const z = this.dlgZipImport;
      if (z.busy || !z.files.length) return;
      z.busy = true;
      try {
        const targets = z.files.filter((f) => f.status === 'pending');
        for (const f of targets) {
          f.status = 'uploading';
          try {
            const j = await uploadManualZip(this._zipBlob[f.id], z.kind);
            f.status = j.ok ? 'ok' : 'bad';
            f.token = j.token || '';
            f.error = j.error || '';
            f.version = j.version || '';
            f.plugin_id = j.plugin_id || '';
            f.plugin_name = j.plugin_name || '';
          } catch (e) {
            f.status = 'bad';
            f.error = e.message || '上传失败';
          }
        }
        const bad = z.files.filter((f) => f.status === 'bad');
        const ok = z.files.filter((f) => f.status === 'ok');
        if (bad.length) {
          const what = z.kind === 'update' ? '工具包' : '插件包';
          const html = '<div style="line-height:1.8">以下压缩包无法解析，可能不是本程序的' + what + '：<br/>'
            + bad.map((f) => '<div style="margin:4px 0">• <b>' + this.zipEsc(f.name) + '</b>'
              + '<br/><span style="color:#9099a8;font-size:12px">' + this.zipEsc(f.error) + '</span></div>').join('')
            + '</div>';
          if (!ok.length) {
            await ElMessageBox.alert(html, '无法解析的压缩包', {
              confirmButtonText: '返回修改', dangerouslyUseHTMLString: true, type: 'error',
            });
            return;
          }
          try {
            await ElMessageBox.confirm(
              html + '<div style="margin-top:10px">是否仍然安装其余 <b>' + ok.length + '</b> 个有效包？</div>',
              '部分压缩包无法解析',
              { confirmButtonText: '仍要安装 ' + ok.length + ' 个', cancelButtonText: '返回修改',
                dangerouslyUseHTMLString: true, type: 'warning' }
            );
          } catch (_) { return; }
        }
        if (!ok.length) return;
        if (z.kind === 'update') await this.startUpdateManualApply(ok[0].token);
        else await this.startPluginManualInstall(ok.map((f) => f.token));
      } finally {
        z.busy = false;
      }
    },
    async startPluginManualInstall(tokens) {
      this.dlgZipImport.visible = false;
      this.dlgPlugRun = {
        visible: true, state: 'running', percent: 0, downloaded: 0, total: 0,
        message: '正在准备安装本地插件包…', error: '', logs: [], busy: true,
        source: 'manual', index: 0, count: tokens.length, current: '', done: [], failed: [],
      };
      try {
        await api('POST', '/api/plugins/manual/install', { tokens });
      } catch (e) {
        this.dlgPlugRun.busy = false;
        this.dlgPlugRun.state = 'error';
        this.dlgPlugRun.error = e.message;
        return;
      }
      this.pollPluginInstall();
    },
    async startUpdateManualApply(token) {
      this.dlgZipImport.visible = false;
      this.dlgUpd = {
        visible: true, state: 'downloading', percent: 0, downloaded: 0, total: 0,
        message: '正在载入手动选择的更新包…', error: '', applyFailed: false,
        busy: true, source: 'manual', logs: [],
      };
      try {
        await api('POST', '/api/update/manual/apply', { token });
      } catch (e) {
        this.dlgUpd.busy = false;
        this.dlgUpd.state = 'error';
        this.dlgUpd.error = e.message;
        return;
      }
      this.pollUpdate();
    },

    gotoCookieForPlugin() {
      const s = this.dlgPlugin.source;
      this.dlgPlugin.visible = false;
      if (s === 'baidu' || s === 'quark') {
        this.activeCloud = s;
        this.openCookieManager(s);
      }
    },
    confirmPluginInstall() {
      if (!this.canConfirmPlugin) return;
      this.startPluginInstall(this.dlgPlugin.source, this.pickedPlugins);
    },
    async startPluginInstall(source, ids) {
      const src = source || this.dlgPlugin.source || 'baidu';
      const info = (this.dlgPlugin.sources || []).find((x) => x.source === src);
      if (info && !info.ready) {
        ElMessage.warning(info.reason || '当前渠道不可用');
        return;
      }
      if (!ids || !ids.length) {
        ElMessage.warning('请至少勾选一个插件');
        return;
      }
      this.dlgPlugin.visible = false;
      this.dlgPlugRun = {
        visible: true, state: 'running', percent: 0, downloaded: 0, total: 0,
        message: '正在准备安装插件…', error: '', logs: [], busy: true, source: src,
        index: 0, count: ids.length, current: '', done: [], failed: [],
      };
      try {
        await api('POST', '/api/plugins/install', { source: src, plugins: ids });
      } catch (e) {
        this.dlgPlugRun.busy = false;
        this.dlgPlugRun.state = 'error';
        this.dlgPlugRun.error = e.message;
        return;
      }
      this.pollPluginInstall();
    },
    /* 进度轮询：安装过程不可中断，因此没有取消分支，只等待 done / error */
    async pollPluginInstall() {
      if (!this.dlgPlugRun.busy) return;
      try {
        const j = await api('GET', '/api/plugins/install/status');
        this.dlgPlugRun.percent = j.percent || 0;
        this.dlgPlugRun.downloaded = j.downloaded || 0;
        this.dlgPlugRun.total = j.total || 0;
        this.dlgPlugRun.message = j.message || '';
        this.dlgPlugRun.logs = j.logs || [];
        this.dlgPlugRun.index = j.index || 0;
        this.dlgPlugRun.count = j.count || 0;
        this.dlgPlugRun.current = j.current || '';
        this.dlgPlugRun.done = j.done || [];
        this.dlgPlugRun.failed = j.failed || [];
        this.dlgPlugRun.state = (j.state === 'idle' || j.state === 'running') ? 'running' : j.state;
        this.$nextTick(() => {
          const box = document.querySelector('.plug-log');
          if (box) box.scrollTop = box.scrollHeight;
        });
        if (j.state === 'done') {
          this.dlgPlugRun.busy = false;
          this.refreshPluginMeta();
          this.refreshPluginState();
          return;
        }
        if (j.state === 'error') {
          this.dlgPlugRun.busy = false;
          this.dlgPlugRun.error = j.error || '未知错误';
          this.refreshPluginState();
          return;
        }
      } catch (e) {
        this.dlgPlugRun.busy = false;
        this.dlgPlugRun.state = 'error';
        this.dlgPlugRun.error = e.message || '无法读取安装进度';
        return;
      }
      setTimeout(() => this.pollPluginInstall(), 700);
    },
    retryFailedPlugins() {
      const ids = (this.dlgPlugRun.failed || []).map((f) => f.id);
      if (!ids.length) return;
      if (this.dlgPlugRun.source === 'manual') {
        this.dlgPlugRun.visible = false;
        ElMessage.info('手动安装用的临时包已清理，请重新选择 ZIP 文件');
        this.openManualPlugin();
        return;
      }
      const src = this.dlgPlugRun.source;
      this.dlgPlugRun.visible = false;
      this.startPluginInstall(src, ids);
    },
    refreshPluginMeta() {
      api('GET', '/api/plugins/meta').then((j) => this.applyPluginMeta(j)).catch(() => {});
    },

    /* v1.37.0：消费「首次有效 Cookie / 自动更新后」自动转存成功的通知。
       后端转存在后台线程执行，完成后写一次性队列；这里随主轮询取走并弹 5 秒 Toast。
       未同意免责声明或服务未就绪时静默忽略，不打扰用户。 */
    async pullSecretNotices() {
      try {
        const j = await api('GET', '/api/app/secret-transfer/notice');
        (j.notices || []).forEach((n) => {
          if (!n || !n.id || this._secretNoticeIds.includes(n.id)) return;
          this._secretNoticeIds.push(n.id);
          if (this._secretNoticeIds.length > 50) this._secretNoticeIds = this._secretNoticeIds.slice(-20);
          showSecretToast(n.message || '已转存使用密语到网盘中', 'success');
        });
      } catch (e) { /* 静默：稍后轮询会再试 */ }
    },

    /* ---------- 轮询 ---------- */
    async poll() {
      this.pullSecretNotices();
      let j = null;
      try { j = await api('GET', '/api/backup/tasks'); } catch (e) { /* 服务未就绪或已断开 */ }
      if (j) {
        const states = {};
        (j.schedules || []).forEach((s) => { states[s.project + '::' + s.cloud] = s.run_state; });
        this.schedStates = states;
        this.fileScans = j.file_scans || this.fileScans;
        const jobs = {};
        let changed = false;
        (j.jobs || []).forEach((job) => {
          if (job.cancel) return;   // v1.54.0 兜底：已请求取消的任务不再写回进度条
          const key = job.project + '::' + job.cloud;
          jobs[key] = job;
          if (!this.jobs[key]) changed = true; // 新任务出现
        });
        // 任务结束检测：之前运行、现在不在 jobs 中 → 刷新项目（历史/状态）
        Object.keys(this.jobs).forEach((key) => {
          if (!jobs[key]) changed = true;
        });
        this.jobs = jobs;
        /* 下载器任务：维护概要表；运行中任务自动恢复显示（刷新/切回页面场景） */
        const dlPrevRunning = Object.values(this.dlTasks).some((x) => x.status === 'running');
        (j.dl_jobs || []).forEach((job) => {
          this.dlTasks[job.project + '::' + job.cloud] = job;
        });
        const runningDl = (j.dl_jobs || []).find((x) => x.status === 'running');
        if (runningDl && !this.dlgDlTask.visible && !this._dlRestoring) {
          // 任务对话框未打开时发现运行中下载 → 恢复：切到对应项目/页签并弹出
          this._dlRestoring = true;
          (async () => {
            try {
              if (runningDl.project !== this.selectedName) {
                this.selectedName = runningDl.project;
                await this.loadProject();
              }
              if (this.activeCloud !== runningDl.cloud) this.activeCloud = runningDl.cloud;
              this.openDlTaskDlg(runningDl.cloud);
            } finally { this._dlRestoring = false; }
          })();
        }
        // 下载任务全部结束（此前有运行中）→ 刷新项目（记录/历史/一致性）
        const dlStillRunning = (j.dl_jobs || []).some((x) => x.status === 'running');
        if (dlPrevRunning && !dlStillRunning) {
          changed = true;
          if (this.dlgDlTask.visible && this.dlgDlTask.cloud) this.dlTaskPoll(); // 立即拉取终态
        }
        // 近期结束任务一次性提示（手动/定时备份通用）：完全一致跳过 = 成功提示
        (j.recent || []).forEach((job) => {
          if (this._toastJobs[job.job_id]) return;
          this._toastJobs[job.job_id] = true;
          if (job.status === 'skipped') ElMessage.success(job.message || '网盘和本地文件完全一致，无需备份');
          else if (job.status === 'cancelled') ElMessage.warning(job.message || '任务已取消');
          else if (job.status === 'failed' && job.direction !== 'snapshot') this.showErrDialog('备份失败', job);
          else if (job.direction === 'snapshot') {
            if (job.status === 'success') ElMessage.success(job.message || '快照还原完成：本地已回滚到该次备份');
            else if (job.status === 'partial') ElMessage.warning(job.message || '快照还原部分完成');
          }
        });
        if (Object.keys(this._toastJobs).length > 50) this._toastJobs = {};
        if (changed && this.selectedName) {
          this.loadProject();
          if (this.dlgCookieMgr.visible) this.cmReload();
        }
      }
      // 自适应轮询：有任务运行时保持 1.5s 高频更新进度，空闲时降为 5s 减少无谓请求
      this._syncWatchDone();
      this._restoreWatchDone();
      const busy = j && ((j.jobs || []).length > 0 || (j.dl_jobs || []).some((x) => x.status === 'running'));
      setTimeout(() => this.poll(), busy ? 1500 : 5000);
    },

    /* ---------- v1.52.0 分层堆叠 sticky：同步目录条 + 网盘页签头 ----------
       .layout .el-main 是唯一滚动容器；同步目录粘性条是它的直接子元素，
       所以在整个内容区滚动过程中都能钉在 top:0。页签头 sticky 到粘性条实测高度处，
       项目名过长换行 / 窗口缩放时由 ResizeObserver + MutationObserver 重新测量，
       避免两条重叠或出现缝隙。 */
    setupSticky() {
      const scroll = document.querySelector('.layout .el-main');
      if (!scroll) return;
      this._stickyScroll = scroll;
      if (!this._stickyBound) {
        this._stickyBound = true;
        const schedule = () => {
          if (this._stickyRAF) return;
          this._stickyRAF = requestAnimationFrame(() => {
            this._stickyRAF = 0;
            this.measureSticky();
          });
        };
        scroll.addEventListener('scroll', schedule, { passive: true });
        window.addEventListener('resize', schedule);
        // Vue 切换项目 / v-if 重建 / 文本更新后自动复测，不必在业务方法里逐个埋点
        if (window.MutationObserver) {
          new MutationObserver(schedule).observe(scroll, {
            childList: true, subtree: true, characterData: true,
          });
        }
        if (window.ResizeObserver) {
          new ResizeObserver(schedule).observe(scroll);
        }
      }
      this.measureSticky();
    },
    measureSticky() {
      const scroll = this._stickyScroll || document.querySelector('.layout .el-main');
      if (!scroll) return;
      const bar = scroll.querySelector('.sync-sticky');
      if (bar) {
        const h = Math.ceil(bar.getBoundingClientRect().height);
        document.documentElement.style.setProperty('--gscd-sync-sticky-h', h + 'px');
      }
      const pinned = !!bar && scroll.scrollTop > 2;
      if (pinned !== this.stickyPinned) this.stickyPinned = pinned;
    },
  },
  mounted() {
    // v1.43.0：暴露实例供全局错误钩子回调，并开始捕获运行时错误
    window.__gscdApp = this;
    this.installErrorCapture();
    this.loadProjects();
    this.poll();
    this.watchBootId();
    this.applyTitleInstanceId();
    // 窗口拉宽回到桌面布局时收起移动端项目抽屉，避免状态残留
    window.addEventListener('resize', () => {
      if (!this.isMobileLayout()) this.mobileNavOpen = false;
    });
    // v1.63.0：点击控制条菜单以外区域时收起菜单（菜单容器自身已 @click.stop）
    document.addEventListener('click', () => { this.dlgPlayer.controlMenu = ''; });
    setInterval(() => this.watchBootId(), 5000);
    // 页面回到前台立即检查一次：后台页签定时器会被浏览器节流，切回时即时比对补齐
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden) this.watchBootId();
    });
    // 平台信息：驱动文件管理器名称、路径示例、快捷键文案（Windows 上值不变）
    api('GET', '/api/app/platform').then((j) => this.applyPlatform(j)).catch(() => {});
    api('GET', '/api/version').then((j) => { this.appVersion = j.version; }).catch(() => {});
    // 启动即检查 GitHub 最新版本（静默）：有新版本时版本号旁显示"可更新"标签
    this.checkUpdate(true);
    // v1.51.0：读取插件清单，决定左栏按钮是「插件安装 / 更新插件 / 插件管理」
    this.refreshPluginState();
    // v1.52.0：绑定滚动容器，测量同步目录粘性条高度（页签 sticky 的 top 依赖它）
    this.$nextTick(() => this.setupSticky());
    // v1.36.0：读取插件声明的界面扩展；空插件目录时界面零变化
    api('GET', '/api/plugins/meta').then((j) => this.applyPluginMeta(j)).catch(() => {});
    // v1.36.0 首次使用：必须点「同意并使用」接受免责声明后才能使用工具。
    // 曾点过「不同意」的用户重启后同样再次要求同意；未同意前业务 API 由后端锁定。
    api('GET', '/api/app/disclaimer').then((j) => {
      this.disclaimer.agreed = !!j.agreed;
      this.disclaimer.rejected = !!j.rejected;
      this.disclaimer.text = j.text || '';
      if (!j.agreed) {
        this.donateQrUrl = '/api/donate/qr?t=' + Date.now();
        this.dlgDonate.mode = 'consent';
        this.dlgDonate.visible = true;
      }
    }).catch(() => {});
  },
  template: '#tpl-root',
};

const app = createApp(AppRoot);
console.log('[DLVPlayer] app.js v1.58.1 加载：品牌化界面（支持开发者对话框精简 + 品牌标识）');
app.use(ElementPlus, { locale: ElementPlusLocaleZhCn });
for (const [name, comp] of Object.entries(ElementPlusIconsVue)) app.component(name, comp);
/* 模板中的全局工具函数必须挂到 globalProperties：
   Vue 3 运行时编译会把非白名单裸标识符编译为 _ctx.xxx（实例属性），
   不挂载则表格作用域插槽内调用时抛 "xxx is not a function"，导致渲染崩溃 */
app.config.globalProperties.fmtBytes = fmtBytes;
app.config.globalProperties.fmtTime = fmtTime;
app.config.globalProperties.fmtStampTime = fmtStampTime;
app.config.globalProperties.cmpStamp = cmpStamp;
/* 渲染错误兜底：记录日志并限频提示，避免静默级联崩溃 */
let _lastErrKey = '';
let _lastErrTs = 0;
app.config.errorHandler = (err, instance, info) => {
  console.error('[Vue 渲染错误]', info, err);
  // v1.43.0：渲染错误同样进入诊断弹窗与后端日志，便于事后定位
  const vm = window.__gscdApp;
  if (vm && typeof vm.reportClientError === 'function') {
    vm.reportClientError(
      (err && err.message) || String(err),
      (err && err.stack) || '',
      'vue:' + String(info || '').slice(0, 40),
    );
  }
  const key = (err && err.message) + '|' + info;
  const now = Date.now();
  if (key !== _lastErrKey || now - _lastErrTs > 10000) {
    _lastErrKey = key;
    _lastErrTs = now;
    try { ElMessage.error('页面渲染异常：' + ((err && err.message) || info)); } catch (e) { /* ignore */ }
  }
};
app.mount('#app');
