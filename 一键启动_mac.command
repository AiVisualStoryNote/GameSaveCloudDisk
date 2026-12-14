#!/bin/bash
# macOS 一键启动（与 Windows 一键启动.bat 等价）
# 直接双击本文件即可；若系统提示「来自身份不明的开发者」，在终端执行：
#   chmod +x 一键启动_mac.command
# 再次双击即可（未经签名的脚本在 macOS 上需要可执行权限）。
set -u

cd "$(dirname "$0")" || exit 1
ROOT="$PWD"
PY=""

# 运行时探测顺序：工程内便携运行时 → 已有 .venv → 系统 python3 + 自动 bootstrap
for candidate in "$ROOT/python/bin/python3" "$ROOT/.venv/bin/python" "$ROOT/.venv/bin/python3"; do
  if [ -x "$candidate" ]; then PY="$candidate"; break; fi
done

if [ -z "$PY" ]; then
  if ! command -v python3 >/dev/null 2>&1; then
    echo "[错误] 未找到 python3，请先安装 Python 3.10+（推荐 3.13，或使用 python-build-standalone 放到 python/ 目录）。"
    read -r -p "按回车键关闭..." _ || true
    exit 1
  fi
  # 依赖清单中的 curl_cffi / fastapi 等要求 Python 3.10+；系统自带 3.9 会 pip 解析失败。
  if ! python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; then
    echo "[错误] 系统 python3 版本低于 3.10，无法安装本项目依赖。"
    echo "        请安装 Python 3.10+（推荐 3.13），或在 python/ 目录放入 python-build-standalone 运行时。"
    read -r -p "按回车键关闭..." _ || true
    exit 1
  fi
  echo "首次运行：正在创建 .venv 并依 passion/requirements.txt 安装依赖（仅首次，需要联网）..."
  python3 "$ROOT/passion/bootstrap_macos.py" || {
    echo "[错误] 依赖安装失败，请检查网络后重试。"
    read -r -p "按回车键关闭..." _ || true
    exit 1
  }
  PY="$ROOT/.venv/bin/python"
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

# 精确探测端口：0=本应用已在运行，2=被其他程序占用，3=空闲
"$PY" "$ROOT/passion/open_page.py" --probe
PROBE=$?
if [ "$PROBE" -eq 2 ]; then
  echo "[错误] 端口 8765 已被其他程序占用，无法启动本应用。"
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
