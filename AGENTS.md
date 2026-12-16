# AGENTS.md — 工程协作规范（Agent 必读）

> **本文件是 Agent 的行为规范。每次执行任务前、每次提交代码前，Agent 都必须先读取并遵循本文件。**

## 1. 工程速览

- **项目**：游戏存档云备份管理器（GameSaveCloudDisk）——把本地游戏存档备份到百度/夸克网盘
- **技术栈**：Python 3.13 便携版（`python/`）+ FastAPI + Uvicorn（127.0.0.1:8765）；前端 Vue 3 + Element Plus（vendored，运行时模板编译）
- **启动**：双击工程根目录 `一键启动.bat`（启动服务并自动打开浏览器）
- **后端入口**：`passion/app/main.py`；API 路由在 `passion/app/api/`；核心逻辑在 `passion/app/core/`
- **前端**：`passion/web/`（index.html 模板 + app.js + style.css），静态资源已加 no-cache 与版本参数

## 2. 用户数据隔离（红线，必须遵守）

- `save_proj/` 是**唯一用户数据根目录**（项目记录、registry.json、Cookie 密文/密钥/日志 `save_proj/data/`、Cookie 备份 `save_proj/Cookie备份/`）
- `save_proj/` 与 `python/`（便携运行时）已被 `.gitignore` 忽略，**任何情况下不得提交、不得改动其忽略规则来"恢复跟踪"**
- 调试脚本、临时文件放系统 TEMP，不进工程根目录
- `help/` 目录（捐赠二维码等展示资源）与 `.versions/` 目录**应提交**

## 3. 版本管理规则（每次更新必须执行）

- 版本目录：`.versions/`（本地隐藏属性，但**必须提交进 Git**）
- **每完成一轮功能/修复，必须新建版本文件**：`.versions/<版本号>.json`，文件名与版本号完全一致
- JSON 字段：`version / date / title / summary / changes[]（type: feature|fix|refactor|docs|chore + desc）/ files[]（本次变更文件清单）`
- 版本号递增：**跟功能挂钩**——小修复/样式微调 +0.0.1（如 1.1.3→1.1.4）；新功能 +0.1.0；大改版 +1.0.0
- **纯文档/协议类改动不升版本号**（LICENSE、README、AGENTS 规则、docs/ 说明等，与程序功能无关的一切文档改动）：不新建 `.versions/` 文件、不改程序版本号、**不打包 ZIP、不发布 Release**，只需以 `docs` 类型 commit 并 push 推送到 GitHub 即可，流程到此结束
- 首页顶部与左栏底部自动显示 `.versions/` 中最新版本号（后端 `GET /api/version`）
- **README 版本同步（必做）**：每次新建 `.versions/<版本号>.json` 更新版本时，必须同步更新根目录 [README.md](../README.md) **顶部显眼位置**的版本号（徽章 + "当前版本"行及发布日期）——README 面向远程仓库展示，版本号必须与 `.versions/` 最新记录一致；遗漏同步视为提交不合格

## 4. Commit 规范（Conventional Commits，每次提交必须遵循）

格式：`<type>(<scope>): <中文主题>`，主题 ≤50 字，不加句号。

| type | 含义 | 示例 |
|------|------|------|
| feat | 新功能 | `feat(backup): 一致性时间戳校验` |
| fix | 缺陷修复 | `fix(web): 修复面板消失的运行时编译问题` |
| refactor | 重构（不改行为） | `refactor(core): 抽取资源管理器公共逻辑` |
| docs | 仅文档 | `docs: 新增 AGENTS.md 工程协作与提交规范` |
| chore | 构建/工具/杂项 | `chore: 用户数据统一收纳至 save_proj` |
| style | 仅样式/格式 | `style(web): 捐赠对话框暖色主题` |
| perf | 性能优化 | `perf(engine): 文件清单并行扫描` |
| test | 测试 | `test: 调度间隔解析用例` |
| revert | 回滚 | `revert: 回滚 xxx` |

