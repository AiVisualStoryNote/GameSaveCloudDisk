# -*- coding: utf-8 -*-
"""macOS 首次启动的 FFmpeg 环境检查（由 一键启动_mac.command 调用）。

职责（仅 macOS，Windows 完全不执行）：
    1. 检查预先配置的 FFmpeg 是否与本机的芯片架构 / 系统环境匹配；
    2. 不匹配或缺失时，在终端明确告知，并自动下载匹配架构的版本；
    3. 下载中断 / 失败时给出具体原因与可执行的处置建议，让用户选择重试、
       降级启动或退出。

退出码：0 = FFmpeg 就绪或用户选择降级启动；3 = 用户选择退出。
本脚本只依赖标准库，且在任何第三方依赖安装完成之前也不会崩溃。
"""
from __future__ import annotations

import sys
from pathlib import Path

# 以脚本方式运行时 sys.path[0] 为 passion/，可直接导入 app.core 包
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.core import macos_ffmpeg  # noqa: E402

_MAX_ATTEMPTS = 3
_EXIT_CHOICE = 3


def _emit(msg: str = "") -> None:
    print(msg, flush=True)


def _print_failure(result: dict) -> None:
    _emit("")
    _emit("----------------------------------------------")
    _emit("[错误] 未能自动准备好 FFmpeg，下载/校验没有完成。")
    _emit("  原因：%s" % (result.get("error") or "未知错误"))
    _emit("  影响：备份、网盘管理、播放器与普通直链下载完全不受影响；")
    _emit("        HLS / m3u8 分片合并、B 站等 DASH 音视频合并、编码不兼容时的")
    _emit("        播放兜底转码暂不可用，直到 FFmpeg 准备完成。")
    _emit("  建议：")
    for h in result.get("hints") or []:
        _emit("    - " + h)
    _emit("----------------------------------------------")


def _choose() -> str:
    if not sys.stdin.isatty():
        return "1"  # 无终端交互（被启动器调用）时默认自动重试，不阻塞
    try:
        _emit("请选择：")
        _emit("  [1] 重试下载（默认，直接回车即可）")
        _emit("  [2] 暂时跳过，仍要启动服务（合并/转码功能暂不可用）")
        _emit("  [3] 退出，稍后重新双击「一键启动_mac.command」")
        return (input("请输入 1 / 2 / 3：") or "1").strip()
    except (EOFError, KeyboardInterrupt):
        return "1"


def main() -> int:
    if sys.platform != "darwin":
        return 0
    _emit("==============================================")
    _emit("  FFmpeg 组件环境检查（macOS 专用）")
    _emit("  本工具的 FFmpeg 以随分发插件包提供并自动装配，无需您自行安装")
    _emit("==============================================")
    try:
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            result = macos_ffmpeg.prepare(_emit)
            if result.get("ok"):
                _emit("[完成] FFmpeg 已就绪，可以正常使用下载/播放全部功能。")
                return 0
            _print_failure(result)
            if attempt >= _MAX_ATTEMPTS:
                _emit("[提示] 已连续尝试 %d 次仍未成功。" % _MAX_ATTEMPTS)
                if sys.stdin.isatty():
                    choice = _choose()
                    if choice == "3":
                        return _EXIT_CHOICE
                    if choice == "2":
                        break
                else:
                    break
                continue
            choice = _choose()
            if choice == "3":
                _emit("[提示] 已退出。处理好后重新双击「一键启动_mac.command」即可。")
                return _EXIT_CHOICE
            if choice == "2":
                break
            _emit("[提示] 第 %d 次重试..." % (attempt + 1))
        _emit("[警告] 将以「无 FFmpeg」模式启动：其他功能正常，合并/转码暂不可用。")
        _emit("[警告] 修复后重新双击「一键启动_mac.command」会自动再次检查。")
        return 0
    except KeyboardInterrupt:
        _emit("")
        _emit("[中断] 检查被手动终止（Ctrl+C 或关闭了终端窗口）。")
        _emit("[建议] 重新双击「一键启动_mac.command」即可继续自动检查与下载。")
        return _EXIT_CHOICE
    except Exception as e:  # 检查器自身绝不能让启动链路崩掉
        _emit("[警告] FFmpeg 检查器异常：%r" % e)
        _emit("[建议] 其他功能不受影响；请把这条信息发给维护者。")
        return 0


if __name__ == "__main__":
    sys.exit(main())
