#!/bin/bash
# 创建 /Applications/DLVPlayer.app 启动器。
# 生成的 .app 只负责打开 Terminal 并运行本目录的「一键启动_mac.command」，
# 不复制运行时、不改变工具包目录结构；工具包升级后无需重新安装启动器。
set -u

cd "$(dirname "$0")" || exit 1
ROOT="$PWD"
PY=""

# 与「一键启动_mac.command」一致：Finder 干净环境里只找得到 3.9 系统 python3，
# create_launcher_app.py 仅需标准库，但仍优先挑 3.10+，再退回任意 python3。
for candidate in "$ROOT/python/bin/python3" "$ROOT/.venv/bin/python" "$ROOT/.venv/bin/python3"; do
  if [ -x "$candidate" ]; then PY="$candidate"; break; fi
done
if [ -z "$PY" ]; then
  for n in python3.13 python3.12 python3.11 python3.10 python3 python; do
    hit="$(command -v "$n" 2>/dev/null || true)"
    if [ -n "$hit" ] && [ -x "$hit" ]; then PY="$hit"; break; fi
  done
fi
if [ -z "$PY" ]; then
  for p in /opt/homebrew/bin/python3 /usr/local/bin/python3 \
           "$HOME/.local/bin"/python3.1[0-9] \
           "$HOME/.workbuddy/binaries/python/versions"/*/bin/python3; do
    if [ -x "$p" ]; then PY="$p"; break; fi
  done
fi
if [ -z "$PY" ]; then
  echo "[错误] 未找到任何可用的 Python 3，无法创建应用程序启动器。"
  read -r -p "按回车键关闭..." _ || true
  exit 1
fi

"$PY" "$ROOT/passion/create_launcher_app.py" "$@"
RC=$?
if [ -t 0 ]; then
  echo ""
  read -r -p "按回车键关闭..." _ || true
fi
exit "$RC"