- scope 可选，常用：`api` / `core` / `web` / `docs` / `version`
- 多内容提交用 body 列要点（每行一个 `- ` 条目），版本发布提交在 body 注明版本号并指向 `.versions/` 记录
- **开发前必先拉取（强制）**：任何功能开发 / 修复开工前，先 `git stash push -u`（若有未提交改动）→ `git pull --ff-only origin main` → `git stash pop`，确认已拉到 `origin/main` 最新代码再动手修改，随后再提交；禁止在过期基线上开发后才发现冲突。多端（Windows / macOS）都可能推送代码，务必先拉后改
- **提交前流程**：① 读本文件；② `git status` 确认不含用户数据；③ `node --check passion/web/app.js`（若改了前端）；④ 服务健康检查通过后才提交
- 一次提交聚焦一个主题；版本文件随对应功能一起提交
- **单远程（强制）**：仅 `origin` = GitHub 一个远程；每次提交后执行 `git push origin main`。**Gitee 远程已被移除并永久弃用**：禁止新增 `gitee` 远程、禁止向其推送任何分支 / tag / Release

## 5. 验证要求（提交前必须完成）

- 后端改动：重启服务 + 对应接口实测（urllib 冒烟）
- 前端改动：`node --check` + 浏览器实测（元素渲染、交互流程、控制台无错误）
- 数据迁移类改动：验证旧数据兼容（如 Cookie 解密、registry 收编）
- 交付时向用户说明：改了什么、为什么、验证结果、遗留项

## 6. 其他约定

- 用户沟通语言：中文
- 后端注释、文档、commit message 均用中文
- 前端全局函数必须挂 `app.config.globalProperties`（运行时模板编译限制）
- Pydantic 模型新增字段必须显式声明（未声明字段被静默丢弃）
- PowerShell 5 下 JSON 反斜杠转义需谨慎，验证以原始 JSON 片段为准

## 7. 远程仓库与 Release 发布（仅 GitHub）

- **唯一远程**：`origin` → `https://github.com/AiVisualStoryNote/GameSaveCloudDisk.git`
- **本机已配置 HTTPS → SSH 自动重写**（本机直连 GitHub 的 HTTPS 需经本地代理，且代理对 `github.com:443` 常返回 502；SSH 443 通道稳定）：
  ```bash
  git config --global url."ssh://git@ssh.github.com:443/".insteadOf "https://github.com/"
  ```
  配置后 `git push origin main` / `git fetch origin` 会自动走 `ssh://git@ssh.github.com:443/...`，命令写法不变。
  新环境若未配置且 `git push` 报 `CONNECT tunnel failed, response 502`，直接执行上面这条命令即可（SSH 公钥已认证为 `microlKL`，是仓库协作者）。
  注意：`api.github.com` / `uploads.github.com` 走 HTTPS 正常，所以 `release_publish.py` 不受影响。
