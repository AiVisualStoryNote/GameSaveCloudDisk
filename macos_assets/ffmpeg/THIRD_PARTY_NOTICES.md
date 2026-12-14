# macOS 预置 FFmpeg 组件说明与第三方许可

本目录是 **macOS 专用**的离线资源目录，用于让 Mac 用户「拿到手就能直接用」FFmpeg，
无需自行 `brew install ffmpeg`、无需在界面里安装插件、无需联网下载。

> **与 Windows 完全隔离**：本目录位于工程顶层，而 `pack_release.py` 的
> `TOOL_COPY_TOP` 只包含 `一键启动.bat / python / passion / help / .versions / AGENTS.md / docs`，
> 因此本目录**不会进入 Windows 工具包 ZIP**，也不会进入任何插件包。
> Windows 原有的 `plugins/ffmpeg/ffmpeg.exe` 插件包、网盘分发渠道、
> `engine._find_ffmpeg()` 的 Windows 查找顺序均保持原样。
> 若误删本目录，Mac 首次启动会自动联网补齐（见 `passion/macos_ffmpeg_check.py`），
> Windows 功能不受任何影响。

## 1. 组件与版本

| 项 | 值 |
|---|---|
| Python 包 | `imageio-ffmpeg==0.8.2`（BSD-2-Clause，包装代码） |
| arm64 wheel | `imageio_ffmpeg-0.8.2-py3-none-macosx_12_0_arm64.whl` |
| arm64 SHA256 | `113f7c0b6ea4bbc67005ddb0d8b63ed27a35b01c13c79ea9c459442f627aa4f3` |
| arm64 内二进制 | `imageio_ffmpeg/binaries/ffmpeg-macos-aarch64-v9.0`（FFmpeg 9.0，Mach-O arm64） |
| arm64 二进制 SHA256 | `591260c945d0eef150e3bf82b0ef988bd36a9cecc18ff05d6679617159f0a95e` |
| x86_64 wheel | `imageio_ffmpeg-0.8.2-py3-none-macosx_10_13_x86_64.whl` |
| x86_64 SHA256 | `f9cbd6416cf0238f0e94167d91b3326b22d4588eeae1fd788c2e7cac9fc0c7c5` |
| x86_64 内二进制 | `imageio_ffmpeg/binaries/ffmpeg-macos-x86_64-v9.0.2`（FFmpeg 9.0.2，Mach-O x86_64） |
| x86_64 二进制 SHA256 | `a45b462cf91ed89148ae218c4577e30896485d7a6792c3673bcf5f823fa01b63` |

wheel 的 SHA256 取自 PyPI 官方 JSON（`https://pypi.org/pypi/imageio-ffmpeg/0.8.2/json`），
二进制 SHA256 取自上游 `imageio/imageio-ffmpeg` 仓库的 `tools/ffmpeg-sources.json`。
`passion/app/core/macos_ffmpeg.py` 内置了这些校验值，任何来源下载后都必须匹配才允许落盘。

## 2. 二进制来源与构建配置

上游 `tools/ffmpeg-sources.json` 记录的来源：

- **arm64**：`https://www.osxexperts.net/ffmpeg9arm.zip`（osxexperts.net），FFmpeg 9.0；
  configure 含 `--enable-gpl`，含 `--enable-libx264 / --enable-libx265 / --enable-libopus / --enable-libvpx / --enable-libaom` 等。
- **x86_64**：`https://evermeet.cx/ffmpeg/ffmpeg-9.0.2.zip`（evermeet.cx），FFmpeg 9.0.2，
  上游 GPG 签名已核验；同为 GPL 构建。

两者都**不含 `--enable-nonfree`**（FFmpeg 官方明确说明带 nonfree 的构建不可再分发），
含 `--enable-gpl`，因此属于 **GPLv3（或更高版本）** 授权的 FFmpeg 二进制。
`imageio-ffmpeg` 的 Python 包装代码为 **BSD-2-Clause**（wheel 内
`imageio_ffmpeg-0.8.2.dist-info/licenses/LICENSE`）。

本工具通过**独立子进程**调用该二进制（`subprocess` 传参、`-version` / 转码 / 合并），
不链接其库、不修改其源码、不与其构成单一派生作品；主程序与 FFmpeg 是
「 mere aggregation 」关系，各自许可独立。

## 3. GPL 源码获取与再分发义务

FFmpeg 是 FFmpeg 开发者的商标与作品，Copyright (c) 2000-2026 the FFmpeg developers。
GPL 构建随本工具分发时，须向接收者提供对应源码或书面要约。本文即提供该信息：

- FFmpeg 源码与版本库：<https://ffmpeg.org/download.html>、
  <https://git.ffmpeg.org/ffmpeg.git> / <https://github.com/FFmpeg/FFmpeg>；
  对应版本 tag：`n9.0`（arm64）、`n9.0.2`（x86_64）。
- 原始二进制构建包与构建说明：上节两个上游链接；构建来源清单见
  <https://github.com/imageio/imageio-ffmpeg/blob/master/tools/ffmpeg-sources.json>。
- GPLv3 全文：<https://www.gnu.org/licenses/gpl-3.0.html>。
- BSD-2-Clause 包装代码与许可全文：<https://github.com/imageio/imageio-ffmpeg>。

接收者可据此获取、编译并替换本目录中的同名二进制（脚本会如实提示 SHA256 变化，
但不会强行拒绝）。若发布者更换了构建来源，请同步更新
`passion/app/core/macos_ffmpeg.py` 中的 `WHEELS` 校验值、本文件与
`docs/10-macOS跨平台支持技术方案.md` 第 9 章。

## 4. 运行机制（供维护者）

1. `passion/requirements.txt` 用环境标记锁定
   `imageio-ffmpeg==0.8.2; sys_platform == "darwin"`；Windows 上 pip 直接跳过。
2. `一键启动_mac.command` 在依赖自检通过后调用 `passion/macos_ffmpeg_check.py`：
   读取 Mach-O cputype 判断架构、实跑 `ffmpeg -version` 验证可执行性。
3. 适配则直接使用；不适配/缺失则在终端明确告知并自动按
   「本地 wheel → 清华 → 阿里云 → 中科大 → PyPI 官方」顺序下载，
   SHA256 校验、解压、`chmod +x`、清除 `com.apple.quarantine`、
   落盘到 `~/Library/Application Support/GameSaveCloudDisk/ffmpeg/ffmpeg`。
4. `platform_compat.ffmpeg_candidates()` 把该托管路径放在 Mac 分支首位，
   `engine._find_ffmpeg()` 无需改动即可命中；`reset_ffmpeg_cache()` 语义不变。
5. 下载失败会打印逐来源原因与可操作建议，并让用户选择「重试 / 降级启动 / 退出」；
   降级启动只影响 HLS/DASH 合并与转码，备份、网盘、播放器、直链下载照常可用。

## 5. 更新 wheel 的注意事项

- 换版本必须同时换 arm64 与 x86_64 两份，且 `file` / `sha256` / `entry` /
  `exe_sha256` / `ffmpeg_version` 与 `WHEELS` 常量保持一致。
- 不要替换为带 `--enable-nonfree` 的构建（如 ffmpeg-static 的 b6.1.1 arm64）。
- 不要放入 `plugins/ffmpeg/`（那是 Windows 插件目录，会被 `.gitignore` 忽略
  且可能污染 Windows 插件包指纹），也不要放进 `passion/`（`pack_release.py`
  会递归拷进 Windows 工具包）。
