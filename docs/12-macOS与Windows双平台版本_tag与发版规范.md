# macOS 与 Windows 双平台 · 版本号 / Tag / Release / 更新链路规范研究

> **文档性质**：技术研究 + 规范制定（本次**只研究与建档**）
> **日期**：2026-12-13
> **当前分支**：`experiment/macos-support`（自 `main@cb6bede` / `v1.64.0` 切出）
> **本次约束**：不提交代码、不 push、不打 tag、不发 Release、不上传任何产物到网盘；仅切换实验分支 + 版本号回退 + 建档
> **依据优先级**：本工程代码（以代码为准）> `AGENTS.md` 第 3/4/7/8 章 > Git / GitHub 官方文档
> **前置文档**：[10-macOS跨平台支持技术方案.md](10-macOS跨平台支持技术方案.md)、[11-macOS安装与使用说明.md](11-macOS安装与使用说明.md)、[05-发布打包方案.md](05-发布打包方案.md)

---

## 0. 结论速览（先给答案）

> **⚠️ 本章为 2026-12-13「仅研究」阶段的初版结论，Tag 一行已被第 12 章正式修订（最终采纳带平台标记的 `v1.64.0-macos`）。**
> 第 12 章同时给出为消除下表中 B 方案风险而必须遵守的两条护栏（不建 Release、Windows 资产保持第一位）。阅读时请以第 12 章为准。

| 议题 | 结论 |
|------|------|
| **分支** | 切到 `experiment/macos-support`；命名法 `<type>/<kebab-case 主题>`，实验性用 `experiment/`，不带版本号 |
| **版本号** | **回退到 1.64.0，与 Windows 完全一致**；`.versions/` 是唯一事实来源，README 徽章/「当前版本」行同步回退 |
| **Tag** | ~~Mac 不单独打 tag~~ → **最终：新增 `v1.64.0-macos`（annotated），且不为它创建 Release**（见第 12 章） |
| **Release** | **一个 tag → 一个 Release → 多个资产**；Mac 工具包作为**新增资产**挂到已有 `v1.64.0` Release，与 Windows 资产靠文件名完全区分 |
| **资产命名** | v1.68.0 起 Windows 改名为 `DLVPlayer_Windows_v<版本>.zip`，与 Mac `DLVPlayer_macOS_v<版本>_<架构>.zip` 对称（均含平台标记，机器可判别）；**v1.70.1 起每轮再附一份字节完全一致的旧名 `GameSaveCloudDisk_v<版本>.zip`，两份都传 Release**——新客户端选新名、老客户端选旧名都能升级。选包按 `_name_rank()` / `_zip_name_rank()` 显式「新名优先、旧名兜底」，不依赖 assets 返回顺序。ZIP 内顶层目录两平台各自不变（Windows `GameSaveCloudDisk/`、Mac `DLVPlayer_macOS_v<版本>_<架构>/`） |
| **插件包** | 现有规范已合格：跨平台包同名共用；平台专属用 `..._<id>_macos_<arch>_v<版本>.zip`（如 `ffmpeg_macos_arm64`）；`dlss5` 仅 Windows |
| **版本包更新** | 必须按 `PLATFORM_KEY + machine_arch()` 选资产；当前 `_collect_assets()` 会误取「Release 第一个 zip」，是**必须修的头号风险** |
| **插件更新** | 必须改为「按清单 `platform`/`arch` 字段过滤」，替换现在 `if IS_MAC and pid == "ffmpeg"` 的硬编码 |
| **两机协作** | 单远程 `origin`；Windows 机管 `main` 与 tag，Mac 机只推实验分支；**tag 只在一台机器打一次**，另一台 `git fetch --tags` 同步 |
| **用户提的「删 Windows tag 再重打同名 Mac tag」** | 技术可行但**强烈不建议**：同名 tag 本就该指向同一份代码，且会破坏已发布 Release 与代理缓存。详见 6.4 |

**一句话**：这次改动「功能上没有任何修改，只是支持 Mac 系统」，因此 Windows 与 Mac 共享**同一份代码线、同一个版本号（1.64.0）、同一个 Release**；只在**产物（资产文件名）、tag 平台标记（`v1.64.0-macos`）与更新时的取包路径**上按平台分流。

---

## 1. 现状事实核查（代码级 + 线上实测）

### 1.1 Git / 远程 / tag 现状

```
当前分支   main @ cb6bede   （= origin/main = HEAD）
唯一远程   origin → git@github.com:AiVisualStoryNote/GameSaveCloudDisk.git
最新 tag   v1.64.0 → cb6bede   fix(core): 补齐 curl_cffi 修复 Win10 启动自检失败
历史 tag   v1.63.2 / v1.63.1 / v1.63.0 / …（每版本一个 v<版本号> tag）
```

- `AGENTS.md` 第 7 章：**唯一远程** `origin` = GitHub；版本发布 tag 名统一 `v<版本号>`，`git push origin v<版本号>`；Gitee 已永久弃用。
- `AGENTS.md` 第 4 章：`<type>(<scope>): <中文主题>`，每次提交后 `git push origin main`。

### 1.2 线上 Release 实测（`GET /releases/tags/v1.64.0`，2026-12-13）

| 字段 | 值 |
|------|-----|
| `tag_name` / `name` | `v1.64.0` |
| `draft` / `prerelease` / **`immutable`** | `false` / `false` / **`false`** |
| `target_commitish` | `main` |
| `created_at` / `published_at` | `2026-12-13T06:49:29Z` / `06:49:48Z` |
| 资产 | `GameSaveCloudDisk_v1.64.0.zip`（52.13 MiB，`sha256:6d3ac202…`）、`SHA256SUMS_v1.64.0.txt` |

`GET /releases/latest` → `v1.64.0`；更新代理 `https://www.winvpet.top/api/gscd-release/latest` 同样返回 `v1.64.0`，并把 `browser_download_url` 重写为 `…/download?tag=v1.64.0&file=GameSaveCloudDisk_v1.64.0.zip`。

> **`immutable: false` 很关键**：说明该 Release 允许后续追加/删除资产，也允许 tag 变动。这决定了「往已有 `v1.64.0` Release 追加 Mac 资产」在技术上**可行**。若将来启用 GitHub Immutable Releases，则发布后资产与 tag 都不可改、tag 名删除 Release 后也**永久不可复用**（见 6.1）。

### 1.3 版本号从哪里来

| 位置 | 行为 |
|------|------|
| `passion/app/core/version.py::current()` | 扫 `.versions/*.json`，按 `_semver_key()` 取最大版本号 |
| `GET /api/version` / 首页顶部 / 左栏底部 | 直接显示 `current()["version"]` |
| `README.md` 徽章 +「当前版本」行 | `AGENTS.md` 第 3 章要求与 `.versions/` 最新记录一致 |
| `pack_release.py::main()` / `release_publish.py::main()` | 都调 `version.current()["version"]` |
| `mac_release/pack_macos.py::latest_version()` | 与 `version.py` 同规则，扫 `.versions/*.json` 取最大 |

**推论**：版本号是**单一事实来源**。只要 `.versions/` 里只有 `1.64.0.json`，Windows 与 Mac 的 `/api/version`、工具包名、tag 名、Release 名必然一致；不存在「两边版本号对不上」的技术前提。

### 1.4 产物命名现状（用户已确认满意）

| 类别 | Windows | macOS |
|------|---------|-------|
| 工具本体包 | `GameSaveCloudDisk_v<版本>.zip` | `DLVPlayer_macOS_v<版本>_<arch>.zip` |
| 跨平台插件包 | `GameSaveCloudDisk_Plugin_<id>_v<插件版本>.zip` | **同名共用**（纯 Python/JS/CSS） |
| 平台专属插件包 | `dlss5`、`ffmpeg`（`ffmpeg.exe`） | `GameSaveCloudDisk_Plugin_ffmpeg_macos_<arch>_v<版本>.zip` |
| 插件清单 | `plugins_manifest.json`（打进工具包 `passion/app/`） | 同左，另带 `platform: macos` / `arch` 字段 |
| 校验和 | `SHA256SUMS_v<版本>.txt` | `mac_release/out/SHA256SUMS`（本地产物） |

代码常量出处：
- `pack_release.py:54-55` `APP_ZIP_TPL` / `PLUGIN_ZIP_TPL`；`release_publish.py:214-215` `tag = f"v{ver}"`。
- `mac_release/pack_macos.py:93-100` `TOP_TPL` / `ZIP_TPL` / `PLUGIN_ZIP_TPL` / `FFMPEG_PLUGIN_ID_TPL` / `FFMPEG_PLUGIN_ZIP_TPL` / `MANIFEST_NAME`。
- 包内结构：Windows 工具包顶层 `GameSaveCloudDisk/`；Mac 工具包顶层 `DLVPlayer_macOS_v<版本>_<arch>/`；插件包内一律 `GameSaveCloudDisk/plugins/<id>/…`。

**区分度论证**：Windows 名不含 `macOS`、不含架构段；Mac 名同时含 `macOS` 与 `arm64`/`x86_64`；前缀一个是 `GameSaveCloudDisk_`、一个是 `DLVPlayer_macOS_`。字符串完全可机器判别，现有的 `_ZIP_RE` / `_PLUGIN_RE` / `_UPDATE_VER_RE` 只要加平台分支即可精确分流，**无需改命名规范**。

### 1.5 更新链路的平台化现状（关键风险清单）

> 这一节是「版本更新和插件更新里获取方式/路径要不一样」的落地依据，全部指向**真实代码行**。

**A. 版本包自动更新（`passion/app/core/update.py`）**

| # | 位置 | 现状 | 多平台后的问题 |
|---|------|------|----------------|
| A1 | `_collect_assets()` :225 | 遍历 `payload["assets"]`，把**所有** `.zip` 当「完整 ZIP」候选（`whole = whole or …` 只取第一个），`.zip.NNN` 当分卷 | **头号风险**：同一 Release 挂 Windows + Mac 两个 zip 时，客户端只取「第一个」，Mac 用户可能下载到 Windows 包（反之亦然） |
| A2 | `check_latest()` :246 | `latest = payload["tag_name"].lstrip("v")`；`has_update = _newer(latest, current)` | 版本号来自 tag，单 tag 多资产方案下天然正确；**若 Mac 另打 tag 会破坏此语义** |
| A3 | `_proxy_download_url()` :189 / `_asset_entry()` :208 | 按 `(tag, name)` 构造代理下载地址 | 已支持按文件名区分，天然可分流，**无需改动** |
| A4 | `_download_package()` :793 | 落盘名硬编码 `GameSaveCloudDisk_v<版本>.zip` | Mac 包会被写成 Windows 名，与断点账本 `.resume_<版本>.json` 混淆 |
| A5 | `_install_package()` :828 | 强制要求包内 `GameSaveCloudDisk/` 顶层目录 | Mac 自包含包顶层是 `DLVPlayer_macOS_v<版本>_<arch>/`，**必然报「更新包结构异常」** |
| A6 | `_write_updater_sh()` :915 | `pkg_root = new_pkg_dir / "GameSaveCloudDisk"` | 同 A5；Mac 部署脚本需平台化 pkg_root |
| A7 | `manual_analyze_saved()` :1092、`_UPDATE_VER_RE` :1086、`core_marks` :1127 | 只认 `GameSaveCloudDisk/` 顶层、`GameSaveCloudDisk_vX.Y.Z` 包名、`DLVPlayer启动器.exe` | Mac 手动更新工具包会被判「不是本程序的更新包」 |
| A8 | `trigger_restart()` :~1030 | 已有 `if platform_compat.IS_MAC:` 分支（`/bin/sh` vs `cmd /c`） | 已平台化，可作范式 |
| A9 | `PACKAGED`（`config.py:42`） | Mac 自包含包写 `.packaged` 标记 | Mac 包**确实会启用自动更新**，A1–A7 是真需求而非预留 |

