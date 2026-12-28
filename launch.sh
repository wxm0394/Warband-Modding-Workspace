#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# 1. 若已有本地 .venv 且包含 PyQt5，直接拉起
if [[ -x ".venv/bin/python" ]] && ".venv/bin/python" -c "import PyQt5" >/dev/null 2>&1; then
    exec ".venv/bin/python" workspace.py "$@"
fi

# 2. 若系统 python3 已安装 PyQt5，直接零配置拉起（无需 PyOpenGL，内置纯 PyQt5 3D 软渲染）
if command -v python3 >/dev/null 2>&1 && python3 -c "import PyQt5" >/dev/null 2>&1; then
    exec python3 workspace.py "$@"
fi

# 3. 否则自动初始化本地 .venv 并安装依赖后拉起
echo "[Warband Modding Workspace] 首次运行：正在创建本地虚拟环境 .venv 并安装依赖..."
python3 -m venv .venv
".venv/bin/python" -m pip install --upgrade pip
".venv/bin/python" -m pip install -r requirements.txt
exec ".venv/bin/python" workspace.py "$@"
