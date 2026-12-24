#!/bin/bash
# 双击本文件即可启动本地服务，并直接打开「车机 Tailscale 入口」标签页
cd "$(dirname "$0")" || exit 1

PY="$(command -v python3 || true)"
if [ -z "$PY" ]; then
  echo "未找到 python3，请先安装 Python 3.9 或更高版本。"
  read -r -p "按回车键退出…" _
  exit 1
fi

exec "$PY" app.py --view car "$@"