- **Gitee 已移除**：本地 `gitee` 远程已删除，不再向 Gitee 推送分支、tag 或 Release；文档、脚本、对话中一律不再提双仓库同步
- 普通提交：`git push origin main`
- 版本发布：tag 名统一为 `v<版本号>`，`git push origin v<版本号>`
- **打包产物（v1.51.0 起）**：`pack_release.py` 产出 **工具包**（v1.68.0 起 `DLVPlayer_Windows_v<版本>.zip`，与 Mac 的 `DLVPlayer_macOS_v<版本>_<架构>.zip` 命名对称；**v1.70.1 起每轮再复制一份字节完全一致的 `GameSaveCloudDisk_v<版本>.zip` 兼容名**，供只认旧命名的老客户端升级；不含 `plugins/` 与 `ffmpeg/`，约 45–50 MiB）+ **每个插件一个独立包**（`out_exe/plugins/GameSaveCloudDisk_Plugin_<id>_v<插件版本>.zip`）+ **插件清单**（`plugins_manifest.json`，打进工具包）。三者的版本规则见 **第 8 章**，必须遵守。ZIP 内顶层目录恒为 `GameSaveCloudDisk/`（改名只动文件名，安装校验与部署脚本不变）
- Release 资产：**只上传工具包的两个命名**（`release_publish.py --split 0`，单包直传，不再分卷）——新名 `DLVPlayer_Windows_v<版本>.zip` 与兼容名 `GameSaveCloudDisk_v<版本>.zip` 两份都传，内容字节完全一致；新客户端优先选新名，老客户端仍可找到旧名自动升级
- 插件包**绝不**上传 GitHub，由发布者放到百度 / 夸克官方分享目录，用户通过界面「插件安装 / 更新插件」转存下载；**未改动插件的旧版本包必须保留在 `out_exe/plugins/` 与网盘分享里**，不能删
- 自动更新客户端同时兼容「单个完整 ZIP」与「`.zip.NNN` 分卷」两种资产形态（分卷能力保留，工具包再次变大时可回退 `--split 95`）
- 发布后核对：`origin/main` 最新提交、tag 指向、Release 资产名与大小、SHA256SUMS 一致；`out_exe/` 根目录只有本次工具包与 `pack_report.txt`，`out_exe/plugins/` 里保留全部插件包

## 8. 插件与工具包独立版本管理（强制规范）

> 本节是打包与发版的核心规则。**换人 / 换 AI 接手开发时，先读本节再动手**，违反会导致用户装了包但版本号没变、或旧插件包被误删而无法回滚。

### 8.1 三类产物

| 产物 | 路径 | 内容 | 谁负责上传、传到哪 |
|------|------|------|----------|
| 工具包 | `out_exe/DLVPlayer_Windows_v<工具包版本>.zip`（v1.68.0 起；旧名 `GameSaveCloudDisk_v<版本>.zip` 仍兼容升级） | Python 运行时 + 业务代码 + 文档，**不含 `plugins/`、不含 `ffmpeg/`**；ZIP 内顶层 `GameSaveCloudDisk/` 不变 | **AI 上传** → GitHub Release |
| 插件包 | `out_exe/plugins/GameSaveCloudDisk_Plugin_<id>_v<插件版本>.zip` | 单个插件的全部文件（包内 `GameSaveCloudDisk/plugins/<id>/…`） | **发布者本人手动上传** → 百度 / 夸克网盘分享目录 |
| 插件清单 | `out_exe/plugins/plugins_manifest.json`（同时打进工具包 `passion/app/plugins_manifest.json`） | 每个插件的 id / 名称 / 目标版本 / 包名 / 大小 / SHA256 | 随工具包（无需单独上传） |

> ### ⛔ 8.1.1 硬性禁止：AI 不得上传插件包到网盘
>
> **插件包⇢网盘分享目录这一步只由发布者（人类）自己完成，AI 与任何自动化脚本一律不许做。**
>
> - 禁止调用百度 / 夸克 / 迅雷的任何上传、转存、分享、创建分享链接接口去处理 `out_exe/plugins/*.zip`；
> - 禁止把插件包写进 `passion/app/share_links.json`、`update_shares.json` 指向的分享目录，也禁止为此新建分享；
> - AI 在发版流程里的产出边界就是：**打包（含插件包与清单）+ 上传工具包到 GitHub Release + push 代码与 tag**，到此结束；
> - 交付时只需**告知**发布者「本次新增 / 更新了哪些插件包、文件名是什么、请自行上传到网盘分享目录」，
>   未改动的插件包保持原样留在分享里，不要提示删除；
> - 这样限制的原因：网盘账号与分享内容归发布者本人掌握，AI 误传 / 误删 / 误建分享会直接影响所有用户拿到插件，
>   且分享目录里的历史插件包是回滚依据，不容自动清理。

### 8.2 版本号规则

