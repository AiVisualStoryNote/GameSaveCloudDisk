# macOS 版安装与使用说明（v1.64.0 起；v1.66.0 起支持手机 / 平板局域网访问）

> 本文只讲**一件事**：拿到 Mac 安装包之后，怎么解压、双击哪个文件、怎么算成功、出问题怎么办。
> 技术方案与代码级细节见 [10-macOS跨平台支持技术方案.md](10-macOS跨平台支持技术方案.md) 第 10～12 章（**最终方案以第 12 章为准**）。
> **Windows 用户请看根目录 `一键启动.bat`，与本文完全无关**——Mac 与 Windows 是两条互相隔离的链路，
> 互不干扰，Windows 现有的 `.bat` / `.exe` / 插件包 / 发布流程一个字节都没有改动。
>
> Mac 与 Windows 一样采用「**工具本体包 + 多个独立插件包**」结构：本体包解压即用、
> 体积可控，本体包内不含 `plugins/` 目录，也**不含任何 FFmpeg 二进制**；共有 **4 个插件包**
> （比 Windows 少了纯 Windows 专属的 DLSS 5）。**请把发布目录里的 `plugins/` 文件夹保留在
> 解压出来的本体文件夹旁边（同一层）**——首次启动会自动替你装好其中的 FFmpeg 插件，
> 你不需要手动安装任何东西。插件细节见第 4.1 节。

---

## 1. 先选对包

Mac 安装包按 **CPU 架构**分开提供，文件名里写得很清楚：

| 文件名 | 适用机器 |
|--------|----------|
| `DLVPlayer_macOS_v1.64.0_arm64.zip` | **Apple Silicon**：M1 / M1 Pro / M1 Max / M2 / M3 / M4 及后续 M 系列 |
| `DLVPlayer_macOS_v1.64.0_x86_64.zip` | **Intel 芯片**的 Mac（Intel Core i5 / i7 / i9 等） |

查看自己是哪一种：点屏幕左上角  → 「关于本机」，看「芯片」或「处理器」一行：
- 显示 `Apple M…` → 下 **arm64** 包；
- 显示 `Intel …` → 下 **x86_64** 包。

> 为什么不分一个通用包？Python 的原生扩展（`.so`）与 FFmpeg 是 Mach-O 二进制，不能跨 CPU 架构混用。
> arm64 包在 Intel Mac 上根本跑不起来，所以按架构分别打包是 macOS 上标准且最稳妥的做法。

---

## 2. 三步跑起来（正常情况只需要这些）

**第 1 步：解压**
双击下载到的 `.zip`，macOS 自带「归档实用工具」会解出一个同名文件夹，例如：

```
DLVPlayer_macOS_v1.64.0_arm64/
```

建议把这个文件夹放在一个**固定、你不会随手删掉**的位置，比如 `应用程序` 或 `文稿` 下
（用户数据默认就存在这个文件夹里，见第 6 节；移动文件夹等于搬数据，不会丢，但别只挪一半）。

**第 2 步：双击 `一键启动_mac.command`**

打开解压出来的文件夹，找到 **`一键启动_mac.command`**，双击它。

- 会弹出一个「终端」窗口，依次打印：
  ```
  ==============================================
    DLVPlayer (macOS)
    地址：http://127.0.0.1:8765/
    关闭本终端窗口即停止服务与定时备份
    运行时：.../python/bin/python3
  ==============================================
  OK (macOS)                          ← 运行环境自检通过
  [FFmpeg] 本机架构：arm64（...）
  [FFmpeg] 检查随分发提供的 Mac 专用插件包：GameSaveCloudDisk_Plugin_ffmpeg_macos_arm64_v1.64.0.zip
  [FFmpeg] 插件组件适配当前环境，已就绪：ffmpeg version 9.0 ...
  正在启动服务...
  ```
  首次启动还会打印一行「已自动安装 FFmpeg 插件到 plugins/ffmpeg_macos_arm64」，
  这是程序**替你装好**的 FFmpeg 组件，不需要你做任何操作。
- 随后**系统默认浏览器**会自动打开 `http://127.0.0.1:8765/`，看到界面就可以正常使用了。

