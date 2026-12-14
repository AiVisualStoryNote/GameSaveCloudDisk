# macOS 跨平台支持技术方案（实验性改造）

> 文档性质：**实验方案 + 改造实施记录**。  
> **版本号沿革提示（2026-12-14 补注）**：第 9～12 章的实测记录发生在版本号临时为 `v1.65.0` 的阶段；后按用户要求
> **回退到 `v1.64.0`**（与 Windows 对齐——纯平台适配不升版本号，见[规范文档第 3 章](12-macOS与Windows双平台版本_tag与发版规范.md)）。
> 因此文中出现的 `DLVPlayer_macOS_v1.65.0_*`、`GameSaveCloudDisk_Plugin_ffmpeg_macos_arm64_v1.65.0.zip` 等文件名，
> **现均对应 `v1.64.0`**；体积、条目数、结论与改造点不变。当前版本、tag 与发版规范以第 12 号文档为准。
> 本次改造约束（用户明确要求）：
> 1. **不升级任何版本号**：不新建 `.versions/<版本号>.json`，不改 `README.md` 版本徽章 / 当前版本行，不改任何程序内版本常量。
> 2. **不提交代码、不打包、不发布 Release**；改造完成后由用户本机实测，确认无误后再决定是否正式发版。
> 3. **不破坏 Windows 现有功能**：所有 Windows 分支保持原行为，Mac 分支以「新增路径」方式加入，禁止原地替换 Windows 逻辑。
> 4. **DLSS 5 插件不参与 Mac 移植**：该插件依附 Magpie / D3D12 / `nvngx_dlssnr.dll` / `gscd_filter.exe`，属 Windows 专属；Mac 端直接跳过加载与展示，不做降级模拟。

---

## 1. 工程架构速览（以代码为准）

| 层 | 入口 / 目录 | 说明 |
|---|---|---|
| Windows 启动器 | `launcher/launcher.py` → `DLVPlayer启动器.exe` | PyInstaller onefile；COM 创建 `.lnk` 桌面快捷方式；转发到 `一键启动.bat` |
| Windows 启动脚本 | `一键启动.bat` | 定位 `python/python.exe` → 运行 `runtime_guard.py` → `open_page.py --probe` → `passion/run.py` |
| 服务入口 | `passion/run.py` | uvicorn 监听 `127.0.0.1:8765`，后台线程调用 `open_page.open_page()` |
| Web 服务 | `passion/app/main.py` | FastAPI，10 个 `/api` 路由 + `StaticFiles` 挂载 `passion/web/` |
| 业务核心 | `passion/app/core/` | 备份引擎、三网盘 provider、下载器、播放器辅助、凭据加密、调度、插件、更新 |
| 前端 | `passion/web/` | Vue 3 + Element Plus（vendored，运行时模板编译），`app.js` 约 6100 行 |
| 插件 | `plugins/` | `dlss5`（Win 专属）、`cast_tv`、`iqiyi`、`kpkuang`、`ffmpeg`（资源插件） |
| 打包 / 发布 | `pack_release.py` / `release_publish.py` | Windows 工具包 + 独立插件包 + GitHub Release |
| 用户数据 | `save_proj/` | 唯一用户数据根（项目记录、Cookie 密文、密钥、日志），被 `.gitignore` 忽略 |

**关键事实**：服务本身是纯 HTTP 本地服务，前端是标准浏览器页面，网盘 / 下载逻辑基于 HTTP + Cookie，凭据用 Fernet 加密落盘 —— 这些**天然跨平台**。真正阻断 Mac 的是「Win32 API 直接调用」「Windows 运行时布局」「路径分隔符硬编码」「`.exe/.bat` 启动链」四类问题。

---

## 2. Windows 依赖全景清单（代码级）

### 2.1 致命级：在 Mac 上会直接导入失败 / 崩溃

| # | 位置 | 问题 | Mac 后果 |
|---|---|---|---|
| F1 | `passion/app/core/explorer.py:7` | `import winreg` 模块顶层导入 | `main.py` 导入 `api.explorer` 时 `ModuleNotFoundError`，**服务完全起不来** |
| F2 | `passion/app/core/explorer.py:11` | `k32 = ctypes.windll.kernel32` 模块顶层执行 | Mac 无 `ctypes.windll`，同上崩溃 |
| F3 | `passion/app/core/update.py:1005` | `subprocess.CREATE_NO_WINDOW` 直接取属性 | Mac 上该属性不存在，触发更新时 `AttributeError` |
| F4 | `passion/app/core/downloader/engine.py:105-108` | ffmpeg 候选只找 `ffmpeg.exe` | Mac 上永远找不到 ffmpeg，DASH/HLS 合并与转码功能失效 |
| F5 | `passion/app/api/explorer.py:84` | `subprocess.Popen(["explorer", path])` | 「打开目录」按钮无效 |
| F6 | `passion/web/app.js:4699-4707,4714,4628-4629` | `slice(0,3)` 当盘符、`split('\\')` 拆路径 | Mac 路径 `/Users/...` 被截成 `/Us`，面包屑 / 返回上级 / 定位父目录全错 |
| F7 | `launcher/launcher.py:12-193` | 全量依赖 `ctypes.windll.ole32/shell32/user32`、`cmd.exe`、`一键启动.bat` | Mac 无法双击启动 |
| F8 | `一键启动.bat` 全文 | `python\python.exe`、`errorlevel`、`pause`、`%~dp0` | Mac 无 cmd 解释器 |
| F9 | `passion/app/core/plugins/__init__.py:559` | `LOCALAPPDATA` 缺失时退回 `~/AppData/Local` | 插件配置写到不存在的 Windows 风格目录（不崩但语义错） |
| F10 | `passion/app/core/update.py:103`、`plugin_install.py:52,708`、`pack_release.py:470,549` | 工作目录用 `os.environ.get("TEMP", ROOT)` | Mac 上 `TEMP` 通常为空 → 写进只读 `.app` 包 / 工程根 |

### 2.2 功能级：可运行但功能异常 / 体验错误

| # | 位置 | 问题 | 处理策略 |
|---:|---|---|---|
| 11 | `passion/open_page.py:45-158` | `EnumWindows`/`SetForegroundWindow`/`keybd_event` 聚焦页签 | Mac 直接走 `webbrowser.open` 新页签；聚焦能力降级，不阻断 |
| 12 | `passion/open_page.py:179-191` | `taskkill /T /F` | Mac 用 `os.kill(pid, SIGTERM)`（仅在内置 Chromium 路径使用，而 Mac 默认禁用该路径） |
| 13 | `passion/app/core/embedded_browser.py:86-121,104,913,1150` | 只找 `chrome-win64/chrome.exe`、系统候选是 `C:\Program Files...`、提示语写「运行 下载内置浏览器.bat」 | Mac 默认强制 `system_default` 模式，完全跳过内置 Chromium 下载 / 预热 / 检测 |
| 14 | `passion/app/api/misc.py:245` | `platform` 只有 `windows` / `unsupported` | 返回 `macos` + 架构，供前端切换文案 |
| 15 | `passion/app/core/display_settings.py:59,166` | 非 Windows 返回空显示器列表 | 保留；前端按 `platform` 隐藏 / 禁用多屏设置，避免空下拉误导 |
| 16 | `passion/app/config.py:132-135` | `attrib +h .versions` | 加 `sys.platform` 守卫；Mac 目录本身以 `.` 开头天然隐藏 |
| 17 | `passion/app/core/project_store.py:274-283` | `attrib +h` 隐藏时间戳目录 | 同上；目录名已以 `.` 开头 |
| 18 | `passion/app/core/downloader/engine.py:750` | yt-dlp `windowsfilenames=True` | Mac 改 False（Windows 分支保持 True） |
| 19 | `passion/app/api/plugins.py:202`、`plugins/__init__.py:554` | 文档串写 `%LOCALAPPDATA%` | 更新注释，逻辑走新抽象层 |
| 20 | `passion/web/index.html:733,742,759,763,769` | 「Windows 资源管理器」「此电脑」「D:\Games\Saves」硬编码 | 改为平台驱动文案 |
| 21 | `passion/web/app.js:2099-2172,3882-3918` | 快捷键只看 `ev.code`，录制到 `MetaLeft` 显示不友好 | Mac 上把 `MetaLeft/MetaRight` 显示为 ⌘，组合键统一抽象 |
| 22 | `passion/web/style.css:56,77,138,158,213` 等 | 字体栈以 Segoe UI / Microsoft YaHei / Consolas 为主 | 追加 `-apple-system` / `PingFang SC` / `SF Mono` / `Menlo`，Windows 保持原优先顺序 |
| 23 | `index.html:7` | favicon 仅 `.ico` | 补 `.png`（不改 `.ico`，Windows 不受影响） |
| 24 | `plugins/dlss5/*` | Magpie / D3D12 / nvngx_dlssnr.dll / `gscd_filter.exe` / UIA 全 Win32 | **本次明确跳过**：Mac 端不加载该插件、插件管理器不展示其安装/更新项 |
| 25 | `plugins/cast_tv/*` | SSDP 组播 + 临时 HTTP 服务 | 代码平台无关；Mac 14+ 可能弹「本地网络」权限、防火墙入站提示，需在 UI 提示，不改代码逻辑 |
| 26 | `plugins/iqiyi/*`、`plugins/kpkuang/*` | 仅站点声明 + 网络请求 | 完全平台无关，零改动 |

### 2.3 发布链路级（本次不产出 Mac 发布包，但方案需明确）

| # | 位置 | 问题 |
|---:|---|---|
| 27 | `pack_release.py:51,57-66,214,520-539,634-637` | 产物名 `DLVPlayer启动器.exe`、`一键启动.bat`、`python/python.exe` 全硬编码；缺 EXE 直接报错退出 |
| 28 | `pack_release.py:382-393,415-457,496-516` | 插件包 / 清单无 `platform` / `arch` 维度；同一版本无法同时带 arm64 与 x86_64 ffmpeg |
| 29 | `passion/app/core/update.py:907-969` | 部署脚本是 GBK 编码 `.bat`，用 `robocopy` / `copy` / `tasklist` / `start` |
| 30 | `release_publish.py:70-87` | Release 说明写死「双击 exe」「7-Zip/WinRAR」 |
| 31 | `.gitignore` | 忽略 `plugins/ffmpeg/ffmpeg.exe`，未忽略 Mac 二进制名 |

---

## 3. Mac 支持技术方案

### 3.1 总体策略：一层平台抽象 + 多条新分支

```
┌───────────────────────────────────────────────────────────┐
│  前端 Vue（平台文案 / 路径解析 / 快捷键）                  │
└──────────────────────┬────────────────────────────────────┘
                       │ HTTP /api
┌──────────────────────▼────────────────────────────────────┐
│  FastAPI 业务层（绝大多数代码零改动）                       │
│  ├─ 备份 / 网盘 / 下载 / 播放 / 插件 / 凭据  ← 平台无关      │
│  └─ explorer / browser / update / ffmpeg  ← 走 platform_compat │
└──────────────────────┬────────────────────────────────────┘
                       │
┌──────────────────────▼────────────────────────────────────┐
│  passion/app/core/platform_compat.py（新增）                │
│  IS_MAC / IS_WINDOWS / ARCH / no_window_flags()            │
│  temp_root() / plugin_state_root() / ffmpeg_candidates()    │
│  open_local_dir() / plugin_supported() / hide_dir()         │
└──────────────────────┬────────────────────────────────────┘
                       │
   Windows 原路径             macOS 新路径
   python/python.exe          .venv/bin/python 或 python/bin/python3
   一键启动.bat                一键启动_mac.command
   DLVPlayer启动器.exe         DLVPlayer.app（后续）/ .command（本次）
```

**原则**：`platform_compat.py` 中 Windows 分支逐字保留现有行为；Mac 分支只在新平台生效。任何共享函数若返回值影响 Windows，必须先跑 Windows 回归。

### 3.2 Python 运行时（M 系列 + Intel）