1. **工具包版本**以 `.versions/<版本>.json` 为准，唯一事实来源。
2. **每个插件有独立版本**，写在 `plugins/<id>/plugin.json` 的 `version` 字段。
3. **插件内容没改动 → 版本号不动**：不发新包、不删旧包、清单继续引用旧包。
4. **插件内容有改动 → 必须把该插件 `plugin.json` 的 `version` 改成本次工具包版本**
   （例如本次发 `v1.51.0`，改动了 `dlss5`，则 `plugins/dlss5/plugin.json` 的 `version` 必须是 `1.51.0`）。
   这样「插件版本 = 它最后一次修改时的工具包版本」，任意时刻都能一眼看出该插件属于哪次发版。
5. **一次发版可以只改插件、不改业务代码**，但工具包版本仍要递增（哪怕只 +0.0.1），
   因为清单是打进工具包分发的 —— 工具包不升版，用户永远拿不到新清单，也就看不到插件更新。
6. 未改动的插件保持它原来的版本号（例如 `iqiyi` 一直停在 `1.0.0` 是正常且正确的），
   **不要为了让版本号看起来整齐而去批量改插件版本**。

### 8.3 打包自动校验（`pack_release.py` 已内置）

- 脚本按「逐文件 SHA256」计算插件内容指纹，与 `out_exe/plugins/.fingerprints.json` 的上次记录对比。
- **指纹变了但 `plugin.json` 的 version 没变** → 直接报错退出，提示把 version 改成当前工具包版本。
  确需临时绕过（例如只改了注释）用 `--allow-unchanged-version`，但**禁止**在正式发版时使用。
- 指纹没变且已有同名包 → 打印 `=` 并直接复用，不重新压缩（省几分钟）。
  需要强制重打用 `--force-repack`。
- 工具包结构校验：出现 `GameSaveCloudDisk/plugins/` 或 `GameSaveCloudDisk/ffmpeg/` 直接报错。
- 插件包结构校验：只能有 `GameSaveCloudDisk/plugins/<id>/` 下的条目，越界即报错。
- 清理策略：`out_exe/` 根目录的旧工具包会被删除；**`out_exe/plugins/` 里的插件包永久保留**。

### 8.4 发版标准流程

```bat
python\python.exe pack_release.py
python\python.exe release_publish.py --split 0
```

1. 改代码 → 改 `plugins/<id>/plugin.json` 的 version（如有插件改动）→ 新建 `.versions/<版本>.json`
2. `pack_release.py`：生成/复用插件包 → 生成清单 → 打工具包 → 写 `pack_report.txt`
3. 提交 + 打 tag + push（见第 4、7 章）
4. `release_publish.py --split 0`：只传工具包与 SHA256SUMS
5. **AI 的流程到此结束**（第 1–4 步）。插件包的上传属于发布者本人的事，见 8.1.1：
   交付时只列出「本次新增 / 更新了哪些插件包 + 文件名」，**不要**去调网盘接口上传，也不要建议 AI 分批上传
6. 发布者自行上传插件包后，核对：工具包能正常下载；界面「插件安装 / 更新插件」状态与清单一致

### 8.5 新增一个插件的步骤

1. 建 `plugins/<id>/`，写 `plugin.json`（`id`/`name`/`version` 必填，`id` 与目录名一致）
2. `version` 填当前工具包版本（新增即本次发版内容）
3. 递增工具包版本、写 `.versions/` 记录
4. `pack_release.py` 会自动发现并打包，清单自动收录
5. 上传新插件包到网盘分享

### 8.6 FFmpeg 是插件，不是工具本体

`ffmpeg/ffmpeg.exe` 已迁到 `plugins/ffmpeg/`，由 `plugins/ffmpeg/plugin.json` 声明（`resource_only: true`），
随插件包分发。查找顺序见 `passion/app/core/downloader/engine.py::_find_ffmpeg`
（`plugins/ffmpeg` → 旧 `ffmpeg/` 兼容 → 系统 PATH）。安装后调用 `reset_ffmpeg_cache()` 立即生效。
**禁止**再把 ffmpeg 加回 `TOOL_COPY_TOP`。

### 8.7 客户端如何判断「有更新」

`GET /api/plugins/install/sources` 返回每个插件的 `action`：