**B. 网盘更新渠道（`passion/app/core/update_netdisk.py`）**

- `_ZIP_RE = ^GameSaveCloudDisk_v?([0-9][0-9A-Za-z.\-]*)\.zip$`（:41）只认 Windows 包名；`_pick_zip()`（:95）按版本号挑包；`dest = …/GameSaveCloudDisk_v<ver>.zip`（:265）。
- Mac 若走网盘渠道，需平台化正则与落盘名，或**实验期在 `sources()` 里对 Mac 隐藏网盘渠道**（推荐，见 8.3）。

**C. 插件安装 / 更新（`passion/app/core/plugin_install.py`）**

| # | 位置 | 现状 |
|---|------|------|
| C1 | `_PLUGIN_RE` :43 / `_NAME_TPL` :44 | 包名解析 `GameSaveCloudDisk_Plugin_<id>_v<版本>.zip`；Mac 专属 id `ffmpeg_macos_arm64` 能被正确解析（id 允许含 `_`） |
| C2 | `items()` :226 | 硬编码 `if platform_compat.IS_MAC and pid == "ffmpeg": continue` |
| C3 | `local_plugins()` :134 | 硬编码 `IS_MAC and d.name == "ffmpeg"` 跳过 + `WINDOWS_ONLY_PLUGINS` 过滤 `dlss5` |
| C4 | `_find_package()` :336 | 优先精确匹配清单 `package`，再按 id 取最高版本；`_purge_old()` 按 id 清理旧包 |
| C5 | `expected_manifest()` :126 | 只读 `passion/app/plugins_manifest.json`，清单已有 `platform`/`arch`/`app_version`（Mac 版） |
| C6 | `_load_links()` / `_load_owner_dirs()` | 从 `passion/app/update_shares.json` 读**同一份**百度/夸克分享与发布者目录 |

**结论**：现有「平台隔离」是靠**硬编码 `if IS_MAC` + 包命名约定**实现的，尚未形成统一的「平台 → 资产/包选择」层。要支持「按系统识别、路径不一样」，应把 A1–A7、B、C2/C3 收敛到 `platform_compat` 的 `PLATFORM_KEY` + `machine_arch()` 上。

**现有可用基础（`passion/app/core/platform_compat.py`）**：`IS_WINDOWS` / `IS_MAC` :21-22、`PLATFORM_KEY`（`windows`/`macos`/`unsupported`）:24、`machine_arch()`（`arm64`/`x86_64`）:32、`WINDOWS_ONLY_PLUGINS = {"dlss5"}` :57、`plugin_supported()` :60。

### 1.6 本次已执行的「实验性回退」动作（未提交）

1. `git checkout -b experiment/macos-support`：31 项未提交改动（19 个已改文件 + 12 个新增）**完整随分支带过来**，`main` 与 `origin/main` 未动。
2. 删除 `.versions/1.65.0.json`（回退到 `1.64.0.json` 为最新），备份在 `/tmp/gscd_versions_1.65.0.json.bak`（不入库）。
3. `README.md` 徽章与「当前版本」行还原 `v1.64.0`。
4. 重打 Mac 包验证回退后命名：产出 `DLVPlayer_macOS_v1.64.0_arm64.zip`（52.57 MiB）+ 4 个插件包（FFmpeg 插件变为 `…_ffmpeg_macos_arm64_v1.64.0.zip`），解压校验通过。
5. **未做**：commit / push / tag / Release / 上传网盘。

---

## 2. 分支命名规范（本次建立）

### 2.1 命名法

```
<type>/<kebab-case 主题>
```

- **`<type>`**：与 `AGENTS.md` 第 4 章 Conventional Commits 的 type 对齐，另增两个辅助前缀：

  | type | 用途 |
  |------|------|
  | `feat/` | 明确要发布的新功能 |
  | `fix/` | 缺陷修复 |
  | `experiment/` | **实验性、不保证合入 main**（本次用） |
  | `platform/` | 平台/构建/打包/运行时改造 |
  | `docs/` `chore/` `refactor/` `perf/` `test/` | 与 commit type 同义 |

- **`<主题>`**：小写 ASCII、连字符 `-` 分词（kebab-case），**禁止**：中文、空格、下划线、版本号（如 `v1.64.0`）、架构名硬编码（除非确实是架构专属主题）。
- **不带版本号的理由**：分支是**长期主题**，版本号每次发版都变；版本由 `.versions/` 与 tag 表达。把版本写进分支名会导致每发一版就要换分支。
- **依据**：GitHub Flow 官方建议「简短、描述性的分支名」（示例 `increase-test-timeout`）；Git Flow 用 `feature/` `release/` `hotfix/` 前缀做分层；GitHub 官方文档明确「可以用分支在受控区域里安全地试验新想法」。

### 2.2 本工程分支表

| 分支 | 角色 | 谁维护 |
|------|------|--------|
| `main` | **唯一发布代码线**，Windows 与 Mac 共用（因为功能完全一致） | Windows 机为主，Mac 机合入时同步 |
| `experiment/macos-support` | **本次**：Mac 实验分支 | Mac 机 |

后续按需：`feat/xxx`、`fix/xxx`、`platform/macos-xxx`。**不建 `macos` 长期分支**：功能一致意味着不应有两条长期分叉代码线，否则 Windows/Mac 功能会漂移，与「以后 Windows 和 Mac 功能保持一致」直接冲突。

### 2.3 两机协作的分支纪律

1. 两台机器都只从 `origin` 拉（`git fetch origin` / `git pull origin main`）。
2. **实验期**：Mac 机只在 `experiment/macos-support` 上工作，只推这一个分支（`git push origin experiment/macos-support`）；**绝不推 main、绝不推 tag**。
3. Windows 机照旧在 `main` 上开发并 `git push origin main`，`pack_release.py` / `release_publish.py` / `一键启动.bat` 零改动。
4. 实验确认无误后，走 PR 把 `experiment/macos-support` 合入 `main`（`--no-ff` 保留分支历史），合入前跑 `AGENTS.md` 第 5 章的 Windows 回归验证。
5. 合入后**只在一台机器打一次 tag**（见 6.5），另一台 `git fetch --tags` 同步。

---

## 3. 版本号规范与本次回退

### 3.1 规则（沿用 `AGENTS.md` 第 3 章，补充平台适配细则）

1. **`.versions/<版本>.json` 是唯一事实来源**（第 8.2.1 条亦明确）；文件名与版本号完全一致；字段 `version / date / title / summary / changes[] / files[]`。
2. **README 同步（必做）**：每次新建 `.versions/<版本>.json` 必同步 README 顶部徽章 +「当前版本」行及发布日期；**回退时同样必须同步回退**（本次已执行）。
3. 递增规则：小修复 `+0.0.1`、新功能 `+0.1.0`、大改版 `+1.0.0`；**纯文档/协议类改动不升版本号**。
4. **新增细则（本次确立）**：**纯平台适配（不改变任何业务功能）不升版本号**。理由——「这次的修改对功能上来说是没有任何修改的，只是支持 Mac 系统」；Mac 与 Windows 功能保持一致 ⇒ 同一个功能集合就该是同一个版本号。跨平台支持属于「同一版本在不同平台的产物差异」，应由**资产名/架构标记**表达，而不是由版本号表达。

### 3.2 为什么回退到 1.64.0

- 用户要求「确保跟 Windows 的版本号保持一致」，Windows 线上最新是 **v1.64.0**（`GET /releases/latest` 实测），并已发布 Release 与工具包。
- 之前为「Mac 支持」升到 1.65.0 属于**实验性动作**；按 3.1(4) 的新细则，Mac 支持不应触发版本递增。
- 回退后 `/api/version` → `1.64.0`，Mac 工具包名 `DLVPlayer_macOS_v1.64.0_arm64.zip`，与 Windows `GameSaveCloudDisk_v1.64.0.zip` **同版本、不同资产名**，正好满足「推送到 release 1.64.0 上面」与「包名完全区分开」两个要求。
- 这是**取消一次不该做的版本递增**，不是功能回退：代码功能一行未删。

### 3.3 回退校验命令（可复核）

```bash
# 唯一事实来源
python3 -c "import sys; sys.path.insert(0,'passion'); from app.core import version; print(version.current()['version'])"
# → 1.64.0
grep -n '当前版本' README.md          # → v1.64.0（徽章 + 行）
ls .versions/*.json | sort -V | tail -1 # → 1.64.0.json
curl -s http://127.0.0.1:8765/api/version
```

---

## 4. 产物 / 资产命名规范（本次确认固化）

### 4.1 强制模板

| 产物 | 模板 | 实例 |
|------|------|------|
| Windows 工具包 | `GameSaveCloudDisk_v<版本>.zip` | `GameSaveCloudDisk_v1.64.0.zip` |
| **Mac 工具包** | `DLVPlayer_macOS_v<版本>_<arch>.zip`（`arch` ∈ `arm64` / `x86_64`） | `DLVPlayer_macOS_v1.64.0_arm64.zip` |
| 跨平台插件包 | `GameSaveCloudDisk_Plugin_<id>_v<插件版本>.zip` | `…_cast_tv_v1.63.2.zip` |
| 平台专属插件包 | `GameSaveCloudDisk_Plugin_<id>_<platform>_<arch>_v<版本>.zip` | `…_ffmpeg_macos_arm64_v1.64.0.zip` |
| 插件清单 | `plugins_manifest.json`（打进工具包 `passion/app/`） | — |
| Windows 校验和资产 | `SHA256SUMS_v<版本>.txt` | `SHA256SUMS_v1.64.0.txt` |
| **Mac 校验和资产** | `SHA256SUMS_v<版本>_macos_<arch>.txt` | `SHA256SUMS_v1.64.0_macos_arm64.txt` |

> **Mac 校验和资产必须带 `_macos_<arch>` 后缀**：`release_publish.py:241` 生成 `SHA256SUMS_v<版本>.txt`，`_delete_asset()`（:143）会在同名资产大小不同时**先删后传**。若 Mac 复用同名，会把 Windows 的校验和资产删掉/覆盖 —— 这是单 Release 多平台资产方案下的一处真实冲突点。

### 4.2 清单字段规范（`plugins_manifest.json`）

```jsonc
{
  "generated": "...",
  "app_version": "1.64.0",
  "platform": "macos",        // windows | macos
  "arch": "arm64",            // x86_64 | arm64（Windows 填 x86_64）
  "plugins": [
    { "id": "...", "name": "...", "version": "...",
      "package": "...", "size": 0, "sha256": "...",
      "resource_only": false,
      "platform": "any",      // 建议新增：any | windows | macos
      "arch": "any" }         // 建议新增：any | x86_64 | arm64
  ]
}
```

