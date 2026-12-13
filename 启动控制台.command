#!/bin/bash
# ============================================================
#  飞友 MCP · 批量注册控制台  ——  双击本文件即可启动
#  首次运行会自动建虚拟环境、装依赖；之后再双击是秒开。
# ============================================================
cd "$(dirname "$0")" || exit 1

BASE_PORT=8777
PY="./.venv/bin/python"

clear
echo "╔══════════════════════════════════════════════╗"
echo "║   飞友 MCP · 批量注册控制台                  ║"
echo "╚══════════════════════════════════════════════╝"
echo ""

# ---------- 1. 虚拟环境 ----------
if [ ! -x "$PY" ]; then
  echo "[1/3] 首次运行，创建 Python 环境…"
  if ! command -v python3 >/dev/null 2>&1; then
    echo "  ✗ 找不到 python3，请先安装 Python 3"
    echo ""; read -n 1 -s -r -p "按任意键关闭…"; exit 1
  fi
  python3 -m venv .venv || { echo "  ✗ 创建失败"; read -n 1 -s -r -p "按任意键关闭…"; exit 1; }
  "$PY" -m pip -q install --upgrade pip
  echo "  ✓ 环境就绪"
else
  echo "[1/3] Python 环境已存在"
fi

# ---------- 2. 依赖 ----------
if ! "$PY" -c "import yaml, httpx" >/dev/null 2>&1; then
  echo "[2/3] 安装依赖（首次约 30 秒）…"
  "$PY" -m pip -q install -r requirements.txt
  echo "  ✓ 依赖完成"
else
  echo "[2/3] 依赖已就绪"
fi

# ---------- 3. 找空闲端口 ----------
PORT=$BASE_PORT
if command -v nc >/dev/null 2>&1; then
  while nc -z 127.0.0.1 $PORT >/dev/null 2>&1; do
    PORT=$((PORT + 1))
  done
fi

echo "[3/3] 启动服务 → http://127.0.0.1:$PORT"
echo ""
echo "  ▸ 浏览器会自动打开，没打开就手动访问上面的地址"
echo "  ▸ 用完按 Ctrl+C 停止（关掉这个窗口也行）"
echo "──────────────────────────────────────────────"
echo ""

# 等服务起来再开浏览器
if [ -z "$NO_OPEN" ]; then
  ( sleep 1.5; open "http://127.0.0.1:$PORT" >/dev/null 2>&1 ) &
fi

"$PY" webapp.py "$PORT"

echo ""
echo "服务已停止。"
read -n 1 -s -r -p "按任意键关闭窗口…"