**第 3 步：用完关闭**
直接**关闭那个终端窗口**即停止服务与定时备份。下次要用，再双击一次 `一键启动_mac.command`。

**可选：放到「应用程序」**
双击本文件夹里的 **`安装到应用程序.command`**，程序会在 `/Applications/DLVPlayer.app`
生成一个带品牌图标的轻量启动器。以后从「应用程序」双击 **DLVPlayer** 即可，效果与双击
`一键启动_mac.command` 完全一致：仍由 Terminal 运行现有启动脚本，关闭 Terminal 即停止服务。
启动器只记录本文件夹路径，不复制 Python 运行时；以后移动了工具包文件夹，重新运行一次
`安装到应用程序.command` 即可。

> ✅ **不需要**：安装 Python、安装 Homebrew、安装 FFmpeg、执行 `pip install`、联网、配置环境变量、
> 敲任何命令行。本体包自带 Python 运行时与全部依赖，FFmpeg 由旁边的独立插件包在首次启动时
> 自动校验并装配好，属于解压即用的自包含包。

---

## 3. 首次双击没反应 / 提示「来自身份不明的开发者」

这是 **macOS Gatekeeper 对「从网上下载来的未签名程序」的正常拦截**，不是包坏了。浏览器 / 网盘下载的
ZIP 会被打上 `com.apple.quarantine` 隔离属性，解压后 `.command` 也带着它，于是双击被拦。

两种解法，任选其一（**只需做一次**）：

**解法 A：右键打开**
在 Finder 里 **右键**点 `一键启动_mac.command` → 「打开」→ 弹窗里再点「打开」。之后双击就正常了。

**解法 B：终端执行一次（最彻底，推荐）**
在解压出来的文件夹里打开终端（Finder 中右键该文件夹 → 「服务」→「新建位于文件夹位置的终端窗口」），执行：

```bash
xattr -r -d com.apple.quarantine .
chmod +x 一键启动_mac.command
```

然后重新双击 `一键启动_mac.command`。

> 包内根目录也放了一份 `使用说明_Mac.txt`，内容就是上面这段，方便解压后第一眼看到。
> 如果双击后终端一闪而过，多半也是这个原因；用解法 B 处理后即可。

---

## 4. 解压后文件夹长什么样

```
DLVPlayer_macOS_v1.64.0_arm64/
├─ 一键启动_mac.command     ← ★ 双击这个（直接启动，已带可执行权限）
├─ 安装到应用程序.command   ← 可选：生成 /Applications/DLVPlayer.app 图标
├─ 使用说明_Mac.txt        ← 快速提示（隔离属性处理、双击哪个文件）
├─ python/                 ← 自带 Python 3.13 运行时 + 已装好的全部依赖，不用管
├─ macos_assets/ffmpeg/    ← 仅 THIRD_PARTY_NOTICES.md（FFmpeg 的 GPL 许可与源码义务说明）
├─ passion/                ← 程序代码（含启动自检、FFmpeg 检查器、插件清单）
├─ docs/                   ← 全部文档（含本文）
├─ help/                   ← 捐赠二维码等展示资源
├─ .versions/              ← 版本记录（首页与左栏显示的版本号来源）
├─ AGENTS.md / LICENSE / README.md
└─ .packaged               ← 打包标记（让服务日志静默），不用管
```

发布目录里，这个文件夹**旁边**还有一个 `plugins/` 文件夹（4 个插件包 + 清单），请保持同级：

```
<发布目录>/
├─ DLVPlayer_macOS_v1.64.0_arm64/     ← 上面这个本体文件夹
└─ plugins/                            ← 4 个插件包 + plugins_manifest.json
```

**注意**：本体包里**没有** `.bat`、`.exe`、`plugins/` 目录，也**没有 FFmpeg 二进制 / wheel**——
这是刻意为之：**本体与插件分离**，和 Windows 工具包（`out_exe/GameSaveCloudDisk_v*.zip` 不含 `plugins/`）
是同一套设计，目的是控制本体体积（本版 52.6 MiB，而不是把 ~69 MiB 的 FFmpeg 塞进去）、
让插件可以独立分发与独立升版本。`.bat` / `.exe` 是 Windows 专属资产，不进 Mac 包。