- Mac 清单已带顶部 `platform`/`arch`（`pack_macos.py:617-626`）；建议 **Windows 清单也补齐这两个字段**，并在 `plugins[]` 每项加 `platform`/`arch`，让客户端从「硬编码 id 判断」升级为「数据驱动过滤」（见 9.2）。
- `app_version` 必须与工具包版本一致（当前由 `latest_version()` 注入，回退后为 `1.64.0`）。

### 4.3 可机器解析性（供代码分流的正则草案）

```python
# 工具本体包（按平台/架构精确匹配，避免误收另一平台的 zip）
WIN_TOOL = r"^GameSaveCloudDisk_v(?P<ver>\d+\.\d+\.\d+)\.zip$"
MAC_TOOL = r"^DLVPlayer_macOS_v(?P<ver>\d+\.\d+\.\d+)_(?P<arch>arm64|x86_64)\.zip$"
# 插件包（id 允许含下划线，以承载 ffmpeg_macos_arm64）
PLUGIN   = r"^GameSaveCloudDisk_Plugin_(?P<id>.+?)_v(?P<ver>[0-9][0-9A-Za-z.\-]*)\.zip$"
```

现有 `_PLUGIN_RE`（`plugin_install.py:43`）已能解析 `ffmpeg_macos_arm64`；`_ZIP_RE`（`update_netdisk.py:41`）与 `_UPDATE_VER_RE`（`update.py:1086`）只认 Windows 名，需平台化。

---

## 5. GitHub Release 策略（单 tag · 单 Release · 多资产）

### 5.1 推荐结构

```
Tag      v1.64.0  →  cb6bede (main)
Release  v1.64.0  (draft=false, prerelease=false, immutable=false)
  ├─ GameSaveCloudDisk_v1.64.0.zip              ← Windows 工具包（AI 上传，已有）
  ├─ SHA256SUMS_v1.64.0.txt                    ← Windows 校验和（已有）
  ├─ DLVPlayer_macOS_v1.64.0_arm64.zip         ← Mac 工具包（本次计划新增）
  ├─ DLVPlayer_macOS_v1.64.0_x86_64.zip        ← Mac Intel 包（后续）
  └─ SHA256SUMS_v1.64.0_macos_arm64.txt        ← Mac 校验和（避免同名覆盖）
```

### 5.2 为什么必须「同一个 Release」

- `GET /releases/latest` 返回**最近一个非 draft、非 prerelease 的 Release（按 `created_at` 排序）**。客户端 `check_latest()` 正是拿它的 `tag_name` 当 `latest_version`，并遍历它的 `assets` 取更新包。
- 若 Mac 单独建一个 tag/Release（如 `v1.64.0-macos`）且设为正式发布 → 它会**抢走 latest**，Windows 客户端会拿到 Mac 的 Release（甚至误判版本/拿错资产）。
- 若设为 `prerelease` 以避开 latest → Mac 客户端走默认 `latest` 接口就**永远看不到** Mac 包，必须改客户端去查特定 tag，改动面更大。
- **一个 tag 只能对应一个 Release**（`tag_name` 唯一；`POST /releases` 用已存在 tag 会复用/冲突）。`release_publish.py::_ensure_release()` 正是用 `GET /releases/tags/{tag}` 查到后 `PATCH body` 复用。
- 因此：**共用一个 `v1.64.0` Release，靠资产文件名区分平台**，是唯一与现有客户端（`check_latest` → latest → assets）、现有代理（`?tag=&file=`）、`AGENTS.md` 第 7 章 tag 规范都自洽的方案。

### 5.3 上传边界（红线，来自 `AGENTS.md` 第 8 章）

- **工具包本体 → GitHub Release**：由 AI 上传（`release_publish.py --split 0`）。
- **插件包绝不上传 GitHub**，由发布者本人放到百度/夸克官方分享目录，用户通过界面「插件安装 / 更新插件」转存下载（**8.1.1：AI 不得上传插件包到网盘**）。
- 本次为**研究阶段，不执行任何上传**。
- 若后续要写 Mac 专用发布脚本，注意 `release_publish.py::_ensure_release()` 会 `PATCH {body}` 覆盖 Release 说明 → Mac 脚本**不能复用**该函数的「更新说明」行为，否则会把 Windows 的发布说明覆盖掉；应只查 `GET /releases/tags/{tag}` 拿 `id`，再走 `_upload()`/`_remote_assets()` 追加资产。建议放在 `mac_release/` 下新建独立脚本，**不动 Windows 的 `release_publish.py`**。

### 5.4 发布后核对（扩展 `AGENTS.md` 第 7 章）

```
origin/main 最新提交 / tag 指向 / Release 资产名与大小 /
SHA256SUMS 一致 / 各平台资产齐全（Windows + Mac arm64 [+ x86_64]）/
latest 接口仍返回 v1.64.0 / 代理 ?tag=&file= 能取到 Mac 资产
```

---

## 6. Tag 策略研究（本次核心）

### 6.1 必须先讲清的 Git / GitHub 语义（权威依据）

1. **Tag 是仓库级引用** `refs/tags/<name>`，**名字全局唯一**，指向**一个 commit**。Git 支持 lightweight（只是 commit 指针）与 annotated（含 tagger/日期/说明、可 GPG 签名，官方推荐）；没有「Windows 的 `v1.64.0`」和「Mac 的 `v1.64.0`」两个 tag —— 同名即同一个 ref。
2. **`git push` 默认不推 tag**，必须显式 `git push origin v<版本>`；`git push origin --tags` 会推送所有本地未上传的 tag（⚠️ 两机协同时慎用）。
3. 删除远端 tag：`git push origin --delete <tag>` 或 `git push origin :refs/tags/<tag>`；本地 `git tag -d <tag>` 不影响远端。
4. **一个 Release 绑定一个 `tag_name`**，但可挂**任意多个 assets**；`target_commitish` 在 tag 已存在时被忽略。
5. **`GET /releases/latest`**：最近的非 prerelease、非 draft Release（按 `created_at`，即 release 所用 commit 的日期）。`make_latest` 可显式控制。
6. **Immutable Releases**（GitHub 供应链安全特性）：发布后**资产不可改/删、tag 不可移动/删除**；即便删掉 Release，**同名 tag 也永久不可复用**。本仓库当前 `immutable: false`，但规范应按「将来可能启用」来设计。

### 6.2 四个候选方案对比

| 方案 | 做法 | `AGENTS.md` 一致性 | latest 语义 | 对现有 Windows 用户 | 客户端改动 | 两机冲突风险 |
|------|------|:---:|:---:|:---:|:---:|:---:|
| **A（推荐）单 tag + 单 Release + 多资产** | 保留 `v1.64.0`，追加 Mac 资产到同一 Release | ✅ `v<版本>` | ✅ 唯一 latest | ✅ 零影响 | 中（A1–A7 平台化） | 低 |
| B Mac 独立 tag | `v1.64.0-macos` 之类 | ❌ 破坏 tag 命名规范 | ❌ 正式发布抢 latest；prerelease 则 Mac 查不到 | ⚠️ 可能误判版本 | 大 | 中 |
| C 删 Windows tag → Mac 重打同名 | 删 `v1.64.0` 后在新 commit 重建 | ⚠️ 名字合规但属**移动已发布 tag** | ⚠️ 删除/重建窗口 latest 抖动 | ❌ 已发布 Release 与代理缓存受影响 | 小 | **高** |
| D Mac 完全不打 tag | 只上传资产到已有 `v1.64.0` Release | ✅ | ✅ | ✅ | 中（同 A） | 低 |

> **A 与 D 实为同一落地形态**：「Mac 不打新 tag」+「共用 Windows 已有的 `v1.64.0` tag/Release」。只是 A 强调最终规范，D 强调实验期动作。**结论：实验期按 D 执行，长期按 A 固化。**

### 6.3 为什么选 A/D（与「代码一样、功能一致」对齐）

- 用户前提：「**我们这次的修改对于功能上来说是没有任何的修改的，只是支持 Mac 系统**」「**我们的代码是一样的**」「**以后 Windows 和 Mac 系统的功能都是保持一致的**」。
- Git tag 的语义是「**标记代码历史中的一个重要点（通常是发布点）**」，不是「标记某个平台的产物」。同一份代码、同一个功能集合、同一个版本号 ⇒ **本就该是同一个 tag**。平台差异属于**构建产物**维度，应由资产文件名与架构标记承载。
- 现有客户端 `check_latest()` 从 `tag_name` 取版本号、`_collect_assets()` 从同一个 Release 的 `assets` 取包 —— 天然就是「单 tag 多资产」模型。改成按平台过滤资产，比改成「多 tag 找对应 Release」改动小得多、风险低得多。
- 代理 `?tag=v1.64.0&file=<资产名>` 已按 `(tag, file)` 定位，Mac 资产名一挂上去即可被代理转发，**代理侧无需改代码**。

### 6.4 对用户提的「删 Windows tag → Mac 重打同名 tag」的专业评估

> 用户原话大意：*「把 Windows 的 1.64.0 tag 删除，Mac 提交上去之后也打 1.64.0 的相同版本号 tag 推送上去……我们又是包含 Windows 的功能的，是不是可以这么做？」*

**技术上可以做**（`git push origin --delete v1.64.0` → 在 Mac 新 commit 上 `git tag -a v1.64.0 -m ...` → `git push origin v1.64.0`，或在 GitHub 网页重新关联 Release），但**强烈不建议**：

1. **概念上多余**：同名 tag 是同一个 ref。「Mac 的 `v1.64.0`」与「Windows 的 `v1.64.0`」不可能并存；删了重建只是把**同一个 tag 移到新 commit**（即「移动已发布 tag」），而用户想要的「两边都是 1.64.0」**不删就已经成立**。
2. **破坏已发布物**：`v1.64.0` Release 已于 `2026-12-13T06:49Z` 发布并挂有 Windows 资产；删除 tag 会让 Release 失去引用，需要重新关联/重建，Windows 资产与校验和可能要重传。
3. **缓存/用户受影响**：更新代理 `www.winvpet.top` 按 `tag` 缓存/转发；已 fetch 过该 tag 的本地仓库会持有旧 ref（annotated tag 对象不同，普通 `git fetch` 不会自动改写，需 `--force`），造成两机不一致。
4. **与 immutable releases 相悖**：GitHub 明确「tag 一旦随 immutable release 发布即锁定；即便删除 Release，同名 tag 也不可复用」。本仓库今天 `immutable=false`，但按这个方向设计等于给将来启用该安全特性埋雷。
5. **latest 抖动**：删除与重建之间 `/releases/latest` 可能 404 或返回别的版本，客户端「可更新」判断会抖。
6. **「包含 Windows 功能」恰恰是共用 tag 的理由**：Mac 分支本就是从 `main@cb6bede`（也就是 Windows 发布 commit）切出的；合入 `main` 后代码同时服务两个平台，一个 tag 指向它就足够了。

**结论：不删、不重打、不另建；直接复用现有 `v1.64.0` tag 与 Release。**

### 6.5 两台电脑开发的 tag 规范（本次建立）