调研结论（官方文档 / 开源项目）：
- **python-build-standalone**（Astral，MPL-2.0）提供可再分发、可放任意路径的自包含 CPython，覆盖 `aarch64-apple-darwin`（macOS 11+）与 `x86_64-apple-darwin`（macOS 10.15+），3.11–3.16 均可：[文档](https://docs.astral.sh/python-build-standalone/)。
- **BeeWare Briefcase** 可把 Python 项目打包为 `.app` / DMG，支持 `universal_build`（同时含 x86_64 + arm64），但 ad-hoc 签名仅本机可用，分发需开发者证书 + 公证：[文档](https://briefcase.beeware.org/en/v0.3.16/reference/platforms/macOS/app.html)。

本次（实验阶段）采用**三级探测**而非直接绑定单一运行时：

1. 工程内 `python/bin/python3`（与 Windows 的 `python/python.exe` 对称，供后续放 python-build-standalone 解压包）；
2. 工程内 `.venv/bin/python`（由 bootstrap 脚本用系统 `python3` 创建，安装 `passion/requirements.txt`）；
3. 系统 `python3`（PATH 查找）。

`一键启动_mac.command` 流程：
```
cd 脚本所在目录
若 python/bin/python3 存在 → 用它
否则若 .venv/bin/python 存在 → 用它
否则 → python3 -m venv .venv && .venv/bin/pip install -r passion/requirements.txt
运行 passion/runtime_guard.py（Mac 分支：若 site-packages 结构不同则只做依赖探测、不回滚）
运行 passion/open_page.py --probe（纯 HTTP，跨平台）
运行 passion/run.py（uvicorn）
```
所有分支都保留「关闭终端窗口即停止服务」的语义，与 Windows 一致。

> **架构**：M 系列与 Intel Mac 用**同一份纯 Python 代码**；只有 `curl_cffi`、`cryptography`、ffmpeg 等原生二进制需要按架构分装。python-build-standalone 按 `arm64` / `x86_64` 各取一份；如需单包双架构，可用 `lipo -create` 合成 universal ffmpeg，Python 运行时本身不做 fat（会因架构不一致导致扩展模块错配）。

### 3.3 用户数据位置

- **源码/实验运行**：继续使用工程根 `save_proj/`，与 Windows 完全一致，方便用户在两台机器间用「导出/导入」迁移数据。
- **后续 .app 分发**：`save_proj/` 必须放到 `.app` 之外，推荐 `~/Library/Application Support/GameSaveCloudDisk/`；工程内通过 `config.SAVE_PROJ_DIR` 单点切换，禁止散落路径判断。
- 插件私有配置：`LOCALAPPDATA` → `~/Library/Application Support/GameSaveCloudDisk/plugins`（Windows 分支不变）。

### 3.4 本地资源管理器（最大功能差异点）

Mac 没有盘符。方案：`core/explorer.py` 顶层去掉 `winreg` / `ctypes.windll`，改为延迟导入；`list_drives()` 按平台分支：

- Windows：原逻辑逐字保留（`GetLogicalDrives` + 注册表 Shell Folders）。
- macOS：
  - `/` → `{letter: "启动磁盘", path: "/", label: "Macintosh HD", type: "固定磁盘", removable: false}`
  - `Path.home()` → `{letter: "~", path: 家目录绝对路径, label: "个人", type: "固定磁盘"}`
  - 遍历 `/Volumes/` 下所有挂载点（排除 `.DS_Store`），`letter` 用卷名，`type: "外置磁盘"/"网络卷"`，`removable` 按挂载属性判断；
  - `user_dirs()` 用 `~/Desktop`、`~/Downloads`、`~/Pictures`、`~/Movies`、`~/Documents`、`~/Music`，存在才返回。
- 字段契约 `{letter,path,label,type,removable}` **保持不变**，前端无需为数据结构分叉。

`open-dir`：Windows 仍 `explorer <path>`；Mac 用 `open <path>`（`subprocess.Popen(["open", str(p)])`），文件项目也支持。

前端路径解析改为**分隔符自适应**：
```js
function splitNativePath(p) {
  const win = /^[A-Za-z]:[\\/]/.test(p) || (!p.startsWith('/') && p.includes('\\'));
  const sep = win ? '\\' : '/';
  // win: 根 = p.slice(0,3)；posix: 根 = '/'
  // 返回 [{label, path}, ...]，向上取 parent 同样按 sep 计算
}
```
`expCrumbSegments()` / `expUp()` / `openExplorer()` 的父目录计算统一走该函数；根标签由 `isMac` 决定（「此电脑」/「启动磁盘」）。

### 3.5 ffmpeg（两条完全隔离的链路）

> 补充需求（2026-12-13）：Mac 用户**不应自行安装 FFmpeg**，应随工具预先配置好；
> 首次启动必须检查预置组件与本机环境是否匹配，不匹配则告知并自动下载，
> 失败要给出清晰错误与可操作建议。完整方案与实测见 **第 9 章**。
>
> ⚠️ **本节后半段与第 9 / 11 章的「Mac FFmpeg 内置在本体包、不走插件渠道」结论已被第 12 章修订**：
> Mac 的 FFmpeg 现在同样是**独立插件包**（第 4 个，id `ffmpeg_macos_<arch>`），本体包不再内嵌
> 任何 FFmpeg 二进制 / wheel；首次启动改为自动装配该插件包，仍无需用户手动安装。
> 本节与第 9、11 章作为历史方案记录保留，最终以 **第 12 章** 为准。

- **Windows 链路（原样保留，一个字节不改）**：
  `ffmpeg.exe` 是独立插件包，由发布者放网盘分享目录、用户在界面按需转存安装；
  工具包不含 `plugins/` 与 `ffmpeg/`。`engine._find_ffmpeg()` 顺序：
  `plugins/ffmpeg/ffmpeg.exe` → `ffmpeg/ffmpeg.exe` → `ffmpeg.exe` → `python/ffmpeg.exe`。
- **macOS 链路（独立新增）**：
  - 依赖层用环境标记锁定 `imageio-ffmpeg==0.8.2; sys_platform == "darwin"`；
    pip 按 arm64 / x86_64 自动选 wheel，wheel 内自带原生 Mach-O FFmpeg。
  - 发布包可在顶层 `macos_assets/ffmpeg/` 预置两份 wheel（离线开箱即用）；
    该目录**不在** `pack_release.py` 的 `TOOL_COPY_TOP` 中，绝不进入 Windows 工具包。
  - `一键启动_mac.command` 调用 `passion/macos_ffmpeg_check.py` 做架构 + 可执行性实测；
    不适配/缺失时自动按镜像顺序下载匹配架构 wheel，SHA256 校验后落盘到
    `~/Library/Application Support/GameSaveCloudDisk/ffmpeg/ffmpeg`。
  - `platform_compat.ffmpeg_candidates()` 把该托管路径放在 Mac 分支首位，
    其后仍是 `plugins/ffmpeg/ffmpeg*`、`/opt/homebrew/bin/ffmpeg`、`/usr/local/bin/ffmpeg`、
    `shutil.which("ffmpeg")`；`engine._find_ffmpeg()` 与 `reset_ffmpeg_cache()` **本轮无需改动**
    （上一轮 macOS 适配已把前者改为调用 `platform_compat.ffmpeg_candidates()`）。
  - Mac 插件管理器不再展示 `ffmpeg` 条目，避免误导用户去转存 Windows 的 `ffmpeg.exe` 包。
- yt-dlp `windowsfilenames` 按平台设置为 `True/False`。
- 原「ffmpeg 插件包按平台命名 / 清单加 `platform`+`arch`」的设想**不再用于 Mac**：
  Mac 走内置二进制，不新增任何插件包、不改插件清单结构、不改插件版本号。

### 3.6 浏览器

- Mac 启动即把 `browser_mode.json` 的 `mode` 视为 `system_default`（不写文件、只在 `open_page()` 分支判断 `IS_MAC` 后直接 `webbrowser.open`），跳过下载 Chrome for Testing、预热、能力检测、白屏兜底、`taskkill` 等整条 Windows 专用链。
- `profile_dir()` / `resolve()` 等函数保留，Windows 行为不变；错误提示中的「运行 下载内置浏览器.bat」在 Mac 分支改为「请安装任意现代浏览器」。
- 页面聚焦：Mac 无等效 Win32 枚举接口，直接新开页签；这是可接受的降级（Windows 上「已打开则聚焦」是增强项，不是功能依赖）。

### 3.7 自动更新

- 实验阶段：Mac 源码运行 `config.PACKAGED=False`，`_require_packaged()` 已阻止自动更新，保持「提示用 Git 拉取」。
- 代码层面仍做平台分支，防止后续 Mac 打包后崩溃：
  - `TEMP` → `temp_root()`（Windows 仍优先 `TEMP`；Mac 用 `tempfile.gettempdir()`，尊重 `TMPDIR`）；
  - `_write_updater_bat()` 拆成 `_write_updater_script()`：Windows 生成 GBK `.bat`，Mac 生成 UTF-8/LF `updater.sh`。实际实现用 `mkdir -p` + `tar cf - . | tar xf -` 逐项覆盖目录、用 `cp -f` 覆盖文件（**不做任何镜像删除**，避免误删 `save_proj`），等待 PID 用 `kill -0`，重启用 `nohup sh "$INST/一键启动_mac.command" &`；
  - `trigger_restart()`：`cmd /c` + `CREATE_NO_WINDOW|CREATE_NEW_PROCESS_GROUP` → `/bin/sh` + `start_new_session=True`。
- `.app` 场景的正确顺序应为：下载 → 解压到 staging → 退出旧进程 → 备份旧 bundle → `mv` 新 bundle 到位 → 重启 → 清理 staging（POSIX 下可直接 rename 已运行 bundle，但签名失效风险需公证后验证）。本次不实施。

### 3.8 插件

- 新增 `plugin_supported(pid)`：Mac 上 `dlss5` 返回 False；`load()` 与 `plugin_install._local_plugins()` / `install_sources()` 统一过滤。
- `cast_tv`：代码不改；文档中提示 Mac 用户首次投屏需在「系统设置 → 隐私与安全性 → 本地网络」允许，并允许防火墙入站。
- `iqiyi` / `kpkuang` / `ffmpeg`（资源声明）：平台无关。

### 3.9 前端文案 / 样式 / 快捷键

- `data` 增加 `isMac`（由 `navigator.platform/userAgent` 判断）与 `dlgExplorer.rootLabel`。
- 平台化文案：根标签、「打开目录」按钮 title（资源管理器 / 访达）、路径输入 placeholder、显示器设置不可用提示、更新后重启提示（`DLVPlayer启动器.exe` → `一键启动_mac.command` / `DLVPlayer.app`）。
- 快捷键：播放器自身的 Space / 方向键 / F / Esc 与平台无关，无需改动；插件热键录制面板不显示 DLSS 5（Mac 已过滤），因此 **本轮未改 `MetaLeft` 显示逻辑**。仅把安装完成提示里的 `Ctrl+F5` 按平台改为 `⌘+Shift+R`。
- 字体：新增 `--font-ui` / `--font-mono` CSS 变量并把多处以 `Consolas` 硬编码的样式收敛到变量。实际变量值为 `"SF Mono", Menlo, Monaco, Consolas, ...`：Windows 如果装了 SF Mono / Menlo 会优先于 Consolas，视觉差异极小但**不是严格意义的“优先级完全不变”**；如需严格回归可把 `Consolas` 提到变量首位。
- favicon：新增 `.png` 引用（保留 `.ico`，资源 `passion/web/assets/brand/dlvp_icon.png` 已存在）。

---

## 4. 逐文件改造清单

| 文件 | 改动摘要 | Windows 影响 |
|---|---|---|
| `passion/app/core/platform_compat.py`（新增） | 平台常量与统一助手；`mac_ffmpeg_binary()` 与 Mac 分支候选首位（第 9 章） | 无（新文件；Windows 分支逐字未变） |
| `passion/app/core/explorer.py` | 去掉顶层 winreg/windll；Mac 分支卷枚举与用户目录；`_entry_info` 隐藏属性跨平台 | 原逻辑保留 |
| `passion/app/api/explorer.py` | `open-dir` 调 `platform_compat.open_local_dir()` | 仍调 explorer |
| `passion/app/config.py` | `attrib` 加平台守卫；`SAVE_PROJ_DIR` 支持环境变量覆盖（供 .app） | 默认值不变 |
| `passion/app/core/project_store.py` | `_hide_windows` 加平台守卫 | 不变 |
| `passion/app/core/plugins/__init__.py` | `state_root()` Mac → `~/Library/Application Support/...`；`load()` 过滤不支持插件；**修复 `from . import platform_compat` 相对导入层级错误**（应为 `from .. import`，原写法会让插件加载 100% 失败） | 不变（修复后 Windows 插件加载恢复） |
| `passion/app/core/plugin_install.py` | `TEMP` → `temp_root()`；本地插件扫描过滤；**Mac 分支额外隐藏 `ffmpeg` 条目**（内置二进制已提供，清单里的 ffmpeg 描述的是 Windows 插件包） | 不变（过滤仅在 `IS_MAC` 时生效） |
| `passion/app/core/data_transfer.py`（审计后新增） | `_safe_target()` 按 `PurePosixPath` 拆 ZIP 条目路径，替代原来 `"/" → "\\"` 的 Win-only 写法 | Windows 上仍拼出 `a\b`，路径穿越防护更强 |
| `passion/app/api/plugins.py` | 文档串更新；无逻辑变更 | 无 |
| `passion/app/core/downloader/engine.py` | ffmpeg 候选扩展；`windowsfilenames` 平台化 | 不变 |
| `passion/app/core/update.py` | `TEMP` → `temp_root()`；部署脚本平台分支；`trigger_restart` 平台分支 | 不变 |
| `passion/open_page.py` | Mac 走默认浏览器；`_kill_browser_tree` 用 kill；`BROWSER_CLASSES` 仅 Windows 使用 | 不变 |
| `passion/app/core/embedded_browser.py` | Mac 候选与提示语；`CHROME_ZIP_NAME` 平台化（不下载）；`launch()` 提示改文案 | 不变 |
| `passion/app/api/misc.py` | `platform` 返回 `macos` + 架构；新增 `/api/app/platform` | 仍返回 `windows` |
| `passion/app/core/display_settings.py` | 保持非 Windows 返回空；补注释 | 无 |
| `launcher/launcher_macos.py`（新增） | Mac 启动器：探测运行时 / 可选 bootstrap / 调用 `一键启动_mac.command` | 无 |
| `一键启动_mac.command`（新增，可执行） | Mac 一键启动脚本；**增加系统 python3 ≥3.10 前置检查**；依赖自检后调用 FFmpeg 首次启动检查（退出码 3 = 用户选择退出） | 无 |
| `passion/bootstrap_macos.py`（新增） | 创建 `.venv` + 按锁定 requirements 安装依赖；**增加 Python ≥3.10 检查** | 无 |
| `passion/app/core/macos_ffmpeg.py`（第 9 章新增） | Mac 专用 FFmpeg 供给：架构识别、可执行性实测、离线 wheel/镜像下载、SHA256 校验、托管落盘 | 无（仅 darwin 调用） |
| `passion/macos_ffmpeg_check.py`（第 9 章新增） | 终端交互检查器：告知、自动下载、失败原因与处置建议、重试/降级/退出选择 | 无 |
| `passion/requirements.txt`（第 9 章追加） | 追加带 `sys_platform == "darwin"` 标记的 `imageio-ffmpeg==0.8.2` | Windows 上 pip 直接跳过该行 |
| `macos_assets/ffmpeg/`（第 9 章新增） | 双架构离线 wheel + `THIRD_PARTY_NOTICES.md`（GPL 源码义务与校验值） | 顶层目录，不在工具包 `TOOL_COPY_TOP` 内 |
| `.gitignore`（审计后新增） | 忽略 `.venv/` 与 Mac 版 ffmpeg 二进制名 | 原有忽略规则不变 |
| `passion/web/app.js` | 路径 helpers、平台文案、快捷键、favicon 容错 | Windows 路径解析保持原结果 |
| `passion/web/index.html` | 平台化文案占位、favicon `.png` | 显示不变 |
| `passion/web/style.css` | Apple 字体栈 | Windows 字体优先级不变 |
| `docs/10-macOS跨平台支持技术方案.md`（本文档） | 方案 + 实施记录 | 文档 |

---

## 5. 验证清单（用户实测前请按此顺序）

### 5.1 Mac（Apple Silicon，本次环境 Darwin/arm64）
1. `chmod +x 一键启动_mac.command` 后双击 / 终端运行，观察终端输出「服务已启动」且浏览器自动打开 `http://127.0.0.1:8765/`。
2. 首次同意免责声明 → 项目列表 → 新建项目 → 本地目录对话框：
   - 左侧出现「启动磁盘 / 个人 / /Volumes 卷」，可逐级进入 `/Users/...`；
   - 面包屑、返回上级、输入绝对路径定位均正确；
   - 「打开目录」在访达中打开正确路径。
3. 百度 / 夸克 / 迅雷任一家填 Cookie → 立即备份 → 一致性对比 → 还原历史快照（网络依赖真实账号）。
4. **FFmpeg 首次启动检查**：双击启动时终端应打印「FFmpeg 组件环境检查」→ 架构（arm64）→「预置组件适配当前环境，已就绪：ffmpeg version 9.0」→「FFmpeg 已就绪」。不需要任何手动安装或插件转存。
5. 视频下载器：粘贴 B 站单视频 + 列表 → 下载 → 已下载记录 → 播放器播放 / 跳过区域 / 标签；HLS / m3u8 合并、DASH 音视频合并、编码不兼容转码应直接可用（第 9 章已实测 libx264 / aac / hls demuxer / https 协议与真实转码）。
6. 插件页：不出现 DLSS 5，也不出现「FFmpeg 转码组件」（Mac 已内置）；爱奇艺 / 看片狂人 / 投屏 TV 可正常安装与显示。
7. 投屏 TV：允许「本地网络」权限后可发现设备；如被系统拦截，按文档提示开启。
8. 设置对话框：显示器项显示「当前系统不支持多屏选择」或不显示，不报错。
9. 控制台无 JS 异常；`node --check passion/web/app.js` 通过。

### 5.2 Intel Mac
- 用同一份源码 + x86_64 版 python-build-standalone（或系统 Python 3.10+）重复 5.1；重点验证 `curl_cffi` / `cryptography` 原生扩展可导入。
- FFmpeg 无需另行准备：`macos_assets/ffmpeg/` 已预置 `...macosx_10_13_x86_64.whl`，
  `macos_ffmpeg_check.py` 会自动选用 x86_64 那份（FFmpeg 9.0.2）并实测架构匹配；
  若预置 wheel 损坏或缺失，会按第 9 章的镜像顺序自动下载 x86_64 wheel。

### 5.3 Windows 回归（必须）
- 原 `一键启动.bat` 启动正常；目录对话框显示盘符且 `slice(0,3)` 行为一致；内置 Chromium 流程与更新部署脚本与改造前逐字一致；插件管理器仍显示 DLSS 5 并可更新。

### 5.4 冒烟命令
```bash
# 语法
node --check passion/web/app.js
# 导入（Mac 上原版本应在 explorer.py 因 winreg 崩溃；改造后应通过）
python3 -c "import sys; sys.path.insert(0,'passion'); from app import config; print(config.ROOT_DIR)"
# 后端接口
python3 passion/run.py   # 另开终端
curl http://127.0.0.1:8765/api/app/identify
curl http://127.0.0.1:8765/api/local/drives
curl http://127.0.0.1:8765/api/app/platform
# FFmpeg 检查器（可单独运行，默认不写用户真实目录时可加 GSCD_APP_SUPPORT_DIR 覆盖）
python3 passion/macos_ffmpeg_check.py
# 引擎是否命中托管二进制（应打印托管路径）
python3 -c "import sys; sys.path.insert(0,'passion'); from app.core.downloader import engine; print(engine.ffmpeg_path())"
```

---

## 6. 风险与回退

| 风险 | 说明 | 回退方式 |
|---|---|---|
| Win32 行为被意外改变 | 平台抽象层虽然保留原分支，但共享函数调用点变化 | 逐文件 `git diff` 审核；Windows 回归清单逐项跑 |
| Mac 路径含空格 / 中文 | `open` 命令与 `subprocess` 列表传参已规避拆词；前端 URL 编码保持 | 手工构造特殊路径测试 |
| 内置 Chromium 在 Mac 直接跳过 | 用户失去「独立应用窗口」体验，但功能等价（系统浏览器打开同一页面） | 后续可按 Chrome for Testing mac-arm64/mac-x64 补做 |
| 自动更新在 Mac 未实测 | 实验阶段 `PACKAGED=False` 不触发 | 用户实测前不要手工创建 `.packaged` |
| DLSS 5 在 Mac 不可用 | 用户明确要求跳过 | 插件管理器不展示，避免误装 |
| 原生依赖架构不匹配 | `curl_cffi` / `cryptography` 需按架构装；ffmpeg 因 Mac 芯片有 arm64 / x86_64 两份构建 | bootstrap 失败时提示用对应架构 Python；FFmpeg 由第 9 章的「架构实测 + 自动下载匹配 wheel」兜底，不要求用户处理 |
| 预置 FFmpeg 不可再分发 | 多数第三方静态构建带 `--enable-nonfree`（FFmpeg 官方明确说明不可再分发） | 只使用已核验的 GPL 构建（`imageio-ffmpeg 0.8.2` macOS wheel），并在 `THIRD_PARTY_NOTICES.md` 提供源码获取方式；详见 9.3 |
| 下载中断 / 网络被代理拦截 | 自动下载可能超时、502、被 Ctrl+C 中断 | 逐来源回退 + SHA256 校验 + 明确错误与三条处置建议 + 重试/降级/退出选择；详见 9.5 |

---

## 7. 实施记录

- 2026-12-13：完成代码通读与平台耦合分析，形成本文档。
- 2026-12-13：按第 4 章清单实施改造；未升版本、未提交、未打包。
- 2026-12-13（中断续接）：全量审计已落地改动，修复下列缺陷并补测。
- 2026-12-13（补充需求）：Mac 端 FFmpeg 开箱即用 + 首次启动环境自检 + 自动下载，
  形成第 9 章；新增 5 个文件（含 2 份离线 wheel）、改动 4 个既有文件；
  Windows 链路零改动；未升版本、未提交、未打包，留待用户实测。

---

## 8. 中断续接后的代码审计与补齐记录

### 8.1 续接时发现的实际进度

工作区处于「已实现大部分方案、尚未验证」状态：

- 新增文件 4 个：`docs/10-macOS跨平台支持技术方案.md`、`launcher/launcher_macos.py`、`passion/app/core/platform_compat.py`、`passion/bootstrap_macos.py`、`一键启动_mac.command`（文档 + 4 个代码/脚本文件）。
- 已修改 16 个后端 / 前端文件，覆盖平台抽象、资源管理器、浏览器、下载器 ffmpeg、更新部署、插件、前端路径与文案。
- 未升版本、未新建 `.versions/`、未改 README 版本号、未提交、未打包，符合用户约束。

### 8.2 审计发现并已修复的缺陷

| # | 缺陷 | 影响 | 修复 |
|---:|---|---|---|
| D1 | `plugins/__init__.py` 两处写成 `from . import platform_compat`。该模块本身是 `app.core.plugins` 包，`platform_compat` 在上级 `app.core` | **Windows / Mac 全部平台插件加载 100% 失败**；服务启动时只打印「插件加载跳过」并静默丢失全部插件能力 | 改为 `from .. import platform_compat`；实测 `plugins.load()` 正常返回 4 个 Mac 可用插件并正确过滤 `dlss5` |
| D2 | `data_transfer._safe_target()` 把 ZIP 条目里的 `/` 替换成 `\` 再构造 `Path` | Mac / Linux 上导入包后所有子目录层级被拍平成含反斜杠的文件名，导入导出功能实质失效 | 改用 `PurePosixPath` 拆段后逐段 `joinpath`；Windows 仍得到 `a\b`，并显式拒绝 `\` 与绝对路径 |
| D3 | `.gitignore` 未忽略 `.venv/` | Mac 首次启动自动创建的虚拟环境会污染 Git 工作区 | 新增 `.venv/`，并补充 Mac 版 ffmpeg 二进制名忽略规则 |
| D4 | Mac 启动脚本直接用系统 `python3` 建 `.venv`，可能是 3.9；依赖清单需要 3.10+ | pip 解析失败或装出无 wheel 的原生包，首次启动失败且不给出原因 | `.command` 与 `bootstrap_macos.py` 前置检查 `sys.version_info >= (3,10)`，并提示推荐 3.13 |
| D5 | 首次 bootstrap 网络中断后 `.venv` 已存在，启动脚本跳过 bootstrap、自检失败只提示「再运行同一个脚本」 | 死循环，用户无法自愈 | 自检失败且当前运行时确为 `.venv` 时，自动重跑 bootstrap 并复检一次 |

### 8.3 文档修订

- 第 3.7 节：更新脚本实现由文中早先写的 `rsync -a` 更正为实际落地的 `mkdir -p` + `tar` 管道覆盖，并强调不做镜像删除。
- 第 3.9 节：删除「已改 MetaLeft 显示 / 组合键抽象」的不实描述；播放器快捷键本就与平台无关，本轮只按平台改了强制刷新提示。字体变量说明补充 Windows 字体优先级细微变化的如实描述。
- 第 4 章：补充 `data_transfer.py`、`.gitignore` 及 Python 版本检查。

### 8.4 已完成的静态验证

- `node --check passion/web/app.js`：通过。
- `bash -n 一键启动_mac.command`：通过。
- `python -m py_compile`：新增 / 修复的 Python 文件全部通过。
- `git diff --check`：无空白错误。
- `plugins.load()`（Darwin/arm64）：返回 `cast_tv` / `ffmpeg` / `iqiyi` / `kpkuang`，`dlss5` 被正确跳过。
- 系统 Python 3.9 对 `passion/`、`launcher/` 全量 `compileall` 通过（语法层面兼容，但依赖仍要求 3.10+）。

### 8.5 已完成的动态验证（Darwin/arm64，Python 3.13.12）

为避免触碰用户数据，测试时给服务设置 `GSCD_SAVE_PROJ_DIR=/tmp/gscd_mac_smoke`，全部写入隔离目录；测试结束后服务已停止，8765 端口已释放。

| 验证项 | 结果 |
|---|---|
| 依赖安装 | `fastapi / uvicorn / requests / cryptography / yt-dlp / curl_cffi / pydantic` 在 macOS arm64 全部可导入；`curl_cffi` 实际命中 `cp310-abi3-macosx_11_0_arm64` wheel |
| 运行时守卫 | `[runtime-guard] OK (macOS)`，未触发 Windows 基线回滚 |
| 服务启动 | `python passion/run.py` 正常启动，浏览器打开 `http://127.0.0.1:8765/`，页面成功加载并调用 10+ 个接口 |
| `/api/app/platform` | `{"os":"macos","arch":"arm64","is_mac":true,...}` |
| `/api/local/drives` | 返回「启动磁盘 / 个人 / Macintosh HD」与六个用户目录 |
| `/api/local/list?path=/Users/microl` | 正确列出 POSIX 路径内容（含点号目录） |
| `/api/local/search`、`/api/local/open-dir` | 均返回正常结果；`open-dir` 调用访达成功 |
| 项目创建 + POSIX 路径配置 | 含空格与中文的 `/tmp/游戏存档 测试` 正常工作 |
| 插件加载 | `plugins.load()` 返回 `cast_tv / ffmpeg / iqiyi / kpkuang`，`dlss5` 被过滤；`/api/plugins/meta`、`/api/plugins/install/sources` 正常 |
| 数据导入 | 构造含 `projects/测试项目/备份历史/快照1/a.txt` 的 ZIP，走 `/api/data/import/preview` + `/start` + `/status`，导入成功且**目录层级完整保留**（修复前会被拍平） |
| 数据导出 | `/api/data/export` 成功，ZIP 条目为 `projects/<项目名>/...` 的 POSIX 路径 |
| 只读接口批量 | `/api/app/disclaimer`、`/api/app/monitors`（`platform:"macos"`）、`/api/cloud/*/capabilities`（未配置 Cookie 返回 401 属预期）、`/api/plugins/install/status`、`/api/update/sources`、`/api/projects`、`/api/backup/tasks` 均按预期响应 |
| 端口探测与浏览器分支 | `open_page.py --probe` 在服务运行时返回 0；`open_page.py` 命中「macOS 使用系统默认浏览器」分支并正常退出 |
| 版本约束 | `/api/version` 仍为 `1.64.0`；`.versions/` 与 `README.md` 无任何改动；未提交、未打包 |

### 8.6 仍需用户本机确认 / 已知限制

1. **FFmpeg 已随源码工程提供（第 9 章已解决）**：`macos_assets/ffmpeg/` 预置双架构离线 wheel，
   `requirements.txt` 用平台标记锁定 `imageio-ffmpeg==0.8.2`，首次启动自动校验架构并落盘到
   应用支持目录；用户无需 `brew install`、无需安装插件。原「未安装时合并/转码不可用」的限制
   仅在自动下载也全部失败且用户选择降级启动时才出现。
2. **内置 Chromium 在 Mac 直接跳过**：使用系统默认浏览器（Safari / Chrome / Edge）打开同一本地页面；无独立应用窗口、无 Win32 窗口聚焦增强，功能等价。
3. **DLSS 5 插件在 Mac 不加载也不展示**（用户此前明确要求），投屏 TV 首次使用可能需要在「系统设置 → 隐私与安全性 → 本地网络」放行。
4. **Intel Mac 未在本机实测**：代码路径与架构无关，但 `curl_cffi` / `cryptography` / ffmpeg 需使用 x86_64 对应二进制；建议用同一份源码 + x86_64 Python 3.10+ 复跑 8.5 清单。
5. **自动更新**：源码运行 `PACKAGED=False`，不会触发在线更新部署脚本；Mac 的 `updater.sh` 分支已实现但未做真实更新实测，用户实测前不要手工创建 `.packaged`。
6. 测试期间出现的一条 `/api/backup/tasks` 日志异常，根因是**本轮测试自造的精简 `project.json` 缺少 `name` 字段**，非 Mac 适配缺陷；真实项目配置不含此问题。

---

## 9. Mac 端 FFmpeg 开箱即用与首次启动环境自检（补充需求）

> 需求原文要点：FFmpeg 不该让用户自己安装，应预先准备好打包进去，拿到手就能用；
> Mac 与 Windows 两条链路必须隔离，不能影响 Windows 的 `.bat` / `.exe` 相关功能；
> 首次启动服务时要检查预置 FFmpeg 是否适配本机环境（不同 Mac 芯片 / 环境可能不同），
> 不适配则在终端明确告知并自动下载，下载中断/失败要提示清楚错误原因与交给用户的操作建议。

### 9.1 结论摘要

| 目标 | 落地方式 | 状态 |
|---|---|---|
| 用户无需自行安装 FFmpeg | `requirements.txt` 平台标记锁定 `imageio-ffmpeg==0.8.2`，wheel 自带原生 Mach-O 二进制；另在 `macos_assets/ffmpeg/` 预置双架构离线 wheel | 已实现并实测 |
| 拿到手就有（可完全离线） | 顶层 `macos_assets/ffmpeg/` 两份 wheel 随源码/发布包分发，首次启动直接从本地 wheel 抽取 | 已实现并实测 |
| 首次启动检查环境是否匹配 | `passion/macos_ffmpeg_check.py` → `macos_ffmpeg.prepare()`：读 Mach-O cputype 判架构 + 实跑 `ffmpeg -version` | 已实现并实测 |
| 不适配时告知 + 自动下载 | 终端中文提示 → 按「本地 wheel → 清华 → 阿里云 → 中科大 → PyPI 官方」自动下载 | 已实现并实测 |
| 中断/失败给清晰错误与操作建议 | 逐来源回退、SHA256 校验、具体原因、三条处置建议、重试/降级/退出选择 | 已实现并实测 |
| Windows 零影响 | Windows 分支、插件包、打包清单、版本号一律不动；新增顶层目录不入 Windows 工具包 | 已核验 |

本次**未升版本号、未提交代码、未打包**，留待用户实测后决定。

### 9.2 Windows / Mac 两条链路隔离矩阵

| 维度 | Windows（原样） | macOS（新增） |
|---|---|---|
| 二进制形态 | `ffmpeg.exe`（PE） | `ffmpeg`（Mach-O，arm64 / x86_64 各一份） |
| 获取方式 | 发布者上传**独立插件包**到网盘分享目录，用户界面「插件安装 / 更新插件」转存安装 | 随 `imageio-ffmpeg` wheel 自动安装 + `macos_assets/ffmpeg/` 离线预置，必要时自动下载 |
| 是否要求用户操作 | 需要（按需安装组件） | **不需要** |
| 查找顺序 | `plugins/ffmpeg/ffmpeg.exe` → `ffmpeg/ffmpeg.exe` → `ffmpeg.exe` → `python/ffmpeg.exe` | 托管路径 `~/Library/Application Support/GameSaveCloudDisk/ffmpeg/ffmpeg` → `plugins/ffmpeg/ffmpeg*` → `ffmpeg/` → `/opt/homebrew/bin/ffmpeg` → `/usr/local/bin/ffmpeg` → `shutil.which("ffmpeg")` |
| 插件管理器条目 | 显示 `FFmpeg 转码组件`，可安装/更新 | **不显示**（`IS_MAC` 分支过滤），避免误导用户去转存 Windows 的 `ffmpeg.exe` |
| 清单 / 版本 | `plugins_manifest.json` 收录 ffmpeg 插件，`plugins/ffmpeg/plugin.json` 版本 1.51.0 | 不新增清单字段、不改插件版本、不新增插件包 |
| 工具包 | `pack_release.py` 的 `TOOL_COPY_TOP` 不含 `plugins/` 与 `ffmpeg/` | `macos_assets/` 是顶层目录，**不在** `TOOL_COPY_TOP`，不进 Windows 工具包 ZIP |
| 启动脚本 | `一键启动.bat` / `DLVPlayer启动器.exe` 完全不调用 FFmpeg 检查 | `一键启动_mac.command` 在依赖自检后调用 `macos_ffmpeg_check.py` |

关键实现约束：所有 Mac 新逻辑都以 `sys.platform == "darwin"` / `platform_compat.IS_MAC` 为入口，
或位于仅由 `.command` 调用的文件里；`ffmpeg_candidates()` 的 Windows 分支保持逐字原样。

### 9.3 调研记录（为什么选 `imageio-ffmpeg`）

#### 9.3.1 候选来源实测

| 候选 | 结果 |
|---|---|
| `ffmpeg.martin-riedl.de` 官方推荐静态构建 | 直链在本机网络被代理拦截（下载失败），且 GPL/签名状态需额外核验；不作为自动下载主源 |
| `evermeet.cx` | 只提供 Intel/x86_64 构建，无 Apple Silicon 原生版；被 `imageio-ffmpeg` 间接用作 x86_64 二进制来源 |
| `osxexperts.net` | 提供 arm64 构建（FFmpeg 9.0），被 `imageio-ffmpeg` 间接用作 arm64 二进制来源 |
| `eugeneware/ffmpeg-static`、`ncryptedV1/ffmpeg-static` b6.1.1 / b8.0.1 | GitHub Release 直链被本机代理 502 拦截；npmmirror 镜像拿到的 arm64 包 configure 含 `--enable-nonfree`，**不可再分发**，排除 |
| `@ffmpeg-installer/darwin-arm64` / `darwin-x64` | 能拿到分架构二进制，但许可证与构建来源不够清晰，且无统一锁定版本，排除 |
| **`imageio-ffmpeg==0.8.2`（PyPI）** | ✅ 官方 PyPI 同时提供 `macosx_12_0_arm64` 与 `macosx_10_13_x86_64` 两个 wheel；pip 会自动按架构选；构建来源、版本、校验值在上游 `tools/ffmpeg-sources.json` 完整公开；清华/阿里云/中科大/PyPI 官方四个镜像路径一致，便于回退 |

#### 9.3.2 许可证核验（红线）

- FFmpeg 官方 `legal.html` 明确：**带 `--enable-nonfree` 的构建不可再分发**。
  ffmpeg-static 的 arm64 构建含该标志，故即使能下载也**不能**塞进产品。
- `imageio-ffmpeg 0.8.2` 的 macOS wheel 内二进制：
  - arm64：`ffmpeg version 9.0`，configure 含 `--enable-gpl`、
    `--enable-libx264 / --enable-libx265 / --enable-libopus / --enable-libvpx / --enable-libaom` 等，
    **不含 `--enable-nonfree`**；
  - x86_64：`ffmpeg version 9.0.2`，来源 evermeet.cx，上游 GPG 签名已核验，同为 GPL 构建。
- 结论：属 **GPLv3（或更高）** 可再分发构建；`imageio-ffmpeg` 包装代码为 **BSD-2-Clause**。
- 本工具以**独立子进程**调用（`subprocess` 传参），不链接其库、不修改其源码，
  属「mere aggregation」，主程序许可不受污染。
- GPL 义务（源码获取方式、版权声明、原始构建包链接、tag）已写入
  `macos_assets/ffmpeg/THIRD_PARTY_NOTICES.md`，随工程分发即构成书面要约。

#### 9.3.3 架构、签名与 macOS 安全机制

- wheel 内二进制是 **Mach-O thin**：arm64 为 `cputype 0x0100000c`，x86_64 为 `0x01000007`，
  `codesign -dv` 显示 `Signature=adhoc`（linker-signed），无 Team ID。
- ad-hoc 签名的命令行工具在 macOS 上可直接由本进程 `subprocess` 执行；
  Gatekeeper 的「身份不明开发者」拦截主要针对**带 `com.apple.quarantine` 扩展属性**的下载文件。
  本项目里 wheel 由本脚本下载/解压生成，不经过浏览器或 LaunchServices，实测**不带 quarantine 属性**；
  代码仍在落盘后执行 `xattr -d com.apple.quarantine` 兜底，并以实跑 `-version` 作为最终判定。
- 不采用 `lipo` 合成 universal 二进制：两个架构的 FFmpeg 版本不同（9.0 / 9.0.2），
  且 fat 二进制会让「是否真的适配本机」的判定变复杂；改为**按架构各一份 wheel，首次启动精确匹配**。
- Rosetta 2 可能让 x86_64 二进制在 Apple Silicon 上跑起来，但那是慢路径且依赖用户装了 Rosetta；
  因此检查器**先读 Mach-O cputype 判定架构**，不匹配就判定为「不适配」并下载原生版本，
  不会误把能跑的转译版本当成适配。

#### 9.3.4 体积与能力核验

| 项 | arm64 | x86_64 |
|---|---|---|
| wheel 大小 | 22,625,837 B（约 21.6 MiB） | 26,974,745 B（约 25.7 MiB） |
| wheel SHA256 | `113f7c0b…aa4f3` | `f9cbd641…c7c5` |
| 内二进制 | `ffmpeg-macos-aarch64-v9.0`（52,070,376 B） | `ffmpeg-macos-x86_64-v9.0.2`（80,827,688 B） |
| 二进制 SHA256 | `591260c9…a95e` | `a45b462c…1b63` |

实测 arm64 二进制具备下载器/播放器所需能力：编码器 `libx264 / libx265 / aac / aac_at / libmp3lame`，
协议 `https / file / concat / concatf`，解复用器 `hls / concat / mov,mp4`；
并成功完成一次真实 `lavfi → libx264 → mp4` 转码与回读（第 9.8 节）。
**不依赖 `ffprobe`**：项目里 ffmpeg 全部用于 HLS/DASH 合并、转码与封装，未调用 ffprobe。

### 9.4 技术方案（分层与逐项细节）

```
双击 一键启动_mac.command
   │
   ├─ 运行时探测：python/bin/python3 → .venv/bin/python → 系统 python3 + bootstrap
   ├─ runtime_guard.py（依赖自检，Windows 基线回滚只在 Windows 分支）
   ├─ ★ macos_ffmpeg_check.py（本章新增）
   │      └─ app.core.macos_ffmpeg.prepare()
   │           ① 托管二进制快速复检（存在且适配 → 直接就绪）
   │           ② 随 .venv 安装的 imageio-ffmpeg wheel 内二进制
   │           ③ 随工程预置的离线 wheel（macos_assets/ffmpeg/）
   │           ④ 以上都不行 → 明确告知 + 自动下载匹配架构 wheel
   │                 └─ SHA256 → 解压 → chmod 755 → 清 quarantine → 实跑 -version
   │                       → os.replace 落盘 → state.json
   ├─ open_page.py --probe（端口判定）
   └─ run.py（uvicorn 启动）
          └─ engine.ffmpeg_path() → platform_compat.ffmpeg_candidates()[0] = 托管二进制
```

1. **依赖层**：`passion/requirements.txt` 追加
   `imageio-ffmpeg==0.8.2; sys_platform == "darwin"`。
   `bootstrap_macos.py` 用 `pip install -r` 安装时，pip 在 Mac 上按当前架构自动选 wheel；
   在 Windows 上环境标记求值为 False，`pip` 直接跳过该行（实测 `Marker.evaluate({'sys_platform':'win32'}) == False`）。
   全部依赖仍为 `==` 锁定，不引入版本漂移。
2. **离线预置层**：`macos_assets/ffmpeg/` 放两份 wheel（文件名与 `WHEELS` 常量一致）。
   发布者也可只保留其中一份，另一架构由自动下载补齐；删掉整个目录同样可工作（联网补齐）。
   该目录是**顶层目录**，不在 `TOOL_COPY_TOP`，也不在 `plugins/` 下，因此不会触发
   `pack_release.py` 的插件指纹校验或工具包结构校验。
3. **检查层**：`passion/app/core/macos_ffmpeg.py`（标准库 + 可选 `imageio_ffmpeg` 导入）——
   - `mach_arches()`：解析 Mach-O 头（`0xcffaedfe` thin / `0xcafebabe`、`0xcafebabf` fat），
     不依赖 `file` 命令（用户机器未必装 Xcode CLT）；
   - `verify()`：架构判定 → `os.access(X_OK)`/必要时 `chmod(0o755)` →
     `subprocess.run([path, '-hide_banner', '-version'], timeout=20)` →
     返回 `(是否可用, 版本行或具体原因)`；超时、OSError、返回码非 0 都有独立文案；
   - `clear_quarantine()`：`xattr -d com.apple.quarantine` 兜底；
   - `_install_from_wheel()`：先校验 wheel SHA256（与 PyPI 官方值一致），再从
     `imageio_ffmpeg/binaries/ffmpeg-macos-*` 抽出二进制，实跑验证，
     最后 `os.replace` 到同目录的托管路径（同卷原子替换，避免跨卷失败）；
   - `_write_state()`：写 `state.json`（架构 / wheel 版本 / FFmpeg 版本 / 二进制 SHA256 / 来源 / 时间），
     纯诊断用途，写失败不影响可用性；
   - `_download_sources()`：本地 wheel 优先，之后 清华 → 阿里云 → 中科大 → PyPI 官方，
     四个镜像的 `/packages/<hash>/<file>` 路径完全一致，只换主机；
   - `_http_download()`：`urllib.request` 流式下载，每 5 MB 打印进度；
   - `_auto_download()`：逐来源尝试，单来源失败记录原因后继续回退，
     `KeyboardInterrupt` 单独识别为「终端被关闭 / Ctrl+C」；
   - `prepare()`：串起 ①~④ 的供给优先级，返回结构化结果；
   - `diagnostics()`：供诊断/日志使用的只读快照。
   - 托管目录用 `GSCD_APP_SUPPORT_DIR` 可覆盖（便于测试与 `.app` 沙箱重定向），
     默认 `~/Library/Application Support/GameSaveCloudDisk/ffmpeg/`；
     **不写工程目录、不写 `save_proj/`、不写发布包内部**。
4. **运行期层**：`platform_compat.mac_ffmpeg_binary()` 提供托管路径，
   `ffmpeg_candidates()` 在 Mac 分支把它 `insert` 到首位；
   `engine._find_ffmpeg()`、`ffmpeg_path()`、`reset_ffmpeg_cache()` **本轮一行未改**
   （上一轮 macOS 适配已把 `_find_ffmpeg()` 改为调用 `ffmpeg_candidates()`），
   因此只需在 Mac 候选首位插入托管路径即可自动命中。
5. **界面层**：`plugin_install.local_plugins()` 与 `items()` 在 `IS_MAC` 时跳过 `ffmpeg` 条目，
   避免插件管理器出现「FFmpeg 转码组件（外部）」或引导用户去装 Windows 插件包。

### 9.5 终端交互与失败处理（完整逻辑）

**成功路径**（首次启动，预置适配）：
```
==============================================
  FFmpeg 组件环境检查（macOS 专用）
  本工具的 FFmpeg 已预先配置，无需您自行安装
==============================================
[FFmpeg] 本机架构：arm64（macOS-26.6.2-arm64-...）
[FFmpeg] 检查随运行环境预置的 FFmpeg：<path>
[FFmpeg] 预置组件适配当前环境：ffmpeg version 9.0 ...
[FFmpeg] 已就绪：ffmpeg version 9.0 ...
[完成] FFmpeg 已就绪，可以正常使用下载/播放全部功能。
```
二次启动走快速路径，只打印「预置组件适配当前环境，已就绪」+ 位置，无拷贝、无网络。

**不匹配路径**（例如把 x86_64 二进制放到了 M 芯片机器上）：
```
[FFmpeg] 检测到预先配置的 FFmpeg 与当前环境不适配：
         二进制架构不匹配（文件：x86_64；本机：arm64）
[FFmpeg] 检查随运行环境预置的 FFmpeg：...
```
随后自动用适配的预置源恢复；若所有预置源都不适配，则打印：
```
[FFmpeg] 当前没有与本机环境匹配的可用 FFmpeg，正在自动下载（arm64，约 21.6 MB）...
[FFmpeg] 下载会校验官方 SHA256，完成后立即实跑验证；期间请保持网络畅通。
  尝试来源：清华 PyPI 镜像
    已下载 5.0 / 21.6 MB ... 21.6 / 21.6 MB
[FFmpeg] 下载并验证完成：ffmpeg version 9.0 ...
[FFmpeg] 位置：~/Library/Application Support/GameSaveCloudDisk/ffmpeg/ffmpeg
```

**失败路径**：逐来源打印 `[失败] <具体原因>`，最终汇总并给出三条可操作建议：
```
[错误] 未能自动准备好 FFmpeg，下载/校验没有完成。
  原因：所有来源均失败：<逐来源原因，如「网络不可达或超时（Tunnel connection failed: 502
        Bad Gateway）；可检查代理 / 换网络后重试」>
  影响：备份、网盘管理、播放器与普通直链下载完全不受影响；
        HLS / m3u8 分片合并、B 站等 DASH 音视频合并、编码不兼容时的
        播放兜底转码暂不可用，直到 FFmpeg 准备完成。
  建议：
    - 检查网络或代理设置后，关闭本终端窗口，重新双击「一键启动_mac.command」重试；
    - 也可手动下载 <wheel 文件名> 放到 macos_assets/ffmpeg/ 后重新启动（自动校验 SHA256）；
    - 若持续失败，请把上方错误信息发给维护者；备份、网盘管理与播放器功能不受影响。
```
随后提供选择：`[1] 重试下载（默认/回车）` / `[2] 暂时跳过仍要启动` / `[3] 退出`；
最多自动重试 3 次；无 TTY（被启动器调用）时默认重试、不阻塞，最终以「无 FFmpeg」模式
降级启动并打印醒目警告，其他功能照常可用。
`Ctrl+C` / 关闭终端单独识别为「下载被中断」，提示重新双击即可继续。

退出码：`0` = 就绪或用户选择降级启动；`3` = 用户选择退出（`.command` 提示回车后结束）。
检查器自身异常也被捕获，只降级不阻断服务。

### 9.6 逐文件改动明细

| 文件 | 类型 | 细节 |
|---|---|---|
| `passion/requirements.txt` | 改 | 末尾追加 `imageio-ffmpeg==0.8.2; sys_platform == "darwin"` 与说明注释 |
| `passion/app/core/platform_compat.py` | 改 | 新增 `mac_ffmpeg_binary()`；`ffmpeg_candidates()` Mac 分支首位插入托管路径；**Windows 分支未改** |
| `passion/app/core/macos_ffmpeg.py` | 新增 | 9.4 所述全部供给逻辑（约 400 行，纯标准库） |
| `passion/macos_ffmpeg_check.py` | 新增 | 终端交互检查器、失败提示、重试/降级/退出选择 |
| `一键启动_mac.command` | 改 | 在 `runtime_guard` 之后、`open_page --probe` 之前调用检查器，处理退出码 3 |
| `passion/app/core/plugin_install.py` | 改 | `local_plugins()` / `items()` 各加一处 `IS_MAC` 守卫跳过 `ffmpeg` |
| `macos_assets/ffmpeg/*.whl` | 新增 | 两份离线 wheel（21.6 MiB + 25.7 MiB） |
| `macos_assets/ffmpeg/THIRD_PARTY_NOTICES.md` | 新增 | 版本/校验值、二进制来源、GPL 源码获取义务、隔离说明、wheel 更新注意事项 |
| `docs/10-macOS跨平台支持技术方案.md` | 改 | 3.5 / 4 / 5 / 6 / 7 / 8.6 修订 + 本章 |

**本轮未改动**：`pack_release.py`、`release_publish.py`、`engine.py`（其相对 HEAD 的 diff 全部来自
上一轮 macOS 适配，本轮未新增）、`plugins/ffmpeg/plugin.json`、`plugins_manifest.json`、
`.versions/`、`README.md`、`一键启动.bat`、所有 `.exe`、所有 Windows 插件包。

### 9.7 Windows 零影响论证

1. `pack_release.py` 的 `TOOL_COPY_TOP` 不含 `macos_assets/`，`grep macos_assets pack_release.py` 无命中，
   故 Windows 工具包 ZIP 内容与本次改动前一致（只多出 `passion/` 下两个惰性 Python 文件）。
2. 两个新增 Python 文件一个只被 `.command` 调用，一个只在 `prepare()` 被 Mac 调用；
   Windows 上没有任何入口会导入它们，也不会执行 `xattr` / `chmod` / wheel 下载。
3. `ffmpeg_candidates()` 的 `IS_WINDOWS` 分支返回值逐字未变（4 个 `ffmpeg.exe` 候选顺序不变），
   `engine._find_ffmpeg()` 本轮未改动（上一轮已改为调用 `ffmpeg_candidates()`，Windows 侧顺序由此保持一致）。
4. `requirements.txt` 新增行带 `sys_platform == "darwin"` 标记，Windows 上 pip 求值为 False；
   Windows 发布包的启动链路本来就不执行 `pip install`（依赖随便携运行时分发）。
5. `plugin_install.py` 新增的两处过滤都在 `platform_compat.IS_MAC` 守卫内；
   模拟 `IS_MAC=False` 时 `local_plugins()` 仍返回含 `ffmpeg` 的 4 个插件（实测）。
6. 未新建 `.versions/` 记录、未改程序版本号、未改 README 版本、未提交、未打包、未动 `save_proj/`。

### 9.8 实测结果（Darwin/arm64，Python 3.13.12，2026-12-13）

| 场景 | 结果 |
|---|---|
| 静态检查 | `py_compile` × 4、`bash -n 一键启动_mac.command`、`node --check app.js`、`git diff --check` 全通过 |
| 双架构 wheel SHA256 | 与 PyPI 官方值完全一致；x86_64 二进制 Mach-O cputype = `0x1000007`，arm64 = arm64 |
| 首次启动（新鲜目录） | 检查器识别 arm64 → 校验 venv wheel 内二进制 → 拷贝落盘 → 写 `state.json` → 退出 0 |
| 二次启动（快速路径） | 直接打印「预置组件适配当前环境，已就绪」+ 位置，无网络、无拷贝 |
| **架构不匹配** | 人为放入 x86_64 二进制 → `verify()` 返回「二进制架构不匹配（文件：x86_64；本机：arm64）」→ 检查器明确告知 → 自动恢复为原生 arm64，托管文件复检为 `{'arm64'}` |
| **自动下载** | 屏蔽 venv wheel 与本地 wheel 后自动从清华镜像下载 21.6 MB，打印进度、SHA256 校验、解压、实跑验证、落盘成功 |
| **全部来源失败** | 故意指向不可用源 → 打印具体网络原因 + 三条处置建议，返回 `ok=False`，提示信息完整 |
| **交互失败流程** | 模拟连续失败 3 次 → 每次打印完整错误块 → 最终降级启动警告，退出 0；无 TTY 不阻塞 |
| 引擎命中 | `engine.ffmpeg_path()` 返回托管路径 `/tmp/gscd_mac_appsupport/GameSaveCloudDisk/ffmpeg/ffmpeg`（用 `GSCD_APP_SUPPORT_DIR` 覆盖以隔离测试） |
| 实际转码能力 | `libx264` 编码生成 mp4 成功、可回读；`hls` 解复用器、`https` 协议存在 |
| 服务端到端 | `/api/app/platform` → `macos / arm64`；`/api/plugins/install/sources` 的 items 为 `cast_tv / iqiyi / kpkuang`（不含 ffmpeg）；`/api/version` 仍为 `1.64.0` |
| 平台标记 | `Marker('sys_platform == "darwin"')` 在 darwin 为 True、win32 为 False；Mac 上 `pip install --dry-run -r` 解析到 `imageio-ffmpeg==0.8.2` |

测试使用 `GSCD_SAVE_PROJ_DIR`、`GSCD_APP_SUPPORT_DIR` 指向 `/tmp` 隔离目录，
**未触碰真实 `save_proj/` 与用户 `~/Library/Application Support`**；测试服务已停止、8765 端口已释放。

### 9.9 遗留项与运维提示

- Intel Mac 未在本机实测（本机为 Apple Silicon）：`macos_assets/ffmpeg/` 已备好 x86_64 wheel，
  检查器会按 `platform.machine()` 自动选；建议在 Intel Mac 上按 5.2 复跑一次架构实测。
- 二进制是 **ad-hoc 签名**且不带 quarantine，实测可正常执行；若未来改为「用户手动下载后拖入」，
  应保留 `clear_quarantine()` 与实跑校验。
- 若上游发布新版本，更新 wheel 必须**同时**替换两份、同步
  `macos_ffmpeg.py` 的 `WHEELS`（`file/sha256/entry/exe_sha256/ffmpeg_version/size`）、
  `THIRD_PARTY_NOTICES.md` 与本章；**禁止**换成带 `--enable-nonfree` 的构建。
- 不要把 Mac 二进制放进 `plugins/ffmpeg/`（Windows 插件目录，被 `.gitignore` 忽略且会污染
  插件指纹）或 `passion/`（`pack_release.py` 会递归拷进 Windows 工具包）。
- 插件包上传仍遵循 AGENTS.md 8.1.1：本次**没有**任何插件包需要发布者上传；
  Mac 的 FFmpeg 不通过网盘插件渠道分发。

---

## 10. macOS 自包含安装包（打包方案与实测）

> 配套用户向文档：[11-macOS安装与使用说明.md](11-macOS安装与使用说明.md)。
> 本章是技术与实现细节，用户看第 11 篇即可。

### 10.1 目标与硬约束

需求：Mac 也要有一个**独立打包产物**，用户下载 / 解压后**直接能用**，不需要自己装 Python、
FFmpeg 或任何依赖；打包脚本与产物放在**根目录下专门的文件夹**，Windows 正式链路零改动。

约束（本轮交付）：只升级版本号到 **v1.65.0**（第二位 +0.1.0，属新功能）；**不提交代码、不打 tag、
不发布 Release、不改 Windows 功能**；产物定位为**临时实测包**，供发布者自行实测验证。

### 10.2 候选方案对比（为什么选自包含 ZIP）

| 方案 | 解压即用 | 离线 | 双架构 | 与 Windows 隔离 | 结论 |
|------|----------|------|--------|------------------|------|
| A. 源码包 + 首次联网 bootstrap | ✗（要等装依赖） | ✗ | ✅（pip 按架构选） | ✅ | 否：违背「拿到手直接用」 |
| B. **自带 python-build-standalone 运行时 + 已装 site-packages + 离线 wheel** | ✅ | ✅ | ✅（分架构产物） | ✅ | **选定** |
| C. `.app` bundle | ✅ | ✅ | ✅ | ✅ | 否：未签名 / 未公证仍被 Gatekeeper 拦，且需改数据目录布局，本轮不做 |
| D. PyInstaller / Nuitka 单文件 | ✅ | ✅ | 需按架构分别构建 | ✅ | 否：改动大、打包慢、与现有「服务 + 浏览器」模型耦合，风险高于收益 |
| E. 让用户 `brew install ffmpeg` | ✗ | ✗ | ✅ | ✅ | 明确排除（用户上一轮已否定） |

关键实测依据：`python-build-standalone` 运行时**可重定位**——把
`~/.workbuddy/binaries/python/versions/3.13.12` 整个目录复制到 `/tmp` 后，
`bin/python3` 的 `sys.prefix` 自动跟随新位置（`getpath` 基于可执行文件相对定位），
把已装好的 `site-packages` 拷进 `lib/python3.13/site-packages` 后
`fastapi / uvicorn / requests / cryptography / yt_dlp / curl_cffi / pydantic / imageio_ffmpeg`
全部可导入。这让方案 B 无需 PyInstaller 也能做到真正的自包含。

### 10.3 选定方案与产物结构

脚本 `mac_release/pack_macos.py`，产物目录 `mac_release/out/`（`.gitignore` 忽略产物，
脚本本身保留）。产物命名：

```
mac_release/out/DLVPlayer_macOS_v<版本>_<架构>.zip
mac_release/out/pack_report.txt
mac_release/out/SHA256SUMS
```

ZIP 内**单一顶层目录** `DLVPlayer_macOS_v1.65.0_arm64/`，内容：

```
一键启动_mac.command        # 唯一入口，ZIP 内保留 Unix 可执行位 0755
使用说明_Mac.txt            # 解压后第一眼看到的快速指引
python/                     # 运行时 + 全部依赖（含 imageio_ffmpeg wheel 内二进制）
macos_assets/ffmpeg/        # arm64 / x86_64 两份离线 FFmpeg wheel + 许可说明
passion/ docs/ help/ .versions/
AGENTS.md / LICENSE / README.md
.packaged                   # 让 config.PACKAGED=True，服务日志静默
```

包内**不含** `.bat` / `.exe` / `plugins/` / `save_proj/` / `launcher/`，用显式白名单
`COPY_TOP` 与 `EXCLUDE_NAMES` 双重保证。

### 10.4 分架构策略（不做 universal）

Mach-O 与 Python 原生扩展（`.so`）不能跨 CPU 架构混用；`lipo` 合成 universal 需要逐个
合并所有扩展且不可靠，因此按 macOS 常规做法**分架构发两个包**：
`arm64`（Apple Silicon）与 `x86_64`（Intel）。脚本 `--arch` 参数化，会读
`bin/python3.13` 与 `imageio_ffmpeg` 二进制的 Mach-O cputype（0x0100000C / 0x01000007）
校验运行时、依赖与目标架构三者一致，**不一致直接拒绝出包**，避免产出「看着有、跑不起来」的坏包。
本次实测机为 Darwin/arm64，实际产出 arm64 包；x86_64 包需在 Intel Mac（或备好 x86_64 运行时与依赖）
上执行 `--arch x86_64 --python-runtime … --site-packages …`。

### 10.5 打包脚本实现要点（踩过的坑）

1. **显式白名单复制**：`COPY_TOP` 只列 Mac 需要的顶层项，`EXCLUDE_NAMES` 再排除
   `__pycache__ / *.pyc / *.log / save_proj / .venv / out_exe / mac_release / .git / .workbuddy` 等；
   `EXCLUDE_GLOBS` 额外挡住 `*.exe / *.bat`。
2. **运行时重定位**：`_copy_runtime()` 复制运行时并裁掉 `lib/python3.13/test`、
   `idlelib`、`bin/pip*` 等开发组件；`site-packages` 同名目录**先删后拷**，避免随包自带旧版混装。
3. **符号链接陷阱（重要）**：python-build-standalone 的 `bin/python3 -> python3.13` 是符号链接，
   而 **ZIP 解压（含 macOS 归档实用工具）不会重建符号链接**，会把链接目标字符串写成普通文本文件，
   导致解压后 `python/bin/python3` 不可执行、启动直接失败。脚本因此把符号链接**解析成真实文件复制**
   （`os.readlink` → `resolve()` → `copy2`），site-packages 也用 `copytree(symlinks=False)` 跟随复制，
   保证包内不出现任何链接条目。
4. **可执行位**：`ZipInfo.create_system=3`、`external_attr = 0o100755 << 16` 写给
   `一键启动_mac.command`、`python/bin/*`、`imageio_ffmpeg/binaries/*`；目录项 `0o40755 | 0x10`。
   校验阶段反过来检查该权限位并 `os.access(..., os.X_OK)` 复查。
5. **出包前隔离探测**：用组装好的解释器执行
   `python3 -s -E -c "import …"`（禁用 user site 与 `PYTHON*` 环境变量），
   核心依赖 + `yt_dlp / curl_cffi / imageio_ffmpeg` 全通过才允许出包，杜绝开发机额外安装掩盖缺包。
6. **离线 FFmpeg 双保险**：`macos_assets/ffmpeg/` 两份 wheel 出包前校验官方 SHA256；
   包内 `python/…/imageio_ffmpeg` 已带对应架构二进制。首次启动 `macos_ffmpeg_check.py`
   只做架构实测与本地收纳，**不联网下载**（详见第 9 章）。
7. **出包后完整解压校验**：`testzip()` → 顶层目录唯一 → 必需文件齐全 → 无 Windows/用户数据条目 →
   `.command` 权限位 → wheel SHA256 → 解压到临时目录 → 运行时架构 → 依赖隔离探测 →
   `runtime_guard.py` → `macos_ffmpeg_check.py`（`GSCD_APP_SUPPORT_DIR` / `GSCD_SAVE_PROJ_DIR`
   重定向到临时目录，**不触碰真实用户目录**）→ 确认 FFmpeg 离线落盘 → `engine.ffmpeg_path()` 命中。
8. **报告**：`pack_report.txt`（版本、架构、体积、SHA256、来源、校验结果）与 `SHA256SUMS`。

### 10.6 首次运行体验与 Gatekeeper

未签名 + 从网络下载的 ZIP 会带 `com.apple.quarantine`，双击 `.command` 可能被拦。
这是 macOS 固有限制，不能靠打包脚本绕过（代码签名 / 公证需要 Apple Developer 账号与公证流程）。
因此：包内 `使用说明_Mac.txt` 与第 11 篇文档给出一次性处理
`xattr -r -d com.apple.quarantine .` + `chmod +x 一键启动_mac.command`，
以及「右键 → 打开」的替代方案。FFmpeg 侧已有 `clear_quarantine()` 兜底。

### 10.7 Windows 零影响论证

- `pack_release.py`、`release_publish.py`、`一键启动.bat`、`一键打包.bat`、
  `下载内置浏览器.bat`、`DLVPlayer启动器.exe`、`plugins/`、`plugins_manifest.json`、
  `.versions/` 的旧记录、`out_exe/` **均未改动**。
- `mac_release/` 是新增顶层目录，不在 `pack_release.py` 的 `TOOL_COPY_TOP` 中；
  `macos_assets/` 同样不在该清单内，绝不进入 Windows 工具包。
- 本轮只新增 `.versions/1.65.0.json`、同步 README 版本徽章与「当前版本」行、
  新增两份文档、新增 `.gitignore` 一条产物忽略规则、新增 `mac_release/pack_macos.py`。
- `/api/version` 由 `.versions/` 中最大版本号决定，因此会显示 v1.65.0（本轮需求即升级版本号）；
  除此之外所有接口与业务行为不变。

### 10.8 实测结果（Darwin/arm64，Python 3.13.12，2026-12-13）

| 项目 | 结果 |
|------|------|
| 产物 | `DLVPlayer_macOS_v1.65.0_arm64.zip`，**122.87 MiB**（128834528 bytes），6243 条目，解压后 236.8 MiB |
| 校验和 | SHA256 `94273f07e44f9abe11dc72bc0e0403ef3d6ed566bbe5dc0e07ea8c7f6ddb1ea9`，`SHA256SUMS -c` 复核 OK；`pack_report.txt` 已生成 |
| 出包前 | 运行时 / 依赖架构均 arm64；`-s -E` 隔离探测 `DEPS OK`；两份离线 wheel SHA256 与官方一致 |
| 出包校验 | 系统 unzip 解压后 `一键启动_mac.command` 为 `-rwxr-xr-x`；顶层目录唯一；无 `.exe` / `.bat` / `save_proj/` / `plugins/`；`runtime_guard` 输出 `OK (macOS)`；FFmpeg 从随包 `imageio_ffmpeg` wheel 离线收纳成功（ffmpeg 9.0）；`engine.ffmpeg_path()` 命中托管路径 |
| 端到端 | 解压后走**用户真实入口** `一键启动_mac.command`，**3 秒**服务就绪；日志依次为 `OK (macOS)` → `[FFmpeg] 已就绪` → `服务已启动` → `[浏览器] macOS 使用系统默认浏览器`；`/api/app/identify`、`/api/app/platform`（macos/arm64）、`/api/version`（1.65.0）、`/api/local/drives`、`/api/plugins/install/sources`、首页 200 全部通过 |
| 离线 | 全程无网络请求：FFmpeg 命中随包 wheel，未触发自动下载；未执行 pip / bootstrap |
| 隔离 | 测试用 `GSCD_SAVE_PROJ_DIR` / `GSCD_APP_SUPPORT_DIR` 指向 `/tmp`，未触碰真实 `save_proj/` 与 `~/Library`；服务已停止、8765 端口释放 |

打包过程中实测发现并已固化进脚本的三个坑：

1. **venv 自带 pip 把 Windows 启动器带进包**：`pip/_vendor/distlib/t32.exe` 等触发结构校验失败。
   → 覆盖 site-packages 时排除 `pip` / `setuptools` / `wheel`，并在 `python/` 子树兜底清理 `.exe` / `.bat`。
2. **ZIP 不重建符号链接**：`bin/python3 -> python3.13` 解压后变成文本文件，启动直接失败。
   → 把符号链接解析成真实 Mach-O 复制，site-packages 用 `copytree(symlinks=False)`。
3. **Python `zipfile.extractall()` 不恢复 Unix 权限**：校验误报「.command 不可执行」，
   而 macOS 归档实用工具 / `unzip` / `ditto` 都会恢复。
   → 校验改用系统 `/usr/bin/unzip`（与用户双击行为一致），非 macOS 环境回退手动按 `external_attr` chmod。

静态检查：`bash -n 一键启动_mac.command`、`node --check passion/web/app.js`、
`py_compile mac_release/pack_macos.py`、`git diff --check` 全部通过。

### 10.9 遗留项

- Intel Mac 的本机实跑未做（需 x86_64 运行时与依赖）；脚本与文档已给出产出方式。
- `.app` bundle、代码签名与公证未做；若后续要上架或彻底消除 Gatekeeper 提示，可另行评估。
- 本轮为临时实测包，未提交、未打 tag、未发布 Release；发布动作待实测确认后决定。

---

## 11. 补齐「工具本体包 + 多插件包」架构（打包质疑复盘与修正）

> 用户质疑：Windows 是「工具本体包 + 多个独立插件包」，本体要控制体积、插件隔离且可独立分发；
> 而 Mac 只产出了 1 个 ZIP，是不是理解错了、做漏了？
> **结论：质疑成立，上一轮确实漏了插件分发链路。** 本章记录事实核查、偏差根因、修正实现与实测。

### 11.1 Windows 侧的既定架构（AGENTS.md 第 8 章 + `pack_release.py`）

| 产物 | 路径 | 内容 | 分发方 |
|------|------|------|--------|
| 工具本体包 | `out_exe/GameSaveCloudDisk_v<版本>.zip` | Python 运行时 + 业务代码 + 文档，**不含 `plugins/`、不含 `ffmpeg/`**，约 45–50 MiB | AI 上传 GitHub Release |
| 插件包 ×N | `out_exe/plugins/GameSaveCloudDisk_Plugin_<id>_v<插件版本>.zip` | 单个插件全部文件，包内 `GameSaveCloudDisk/plugins/<id>/…` | **发布者本人**上传到百度 / 夸克分享目录 |
| 插件清单 | `out_exe/plugins/plugins_manifest.json` → 打进工具包 `passion/app/plugins_manifest.json` | 每个插件的 id / 名称 / 目标版本 / 包名 / 大小 / SHA256 | 随工具包，无需单独上传 |

设计要点（也是我们 Mac 侧必须对齐的）：
- **本体与插件物理隔离**：工具包结构校验出现 `GameSaveCloudDisk/plugins/` 直接报错（`forbid_prefix`）。
- **插件版本独立**：内容没改 → 版本号不动、不发新包、不删旧包；改了 → 版本改成当前工具包版本。
- **客户端判断更新是纯本地的**：`plugin_install.items()` 拿清单目标版本与 `plugins/<id>/plugin.json`
  的已装版本比较，得出 `install` / `upgrade` / `none` / `external`，不需要联网。
- **插件包绝不上传 GitHub**，也**绝不由 AI 上传到网盘**（AGENTS.md 8.1.1 硬性禁止）。

### 11.2 上一轮 Mac 产物的真实状态（事实核查）

对 `mac_release/out/DLVPlayer_macOS_v1.65.0_arm64.zip` 逐条检查：

- 顶层含 `python/`、`passion/`、`macos_assets/`、`docs/`、`help/`、`.versions/`、入口脚本等；
- **不含 `plugins/` 目录**（打包脚本 `COPY_TOP` 白名单刻意排除，校验也把 `top/plugins/` 列为禁止项）；
- **`passion/app/plugins_manifest.json` 命中 0 条** —— 本体包里连插件清单都没有。

后果（真实缺陷，不是「设计取舍」）：
`plugin_install.expected_manifest()` 返回空 → `items()` 返回空 → 界面「插件安装」点进去没有任何可装项，
用户拿不到 `cast_tv`（投屏 TV）、`iqiyi`（爱奇艺解析）、`kpkuang`（看片狂人解析）这 3 个**纯代码、跨平台**
的插件。上一轮实测里 `/api/plugins/install/sources` 返回 200 且「不含 ffmpeg」，
掩盖了「清单缺失、其余插件也全都没有」这个更严重的问题。

### 11.3 偏差根因（我哪里理解错了）

上一轮把用户「**Mac 与 Windows 要隔离、不要影响 Windows**」以及「**FFmpeg 要开箱即用、不该让用户自己装**」
两条约束，错误地**扩大化**成了「Mac 不需要插件分发体系」：

1. 为了隔离 Windows 专属插件，`plugin_install.py` 在 Mac 上隐藏了 `ffmpeg` 条目，`plugins/__init__.py`
   过滤 `dlss5` —— 这一步是对的（见 9.2 隔离矩阵）。
2. 但把 FFmpeg 做成内置 wheel 之后，顺手在打包时把整个 `plugins/` 目录排除，且**没有生成插件清单**，
   等于把「只是 FFmpeg 这一个 Windows 二进制组件不走插件渠道」误推成「Mac 上所有插件都不走插件渠道」。
3. 混淆了两个不同的「体积」问题：Mac 本体包 122.9 MiB 是因为**必须自带 Python 运行时**
   （用户不能自己装 Python，这是 Mac 特有且不可避免的）；它与「插件隔离、本体不塞插件」并不矛盾。
   正确做法是像 Windows 一样把插件从本体里拿出来，而不是把插件体系一起删掉。

**正确结论**：Mac 只需要在插件层面隔离两个 Windows 专属项（`dlss5`、`ffmpeg`），
其余跨平台插件应沿用 Windows 那套「本体包 + 独立插件包 + 随包清单」架构。

### 11.4 修正实现（只改 `mac_release/pack_macos.py` 与两份文档）

产物结构改为与 Windows 同构：

```
mac_release/out/
├─ DLVPlayer_macOS_v1.65.0_arm64.zip        ← 工具本体包（仍不含 plugins/）
├─ plugins/
│  ├─ GameSaveCloudDisk_Plugin_cast_tv_v1.63.2.zip
│  ├─ GameSaveCloudDisk_Plugin_iqiyi_v1.0.0.zip
│  ├─ GameSaveCloudDisk_Plugin_kpkuang_v1.0.0.zip
│  └─ plugins_manifest.json                  ← 清单（同一份打进本体包）
├─ pack_report.txt
└─ SHA256SUMS                                ← 覆盖本体包 + 全部插件包
```

脚本新增的具体逻辑：

1. **`_scan_mac_plugins()`**：扫描 `plugins/*/plugin.json`，只收 Mac 适用插件。
   过滤 = `MAC_UNSUPPORTED_PLUGINS = {"dlss5", "ffmpeg"}` + 兜底防线
   （任何插件目录内含 `.exe` / `.bat` 一律跳过，防止将来新增 Windows 专属插件被误打进 Mac 包）。
   同时校验 `id` 与目录名一致、`version` 非空，与 `_find_package` / `manual_analyze_saved` 的假设对齐。
2. **`_write_plugin_zip()`**：每个插件独立 ZIP，包内路径 `GameSaveCloudDisk/plugins/<id>/…`，
   **文件名与 Windows 插件包完全一致** —— 因为这 3 个插件是纯 Python / JS / CSS，不含任何平台二进制，
   两个系统本来就共用同一份包，发布者上传时不会与 Windows 包冲突。
3. **`_verify_plugin_zip()`**：越界条目、`plugin.json`、`id` 一致性、Windows 可执行资产四项校验。
4. **`_manifest_payload()`**：生成清单，字段与 Windows 清单兼容
   （`schema` / `app_version` / `generated` / `plugins[]`），额外加 `platform: "macos"` 与 `arch` 标注；
   客户端只读已知字段，多余字段不影响解析。
5. **清单双写**：写 `out/plugins/plugins_manifest.json`，并在 staging 阶段 `shutil.copy2` 到
   `passion/app/plugins_manifest.json`，随本体包分发 —— 这是界面能列出插件的关键。
6. **校验加严**：`_verify_zip` 把 `top/passion/app/plugins_manifest.json` 列入必需文件，
   并比对本体包内清单与 `out/plugins/` 清单**逐字一致**、版本/平台标记正确、不含 Windows 专属插件。
7. **报告与校验和**：`pack_report.txt` 列出每个插件包的文件数、体积、SHA256 与清单插件；
   `SHA256SUMS` 覆盖本体包与全部插件包，`cd out && shasum -a 256 -c SHA256SUMS` 可整体验证。
8. **历史包保留**：与 Windows 发版规则一致，插件包**只覆盖同名包、绝不自动删除**（回滚依据）。

未改动的边界：`pack_release.py`、`release_publish.py`、`plugins/`、所有 `.bat` / `.exe`、
`plugin_install.py`、`plugins/__init__.py`、业务代码、`.versions/`、`README.md`。

### 11.5 用户实测插件的通道（无需网盘、无需 Cookie）

项目里已有「手动更新」通道（`plugin_install.manual_analyze_saved` / `manual_start`，v1.55.0），
它要求的正是 `GameSaveCloudDisk/plugins/<id>/` 结构，所以**零业务代码改动**即可复用：

界面「插件安装」看到 3 个插件（清单生效）→ 打开「手动更新」→ 拖入 `out/plugins/*.zip` →
预览确认 → 解压校验、覆盖安装到解压目录的 `plugins/<id>/`、`_hot_reload()` 热重载 → 刷新即可用。

正式分发时，发布者把这几个插件包放到网盘官方分享目录后，用户走标准「插件安装 / 更新插件」渠道，
与 Windows 完全一致。脚本不调用任何网盘上传 / 转存 / 分享接口（AGENTS.md 8.1.1）。

### 11.6 隔离矩阵（修正后）

| 项 | Windows 链路 | macOS 链路 |
|----|--------------|------------|
| 工具本体包 | `GameSaveCloudDisk_v*.zip`（不含 `plugins/`） | `DLVPlayer_macOS_v*_<arch>.zip`（不含 `plugins/`） |
| 插件清单 | 打进 `passion/app/plugins_manifest.json` | 打进同名文件，但只列 Mac 适用插件并标注 `platform`/`arch` |
| 跨平台插件 `cast_tv`/`iqiyi`/`kpkuang` | 独立插件包，网盘分发 | 同名独立插件包，格式一致，网盘分发（实测可走「手动更新」） |
| `dlss5` | 独立插件包，正常加载 | **不打 Mac 包、不进清单、加载时过滤** |
| `ffmpeg.exe` | `resource_only` 独立插件包，网盘分发 | **不打 Mac 包、不进清单、界面不展示** |
| FFmpeg 二进制 | 由上述插件提供 | 内置 `imageio-ffmpeg` wheel + 首次启动自检/自动下载（第 9 章）→ **第 12 章修订为独立插件包** |
| Python 运行时 | `python/` 便携运行时随工具包 | 自带 python-build-standalone 运行时（Mac 特有） |

> 本矩阵是第 11 章修正时的快照；`ffmpeg.exe` / FFmpeg 二进制两行已由 **第 12 章** 修订为
> 「Mac 侧产出第 4 个插件包 `ffmpeg_macos_<arch>`，本体包不含 FFmpeg 二进制」。

### 11.7 打包过程中发现并修复的第四个坑

首次按新方案出包后，实测「手动更新」上传插件包被拒：
`不是本程序的插件包（缺少 GameSaveCloudDisk/plugins/<id>/ 结构）`。

根因：我在 `_write_plugin_zip()` 里额外写了 `GameSaveCloudDisk/`、`GameSaveCloudDisk/plugins/`、
`GameSaveCloudDisk/plugins/<id>/` 三个**目录条目**，而 `manual_analyze_saved` 要求
`names` 中**每一个条目**都匹配 `^GameSaveCloudDisk/plugins/([^/]+)/`，目录条目不匹配即判非法。
对照 `pack_release.py::_zip_package` 确认：Windows 只写文件条目（`f.is_file()`），不写目录条目。

修复：去掉三个目录条目，`_verify_plugin_zip` 的越界判断收紧为严格前缀匹配。
这个坑已固化进脚本校验，后续不会再出现「包打出来但客户端不认」的情况。

### 11.8 实测结果（Darwin/arm64，Python 3.13.12，2026-12-13）

| 项目 | 结果 |
|------|------|
| 产物 | 本体包 `DLVPlayer_macOS_v1.65.0_arm64.zip` **122.87 MiB**（128838579 bytes，6244 条目，解压后 236.8 MiB）+ 插件包 3 个（25.4 / 7.0 / 6.6 KiB）+ 清单；`SHA256SUMS` 覆盖 4 个包，`shasum -a 256 -c` 全部 OK |
| 隔离 | 本体包仍**不含** `plugins/`；插件包内只有 `GameSaveCloudDisk/plugins/<id>/` 下的文件条目；`dlss5` / `ffmpeg` 两个包不产出、不进清单 |
| 清单 | `platform: macos` / `arch: arm64` / `app_version: 1.65.0`；本体包内清单与 `out/plugins/` 清单逐字一致（校验器强制比对） |
| 界面 | 解压后走**用户真实入口** `一键启动_mac.command`，服务就绪；`/api/plugins/install/sources` 返回 `manifest_available: true`、`button_state: install`，items 为 `cast_tv`(1.63.2) / `iqiyi`(1.0.0) / `kpkuang`(1.0.0)，全部 `action=install` |
| 本地安装 | 用 `/api/plugins/manual/upload` 上传 `cast_tv` 与 `iqiyi` 两个包，均返回 `ok:true` 并解析出 id / 名称 / 版本；`/api/plugins/manual/install` 后状态 `done`，`failed=[]`，日志「插件已热重载」 |
| 落盘与热重载 | 解压目录内出现 `plugins/cast_tv/`（6 个文件）与 `plugins/iqiyi/`（2 个文件）；`/api/plugins/meta` 返回 `total: 2`、`plugins: [cast_tv, iqiyi]`、`schemes_count: 2`、`errors: []` |
| 状态流转 | 安装后 `button_state: update`、`installed_count: 2`、`upgradable: ['kpkuang']`，`cast_tv`/`iqiyi` 变 `action=none` 且已装版本正确 —— 说明清单驱动的更新判断链路完整可用 |
| 其它接口 | `/api/app/platform` → macos/arm64，`/api/version` → 1.65.0；FFmpeg 从随包 wheel 离线就绪，`engine.ffmpeg_path()` 命中托管路径 |
| 静态检查 | `py_compile` / `bash -n` / `node --check` / `git diff --check` 全部通过 |
| 环境隔离 | 测试用 `GSCD_SAVE_PROJ_DIR` / `GSCD_APP_SUPPORT_DIR` 指向 `/tmp`，未触碰真实 `save_proj/` 与 `~/Library`；服务已停止、8765 端口释放 |

修复 11.7 的目录条目坑之后，第一次「手动更新」被拒、第二次全链路通过，两次结果对比也反向验证了
`manual_analyze_saved` 的结构约束确实被正确满足。

### 11.9 约束与遗留

- 版本号保持 **1.65.0**（上一轮已按用户要求升第二位），本轮**不升版本**：属打包方案修正，
  且不新建 `.versions/` 记录、不改 README 版本行。
- **未提交、未打 tag、未发布 Release**；未调用任何网盘接口上传插件包。
- 插件包由发布者本人上传到网盘分享目录；交付时只需列出本次产出/更新的插件包文件名。
- Intel Mac 包仍需在 x86_64 环境产出；插件包本身是纯代码，两个架构共用同一份。

---

## 12. FFmpeg 插件化回归：4 个插件包 + 本体瘦身（打包质疑复盘之二）

> 本章是当前**最终方案**，覆盖第 3.5 / 9 / 11 章中「Mac FFmpeg 内置在本体包、不走插件渠道」的旧结论。

### 12.1 用户的质疑与事实核查

用户指出：Windows 打出 **5 个插件包**，Mac 只打出 **3 个**；Mac 不支持 DLSS 5 所以少一个是对的，
但 **FFmpeg 也应该是一个插件**，Mac 应当是 4 个插件包；而且本体包应该更小 —— 怀疑 FFmpeg 被塞进了本体。

逐项核查（以代码与产物为准，不凭印象）：

| 核查项 | 事实 |
|--------|------|
| `plugins/` 源码目录 | 5 个：`cast_tv` / `dlss5` / `ffmpeg` / `iqiyi` / `kpkuang`；`pack_release.py::_build_plugin_pkg` 每个目录产出一个包 → Windows 5 个 |
| `plugins/ffmpeg/plugin.json` | `resource_only: true`，版本 1.51.0，描述明确写「只是 ffmpeg.exe 本体（约 89 MB）」；源码目录里只有这一份声明，没有二进制（打包时由发布环境提供 `ffmpeg.exe`） |
| Mac 产物（第 11 章修正后） | `mac_release/out/plugins/` 只有 3 个包；清单 `plugins_manifest.json` 只有 3 项，note 写「FFmpeg 由 Mac 包内置原生二进制提供，不走插件渠道」 |
| Mac 本体包体积 | `DLVPlayer_macOS_v1.65.0_arm64.zip` = **122.87 MiB**（压缩后），原始 236.8 MiB |
| FFmpeg 在本体包里占多少 | 35 个相关条目、原始 **97.2 MiB** / 压缩 **68.8 MiB**（≈ 本体压缩体积的 **57%**）：`macos_assets/ffmpeg/` 两份离线 wheel 47.3 MiB，以及 `python/lib/python3.13/site-packages/imageio_ffmpeg/binaries/ffmpeg-macos-aarch64-v9.0` **49.66 MiB** |

**结论：用户的判断完全正确。** FFmpeg 确实被内嵌在本体包里，且是本体膨胀的主因；
「少一个 DLSS 5」之外的 FFmpeg 插件包被漏掉了。

### 12.2 偏差根因（我上一轮哪里又理解偏了）

连续两轮把「隔离」理解扩大化：

1. 第 9 轮为解决「Mac 拿到手就能用 FFmpeg，不能让用户 `brew install`」，选了
   `imageio-ffmpeg==0.8.2; sys_platform == "darwin"` 随依赖装二进制 + `macos_assets/ffmpeg/`
   离线 wheel 双保险，并让 `macos_ffmpeg_check.py` 首次启动自检/自动下载 —— 这一步本身没错。
2. 第 10 轮打自包含包时，把这套「内置二进制」原样复制进了本体包，于是本体包同时带了
   两份 wheel（47 MiB）与 site-packages 里的 49.66 MiB Mach-O。
3. 第 11 轮补「本体 + 多插件包」架构时，为了不把 Windows 的 `ffmpeg.exe` 插件包带进 Mac，
   在 `pack_macos.py` 用 `MAC_UNSUPPORTED_PLUGINS = {"dlss5", "ffmpeg"}` 把 `ffmpeg` 源码目录
   整个排除，并在 `plugin_install.py` 的 `local_plugins()` / `items()` 里加 Mac 侧 `ffmpeg` 隐藏 ——
   于是 **Mac 连自己的 FFmpeg 插件包也一起没有了**。

混淆的两个概念：
- **「FFmpeg 免安装」≠「FFmpeg 必须进本体包」**：可以是一个随分发提供的独立插件包，
  由首次启动**自动装配**，用户同样不需要做任何安装动作。
- **「Windows 的 ffmpeg.exe 不能在 Mac 用」≠「Mac 不需要 ffmpeg 插件」**：Mac 应该产出**自己的**
  FFmpeg 插件包（Mach-O 二进制），而不是删掉整个插件位。

### 12.3 目标架构（与 Windows 同构）

```
mac_release/out/
├─ DLVPlayer_macOS_v1.65.0_arm64.zip                    ← 本体包，不含 plugins/、不含任何 FFmpeg 二进制/wheel
└─ plugins/
   ├─ GameSaveCloudDisk_Plugin_cast_tv_v1.63.2.zip
   ├─ GameSaveCloudDisk_Plugin_iqiyi_v1.0.0.zip
   ├─ GameSaveCloudDisk_Plugin_kpkuang_v1.0.0.zip
   ├─ GameSaveCloudDisk_Plugin_ffmpeg_macos_arm64_v1.65.0.zip   ← 第 4 个：Mac 专用 FFmpeg 资源插件
   ├─ plugins_manifest.json                            ← 4 项（同一份打进本体包）
   └─ .fingerprints.json                              ← 插件包内容指纹（复用依据）
```

Windows 5 个插件 = 3 个跨平台插件 + `dlss5` + `ffmpeg`（ffmpeg.exe）；
Mac 4 个插件 = 3 个跨平台插件 + `ffmpeg_macos_<arch>`（Mach-O）。**唯一排除项就是 `dlss5`**。

### 12.4 关键设计决策

**① 为什么 Mac FFmpeg 插件的 id 要带 `macos_<arch>` 后缀（`ffmpeg_macos_arm64`）**

- 插件安装链路 `plugin_install._PLUGIN_RE` = `^GameSaveCloudDisk_Plugin_(?P<id>.+?)_v(?P<ver>…)\.zip$`，
  `_find_package` 用解析出的 id 与清单 `id` 比对。若 Mac 仍叫 `ffmpeg` 却用不同文件名，
  网盘渠道会「按 id 兜底取最高版本」，**有可能把 Windows 的 `ffmpeg.exe` 包装到 Mac 上**。
- 带后缀后，包名 `GameSaveCloudDisk_Plugin_ffmpeg_macos_arm64_v1.65.0.zip` 解析出 id
  `ffmpeg_macos_arm64`，与包内目录、清单 id 三者一致，走标准渠道也能精确匹配；
  与 Windows 的 `GameSaveCloudDisk_Plugin_ffmpeg_v1.51.0.zip` 在分享目录里**不撞名、不互相覆盖**。
- 该 id 满足 `_MANUAL_ID_RE`（`^[A-Za-z0-9_-]+$`）、`plugins._valid_manifest` 的 id 字符集，
  可直接被项目已有的「手动更新」通道识别。

**② 本体包怎么瘦身**

| 剔除项 | 位置 | 做法 |
|--------|------|------|
| 两份离线 wheel（47.3 MiB） | `macos_assets/ffmpeg/*.whl` | `EXCLUDE_GLOBS` 加 `*.whl`；本体只保留 `THIRD_PARTY_NOTICES.md`（GPL 义务说明） |
| wheel 内 Mach-O（49.66 MiB） | `python/lib/python3.13/site-packages/imageio_ffmpeg/binaries/ffmpeg-macos-*` | `_copy_runtime` 对 `imageio_ffmpeg` 目录用 `shutil.ignore_patterns("ffmpeg-macos-*")`；保留 Python 包装代码（可导入、可诊断） |
| 校验防线 | `_verify_zip` | 新增 `ffmpeg_in_body` 检查：出现任何 `.whl` / `imageio_ffmpeg/binaries/ffmpeg-` / `macos_assets/ffmpeg/ffmpeg*` 直接拒绝出包 |

**③ 为什么仍然「开箱即用」**

`macos_ffmpeg.prepare()` 的供给顺序调整为（全部 Mac 专用，Windows 不走该模块）：

1. 应用支持目录里上次落盘的托管二进制（快速复检）；
2. **随分发提供的 Mac 专用 FFmpeg 插件包**（新增，首选离线来源）；
3. 随运行环境安装的 `imageio-ffmpeg` wheel 内二进制（源码态 / 旧版包兜底）；
4. 随工程预置的离线 wheel；
5. 清华 → 阿里云 → 中科大 → PyPI 官方镜像自动下载（SHA256 校验 + 解压 + 实跑验证）。

第 2 步 `local_plugin_package(arch)` 在 `ROOT/plugins`、`ROOT.parent/plugins`、
`ROOT.parent.parent/plugins`、`macos_assets/plugins` 以及环境变量 `GSCD_MAC_PLUGIN_DIR`
里找 `GameSaveCloudDisk_Plugin_ffmpeg_macos_<arch>_v*.zip`。分发时把 `plugins/` 与本体包
放在同一层即可命中；打包校验阶段用 `GSCD_MAC_PLUGIN_DIR` 指向 `out/plugins/` 做等价验证。

**④ 首次启动自检 / 失败提示没有退化**

插件包来源同样走完整的 `verify()`：读 `plugin.json` 的 `platform`/`arch`、读 Mach-O cputype、
比 `exe_sha256`、实跑 `ffmpeg -version`。不适配时终端明确打印
「预先配置的 FFmpeg 插件包与当前环境不适配」并进入下一来源；全部失败仍由
`macos_ffmpeg_check.py` 打印逐来源原因、影响范围、四条处置建议（含插件包文件名），
提供重试 / 降级启动 / 退出，最多 3 次。

### 12.5 逐项技术细节

| 文件 | 改动 |
|------|------|
| `passion/app/core/macos_ffmpeg.py` | 新增 `plugin_id()` / `plugin_package_dirs()` / `local_plugin_package()` / `_install_from_plugin_zip()` / `_install_plugin_dir_best_effort()`；`prepare()` 插入插件包来源；`_failure()` 提示加插件包文件名；`diagnostics()` 加插件包快照；头部文档重写为「插件化 + 自动装配」 |
| `passion/app/core/platform_compat.py` | `ffmpeg_candidates()` 的 **Mac 分支**在托管路径之后插入 `plugins/ffmpeg_macos_<arch>/{ffmpeg,ffmpeg-arm64,ffmpeg-x86_64}`；`IS_WINDOWS` 分支（4 个 `ffmpeg.exe` 候选）逐字未变 |
| `passion/app/core/plugin_install.py` | 新增 `import subprocess`；`_post_apply()` 保留 `pid == "ffmpeg"` 的 Windows 行为，另对 Mac 的 `ffmpeg_macos_*` 补 `chmod 0755` 与 `xattr -d com.apple.quarantine`，并重置 ffmpeg 缓存。**原因**：`zipfile.extractall` 不恢复 Unix 可执行位，用户走界面「手动更新」装完插件包后二进制会是 0644 |
| `passion/macos_ffmpeg_check.py` | 终端横幅改为「以随分发插件包提供并自动装配」 |
| `一键启动_mac.command` | 注释同步；调用点不变 |
| `mac_release/pack_macos.py` | 见下 |
| `passion/requirements.txt` | **不改**：`imageio-ffmpeg==0.8.2; sys_platform == "darwin"` 保留，源码态 Mac 开发 / 旧包兜底仍可用；Windows 因平台标记完全跳过 |

`pack_macos.py` 的具体实现：

- 新增 `FFMPEG_SPECS`（按 arch 存 wheel 文件名、wheel SHA256、wheel 内二进制条目名、
  `exe_sha256`、`ffmpeg_version`），`FFMPEG_WHEELS` 由其派生，与 `macos_ffmpeg.WHEELS` 逐值一致。
- `_ffmpeg_plugin_meta()` 生成**只属于 Mac 产物**的 `plugin.json`（不碰源码 `plugins/ffmpeg/plugin.json`）：
  `id=ffmpeg_macos_<arch>`、`platform=macos`、`arch=<arch>`、`resource_only=true`、
  `capabilities` 全 false、`version` = 当前工具包版本（AGENTS.md 8.2.4：插件内容改动 → 版本跟工具包版本）。
- `_build_ffmpeg_plugin()`：校验 wheel SHA256 → 从 wheel 抽出 Mach-O → 校验 `exe_sha256`
  与 Mach-O cputype → 写 `plugin.json` + `ffmpeg`（chmod 0755）→ `_write_plugin_zip`
  → `_verify_plugin_zip`。指纹 = sha256(plugin.json + 二进制 + 版本 + 架构)，
  记录在 `out/plugins/.fingerprints.json`；**指纹未变且包已存在则复用**，符合 AGENTS.md 8.2.3/8.3。
- `_write_plugin_zip()` 按源文件实际可执行位写 `external_attr`（Mac 插件的 `ffmpeg` 为 0755，
  普通代码插件仍全部 0644，与 Windows 一致）。
- `_build_plugins()` 在 3 个源码插件之后追加第 4 个，并强制 `len(entries) == 4`；
  历史插件包仍**永久保留不删**（回滚依据）。
- `_manifest_payload()` 的 note 改为「4 个插件；dlss5 为唯一排除项；FFmpeg 以 Mac 专用插件包分发」。
- `_verify_zip()`：required 去掉两份 wheel、改为要求 `THIRD_PARTY_NOTICES.md`；
  新增 `ffmpeg_in_body` 红线；清单 id 必须与
  `[cast_tv, iqiyi, kpkuang, ffmpeg_macos_<arch>]` 完全一致；
  解压校验给 `macos_ffmpeg_check.py` 注入 `GSCD_MAC_PLUGIN_DIR=out/plugins/`，
  验证「插件包离线装配 FFmpeg」这条真实路径。
- `使用说明_Mac.txt` / `pack_report.txt` 文案同步（4 个包、plugins/ 与本体同级、FFmpeg 自动装配）。

### 12.6 Windows 零影响论证

- `pack_release.py`、`release_publish.py`、所有 `.bat` / `.exe`、`plugins/` 源码、
  `out_exe/`、`plugins_manifest.json`（Windows 版）、`.versions/`、`README.md` 本轮**一个字节未改**。
- `macos_ffmpeg.py` / `macos_ffmpeg_check.py` 只在 `sys.platform == "darwin"` 生效；
  Windows 启动链路（`一键启动.bat` → `DLVPlayer启动器.exe`）不引用它们。
- `platform_compat.ffmpeg_candidates()` 的 `IS_WINDOWS` 分支返回值逐字未变；
  `plugin_install._post_apply()` 的 `pid == "ffmpeg"` 分支行为逐字未变（只多了 Mac 分支）。
- `requirements.txt` 的 `imageio-ffmpeg` 行带 `sys_platform == "darwin"` 标记，Windows 上 pip 求值为 False。
- Mac 的 FFmpeg 插件包 id/包名带 `macos_<arch>` 后缀，与 Windows `ffmpeg` 包在网盘分享目录里不撞名，
  `_find_package` 也不会把两者互相误配。

### 12.7 实测结果（Darwin/arm64，Python 3.13.12，2026-12-13）

| 项目 | 结果 |
|------|------|
| 产物 | 本体包 **52.6 MiB**（6240 条目，原始 138.2 MiB，较上一版 122.87 MiB **减少 70.3 MiB / 57%**）+ 插件包 **4 个**：25.4 KiB / 7.0 KiB / 6.6 KiB / **21.6 MiB**（FFmpeg 插件，FFmpeg 9.0，arm64）+ 清单 + 指纹文件 |
| 本体瘦身红线 | 包内 `.whl` / `imageio_ffmpeg/binaries/ffmpeg-*` 条目为 0；`macos_assets/ffmpeg/` 只剩 `THIRD_PARTY_NOTICES.md`；校验器强制比对，混入即拒绝出包 |
| 插件包结构 | FFmpeg 插件包仅 2 个文件条目：`ffmpeg`（0755，49.66 MiB Mach-O）与 `plugin.json`（0644）；无目录条目，可被 `manual_analyze_saved` 识别 |
| 打包内置校验 | `DEPS OK`、runtime_guard 通过、**FFmpeg 从随分发插件包离线装配**（日志含「插件组件适配当前环境，已就绪」，无「正在自动下载」）、`engine.ffmpeg_path()` 命中托管路径、清单 4 项 `cast_tv / ffmpeg_macos_arm64 / iqiyi / kpkuang`、本体包内清单与 out/plugins 逐字一致 |
| 真实入口端到端 | 解压本体包 + 把 `plugins/` 放同级 → 双击 `一键启动_mac.command` → 18 秒服务就绪，日志显示自动安装 `plugins/ffmpeg_macos_arm64` 并落盘 `~/Library/.../ffmpeg/ffmpeg`（用 `GSCD_APP_SUPPORT_DIR` 重定向到 `/tmp`），**全程离线** |
| 界面插件列表 | `/api/plugins/install/sources` 返回 4 项：`cast_tv`/`iqiyi`/`kpkuang` 为 `action=install`，`ffmpeg_macos_arm64` 为 `action=none` 且 `installed=1.65.0`、`resource_only=true`；无 `dlss5`、无 Windows `ffmpeg` |
| 手动更新 | 上传其余 3 个包全部 `ok:true`，安装 `done`、`failed=[]`；热重载 `total=4`、`plugins=[cast_tv, ffmpeg_macos_arm64, iqiyi, kpkuang]`、`schemes_count=4`、`errors=[]`；`button_state` 从 `update` → `idle`，`installed_count=4` |
| FFmpeg 能力 | `libx264` 真实转码生成 mp4 成功；`/api/app/platform` → macos/arm64，`/api/version` → 1.65.0 |
| 边界用例 | 造一个 `arch=x86_64` 的错架构插件包 → 明确返回「插件包架构不匹配（包：x86_64；本机：arm64）」；失败提示首条给出应存在的插件包文件名 |
| 修掉的第五个坑 | 首次出包时 `_install_from_plugin_zip` 未先创建托管目录，写 `.ffmpeg.incoming` 抛 `FileNotFoundError`，被误判为「插件包不适配」而**回退联网下载**；已先 `mkdir` 修复，并在 `_verify_zip` 中把「出现正在自动下载 / 缺少插件包就绪标记」直接判为打包失败，杜绝降级被掩盖 |
| 静态检查 | `py_compile` / `bash -n` / `node --check` / `git diff --check` 通过；`SHA256SUMS` 覆盖 5 个包，`shasum -a 256 -c` 全 OK |
| 环境隔离 | 测试用 `GSCD_SAVE_PROJ_DIR` / `GSCD_APP_SUPPORT_DIR` 指向 `/tmp`，未触碰真实 `save_proj/` 与 `~/Library`；服务已停止、8765 端口释放 |

### 12.8 约束与遗留

- 版本号保持 **1.65.0**，本轮**不升版本**、不新建 `.versions/`、不改 README 版本行。
- **未提交、未打 tag、未发 Release**；未调用任何网盘接口；插件包上传仍由发布者本人完成。
- Intel Mac 包需在 x86_64 环境用 `--arch x86_64` 产出，届时 FFmpeg 插件包为
  `ffmpeg_macos_x86_64`（FFmpeg 9.0.2）；3 个纯代码插件包两架构共用。
- `.app` bundle / 签名公证仍未做，Gatekeeper 首次拦截仍需 `xattr -r -d com.apple.quarantine .`。