本体包里**有**一份 `passion/app/plugins_manifest.json`（插件清单），界面靠它知道有哪些插件可装、
版本是多少；插件**文件本身**在独立的插件包里，见下一节。首次启动后，本体文件夹内会自动多出
一个 `plugins/ffmpeg_macos_arm64/`（程序帮你装好的 FFmpeg 插件），这是正常现象。

---

## 4.1 插件包在哪、怎么装（4 个包，FFmpeg 已自动装好）

与 Windows 一样，每个插件一个独立 ZIP，**共 4 个**，放在发布目录的 `plugins/` 子目录里
（打包产出为 `mac_release/out/plugins/`），**不进本体 ZIP**。另外还有一份 `plugins_manifest.json`
清单，同一份内容已打进本体包。

| 插件包 | 作用 | 与 Windows 的关系 |
|--------|------|-------------------|
| `GameSaveCloudDisk_Plugin_cast_tv_v1.63.2.zip` | 投屏 TV（DLNA 局域网投屏） | 纯代码，**同名同包共用** |
| `GameSaveCloudDisk_Plugin_iqiyi_v1.0.0.zip` | 爱奇艺公开流 / 剧集解析 | 纯代码，**同名同包共用** |
| `GameSaveCloudDisk_Plugin_kpkuang_v1.0.0.zip` | 看片狂人线路 / 剧集解析 | 纯代码，**同名同包共用** |
| `GameSaveCloudDisk_Plugin_ffmpeg_macos_arm64_v1.64.0.zip` | **FFmpeg 转码组件（macOS arm64）** | Mac 专用，取代 Windows 的 `ffmpeg`（`ffmpeg.exe`）包 |

前 3 个是纯 Python / JS / CSS 代码，不含平台二进制，两系统共用同一份包；
第 4 个是本架构专属的原生 Mach-O 二进制（Intel 包为 `..._macos_x86_64_...`），
**文件名带 `macos_<架构>` 后缀**，与 Windows 的 `GameSaveCloudDisk_Plugin_ffmpeg_v*.zip`
不会撞名，也不会让 Mac 用户误装 Windows 的 `ffmpeg.exe`。

> **唯一被排除的插件是 `dlss5`**（DLSS 5 神经渲染，依赖 Magpie / D3D12 / UI Automation，
> 纯 Windows 专属）。这就是「两个系统功能隔离」的具体含义：Windows 打 5 个插件包，
> Mac 打 4 个，只少 DLSS 5。

> **v1.66.1 起，界面里也不会再出现 DLSS 5**：插件管理对话框的说明文字、左栏插件按钮提示
> 只列 macOS 实际可用的插件（站点解析；FFmpeg 已内置）。就算把 Windows 的
> `GameSaveCloudDisk_Plugin_dlss5_v*.zip` 拖进「手动更新」，也会被拒绝并提示
> 「该插件包（dlss5）为 Windows 专属，macOS 版不支持安装」。Windows 端的插件列表、文案与
> 安装行为完全不变。

**FFmpeg 插件不用你装**：首次双击 `一键启动_mac.command` 时，终端会打印
「检查随分发提供的 Mac 专用插件包 → 插件组件适配当前环境，已就绪」，程序自动校验
平台/架构、二进制 SHA256 与实跑结果后，把 FFmpeg 收纳到
`~/Library/Application Support/GameSaveCloudDisk/ffmpeg/`，并把插件装到解压目录的
`plugins/ffmpeg_macos_arm64/`，界面里显示为「已安装」。**全程离线，无需网盘、Cookie 或手动操作**。
前提条件只有一个：`plugins/` 文件夹要与本体文件夹保持在同一层。

**其余 3 个插件怎么装（实测阶段推荐，完全离线）**：

1. 先双击 `一键启动_mac.command` 把服务跑起来，浏览器打开 `http://127.0.0.1:8765/`。
2. 界面上的「插件安装」/「更新插件」里已经能列出全部 4 个插件（清单生效），
   其中 FFmpeg 显示为已安装、无需勾选。
3. 打开界面里的「手动更新」，把 `plugins/` 目录下的 `GameSaveCloudDisk_Plugin_*.zip`
   拖进去（可以一次选多个）→ 确认预览 → 安装。程序会解压校验、覆盖到解压目录下的 `plugins/<id>/`、
   热重载插件，界面刷新后即可用，**不需要网盘、不需要 Cookie、不需要联网**。