| 规则 | 说明 |
|------|------|
| **tag 单点创建** | 每个版本由**发版责任人**（建议 Windows 机，与 `release_publish.py` 同一环境）在 `main` 上打**一次** annotated tag：`git tag -a v<版本> -m "…"` → `git push origin v<版本>` |
| **另一台只同步** | Mac 机 `git fetch --tags`（或 `git pull --tags`）；**禁止** `git push --tags`、`git tag -f`、`git push -f origin v…`、`git push origin --delete v…` |
| **tag 与版本同源** | tag 名 = `v` + `.versions/` 最新版本 = Release `tag_name` = 工具包文件名里的版本号 |
| **实验期例外** | Mac 实验分支**不产生任何 tag**；Mac 工具包资产挂到 Windows 已发布的 `v1.64.0` Release 上 |
| **合入后** | `experiment/macos-support` 合入 `main` 后，若需让 tag 指向含 Mac 代码的 commit，只能在**下一个版本号**（如 `v1.64.1`）新打 tag；**不移动 `v1.64.0`**。这与 3.1(4)「纯平台适配不升版本」并不矛盾：合入是「补发同一版本的 Mac 资产」，不是「发布新功能」 |
| **禁止 Gitee** | `AGENTS.md` 第 4/7 章：仅 `origin` 一个远程，Gitee 已永久弃用 |

---

## 7. 版本包更新链路的平台化方案（不实施，供后续开发）

> 目标：**Mac 客户端只取 Mac 版本更新包，Windows 客户端只取 Windows 包**，获取方式与路径按系统区分；Windows 分支行为逐字不变。

### 7.1 统一判别层

在 `platform_compat.py` 增加（或在 `update.py` 内做小助手），全部基于已有的 `PLATFORM_KEY` / `machine_arch()`：

```python
def update_asset_pattern(ver: str) -> re.Pattern:
    """返回本机平台应下载的工具包资产名正则。"""
    if PLATFORM_KEY == "macos":
        return re.compile(r"^DLVPlayer_macOS_v%s_%s\.zip$" % (re.escape(ver), machine_arch()))
    return re.compile(r"^GameSaveCloudDisk_v%s\.zip$" % re.escape(ver))
```

配套：`update_asset_name(ver)`（落盘名）、`update_pkg_root(new_pkg_dir, ver)`（解压后的顶层目录名）、`update_version_re()`（手动更新的版本解析）。**不再散落 `IS_MAC` 硬编码。**

### 7.2 逐项改造点（`passion/app/core/update.py`）

| 项 | 改法 | Windows 影响 |
|----|------|:---:|
| `_collect_assets(payload, latest, source)` | 增加 `platform`/`arch` 参数；`whole` 只接受 `update_asset_pattern(latest)` 命中的资产；分卷同理加平台前缀过滤；**明确忽略其它平台资产** | `IS_WINDOWS` 分支返回值与顺序不变（回退到原正则） |
| `check_latest()` | 不变（单 tag 多资产下天然正确），但建议把 `platform`/`arch` 放进返回体便于前端展示 | 无 |
| `_asset_entry()` / `_proxy_download_url()` | 不变（已按 `(tag, name)` 工作） | 无 |
| `_download_package()` | 落盘名用 `update_asset_name(version_label)`；断点账本 `.resume_<版本>.json`、`.version_<版本>` marker 加平台后缀，避免 Mac/Windows 缓存互串 | Windows 名不变 |
| `_install_package()` | 顶层目录校验用 `update_pkg_root()`；Mac 接受 `DLVPlayer_macOS_v<版本>_<arch>/` | Windows 仍要求 `GameSaveCloudDisk/` |
| `_write_updater_sh()` | `pkg_root` 用 `update_pkg_root()`；保留 `tar cf - | tar xf -` 逐项覆盖、`kill -0` 等 PID、`nohup sh 一键启动_mac.command`、不镜像删除 `save_proj` | 不动 |
| `_write_updater_script()` / `trigger_restart()` | 已有 `IS_MAC` 分支，保持 | 不动 |
| `manual_analyze_saved()` / `_UPDATE_VER_RE` / `core_marks` / `_manual_worker` 的 dest | Mac 分支：认 `DLVPlayer_macOS_v<版本>_<arch>/` 顶层、`python/`+`passion/`+`一键启动_mac.command` 核心标记；从 Mac 包名解析版本 | Windows 的 `core_marks`（含 3 个启动器 exe）逐字不变 |

### 7.3 网盘渠道（`update_netdisk.py`）

- 实验期推荐：`update.py::sources()` 在 Mac 上**只列 GitHub 渠道**，隐藏百度/夸克（因为网盘分享里目前只有 Windows 命名的 `GameSaveCloudDisk_v*.zip`）。
- 将来若要开放：平台化 `_ZIP_RE` 为 `DLVPlayer_macOS_v<ver>_<arch>.zip`，`_pick_zip()` 按平台过滤，`dest` 用 Mac 名；发布者需在分享目录同时放 Mac 包（仍遵守 8.1.1：AI 不上传）。

### 7.4 代理侧影响（已核实）

`/api/gscd-release/latest` 返回结构与 GitHub 兼容，`assets[].browser_download_url` 重写为 `…/download?tag=<tag>&file=<name>`。只要 Mac 资产挂在**同一个 `v1.64.0` Release** 上，代理按文件名即可取到，**代理服务端无需改动**。⚠️ 待确认项：代理当前只返回 1 个 zip 资产（因为线上只有 1 个），需确认它对**多资产**不做截断；这是发版前必须联测的一项。

---

## 8. 插件更新链路的平台化方案（不实施，供后续开发）

### 8.1 分发目录：共用同一分享，靠文件名区分（推荐）

`update_shares.json` 里百度/夸克各一份官方分享，Windows 与 Mac **共用**。理由：

- 改动最小，`_load_links()` / `_load_owner_dirs()` 不用动；
- Mac 专属包 id 已带 `macos_<arch>` 后缀，`_purge_old()` 按 id 清理旧包 → **天然不会误删 Windows 包**（`dlss5`、`ffmpeg` 是不同 id）；
- `_find_package()` 已「优先精确匹配清单 `package`」，只要清单正确，就不会拿错平台包；
- 遵守 `AGENTS.md` 8.1.1：AI 不上传插件包到网盘（本方案也不要求新建分享）。

备选（不推荐）：按平台分子目录或独立分享，需改 `update_shares.json` + 客户端目录解析，且会让「发布者本人上传」多一套路径要维护。

### 8.2 客户端改造点（`plugin_install.py`）

| 项 | 现状 → 建议 |
|----|-------------|
| C2 `items()` | `if IS_MAC and pid == "ffmpeg"` → 按清单项 `platform`/`arch` 与 `PLATFORM_KEY`/`machine_arch()` 过滤（`any` 全通过） |
| C3 `local_plugins()` | 同上，替换硬编码；`WINDOWS_ONLY_PLUGINS` 可保留为兜底 |
| C5 `expected_manifest()` | 读清单后校验 `platform`/`arch` 是否与本机匹配，不匹配给清晰提示（避免用户拿到 Windows 清单） |
| C1/C4 `_PLUGIN_RE` / `_find_package()` | 保持；建议 `want_name` 精确匹配失败时，**不要回退到「按 id 取最高版本」跨版本误取**，或至少限定同 `platform`/`arch` 段 |
| C6 分享配置 | 不变 |

### 8.3 平台专属插件的识别约定

- Windows 专属：`dlss5`（`WINDOWS_ONLY_PLUGINS`）、`ffmpeg`（`ffmpeg.exe` 资源组件）。
- Mac 专属：`ffmpeg_macos_<arch>`（`resource_only: true`，`platform: macos`，`arch` 明确）。
- 跨平台：`cast_tv` / `iqiyi` / `kpkuang`（纯代码，两平台**共用同一份包**，不因平台产生副本）。
- 规则仍遵守 `AGENTS.md` 8.2：插件内容没改动 → 版本号不动、不发新包、旧包永久保留；内容有改动 → 版本改为本次工具包版本。

---

## 9. 分阶段落地路线

### 阶段 0（本次，已做，仅研究与建档）
- 切 `experiment/macos-support`；版本号回退 `1.65.0 → 1.64.0` + README 同步；重打包验证命名；产出本规范文档。
- **不提交、不 push、不 tag、不 Release、不上传网盘。**

### 阶段 1（用户实测通过后，需另行授权）
- 把 7.2 / 7.3 / 8.2 的平台化改造落到代码；补 `platform_compat` 的资产选择助手。
- 前端「自动更新」渠道在 Mac 上隐藏网盘渠道（7.3）。
- 跑 `AGENTS.md` 第 5 章验证：Windows 回归（`.bat`/`.exe`/插件包/`pack_release.py` 零改动）+ Mac 全链路。

### 阶段 2（正式发版）
1. `experiment/macos-support` 经 PR 合入 `main`。
2. 由发版责任人在 `main` 打 `v1.64.0` 沿用（**不打新 tag**）；确认 Release 存在。
3. Windows 侧照旧 `pack_release.py` + `release_publish.py --split 0`（只传 Windows 工具包与 `SHA256SUMS_v1.64.0.txt`）。
4. Mac 侧 `mac_release/pack_macos.py` 产出 `DLVPlayer_macOS_v1.64.0_<arch>.zip` + 4 个插件包；用**新建的 Mac 专用发布脚本**把 Mac 工具包与 `SHA256SUMS_v1.64.0_macos_<arch>.txt` 追加到同一 Release（注意不覆盖 body）。
5. 发布者本人把 Mac 专属/跨平台插件包上传网盘分享目录（AI 不参与）。
6. 按 5.4 核对：`latest` 仍为 `v1.64.0`、资产齐全、代理多资产可取、`SHA256SUMS` 一致。
7. 客户端 `check_latest()` 按平台取对应资产安装。

---

## 10. 风险与红线清单

| # | 风险 | 规避 |
|---|------|------|
| R1 | **`_collect_assets()` 误取另一平台的 zip** | 7.2 平台化过滤，发版前必测 |
| R2 | Mac 校验和资产同名覆盖 Windows `SHA256SUMS_v1.64.0.txt` | 4.1 强制 `_macos_<arch>` 后缀 |
| R3 | Mac 独立 tag 抢走 `/releases/latest` | 6.2 方案 A/D，单 tag |
| R4 | 删除/移动已发布 tag 破坏 Release 与代理缓存 | 6.4 明确禁止 |
| R5 | `_install_package()` / `_write_updater_sh()` 只认 `GameSaveCloudDisk/` 顶层 | 7.2 平台化 pkg_root |
| R6 | 手动更新 `core_marks` 只认 Windows 启动器 exe | 7.2 Mac 分支标记 |
| R7 | 代理对多资产是否截断未验证 | 5.4 联测项 |
| R8 | `immutable releases` 将来启用后资产/tag 不可改、tag 名不可复用 | 规范已按「只追加一次、不移动 tag」设计 |
| R9 | 插件包上传网盘 | `AGENTS.md` 8.1.1 红线：AI 与自动化脚本一律不做 |
| R10 | 用户数据 / 便携运行时入库 | `save_proj/`、`python/`、`mac_release/out/` 已被 `.gitignore` 忽略，不改忽略规则 |
| R11 | 两机各自 `git push --tags` 造成 tag 冲突 | 6.5 tag 单点创建 |

---

## 11. 本次实测、观察与遗留项

### 11.1 已验证