- `install`：清单有、本地没装
- `upgrade`：清单目标版本 > 本地已装版本
- `none`：已是最新（仍可勾选，效果为卸载重装）
- `external`：本地自装、不在清单里（不可勾选）

按钮态：一个都没装 → `install`（「插件安装」）；有 `install`/`upgrade` → `update`（「更新插件」+ 琥珀色闪烁）；
全部最新 → `idle`（「插件管理」灰显但仍可点进去重装）。

### 8.8 命名红线：用户可见名称禁止出现具体网站 / 平台名（强制，版权规避）

> 涉及插件、解析方案、按钮 / 菜单、提示文案等**用户可见的显眼名称**时，一律用功能化、
> 通用化措辞，**禁止**把具体网站 / 平台的名字或拼音写进去。这是硬性规则，不是风格建议。

- **禁止出现在**：插件中文名 `name`、**插件英文 id / 插件目录名**、方案 `schemes[].name`/`desc`
  与方案 id、下载器下拉项、按钮 / 菜单文案、README / 文档标题与展示说明等显眼位置。
- **典型案例（均须改写）**：爱奇艺、看片狂人、抖音、小红书、哔哩哔哩 / B 站、YouTube、
  `iqiyi`、`kpkuang`、`douyin`、`xiaohongshu`、`bilibili` 等站点名或其拼音，不得作为插件 /
  方案的可见名称。历史上以站点名命名的插件（`iqiyi`、`kpkuang`）已分别并入 / 改名为
  `specific_parser`（中文「特定解析」）与 `series_parser`（中文「剧集解析」）。
- **允许保留的位置**（不面向用户、且为兼容所必需，不违反本规则）：
  - 凭证系统的**内部平台 id**（`bilibili` / `douyin` / `xiaohongshu` / `youtube`）——它们是用户
    已保存 Cookie 的键，改名会让存量凭证失效，**必须保持不变**；
  - **凭证平台 `label`**：用户必须据此区分「给哪个来源配 Cookie」，属于凭证对象的必要标识
    （藏在凭证对话框内，非插件 / 方案标题），保留平台通用中文名，不视为违规；
  - URL host 匹配表 `hosts` / `PLATFORM_HOSTS`、cookie 域名、请求头 Referer、接口常量、
    内部 kind 值、代码注释 / 合规说明等技术标识。
  - 一句话区分：**插件名 / 方案名这类产品级标题要模糊化；凭证归属标识与机器数据键按功能与兼容需要保留**。
- **描述措辞**：面向用户的 `description` / `cookie_hint` 用「特定站点」「部分平台」「通用解析」
  一类模糊表述，不要点名具体网站，不要写成「针对 XX 网站解析」。
- **新增 / 改名插件前自检**：`grep` 一遍待提交内容里的站点关键词，确认只落在允许的实现层位置；
  打包清单 `plugins_manifest.json` 的 `name` 同样适用本规则。
- **双平台同步**：插件改名 / 新增 / 删除必须同时检查 macOS 打包侧 `mac_release/pack_macos.py`
  与 `mac_release/test_update_platform.py` 的硬编码清单（跨平台插件 id、`expected_ids`、
  测试包名）以及 `WINDOWS_ONLY_PLUGINS`。本次打包只出 Windows 包，但**代码与清单必须两平台一致**。

## 9. macOS 平台专属约束（强制，v1.66.1 起）

> 本节只约束 macOS 侧。**Windows 的代码路径与界面文案必须逐字不变**，任何改动都要能用
> `git diff` 证明 Windows 分支未变（条件分支用 `v-else` 保留原文、后端用 `plugin_supported()` 恒真短路）。

### 9.1 唯一事实来源：`WINDOWS_ONLY_PLUGINS`

`passion/app/core/platform_compat.py`：