**正式分发时怎么装**：发布者把这 4 个插件包放到百度 / 夸克网盘的官方分享目录后，
用户直接在界面「插件安装 / 更新插件」里勾选走标准渠道即可（与 Windows 一样）。
脚本只负责产出插件包，**绝不会替发布者上传网盘**。

---

## 4.2 用手机 / 平板打开（局域网访问，v1.66.0 起）

Mac 这一侧不需要装任何东西，服务默认就监听了局域网：

1. 正常双击 `一键启动_mac.command`，终端会打印两行地址：

   ```
   本机访问：http://127.0.0.1:8765/
   局域网访问：http://192.168.31.140:8765/      ← 手机用这一行
   ```

2. 手机 / 平板连**同一个 Wi-Fi**，浏览器输入上面那条「局域网访问」地址即可。
3. 第一次打开时，macOS 可能弹「是否允许 Python / 终端查找本地网络设备」——
   **必须点允许**，否则只有本机能打开，手机连不上。

**手机打不开时按顺序排查**：

| 检查项 | 怎么做 |
|---|---|
| 本地网络权限曾点过「不允许」 | 系统设置 → 隐私与安全性 → **本地网络**，把 Python / 终端打开 |
| 防火墙拦截 | 系统设置 → 网络 → 防火墙 → 选项，允许 Python 接受传入连接 |
| 不是同一个 Wi-Fi | 手机连的是 5G 蜂窝或访客网络时一定连不上；访客网络常开了「AP 隔离」 |
| 地址抄错 | 以终端最新打印的那一行为准（路由器重启后 IP 可能变） |

**不想让别人访问**：启动前设置环境变量即可只监听本机：

```bash
GSCD_BIND_HOST=127.0.0.1 ./一键启动_mac.command
```

> 安全提醒：开启局域网访问后，同 Wi-Fi 下的其他设备都能打开这个页面（与 Windows 行为一致），
> 请只在可信网络（家里 / 自己办公室）使用；公共 Wi-Fi 建议用上面的命令关掉。

投屏（DLNA）同理：手机能打开页面后，点播放器里的「投屏」即可搜到局域网内的电视。

---

## 5. 第一次启动会做什么（为什么完全不联网）

启动脚本按顺序执行，全部在本地完成：

1. **找运行时**：优先用包内 `python/bin/python3` → 已自带，直接命中，不会触发联网安装。
   只有当你把 `python/` 删了，才会回退到 `.venv` 或系统 `python3` 并按 `passion/requirements.txt` 引导安装
   （这条兜底路径需要联网，正常用不到）。
2. **运行环境自检**：`passion/runtime_guard.py` 只检查核心依赖能否导入，Mac 分支**不会**用 Windows 的
   `.pyd` 基线去「修复/回滚」；通过时打印 `OK (macOS)`。
3. **FFmpeg 组件环境检查**：`passion/macos_ffmpeg_check.py` 读本机 CPU 架构，在旁边的
   `plugins/` 里找 `GameSaveCloudDisk_Plugin_ffmpeg_macos_<架构>_v*.zip`，校验包内
   `platform`/`arch`、二进制 Mach-O 架构与官方 SHA256，实跑 `ffmpeg -version` 通过后
   收纳到本工具专用目录，并把插件装到 `plugins/ffmpeg_macos_<架构>/`。终端会打印
   `[FFmpeg] 插件组件适配当前环境，已就绪`。**这一步是自动替你安装，不需要你操作**。
   - 万一预置组件与本机不匹配或找不到（例如 `plugins/` 没放在同级、架构不符），终端会
     **明确告知**「预先配置的 FFmpeg 插件包与当前环境不适配」并**自动下载**匹配版本，
     下载会校验官方 SHA256、逐来源列出失败原因，最多重试 3 次；仍失败会给出可操作的建议
     并允许降级启动（只影响 HLS/DASH 合并与转码，备份、网盘、播放器、直链下载照常）。