| 项 | 结果 |
|----|------|
| 分支切换 | `experiment/macos-support`，31 项未提交改动完整保留，`main` 未动 |
| 版本回退 | `version.current()` → `1.64.0`；README 徽章/当前版本行 → `v1.64.0` |
| 重打包 | `DLVPlayer_macOS_v1.64.0_arm64.zip` 52.57 MiB + 4 插件包；FFmpeg 插件 `…_ffmpeg_macos_arm64_v1.64.0.zip`；解压校验通过、DEPS OK、engine 命中 |
| 线上事实 | `v1.64.0` Release 存在且 `immutable=false`，资产 2 个；`latest` 与代理均返回 `v1.64.0` |
| 隔离约束 | 无 commit、无 push、无 tag、无 Release 上传；Windows 正式文件零改动 |

### 11.2 观察：版本回退后「历史高版本插件包」会被优先命中（待处理，本轮不改）

回退到 1.64.0 后，第一次重打包时 `mac_release/out/plugins/` 中因 `AGENTS.md` 8.3「历史插件包永久保留」同时留有两个 FFmpeg 包（本次 `v1.64.0` + 上一轮实验残留 `v1.65.0`），`macos_ffmpeg.py::local_plugin_package()`（:176）用 `sorted(glob, key=name, reverse=True)` 取第一个，字典序 `v1.65.0 > v1.64.0`，因此**打包校验阶段实际装配的是 1.65.0 旧包**（日志 `[FFmpeg] 检查随分发提供的…v1.65.0.zip`）。二者同为 arm64 / FFmpeg 9.0 二进制，功能未受影响、校验通过，但语义上应装配本次 1.64.0 包。

**本轮处置**：清理掉 `out/` 里回退掉的 1.65.0 本体包与该 FFmpeg 插件包（产物目录被 `.gitignore` 忽略，不涉代码库与 Windows），再重打包一次；最终日志确认为 `[FFmpeg] 检查随分发提供的 Mac 专用插件包：GameSaveCloudDisk_Plugin_ffmpeg_macos_arm64_v1.64.0.zip`、`插件组件适配当前环境，已就绪`，`out/` 只剩 1.64.0 一套自洽产物。

**根本修复建议（后续，非本轮）**：把 `local_plugin_package()` 改为**按清单 `app_version` 精确匹配包名**（清单已随版本回退为 1.64.0），而非按文件名倒序。这是「版本号回退」这类操作引入的通用陷阱，值得固化进打包脚本的版本一致性校验，避免将来再次靠手工清理兜底。

### 11.3 遗留项

- Intel Mac（`x86_64`）包需在 x86_64 环境用 `--arch x86_64 --python-runtime … --site-packages …` 产出；插件包为纯代码，两架构共用。
- 代理多资产联测（R7）、`immutable releases` 是否启用、Mac 网盘更新渠道是否开放（7.3）。
- Windows 侧 `plugins_manifest.json` 补 `platform`/`arch` 字段（4.2）。
- 若将来要把 Mac 支持作为正式功能发布，需由发布者决定是否新建 `.versions/` 记录与升版本（按 3.1(4) 应为「不升」）。

---

## 12. 最终决策变更与执行记录（2026-12-14，已执行）

> 本章为**对第 6 章推荐方案的正式修订**：第 6 章在「仅研究」阶段推荐 A/D（Mac 不单独打 tag）；用户看过研究结论后，
> 基于「要能从 tag 上一眼看出这是 Mac 支持点」的诉求，最终决定采纳**带平台标记的 tag**。本章记录该决策、它与第 6 章的差异、
> 以及为消除第 6 章所列风险而必须遵守的护栏。**阅读顺序：先第 6 章（语义与风险），再本章（最终落地形态）。**

### 12.1 最终形态

```
分支   main                                  ← Mac 支持合入 main（不再保留长期实验分支）
Tag    v1.64.0          → cb6bede           ← Windows 已发布，保持不动（不删、不重打）
Tag    v1.64.0-macos    → <Mac 支持提交>      ← 新增：annotated，标明「1.64.0 的 macOS 支持点」
Release v1.64.0（唯一，tag_name 仍是 v1.64.0）
  ├─ GameSaveCloudDisk_v1.64.0.zip               ← Windows 工具包（已有，必须仍在第一位）
  ├─ SHA256SUMS_v1.64.0.txt                      ← Windows 校验和（已有）
  ├─ DLVPlayer_macOS_v1.64.0_arm64.zip           ← Mac 工具包（本次新增）
  └─ SHA256SUMS_v1.64.0_macos_arm64.txt          ← Mac 校验和（本次新增，名字带 macos + arch，避免覆盖）
```

**`v1.64.0-macos` 不创建任何 GitHub Release。** 这是本方案成立的前提，理由见 12.3。
（唯一例外：版本号本身归 Mac 的专属补丁，Release 必须标为 Pre-release 以免抢 `latest`，见 **12.10.5**。）

### 12.2 与第 6 章的差异（为什么改了）

| 项 | 第 6 章推荐（研究阶段） | 本章最终决策 | 变化原因 |
|---|---|---|---|
| Mac tag | 不打，共用 `v1.64.0` | 打 `v1.64.0-macos` | 用户要求「从 tag 上一眼看出是 Mac 支持」，便于两机协作与回溯；且**附加 tag 不改动已有 tag**，风险可控 |
| Release 归属 | 同一个 `v1.64.0` Release | **不变**，仍是同一个 | Mac 资产必须与 Windows 资产同 Release，否则 latest 语义被破坏（6.2 已论证） |
| 版本号 | 1.64.0 | **不变** | 纯平台适配不升版本；`v1.64.0-macos` 里的 `1.64.0` 与 `.versions/1.64.0.json` 严格对齐 |
| 资产顺序 | 未强调 | **强制：Windows 资产必须排在第一位** | `update.py::_collect_assets()` 取 Release 中**第一个** `.zip`（见 12.4） |

tag 命名沿用第 4 章资产命名规范里的平台标记：`macOS` 在资产名中为大写（`DLVPlayer_macOS_…`），
而 Git tag 惯例全小写、以 `-` 分隔后缀，故写作 `v1.64.0-macos`——**版本号部分与 Windows 完全一致，平台标记与产物命名一一对应**。
未来 Intel 包同样挂 `v1.64.0-macos`（架构差异由资产名 `_x86_64` 承载），**不按架构再开 tag**。

### 12.3 关键护栏：`v1.64.0-macos` 绝不能建 Release

第 6 章 6.2 的 B 方案风险来自「Mac 有自己的 Release」：`GET /releases/latest` 按 `created_at` 取最近的非 draft、非 prerelease Release，
若 `v1.64.0-macos` 建成正式 Release，**它会抢走 latest**，Windows 客户端 `check_latest()` 拿到的 `tag_name` 会变成 `1.64.0-macos`，
`_newer()` 解析失败或误判，进而可能下载 Mac 资产。

- ✅ 只 `git push` 这个 tag（纯 Git 引用），**不调用 `POST /releases`** → latest 仍唯一指向 `v1.64.0`。
- ❌ 任何时候都不得为 `v1.64.0-macos` 创建 Release；若将来确需（例如要单独写说明），**必须 `prerelease=true`**。
- 该 tag 的用途仅有三项：① 标记代码历史中的 macOS 支持点；② 两机 `git fetch --tags` 后可直接 `git checkout v1.64.0-macos` 复核该状态；
  ③ Release 说明里可引用它作为「本次 Mac 资产对应的代码点」。

### 12.4 关键护栏：Release 资产顺序（**结论已在 12.8.1 被证伪并改由代码解决**）

> ⚠️ 本节写于实际发布前，其中「GitHub 按 id（创建顺序）返回、Windows 资产天然在前」的推断**是错误的**。
> 实测（见 12.8.1）：资产按**文件名 ASCII 升序**返回，`DLVPlayer_macOS_*`（D）恒排在 `GameSaveCloudDisk_*`（G）之前，
> **与上传顺序无关**。因此「靠顺序保护」不可行，已改为在 `_collect_assets()` 里按平台精确选包（12.8.2）。
> 本节保留原文，作为「为什么必须核验、不能假设」的反面记录。

`passion/app/core/update.py::_collect_assets()`（改造前）对 `payload["assets"]` 遍历，遇到第一个 `.zip` 就
`whole = whole or entry`，**不做任何平台过滤**。因此当同一 Release 同时存在 Windows 与 Mac 两个 `.zip` 时：

- 第一位的包会被所有平台无差别取用：Windows 客户端拿到 Mac 包后，顶层目录是 `DLVPlayer_macOS_v1.64.0_arm64/`，
  `_install_package` 校验失败 → 更新报错。
- ~~GitHub API 按资产 id（创建顺序）返回，Windows 资产先创建，天然在前~~ → **错，见 12.8.1**。
- 最终解法：`_collect_assets()` 按平台/架构精确匹配文件名，并保留「无匹配时回退第一个 zip」的兼容分支（12.8.2），
  保证 Windows 单包场景行为逐字不变。

### 12.5 本次对 `AGENTS.md` 第 3 章的处理（同一版本号如何留痕）

`AGENTS.md` 要求「每完成一轮功能/修复必须新建 `.versions/<版本号>.json`」。本轮版本号**不升**，
因此**不新建文件**，而是把 macOS 支持作为 `feature` / `docs` / `test` 条目**追加进 `.versions/1.64.0.json`**，
`files[]` 补齐本轮 30 个文件，`summary` 末尾注明「同一版本号内另新增 macOS 支持，Windows 行为不变，Mac 产物以独立标记 tag 发布」。
这样：`.versions/1.64.0.json` = `v1.64.0` = `v1.64.0-macos` = README 徽章 = 产物文件名里的版本号，**五处同源**。

### 12.6 发布后核验清单（必须逐条通过）

```bash
# 1) tag 与提交
git tag --points-at HEAD            # 期望同时看到 v1.64.0-macos（v1.64.0 不应指向新提交）
git ls-remote --tags origin | grep 1.64.0
# 2) latest 未被抢走
curl -s https://api.github.com/repos/AiVisualStoryNote/GameSaveCloudDisk/releases/latest \
  | python3 -c "import json,sys; print(json.load(sys.stdin)['tag_name'])"     # 期望 v1.64.0
# 3) 资产顺序（Windows 必须第一位）
curl -s https://api.github.com/repos/AiVisualStoryNote/GameSaveCloudDisk/releases/tags/v1.64.0 \
  | python3 -c "import json,sys; [print(i, a['name'], round(a['size']/1048576,2), 'MiB') for i,a in enumerate(json.load(sys.stdin)['assets'])]"
# 4) v1.64.0-macos 没有 Release
curl -s -o /dev/null -w '%{http_code}\n' \
  https://api.github.com/repos/AiVisualStoryNote/GameSaveCloudDisk/releases/tags/v1.64.0-macos   # 期望 404
# 5) 校验和可核对
curl -sL https://github.com/AiVisualStoryNote/GameSaveCloudDisk/releases/download/v1.64.0/SHA256SUMS_v1.64.0_macos_arm64.txt
```

### 12.7 本次执行结果（2026-12-14 已全部执行完毕）