| 符号 | 作用 |
|------|------|
| `WINDOWS_ONLY_PLUGINS = frozenset({"dlss5"})` | Windows 专属插件 id 集合，**唯一事实来源** |
| `plugin_supported(pid)` | Windows 恒返回 `True`；macOS 返回 `pid not in WINDOWS_ONLY_PLUGINS` |
| `PLATFORM_KEY` | `windows` / `macos` / `unsupported`，经接口下发给前端做文案分流 |

**新增 Windows 专属插件时只改这一处**：客户端 4 层过滤与 Mac 打包脚本会自动生效。

### 9.2 为什么 `dlss5` 在 macOS 上必须排除

`plugins/dlss5` 依赖 Magpie Experimental 私有引擎、D3D12、`nvngx_dlssnr.dll`、`gscd_filter.exe`、
UI Automation 与 Win32 窗口操作，是纯 Windows 的逐帧滤镜。macOS 上没有任何可运行路径：
装进去只会得到一个永远点不亮的「DLSS 5」按钮，并让左栏按钮误报「有插件可升级」。

### 9.3 客户端四层过滤（缺一不可）

| 层 | 位置 | 行为 |
|----|------|------|
| L1 | `plugin_install.py::items()` | 清单中的 Windows 专属插件不进列表（`plugin_supported` 判定），按钮态不再被它拉成 `update` |
| L2 | `plugin_install.py::start()` | 手工 POST `{"plugins":["dlss5"]}` → 报错「当前系统（macOS）不支持插件 dlss5」 |
| L3 | `plugin_install.py::_worker()` | 下载循环再判一次：网盘分享目录 Windows / Mac 插件包混放，任何路径都不许落盘 |
| L4 | `plugin_install.py::manual_analyze_saved()` | 本地 ZIP 手动更新：解析出 `dlss5` 立即拒绝并删除临时包（含 Windows 用户转给 Mac 用户的场景） |

### 9.4 打包侧第 5 层

`mac_release/pack_macos.py`：

- `MAC_UNSUPPORTED_PLUGINS`（静态 `dlss5` + `ffmpeg`）会自动并入 `WINDOWS_ONLY_PLUGINS`，
  两者取并集后再 `_scan_mac_plugins()`，将来新增专属插件不会漏；
- 目录内含 `.exe` / `.bat` 的插件一律跳过（兜底防线）；
- 出包后断言：清单 `platform == macos`、不得含专属 id、必须恰好 4 个 Mac 插件
  （`cast_tv` / `iqiyi` / `kpkuang` / `ffmpeg_macos_<arch>`）、本体包内不得出现任何 FFmpeg 二进制。

### 9.5 前端文案只能用服务端平台标记

插件管理对话框说明、左栏按钮 tooltip、导出说明按平台分流时：

- 用 `sources().platform`（写入 `dlgPlugin.platform`）或 `osPlatform`；
- **禁止用 `isMac`**：它初值来自浏览器 UA，手机连 Windows 主机时 UA 是 iPhone，会把 Windows 误判成 macOS；
- Windows 文案必须逐字保留在原 `v-else` 分支，不得改写。

### 9.6 验收（每次动插件链路都要跑）

```bash
python mac_release/test_plugin_platform_filter.py    # 列表 / 请求 / 本地 ZIP / 平台标记 共 17 项断言
python3 mac_release/pack_macos.py                    # 出包并跑脚本自带断言
unzip -l mac_release/out/DLVPlayer_macOS_v*_arm64.zip | grep -iE "plugins/dlss5"   # 必须无输出
```

> 注意：`docs/07-DLSS5…md`（Windows 侧工程设计方案）会随 `docs/` 进入 Mac 包，`grep -i dlss` 会命中它，
> 属**预期**。验收只针对插件代码与清单（`plugins/dlss5`、`manifest` 里的 `dlss5` 条目）。

### 9.7 Mac 专属补丁版本的发布方式（不碰 Windows）

macOS 单独修复、Windows 没有对应版本时（如 `1.66.0 → 1.66.1`）：