4. **端口检查**：8765 已被本应用占用 → 直接打开页面；被别的程序占用 → 明确报错；空闲 → 启动服务。
5. **启动并打开浏览器**：Mac 上使用**系统默认浏览器**（内置 Chromium 是 Windows 专属，Mac 按设计跳过）。

---

## 6. 我的数据存在哪

| 内容 | 位置 |
|------|------|
| 项目记录、`registry.json`、Cookie 密文 / 密钥 / 日志 | **解压目录下的 `save_proj/`**（首次启动自动创建） |
| FFmpeg 托管二进制、插件私有状态 | `~/Library/Application Support/GameSaveCloudDisk/` |

- **不要删 `save_proj/`**，那是你的项目与凭据；换机 / 升级时用界面里的「数据导出 / 导入」迁移。
- 想把数据放到别处：启动前设置环境变量 `GSCD_SAVE_PROJ_DIR`（指向可写目录）；
  FFmpeg / 插件状态可用 `GSCD_APP_SUPPORT_DIR` 重定向。这两个变量只影响 Mac 运行期，不改代码。

---

## 7. 怎么确认「装好了」（逐项验证清单）

按这个顺序自测，全部符合即说明包没问题：

1. 双击 `一键启动_mac.command`，终端不报红字，出现 `OK (macOS)` 与
   `[FFmpeg] 插件组件适配当前环境，已就绪`；不应出现「正在自动下载」。
2. 浏览器自动打开 `http://127.0.0.1:8765/`，页面正常渲染，首屏版本号显示 **v1.64.0**。
3. 界面左栏 / 设置里查看平台信息为 `macos / arm64`（Intel 机为 `x86_64`）。
4. 「本地资源管理器」能列出 `/Users/<你的用户名>` 下的目录，中文与带空格的路径显示正常。
5. 新建一个项目，同步目录指向一个 POSIX 路径（如 `/Users/<用户名>/Documents/测试`），保存成功。
6. 网盘页：配置 Cookie 后能读到你网盘目录（真实登录流程需你本机确认）。
7. 插件相关：界面「插件安装」能列出 **投屏 TV / 爱奇艺 / 看片狂人 / FFmpeg 转码组件（macOS arm64）**
   共 4 项；不出现 DLSS 5，也不出现 Windows 的 `ffmpeg` 项；FFmpeg 项显示为已安装。
   把 `plugins/` 里的其余 ZIP 拖进「手动更新」安装后刷新页面，对应插件功能正常显示/可用。
   发布目录的 `plugins/` 里应有 4 个 `GameSaveCloudDisk_Plugin_*.zip`。
8. 数据导出打出一个 ZIP，再用「数据导入」导回，目录层级（含中文子目录）保持完整。
9. 下载器：粘贴一个 B 站视频链接可正常下载；已下载记录能在播放器里播放。
10. 关闭终端窗口后，再打开 `http://127.0.0.1:8765/` 应连不上（服务确已停止）。

---

## 8. 常见问题

| 现象 | 原因 / 处理 |
|------|-------------|
| 双击没反应、提示「来自身份不明的开发者」 | 见第 3 节，执行一次 `xattr -r -d com.apple.quarantine .` |
| 提示 `permission denied` / `.command` 不可执行 | 在上述命令后补一句 `chmod +x 一键启动_mac.command` |
| 提示「端口 8765 已被其他程序占用」 | 关掉占用 8765 的程序再双击；或 `lsof -nP -iTCP:8765 -sTCP:LISTEN` 查是谁 |
| 终端显示「服务已在运行中，正在打开/聚焦页面」 | 说明之前那个终端还没关，属正常；直接切到浏览器即可（此时也会补打本机 / 局域网地址） |
| 手机 / 平板打不开「局域网访问」地址 | 见第 4.2 节：本地网络权限是否点过允许、防火墙是否放行、是否同一 Wi-Fi、地址是否过期 |
| 投屏提示「页面来源不属于本机」 | 手机端用终端横幅里那条局域网地址重新打开页面；旧收藏的 IP 变更后会命中这条校验 |
| Intel Mac 双击闪退 / `bad CPU type` | 下的是 arm64 包，改下 `x86_64` 包；不要用 Rosetta 硬跑 |
| 首次运行出现「正在自动下载 FFmpeg」 | 说明旁边的 `plugins/` 没放在同级、或包内架构与本机不符，脚本在自愈；保持网络畅通即可，成功后写入专用目录。正常情况**不应出现**这一行 |
| FFmpeg 下载全部失败 | 终端会列出每个来源的具体原因、影响范围与四条建议（含应存在的插件包文件名）；也可手动把对应 wheel 放到 `macos_assets/ffmpeg/` 后重启 |
| 想看更详细日志 | 启动脚本是 `passion/run.py`；包内 `.packaged` 会让服务日志静默，调试时可临时删掉该文件 |
| 换机 / 重装 | 保留解压文件夹里的 `save_proj/`，或先用「数据导出」打 ZIP，新包解压后再「数据导入」 |