| 步骤 | 结果 |
|---|---|
| 分支 | 由 `experiment/macos-support` 直接切回 `main` 提交（该分支与 `main` 同源，未产生额外提交） |
| 提交① | `ba577ea` `feat(macos): 新增 macOS 全平台支持与自带运行时打包`，**34 个文件**（21 改 + 13 增），`一键启动_mac.command` 以 `100755` 入库 |
| 提交② | `d8113d3` `fix(update): 按平台挑选升级包，避免取到另一平台资产`（12.8 发现的缺陷修复） |
| 版本号 | `1.64.0`（未升），`.versions/1.64.0.json` 追加 macOS 条目，`/api/version` 归一为 1.64.0 |
| tag | `v1.64.0-macos`（annotated，tag 对象 `a2348327` → commit `ba577ea`）；`v1.64.0` **仍指向 `cb6bede` 未移动** |
| Release | 既有 `v1.64.0`（id `480163291`）**追加**两个资产，`body` 未被修改；`v1.64.0-macos` 无 Release（`GET → 404`） |
| 新增资产 | `DLVPlayer_macOS_v1.64.0_arm64.zip`（55,145,654 B ≈ 52.59 MiB，asset id `877165037`）+ `SHA256SUMS_v1.64.0_macos_arm64.txt`（100 B） |
| latest | 仍为 `v1.64.0`，未被 Mac tag 抢走 |
| 插件包 | 4 个插件包**全部留在本地** `mac_release/out/plugins/`，**未上传 GitHub**（遵守 `AGENTS.md` 8.1.1） |
| 实测 | 解压后包内 FFmpeg 检查器（随包插件包→离线装配；无插件包→自动下载 21.6 MB 成功）、`runtime_guard` OK、服务端到端接口（`macos/arm64`、`1.64.0`、4 项插件、首页 200）全部通过；`shasum -a 256 -c` 5 项全 OK |

### 12.8 执行中发现的两个真问题（含修复）

#### 12.8.1 资产顺序并非「Windows 必然第一」（12.4 的假设被证伪）

上传 Mac 资产后实测 `GET /releases/tags/v1.64.0` 的 `assets` 顺序：

```
[0] DLVPlayer_macOS_v1.64.0_arm64.zip        2026-12-14T01:02:02Z   id 877165037
[1] GameSaveCloudDisk_v1.64.0.zip            2026-12-13T06:50:10Z   id 873445419
[2] SHA256SUMS_v1.64.0.txt                   2026-12-13T06:52:54Z   id 873452886
[3] SHA256SUMS_v1.64.0_macos_arm64.txt       2026-12-14T01:05:05Z   id 877174035
```

- 该顺序 **完全等于「文件名 ASCII 升序」**（`DLVPlayer…` < `GameSaveCloudDisk…` < `SHA256SUMS…`，而 `.txt` 的 `.`(0x2E) < `_macos` 的 `_`(0x5F)）。
- **不是** `created_at` 升/降序（Mac 校验和最后上传却排最后，Mac 本体最新上传却排第一，两种单键排序都解释不了），**也不是** id 升序。
- 结论：12.4 里「Windows 资产先创建 → 天然在前」的推断**错误**。只要 Mac 包名以 `D` 开头，它就**恒排在 Windows 包之前**，与上传顺序无关。→ 已按 12.8.2 修代码。

#### 12.8.2 `_collect_assets()` 已平台化（提交 `d8113d3`）

```python
# passion/app/core/update.py
def _is_own_package(name) -> bool:      # 本平台工具包判定
    low = name.lower()
    if not low.endswith(".zip"): return False
    mac = "macos" in low
    return mac if platform_compat.IS_MAC else (not mac and low.startswith("gamesaveclouddisk_v"))

def _collect_assets(...):
    ...  # 优先取 _is_own_package 命中的 zip；否则回退「第一个 .zip」（历史行为）
```

| 场景（用**线上真实 payload** 验证） | 结果 |
|---|---|
| Windows 客户端 + 双平台资产 | `GameSaveCloudDisk_v1.64.0.zip` ✅ |
| macOS 客户端 + 双平台资产 | `DLVPlayer_macOS_v1.64.0_arm64.zip` ✅ |
| 旧版本 Release（只有 Windows 包） | 两平台均取该包，**与历史行为逐字一致** ✅ |
| 无任何平台特征的名字 | 回退第一个 `.zip` ✅ |
| 分卷 `.zip.001/.002` | 排序合并逻辑未受影响 ✅ |

#### 12.8.3 更新代理只暴露 Windows 资产（对 Windows 是保护，对 Mac 是缺口）

`GET https://www.winvpet.top/api/gscd-release/latest` 实测（上传 Mac 资产之后多次请求）：

```json
"assets": [ { "name": "GameSaveCloudDisk_v1.64.0.zip", "size": 54659050 } ]
```

- **对 Windows 是好事**：无论客户端新旧、无论 GitHub 上的资产顺序如何，经代理只会拿到 Windows 包 → **旧版本（≤1.63.x）Windows 用户不会被 Mac 包误伤**。
- **对 Mac 是缺口**：代理若始终只回 Windows 资产，Mac 客户端「检查更新」会取不到 Mac 包（旧逻辑回退成 Windows 包 → 安装校验失败）。**Mac 客户端的自动更新必须等代理侧支持 `macos` 资产**，或让 Mac 分支强制走 GitHub 直连（`GSCD_UPDATE_DISABLE_PROXY`/按平台切源）。列为后续项。

#### 12.8.4 遗留与建议（按优先级）

1. **Mac 自动更新通道**：代理侧需透出 `DLVPlayer_macOS_<arch>` 资产，或 Mac 客户端按平台切换到 GitHub 直连；否则 1.64.x → 1.65.x 时 Mac 用户只能手动下载新包。
2. **已发布的 1.64.0 Windows 包不含 12.8.2 的修复**：走代理安全；一旦代理不可用回退 GitHub 直连，旧逻辑仍会取第一个 zip。建议下个版本（1.64.1+）随包带上该修复。
3. **Intel（x86_64）包**：仍需在 x86_64 环境用 `--arch x86_64` 产出，资产名 `DLVPlayer_macOS_v1.64.0_x86_64.zip`，挂同一 Release、同一 `v1.64.0-macos` tag。
4. **`.app` bundle / 代码签名 / 公证**未做：若要与 Gatekeeper 彻底免提示，需 Apple Developer 账号。
5. **提交作者信息**：Mac 机 `git config user.name/user.email` 带中文引号（`“microl-macbookair” <“414464322@qq.com”>`），与 Windows 机的 `asus_mc` 不一致，GitHub 可能不关联账号。建议统一：
   ```bash
   git config user.name "microlKL"
   git config user.email "414464322@qq.com"
   ```
   （已推送的提交不改写历史。）

### 12.9 v1.65.0 / v1.66.0 macOS 兼容复核与发版记录（2026-12-14）

#### 12.9.1 结论速览

| 版本 | 新功能 | macOS 是否需要改代码 | 结论 |
|---|---|---|---|
| 1.65.0 | 通用模式 TS 分片列表解析合并（接口发现 / POST 回退 / AES-128 / 转 MP4） | **不需要** | 纯标准库 + 随包 `cryptography` + 平台化 `ffmpeg_path()`，Mac 端到端实测通过 |
| 1.66.0 | 局域网访问、移动端竖屏适配、手机端投屏修复 | **需要（3 处，均在平台判定分支内）** | 见 12.9.3；Windows 行为逐字未变 |

最终发布物：`DLVPlayer_macOS_v1.66.0_arm64.zip`（52.62 MiB）+ `SHA256SUMS_v1.66.0_macos_arm64.txt`，
追加到既有 `v1.66.0` Release；4 个插件包**只留本地** `mac_release/out/plugins/`。

#### 12.9.2 1.65.0 复核：为什么 Mac 不用改

| 关键点 | 结论（代码位置） |
|---|---|
| AES-128 解密 | 依赖 `cryptography`，已在 `passion/requirements.txt` 锁定 46.0.3，且 `mac_release/pack_macos.py` 的必需依赖清单包含它 → 随包可用 |
| 转封装 MP4 | `engine.ffmpeg_path()` → `platform_compat.ffmpeg_candidates()` → 优先 `mac_ffmpeg_binary()`，再插件目录 / Homebrew / PATH；缺失时降级保留 TS，不影响下载成功 |
| 网络层 | 全部 `urllib.request`（标准库），不走 `curl_cffi`；无 `winreg` / `os.startfile` / 依赖 `CREATE_NO_WINDOW`（POSIX 下 `creationflags=0` 合法） |
| 文件落盘 | `tempfile.mkstemp` + `os.replace` 原子转正，macOS 同卷重命名可用 |
| 文件名 | `store.sanitize_name()` 用 Windows 非法字符集，对 macOS 属「过度清洗但安全」 |

实测（同一脚本跑两遍：开发 venv 与**包内自带 python**）：

- 场景 A：HLS master 选流 + AES-128 加密分片 → 解密剥 PKCS#7 → 合并 **88360 B，字节级与原始 TS 完全一致、188 对齐余数 0**，`remux_ts_to_mp4` 产出 4.04s MP4（video=h264 / audio=aac，解码返回码 0）；
- 场景 B：页面无媒体标签 → 仅接受 POST 的播放接口 → `x-cdn-auth` 透传 → JSON TS 列表 → 合并字节级一致。
- 回归脚本已入库：`mac_release/test_generic_web_macos.py`（自带 mock 服务，仓库内或解压后包根均可运行）。

#### 12.9.3 1.66.0 复核：Mac 侧到底改了什么

**（1）更新渠道与选包（真问题，非新功能本身）**

实测 `www.winvpet.top/api/gscd-release/latest` **只镜像 Windows 资产**。Mac 客户端若先走代理，
`_collect_assets()` 会回退到 `GameSaveCloudDisk_v*.zip`，解压后顶层目录不符 → 安装必然失败；即使不失败，
`_asset_entry()` 还会把下载地址重写成代理端点（代理无此资产，必 404）。修复（提交 `e43de9b`）：

- `_query_release()`：macOS 改为「GitHub 直连优先、代理兜底」；Windows 顺序不变；
- `_collect_assets()`：macOS **不再跨平台回退**，无本平台包时返回空并由 `check_latest()` 给出明确 message；
- `_is_own_package()`：mac 包再按 `machine_arch()` 过滤（为将来 arm64 / x86_64 双资产铺路）；
- `_asset_entry()`：mac 不把 GitHub 下载地址重写为代理端点。

**（2）防火墙 / 本地网络提示**：`passion/netinfo.py` 原文案是 Windows 的「专用网络」，
mac 改为「系统设置 → 隐私与安全性 → 本地网络，允许 Python/终端；或在防火墙中允许传入连接」。
macOS 15+ 首次监听局域网会弹授权框，若曾拒绝需手动打开——这条提示是刚需。

**（3）启动脚本对齐**：`一键启动_mac.command` 在「服务已在运行」分支补调 `netinfo.py --port 8765`，
与 Windows `一键启动.bat` 行为一致（此前只打印回环地址）。

**（4）附带修复**：手机经 `http://192.168.x.x` 访问属非安全上下文，`navigator.clipboard` 为 `undefined`，
`showErrDialog()` 直接调用会抛 TypeError（既不复制也无提示）→ 判空后降级 `execCommand('copy')`，桌面端路径不变。