1. 版本号**第三位 +1**，只写 `.versions/<新版本>.json` 与 README，不产出 Windows 包；
2. tag 用 `v<版本>-macos`（annotated），**不建** Windows 式 `v<版本>` 发布点；
3. Release 必须标 **Pre-release**：GitHub 的 `releases/latest` 会跳过 prerelease，
   从而保证仍停在旧版的 Windows 客户端不会被引向「只有 Mac 包」的 Release——
   它们的 `_collect_assets()` 在无本平台资产时会回退取第一个 zip，拿到 Mac 包必然安装失败；
4. 发布后必须实测更新代理与 `releases/latest` 仍指向旧的 Windows 版本；
5. 等下一次 Windows 同版本发布，`latest` 自然前移，该 prerelease 转为历史记录，
   Mac 用户从那条统一 Release 拿到包含本次修复的新版本。

## 10. 双平台工具包命名与升级分流（强制规范，v1.68.0 起）

> Windows 与 macOS 共用同一份 `passion/` 业务代码、同一个版本号、同一个 Release（`v<版本>`），
> 只在**产物文件名**与**升级选包路径**上按平台分流。任何一次改名 / 动升级链路都必须遵守本章，
> 否则会出现「Windows 客户端升级拿到 Mac 包」「改名后老包无法升级」等线上事故。

### 10.1 命名规范（唯一事实来源）

| 平台 | 工具包 ZIP（产物名） | ZIP 内顶层目录 |
|------|---------------------|---------------|
| Windows | `DLVPlayer_Windows_v<版本>.zip`（v1.68.0 起，新客户端首选） | `GameSaveCloudDisk/`（**恒不变**） |
| Windows 兼容名 | `GameSaveCloudDisk_v<版本>.zip`（v1.70.1 起**每轮都与新名各打一份**、内容字节完全一致，供只认旧命名的老客户端升级；历史 v1.67.0 及更早的老 Release 仍是此名） | `GameSaveCloudDisk/` |
| macOS | `DLVPlayer_macOS_v<版本>_<架构>.zip`（`arm64` / `x86_64`，由 `mac_release/pack_macos.py` 独立产出，AI 不改其命名） | `DLVPlayer_macOS_v<版本>_<架构>/` |

- **两个平台标记必须同时保留**：Windows 名含 `Windows`、Mac 名含 `macOS`，字符串可机器判别；
  绝不能让 Windows 包不带平台标记（否则与 Mac 名无法区分，选包会串）。
- **改名只动 ZIP 文件名，绝不动 ZIP 内顶层目录**。Windows 顶层恒为 `GameSaveCloudDisk/`：
  安装校验 `_tool_top_dir()`、部署脚本 `_write_updater_bat()` 的 robocopy 路径、bat 清理规则
  `del /q "%~dp0GameSaveCloudDisk_*.zip"` 全部依赖它，改动即破坏升级。
- 插件包命名 `GameSaveCloudDisk_Plugin_<id>_v<插件版本>.zip` **不随工具包改名**，保持不变。

### 10.2 改名时必须同步的清点清单（缺一即算未完成）

改工具包名时，以下位置逐一核对（v1.68.0 已全部改到位，作为范例）：

1. `pack_release.py` 的 `APP_ZIP_TPL` —— 产物名；
2. `release_publish.py` 的产物路径、`_release_notes()` 安装说明、`sums` 文案；
3. `passion/app/core/update.py::_is_own_package` / `_WIN_TOOL_PREFIXES` —— 新旧名都要认；
4. `passion/app/core/update.py::_UPDATE_VER_RE` —— 手动更新版本解析兼容新/旧/Mac 名；
5. `passion/app/core/update_netdisk.py` 的 `_WIN_ZIP_RE` / `_LEGACY_WIN_ZIP_RE` / `_MAC_ZIP_RE`；
6. `README.md`、`AGENTS.md`、`docs/12-…规范.md`、`.versions/<版本>.json`；
7. **本地暂存文件名**（`_download_package` 的 `GameSaveCloudDisk_v{ver}.zip`）保持不变——
   它与 bat 清理规则配套，是内部文件名，不受产物改名影响。
