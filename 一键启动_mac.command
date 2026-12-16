#!/bin/bash
# macOS 一键启动（与 Windows 一键启动.bat 等价）
# 直接双击本文件即可；若系统提示「来自身份不明的开发者」，在终端执行：
#   chmod +x 一键启动_mac.command
# 再次双击即可（未经签名的脚本在 macOS 上需要可执行权限）。
set -u

cd "$(dirname "$0")" || exit 1
ROOT="$PWD"
PY=""

# --- Python 运行时发现 -------------------------------------------------------
# Finder 里双击 .app / .command 打开的是「干净登录 shell」，PATH 通常只有
# /usr/bin/python3（macOS 自带的 3.9），看不到 Homebrew / uv / python.org /
# pyenv / 托管运行时里装的 3.10+。因此不能只信 `command -v python3`，必须主动
# 搜索版本化命令与常见安装位置，并优先挑「已装好核心依赖」的解释器（免联网）。
_py_ge310() {
  "$1" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3,10) else 1)' >/dev/null 2>&1
}
_py_ready() {
  "$1" -c 'import fastapi, uvicorn, requests, cryptography, pydantic' >/dev/null 2>&1
}
CANDIDATES=()
_add_py() {
  local p="$1" c
  [ -n "$p" ] && [ -x "$p" ] || return 0
  for c in ${CANDIDATES[@]+"${CANDIDATES[@]}"}; do [ "$c" = "$p" ] && return 0; done
  CANDIDATES+=("$p")
}

# 1) 随包便携运行时（发布包自带，离线可用，最高优先级）
_add_py "$ROOT/python/bin/python3"
# 2) 已引导过的工程内虚拟环境
_add_py "$ROOT/.venv/bin/python"
_add_py "$ROOT/.venv/bin/python3"
# 3) PATH 中的版本化命令（用户手动开终端时常见）
for _n in python3.13 python3.12 python3.11 python3.10 python3 python; do
  _p="$(command -v "$_n" 2>/dev/null || true)"
  [ -n "$_p" ] && _add_py "$_p"
done
# 4) 常见安装位置（Finder 干净 PATH 看不到，需显式展开 glob）
for _p in \
  "$HOME/.local/bin"/python3.1[0-9] \
  /opt/homebrew/bin/python3.1[0-9] /opt/homebrew/bin/python3 \
  /usr/local/bin/python3.1[0-9] /usr/local/bin/python3 \
  /Library/Frameworks/Python.framework/Versions/3.*/bin/python3 \
  "$HOME/.pyenv/versions"/3.*/bin/python3 \
  "$HOME/.workbuddy/binaries/python/versions"/*/bin/python3 \
  "$HOME/.workbuddy/binaries/python/envs"/*/bin/python \
  ; do
  _add_py "$_p"
done

READY_PY=""
BOOT_PY=""
for _p in ${CANDIDATES[@]+"${CANDIDATES[@]}"}; do
  _py_ge310 "$_p" || continue
  if _py_ready "$_p"; then READY_PY="$_p"; break; fi
  [ -n "$BOOT_PY" ] || BOOT_PY="$_p"
done

if [ -n "$READY_PY" ]; then
  PY="$READY_PY"
elif [ -n "$BOOT_PY" ]; then
  echo "首次运行：正在用 $BOOT_PY 创建 .venv 并安装依赖（仅首次，需要联网）..."
  if ! "$BOOT_PY" "$ROOT/passion/bootstrap_macos.py"; then
    echo "[错误] 依赖安装失败，请检查网络后重试。"
    read -r -p "按回车键关闭..." _ || true
    exit 1
  fi
  PY="$ROOT/.venv/bin/python"
else
  _sysver="未安装"
  if command -v python3 >/dev/null 2>&1; then _sysver="$(python3 -V 2>&1)"; fi
  echo "[错误] 未找到 Python 3.10+ 运行时，无法启动服务（系统 python3：$_sysver）。"
  echo "        请任选一种方式："
  echo "          1) 安装 Python 3.13：https://www.python.org/downloads/macos/"
  echo "          2) 重新下载完整 Mac 工具包（自带 python/ 便携运行时，开箱即用）"
  echo "          3) 把 python-build-standalone 解压到本目录的 python/ 文件夹"
  read -r -p "按回车键关闭..." _ || true
  exit 1
fi

echo "=============================================="
echo "  DLVPlayer (macOS)"
echo "  地址：http://127.0.0.1:8765/"
echo "  关闭本终端窗口即停止服务与定时备份"
echo "  运行时：$PY"
echo "=============================================="

# 运行前自检（Mac 分支只探测依赖，绝不用 Windows 基线回滚）
"$PY" "$ROOT/passion/runtime_guard.py"
GUARD=$?
# 首次 bootstrap 可能因网络中断只装了一半；.venv 已存在时自动补装一次再复检，
# 避免“提示继续运行同一个脚本”的死循环。
if [ "$GUARD" -ne 0 ] && [ -x "$ROOT/.venv/bin/python" ] && case "$PY" in "$ROOT/.venv/"*) true ;; *) false ;; esac; then
  echo "[提示] 依赖不完整，尝试重新执行引导安装..."
  "$PY" "$ROOT/passion/bootstrap_macos.py" && "$PY" "$ROOT/passion/runtime_guard.py"
  GUARD=$?
fi
if [ "$GUARD" -ne 0 ]; then
  echo "[错误] 运行环境自检未通过，请按上方 HINT 处理后重试。"
  read -r -p "按回车键关闭..." _ || true
  exit 1
fi

# macOS 专用：首次启动检查随分发提供的 Mac FFmpeg 插件包是否适配本机架构，
# 适配则自动装配（无需用户手动安装）；不适配/缺失则明确告知并自动下载匹配版本。
# Windows 的 ffmpeg.exe 插件渠道与本检查完全隔离，不受影响。
"$PY" "$ROOT/passion/macos_ffmpeg_check.py"
FFCHECK=$?
if [ "$FFCHECK" -eq 3 ]; then
  read -r -p "按回车键关闭..." _ || true
  exit 0
fi

# 精确探测端口：0=本应用已在运行，2=被其他程序占用，3=空闲，6=旧版本残留（已尝试清理）
"$PY" "$ROOT/passion/open_page.py" --probe
PROBE=$?
if [ "$PROBE" -eq 2 ]; then
  echo "[错误] 端口 8765 已被其他程序占用，无法启动本应用。"
  read -r -p "按回车键关闭..." _ || true
  exit 1
fi
if [ "$PROBE" -eq 6 ]; then
  echo "[错误] 端口 8765 上的旧版本服务无法自动结束，请手动关闭后重试。"
  echo "        如需保留多份副本，可设 GSCD_DISABLE_STALE_CLEANUP=1 后重试。"
  read -r -p "按回车键关闭..." _ || true
  exit 1
fi
if [ "$PROBE" -eq 0 ]; then
  echo "[提示] 服务已在运行中，正在打开/聚焦页面..."
  # 与 Windows 一键启动.bat 对齐：已在运行时也打印本机 / 局域网访问地址
  "$PY" "$ROOT/passion/netinfo.py" --port 8765
  "$PY" "$ROOT/passion/open_page.py"
  exit 0
fi

echo "正在启动服务..."
"$PY" "$ROOT/passion/run.py"
echo ""
echo "[提示] 服务已退出。"
read -r -p "按回车键关闭..." _ || true
exit 0