#### 12.9.4 实测核验记录（全部在解压后的包内执行）

| 项 | 方法 | 结果 |
|---|---|---|
| 局域网监听 | 包内 `run.py`（临时端口 8797 / 8798） | `*:port LISTEN`；手机视角 `http://192.168.31.140:port/` 返回 200 |
| 仅本机模式 | `GSCD_BIND_HOST=127.0.0.1` | 只监听 `127.0.0.1`，局域网连接被拒，横幅显示「已关闭」 |
| 地址探测 | `netinfo.lan_ipv4_addresses()` / `dlna.local_ips()` | 均返回 `192.168.31.140` |
| 投屏媒体服务 | 插件包内 `media_server.py` + 模拟上游（支持 Range） | LAN bind OK、`Range 206` 内容一致、全量一致、非法 origin 拒绝、本机主机名放行 |
| 移动端布局 | 无头 Chrome（iPhone UA，390×844） | 出现左上「项目」抽屉按钮与移动端空态文案；1440×900 桌面布局不变 |
| 1.65 功能回归 | 包内 python 跑 `test_generic_web_macos.py` | 两场景全部断言通过 |
| 旧客户端升级 | 伪装 1.64.0 Mac 客户端调 `check_latest()` | `source=github`、`asset=DLVPlayer_macOS_v1.66.0_arm64.zip`、URL 为 GitHub 原址、`can_auto_update=true` |

#### 12.9.5 执行结果

| 项 | 结果 |
|---|---|
| 版本号 | `1.66.0`（未升），`.versions/1.66.0.json` 由 Windows 侧提供，Mac 未改 |
| 提交 | `e43de9b`（更新链路，1.65 期间）、`a8aef73`（回归脚本）、`0b1d250`（剪贴板兜底）、`08aefc9`（Mac 提示与脚本） |
| Tag | `v1.66.0` → `2fdcade`（Windows 发布点，未动）；`v1.66.0-macos` → `08aefc9`；`v1.65.0-macos` → `a8aef73`（仅代码标记） |
| Release | `v1.66.0`（id `481081800`）追加 `DLVPlayer_macOS_v1.66.0_arm64.zip`（55,180,836 B，sha256 `bfdbd143…`）+ `SHA256SUMS_v1.66.0_macos_arm64.txt`；未改说明、未新建 Release、**无插件包** |
| 线上复核 | Windows→`GameSaveCloudDisk_v1.66.0.zip`、macOS→`DLVPlayer_macOS_v1.66.0_arm64.zip`；云端 digest 与本地一致；`latest` 仍 `v1.66.0`；`v1.66.0-macos` 无 Release（404） |

#### 12.9.6 遗留

1. **v1.65.0 无 Mac 资产**：Windows 先发 1.65.0，Mac 打包完成时 1.66.0 已发布，故直接发 1.66.0；
   `v1.65.0-macos` 仅作代码标记点（与 `v1.64.0-macos` 语义不同，后者有资产）。
2. **代理侧若要支持 Mac 自动更新**，需透出 `DLVPlayer_macOS_*`；代码已按「直连优先、代理兜底」写好，代理支持后无需再改。
3. Intel（x86_64）包、`.app` 打包与签名公证仍未做。
4. macOS 真机首次监听局域网会要求「本地网络」授权（用户侧一次性操作，已写入 docs/11）。


### 12.10 v1.66.1：macOS 插件列表排除 DLSS 5（Mac 专属补丁，2026-12-14）

#### 12.10.1 现象

macOS 版打开「插件管理 / 更新插件」时，说明文字写的是
「插件按需安装：**DLSS 5 神经渲染增强**、部分网站特有解析、**FFmpeg 转码组件**」，
左栏插件按钮的 tooltip 与「导出」说明里也同样出现 DLSS 5。用户在 Mac 上根本用不到它，
却会以为缺了插件或需要安装。若程序目录里放了**含 `dlss5` 的清单**（Windows 侧
`pack_release.py` 会写一份开发用的 `passion/app/plugins_manifest.json` 副本，该文件被
`.gitignore` 忽略），列表还会把 DLSS 5 当成待安装项，把左栏按钮从「插件管理」拉成「更新插件」。

#### 12.10.2 根因（三处不一致 + 三处写死）

| # | 位置 | 问题 |
|---|------|------|
| 1 | `plugin_install.py::items()`（清单循环） | 只对 `ffmpeg` 做了 `platform_compat.IS_MAC` 判断，**没有走 `plugin_supported()`**；而 `local_plugins()` 与 `core/plugins/__init__.py::load()` 都已走该函数 —— 三处判定不一致 |
| 2 | `web/index.html` 插件对话框说明（约 :1292） | 文案写死 DLSS 5 / FFmpeg，无平台分支 |
| 3 | `web/index.html` 左栏插件按钮 tooltip（约 :56） | 同上 |
| 4 | `web/index.html` 导出说明（约 :859） | 同上 |

**打包侧一直是对的**：`mac_release/pack_macos.py` 的 `MAC_UNSUPPORTED_PLUGINS = {"dlss5","ffmpeg"}`
早在 1.64.0 就已排除，并有出包断言（清单不得含专属 id、必须恰好 4 个 Mac 插件）。
也就是说 Mac 包里从来没有 `plugins/dlss5/`，问题全部出在「客户端展示」与「清单条目」这一层。

#### 12.10.3 方案：单一事实来源 + 客户端四层 + 打包第五层

单一事实来源固定为 `platform_compat.WINDOWS_ONLY_PLUGINS`（当前 `{"dlss5"}`）与
`plugin_supported(pid)`；Windows 侧该函数**恒返回 True**，所有分支短路，行为逐字不变。

| 层 | 位置 | 行为 |
|----|------|------|
| L1 | `plugin_install.items()` | 统一 `plugin_supported(pid)`；macOS 清单里不再出现 dlss5，按钮态不再被它拉成 `update` |
| L2 | `plugin_install.start()` | 平台专属插件在**凭据校验之前**直接拒绝（不发网络、不要求先配 Cookie） |
| L3 | `plugin_install._worker()` | 下载循环再判一次；网盘分享目录 Windows / Mac 插件包混放，也不会落到 `plugins/` |
| L4 | `plugin_install.manual_analyze_saved()` | 本地 ZIP 手动更新解析出 `dlss5` 立即拒绝并删除临时包 |
| L5 | `pack_macos.py` | `MAC_UNSUPPORTED_PLUGINS` 并入 `WINDOWS_ONLY_PLUGINS`（读取失败退回静态集合），排除集合与客户端同源；仍保留 `.exe/.bat` 兜底与出包断言 |

#### 12.10.4 前端文案分流的两个约束

1. 平台标记来自**服务端**：`GET /api/plugins/install/sources` 新增 `platform` 字段
   （取 `platform_compat.PLATFORM_KEY`），前端写入 `dlgPlugin.platform`。
   **不能用 `isMac`**：它初值来自浏览器 UA（`/Mac|iPhone|iPad/`），手机连 Windows 主机时
   UA 是 iPhone，会把 Windows 误判成 macOS。
2. Windows 文案必须逐字保留在原 `v-else` 分支，不改写、不润色，便于用 `git diff` 复核。

#### 12.10.5 Mac 专属补丁版本：必须发 Pre-release

本版只有 macOS 产物（Windows 没有 1.66.1）。若按常规发正式 Release：

- `releases/latest` 会指向 `v1.66.1-macos`；
- 仍停在 `v1.66.0` 的 Windows 客户端（其 `_collect_assets()` 在没有本平台资产时**回退取第一个 zip**，
  这是 v1.64.0 之前的历史语义，已装机的旧客户端改不了）会拿到 `DLVPlayer_macOS_*.zip`，
  解压后顶层目录不符，安装必然失败。

因此本版 Release 标 **Pre-release**（`prerelease: true`、`make_latest: "false"`）：
`releases/latest` 仍是 `v1.66.0`，更新代理 `www.winvpet.top/api/gscd-release/latest` 也仍返回 Windows 包。

**代价（必须知会发布者）**：Mac 端 `check_latest()` 同样走 `releases/latest`，所以 1.66.0 的 Mac 用户
**不会收到 1.66.1 的自动更新提示**，需要手动下载。这是本版刻意的取舍——客户端在 1.66.0 时
无法区分「latest 只有 Mac 包」的情形。等下一次 Windows 同版本发布（如 1.67.0），`latest` 自然前移，
Mac 用户从那条统一 Release 直接升到包含本次修复的版本，本 prerelease 转为历史记录。

> 这也是 12.3 / 12.4「`-macos` tag 不建 Release」的**唯一例外**：只有当版本号本身归 Mac
> （Windows 无对应版本）且 Release 明确标为 prerelease 时才允许，目的正是让 `latest` 不动。

#### 12.10.6 实测（均在解压后的包内，服务跑 8796，未触碰用户 8765 实例）

| 项 | 方法 | 结果 |
|---|---|---|
| 本体包不含插件代码 | `unzip -l \| grep -i dlss`（仅剩 docs/07 设计文档） | 无 `plugins/dlss5/`，本体包无 `plugins/` 目录 |
| 清单 | 读包内 `plugins_manifest.json` | `app_version=1.66.1`、`platform=macos`、4 个插件，无 dlss5 |
| 插件列表 | `GET /api/plugins/install/sources` | `platform=macos`；4 项；`含 dlss5 = False` |
| 手工请求 | `POST /api/plugins/install {"plugins":["dlss5"]}` | HTTP 400「当前系统（macOS）不支持插件 dlss5：该插件为 Windows 专属……」 |
| 本地 ZIP | `POST /api/plugins/manual/upload`（dlss5 包） | `ok=false`「该插件包（dlss5）为 Windows 专属，macOS 版不支持安装」，临时包已删除 |
| 界面（macOS） | 无头 Chrome 1440×900 截图 + DOM | 对话框文案为「部分网站特有解析。FFmpeg 已内置…；DLSS 5 为 Windows 专属，macOS 版不提供」，4 行插件无 DLSS 5 |
| 界面（Windows 分支） | 强制 `dlgPlugin.platform='windows'` 渲染 | 文案与原文**逐字一致**（脚本比对 True） |
| 旧功能回归 | 包内 python 跑 `test_generic_web_macos.py` | 两场景（AES-128 合并字节一致、POST 接口 + CDN 头）全部断言通过 |
| 平台过滤回归 | `test_plugin_platform_filter.py` | 17 项断言全部通过 |

#### 12.10.7 执行结果

| 项 | 结果 |
|---|---|
| 版本号 | `1.66.1`（第三位 +1，Mac 专属补丁），`.versions/1.66.1.json`，README 徽章与「当前版本」行同步 |
| 提交 | `d967ebc` 后端过滤 → `3e93718` 前端文案 → `a19e3c8` 回归脚本 → `6e6aa57` 版本与规范 |
| Tag | `v1.66.1-macos` → `6e6aa57`（annotated） |
| Release | `v1.66.1-macos`，**Pre-release**，资产 `DLVPlayer_macOS_v1.66.1_arm64.zip`（55,190,285 B，sha256 `477eb400…`）+ `SHA256SUMS_v1.66.1_macos_arm64.txt`；**无插件包** |
| 线上复核 | `releases/latest` 仍 `v1.66.0`；更新代理仍返回 Windows 包；`v1.66.1-macos` 为 prerelease |