---

## 9. 给发布者：这个包是怎么打出来的

打包脚本与产物都在**根目录下专门的 `mac_release/` 文件夹**，与 Windows 的 `pack_release.py` / `out_exe/`
完全隔离：

```bash
# Apple Silicon 包（在 arm64 Mac 上执行）
python3 mac_release/pack_macos.py

# Intel 包（在 x86_64 Mac 上，并准备好对应架构的运行时与依赖）
python3 mac_release/pack_macos.py --arch x86_64 \
    --python-runtime /path/to/cpython-3.13-x86_64 \
    --site-packages /path/to/venv/lib/python3.13/site-packages

python3 mac_release/pack_macos.py --dry-run        # 只看计划不产物
```

产出在 `mac_release/out/`：

```
DLVPlayer_macOS_v<版本>_<架构>.zip     ← 工具本体包（不含 plugins/、不含 FFmpeg 二进制）
plugins/
├─ GameSaveCloudDisk_Plugin_cast_tv_v1.63.2.zip
├─ GameSaveCloudDisk_Plugin_iqiyi_v1.0.0.zip
├─ GameSaveCloudDisk_Plugin_kpkuang_v1.0.0.zip
├─ GameSaveCloudDisk_Plugin_ffmpeg_macos_<架构>_v<版本>.zip   ← Mac 专用 FFmpeg 插件
└─ plugins_manifest.json                          ← 清单（同一份已打进本体包）
pack_report.txt
SHA256SUMS                            ← 覆盖本体包与全部 4 个插件包
```

脚本会做：运行时/依赖架构校验（Mach-O cputype）、出包前 `-s -E` 隔离依赖探测、保留 `.command`
可执行位、写 `.packaged`、出包后完整解压校验（依赖 / 运行时守卫 / **FFmpeg 从插件包离线装配** /
引擎命中 / 本体包内清单与 out/plugins 清单逐字一致 / 本体包内无 FFmpeg 二进制或 wheel）、
生成体积与 SHA256 报告。**架构不匹配或校验发现本体包内混入 FFmpeg 二进制，都会直接拒绝出包。**

插件扫描只排除 `dlss5` 与源码里 Windows 专用的 `ffmpeg` 目录（并兜底排除任何含 `.exe` / `.bat` 的
插件目录），随后**合成**第 4 个 Mac 专用 FFmpeg 插件包（id `ffmpeg_macos_<架构>`）。
历史插件包保留不删；插件包**只由发布者本人上传到网盘分享目录**，脚本不调用任何网盘接口；
交付时只需告知新增/更新了哪些插件包的文件名。

> 本次交付为**临时实测包**：只升级了版本号，**没有提交代码、没有打 tag、没有发布 Release**，
> 也没有改动 Windows 的正式打包与功能。实测确认无误后再决定后续发布动作。

---

## 10. 第三方组件与许可

- 包内 `python/` 为 CPython（python-build-standalone 构建），遵循 PSF 许可。
- FFmpeg 由独立的 Mac 插件包提供，二进制来自 `imageio-ffmpeg==0.8.2` 的 macOS wheel
  （GPL 构建，不含 `--enable-nonfree`），首次启动自动装配；
  二进制来源、SHA256 与 GPL 源码获取义务见 `macos_assets/ffmpeg/THIRD_PARTY_NOTICES.md`。
- FFmpeg 以独立子进程方式调用，与主程序隔离；其余依赖版本锁定见 `passion/requirements.txt`。