8. **新旧双名兼容（v1.70.1 起，每轮发版都要核对）**：
   - `pack_release.py::_tool_zip_names()` / `LEGACY_APP_ZIP_TPL` —— 产出新名 + 字节一致的旧名两份；`_clean_out_dir` 的 keep 必须含两份，不能互相删；
   - `release_publish.py::main()` —— `zip_names` 两份都上传，`sums` 两份都记，`_release_notes()` 写明新旧等价；
   - `passion/app/core/update.py::_name_rank()` / `_collect_assets()` —— GitHub 选包显式「新名优先、旧名兜底」，不能依赖 assets 返回顺序；
   - `passion/app/core/update_netdisk.py::_zip_name_rank()` / `_pick_zip()` —— 网盘选包同规则；
   - `mac_release/test_update_platform.py` —— 双名断言（顺序颠倒仍选新名、仅旧名回退）；
   - **平台隔离不因双名破例**：Windows 老客户端只认 `GameSaveCloudDisk_v*`，Mac 包始终 `DLVPlayer_macOS_v*_<arch>`，两平台选包各自过滤，绝不互取。

### 10.3 升级链路平台隔离（三渠道全覆盖）

- **GitHub**：`_is_own_package()` 按 `windows`/`macos` 标记挑本平台包，`_is_foreign_package()`
  在 `_collect_assets()` 收集前先过滤另一平台包；Mac 端再按 `machine_arch()` 筛架构。
  **禁止**回到「取 assets 第一个 zip」的写法（Mac 包常按文件名升序排在 Windows 包前，必串包）。
- **网盘（百度/夸克）**：`update_netdisk._pick_zip()` 按当前平台+架构过滤候选；
  Mac 包位于发布目录的 `MacOS安装包相关` 子目录时优先进入该目录并递归扫描一层子目录兜底；
  未找到本平台包时按当前平台给出正确包名提示。
- **插件**：`plugin_install._find_package()` 按插件 id 精确匹配天然隔离（id 自带平台标记：
  `dlss5` 仅 Windows、`ffmpeg_macos_<arch>` 仅 Mac）；子目录查找为递归多层（限深 4 层），
  owner 同账号直取补一层子目录扫描；`platform_compat.plugin_supported()` 四层过滤在 Windows 恒真。
- **解压/部署**：`_tool_top_dir()` 从 ZIP 探测顶层目录（Windows 恒 `GameSaveCloudDisk/`），
  `_install_package()` 与 bat/sh 部署脚本按探测到的顶层目录覆盖安装；
  `manual_analyze_saved()` 的 `core_marks` 在 Windows 分支逐字保留。

### 10.4 Windows 零影响验证（每次动升级链路都要跑）

改动后必须用便携 Python 跑双视角断言，全部通过才算完成：

```bat
python\python.exe -c "import sys; sys.path.insert(0,'passion'); from app.core import update as U, update_netdisk as N; \
  assert U._is_own_package('DLVPlayer_Windows_v1.68.0.zip'); \
  assert not U._is_own_package('DLVPlayer_macOS_v1.68.0_arm64.zip'); \
  assert N._zip_info('DLVPlayer_macOS_v1.68.0_arm64.zip')==('1.68.0','macos','arm64')"
```

覆盖：混合资产只选本平台包、Mac 架构筛选、Mac 包子目录定位、新/旧包名版本解析、
顶层目录探测（Windows 恒为 `GameSaveCloudDisk`）。再 `python\python.exe pack_release.py`
确认产物名、ZIP 顶层目录、`out_exe/` 无 plugins 误入。

### 10.5 发版顺序（含 macOS 同步）

Windows 用 `v<版本>` tag 发正式 Release（挂 Windows + Mac 两个资产，`releases/latest` 指向它）；
Mac 专属补丁按 9.7 用 `v<版本>-macos` + Pre-release。改名当次的网盘分享：发布者本人把新名
工具包与 Mac 包放到官方分享目录（AI 不碰网盘上传，见 8.1.1），旧名包可保留供历史版本回退。