#### 12.10.8 遗留

1. Mac 用户需**手动下载** 1.66.1（原因见 12.10.5），下次 Windows 发布后自动回到正常更新通道。
2. 插件包 `GameSaveCloudDisk_Plugin_ffmpeg_macos_arm64_v1.66.1.zip` 与既有 cast_tv / iqiyi / kpkuang 包
   由发布者自行上传网盘分享目录（AI 不上传）。
3. 本体包仍随附 `docs/07-DLSS5…md`（工程设计方案，非插件代码）；如需在 Mac 包里彻底隐藏该文档，
   可在 `pack_macos.py` 的 `COPY_TOP` 阶段按平台排除，本轮未做。

### 12.11 v1.67.0：双平台版本线对齐，Mac 包挂同一条 Release（2026-12-14）

#### 12.11.1 这次是「共享版本」，不是 Mac 专属补丁

v1.67.0 由 Windows 侧先发（tag `v1.67.0` → `9c246a7`，正式 Release id `481135286`，
资产 `GameSaveCloudDisk_v1.67.0.zip` + `SHA256SUMS_v1.67.0.txt`）。macOS 侧**不新建 Release**，
只把 Mac 包挂到同一条 Release 上——这正是 12.3 / 12.4 的常规路径，与 1.66.1 的
「Mac 专属补丁 + prerelease」是两回事。

`1.66.1 → 1.67.0` 的版本跳跃把两条版本线重新对齐：1.66.1 只有 Mac 产物、Windows 无对应版本，
若不合并，Windows 用户永远看不到「1.66.1」这个号却会在 Mac 截图/日志里见到它。
**Mac 侧代码在 1.67.0 里没有新增改动**（1.66.1 的插件平台过滤已在主干），因此 Mac 包与
Windows 包来自同一个 commit。

#### 12.11.2 操作

| 项 | 做法 |
|---|---|
| 同步 | `git fetch --tags && git pull --ff-only`（本地曾落后 1 个 commit） |
| 版本 | 直接用主干已有的 `1.67.0`，**不改版本号、不改 README** |
| 打包 | `python3 mac_release/pack_macos.py` |
| Tag | `v1.67.0-macos`（annotated）→ `9c246a7`，与 `v1.67.0` 同一 commit，**只是代码标记，不建 Release** |
| 上传 | 只往 `releases/481135286/assets` 追加 Mac 资产，不动 Windows 资产、不改正文 |

#### 12.11.3 产物

| 文件 | 大小 | sha256 |
|---|---|---|
| `DLVPlayer_macOS_v1.67.0_arm64.zip` | 55,194,979 B（52.6 MiB） | `532a4435a32e3361d27a984b5ba34777eaf2bf80c02841764f68eb886def4a27` |
| `SHA256SUMS_v1.67.0_macos_arm64.txt` | 100 B | — |

云端 `digest` 与本地 `shasum -a 256` 完全一致。**插件包一个都没传 GitHub**（4 个只留在
`mac_release/out/plugins/`，由发布者自行放网盘）。

#### 12.11.4 实测（解压后的包内跑，服务 8796，未触碰用户 8765 实例）

| 项 | 结果 |
|---|---|
| 出包脚本自带断言 | 7 步全过：依赖 OK、解压校验、runtime_guard、FFmpeg 离线落盘（ffmpeg 9.0）、插件清单 |
| 包内清单 | `app_version=1.67.0`、`platform=macos`、`arch=arm64`、4 个插件（cast_tv / iqiyi / kpkuang / ffmpeg_macos_arm64），无 `dlss5` |
| 包内 `.versions/1.67.0.json` | 版本号 `1.67.0`，与 Windows 一致 |
| 本体包结构 | 无 `plugins/` 目录、无任何 FFmpeg 二进制（只有 wheel 与 `imageio_ffmpeg` 纯 Python 包） |
| `/api/version` | `1.67.0`，标题/摘要/变更条目与 Windows 版一致 |
| `/api/app/platform` | `os=macos, arch=arm64, is_mac=true` |
| `/api/plugins/install/sources` | `platform=macos`，4 项，`含 dlss5 = False` |
| `POST /api/plugins/install {"plugins":["dlss5"]}` | HTTP 400「当前系统（macOS）不支持插件 dlss5…」 |
| 界面（无头 Chrome 1440×900） | 左栏「当前版本 v1.67.0」；插件管理 4 行、无 DLSS 5；FFmpeg（macOS arm64）显示「已更新」；说明文案为「FFmpeg 转码组件已随 macOS 版内置…DLSS 5 神经渲染增强为 Windows 专属，macOS 版不提供」 |
| `test_plugin_platform_filter.py` | 17 项断言全过（含「Windows 列表与改造前一致」「Windows dlss5 仍可见」） |

#### 12.11.5 顺带解决了 1.66.1 的遗留

1.66.1 标了 prerelease，`releases/latest` 当时仍停在 `v1.66.0`，Mac 用户收不到自动更新。
这次 v1.67.0 是**正式** Release，`latest` 前移到它，Mac 侧 `check_latest()` 取到同一
Release 后按平台挑 `DLVPlayer_macOS_v1.67.0_arm64.zip`（`_is_own_package()` 按平台判定），
**Mac 自动更新恢复**，1.66.0 / 1.66.1 用户都能直接升到含插件过滤修复的版本。

#### 12.11.6 遗留

1. 插件包 `GameSaveCloudDisk_Plugin_ffmpeg_macos_arm64_v1.67.0.zip`（21.6 MiB）需发布者上传网盘
   分享目录；cast_tv / iqiyi / kpkuang 三个包未变，继续复用。
2. `docs/07-DLSS5…md`（Windows 侧设计方案）仍随 `docs/` 进入 Mac 包；插件代码与清单里零 `dlss5`。
   若要在 Mac 包里彻底隐藏该文档，可在 `pack_macos.py` 的 `COPY_TOP` 阶段按平台排除，本轮未做。

---

## 附录 A · 权威依据

| 来源 | 关键结论 |
|------|----------|
| Git 官方文档 *Git Basics - Tagging* | tag 分 lightweight / annotated（推荐 annotated）；`git push` 默认不推 tag；`git push origin --delete <tag>` / `:refs/tags/<tag>` 删远端 tag；checkout tag 进入 detached HEAD |
| GitHub REST *Releases* | 一个 Release 一个 `tag_name`，可挂多个 `assets`；`GET /releases/latest` 为最近的非 prerelease、非 draft（按 `created_at`）；`GET /releases/tags/{tag}` 按 tag 取 Release；`make_latest` 可控制 latest |
| GitHub Docs *Managing releases* / *Immutable releases* | 发布后可编辑/追加资产（`immutable=false`）；启用 immutable 后资产不可改/删、tag 不可移动/删除且**名字永久不可复用** |
| GitHub Flow / Git Flow | 分支名简短描述性（`increase-test-timeout`）；`feature/` `release/` `hotfix/` 前缀分层；分支用于「安全地试验新想法」 |
| `AGENTS.md` 第 3/4/7/8 章 | `.versions/` 版本规则与 README 同步；Conventional Commits；单远程 `origin`、tag 统一 `v<版本>`；工具包/插件包/清单三类产物、8.1.1 禁止 AI 上传插件包到网盘、8.2 插件独立版本 |
| 本工程代码 | 见第 1 章逐行引用 |

## 12.12 v1.68.0：工具包改名与三渠道严格平台分流（Windows 侧实施）

> v1.68.0 由 Windows 侧实施，**未打 tag、未提交、未发 Release**，待用户实测后再定。Mac 包命名不变。

**命名对齐**：Windows 工具包 ZIP 从 `GameSaveCloudDisk_v<版本>.zip` 改名为
`DLVPlayer_Windows_v<版本>.zip`，与 Mac 的 `DLVPlayer_macOS_v<版本>_<架构>.zip` 对称；
两者都带 `windows` / `macos` 平台标记，字符串完全可机器判别。**ZIP 内顶层目录不变**
（Windows 仍 `GameSaveCloudDisk/`、Mac 仍 `DLVPlayer_macOS_v<版本>_<架构>/`），
因此安装校验与部署脚本除"按探测到的顶层目录覆盖"外零改动，包内容与结构逐字节兼容旧版。
旧名 `GameSaveCloudDisk_v*` 在升级链路中继续识别（历史 Release / 网盘分享仍可升级）。

**三渠道分流实现**（Windows 分支逐字不变，仅 Mac 新增路径）：

| 文件 | 改动 | 平台隔离手段 |
|------|------|------|
| `pack_release.py` | `APP_ZIP_TPL` 改新名 | ZIP 顶层仍 `GameSaveCloudDisk/` |
| `release_publish.py` | 产物路径 / 说明 / SHA256SUMS 改新名 | 同一 Release 挂 Windows + Mac 资产 |
| `update.py::_is_own_package` | 认 Windows 新/旧名 + Mac 名 | `_is_foreign_package` 先过滤另一平台包；Mac 再按 `machine_arch()` 筛架构 |
| `update.py::_collect_assets` | 收集前跳过外部平台包 | Windows 绝不取 Mac 包，消除"升序取第一个 zip"串包风险 |
| `update_netdisk.py` | 三正则解析新/旧 Windows 名与 Mac 名 | `_pick_zip` 按当前平台+架构过滤；Mac 包从「MacOS安装包相关」子目录递归定位 |
| `plugin_install.py` | 子目录查找一层→递归多层；owner 直取补一层扫描 | 插件 id 自带平台标记，按 id 精确匹配天然隔离 |
| `update.py::_tool_top_dir` | 平台化探测工具包顶层目录 | Windows 恒 `GameSaveCloudDisk`；Mac `DLVPlayer_macOS_v…` |
| `update.py::manual_analyze_saved` / `_UPDATE_VER_RE` | 兼容三种文件名解析版本 | Windows core_marks 逐字保留 |

**验证**：Windows 视角 17 项断言 + 模拟 macOS/arm64 视角 11 项断言全部通过——
覆盖混合资产只选本平台包、Mac 架构筛选、Mac 包子目录定位、新旧包名版本解析、
顶层目录探测。网盘目录名「MacOS安装包相关」为用户在百度/夸克网盘中确认的真实文件夹名，
识别同时保留"任意一层子目录"兜底，不硬性依赖该名字。

## 附录 B · 命令速查（供实测后执行，本轮不执行）

```bash
# 版本一致性
python3 -c "import sys; sys.path.insert(0,'passion'); from app.core import version; print(version.current()['version'])"
# 分支
git branch --show-current                 # experiment/macos-support
git push origin experiment/macos-support # 实验期只推这一个分支
# tag 同步（Mac 机只做同步，不创建）
git fetch --tags
git tag --points-at HEAD
# 线上核对
curl -s https://api.github.com/repos/AiVisualStoryNote/GameSaveCloudDisk/releases/tags/v1.64.0 | python3 -m json.tool | head -40
curl -s https://api.github.com/repos/AiVisualStoryNote/GameSaveCloudDisk/releases/latest
# Mac 打包
python3 mac_release/pack_macos.py                       # arm64（本机）
python3 mac_release/pack_macos.py --arch x86_64 --python-runtime <x86_64运行时> --site-packages <x86_64依赖>
```
