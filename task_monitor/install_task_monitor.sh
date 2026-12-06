#!/usr/bin/env bash
set -euo pipefail

export PATH="/opt/homebrew/bin:/usr/local/bin:${HOME}/.local/bin:${PATH:-/usr/bin:/bin}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_DIR="${HOME}/mcp-gui-workspace/antigravity-task-monitor"
SRC_PY="${SCRIPT_DIR}/task_monitor.py"
DST_PY="${TARGET_DIR}/task_monitor.py"
OS_UNAME="$(uname -s)"

PY_BIN="$(command -v python3 || true)"
if [[ -z "${PY_BIN}" ]]; then
  echo "[!] python3 未找到，请先安装 Python 3.10+。" >&2
  exit 1
fi

mkdir -p "${TARGET_DIR}"

# Stop any older running Task Monitor cleanly
if [[ -f "${DST_PY}" ]]; then
  "${PY_BIN}" "${DST_PY}" --quit >/dev/null 2>&1 || true
  sleep 0.3
fi

if [[ ! "${SRC_PY}" -ef "${DST_PY}" ]]; then
  cp -f "${SRC_PY}" "${DST_PY}"
fi
chmod +x "${DST_PY}"

if [[ "${OS_UNAME}" == "Darwin" ]]; then
  PLIST_DIR="${HOME}/Library/LaunchAgents"
  PLIST_FILE="${PLIST_DIR}/com.antigravity.task-monitor.plist"
  mkdir -p "${PLIST_DIR}"
  cat > "${PLIST_FILE}" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.antigravity.task-monitor</string>
  <key>ProgramArguments</key>
  <array>
    <string>${PY_BIN}</string>
    <string>${DST_PY}</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <false/>
  <key>StandardOutPath</key>
  <string>/tmp/antigravity-task-monitor.out.log</string>
  <key>StandardErrorPath</key>
  <string>/tmp/antigravity-task-monitor.err.log</string>
</dict>
</plist>
EOF
  launchctl unload "${PLIST_FILE}" >/dev/null 2>&1 || true
  launchctl load "${PLIST_FILE}" >/dev/null 2>&1 || true
  echo "Antigravity 置顶任务监控浮窗 (macOS) 已安装并启动！"
  echo " - 程序路径    : ${DST_PY}"
  echo " - LaunchAgent : ${PLIST_FILE}"
elif [[ -n "${DISPLAY:-}" || -n "${WAYLAND_DISPLAY:-}" ]]; then
  if ! "${PY_BIN}" -c "import tkinter" >/dev/null 2>&1; then
    echo "[提示] 未检测到 tkinter，请安装 python3-tk 后使用浮窗（终端可用 --once / --watch）。"
  fi
  AUTOSTART_DIR="${HOME}/.config/autostart"
  DESKTOP_FILE="${AUTOSTART_DIR}/antigravity-task-monitor.desktop"
  mkdir -p "${AUTOSTART_DIR}"
  cat > "${DESKTOP_FILE}" <<EOF
[Desktop Entry]
Type=Application
Name=Antigravity Task Monitor
Comment=Always-on-top floating status HUD for Antigravity tasks
Exec=${PY_BIN} ${DST_PY}
Terminal=false
X-GNOME-Autostart-enabled=true
EOF
  if "${PY_BIN}" -c "import tkinter" >/dev/null 2>&1; then
    nohup "${PY_BIN}" "${DST_PY}" >/dev/null 2>&1 &
  fi
  echo "Antigravity 置顶任务监控浮窗 (Linux 桌面) 已安装！"
  echo " - 程序路径  : ${DST_PY}"
  echo " - 自启配置  : ${DESKTOP_FILE}"
else
  echo "Antigravity 任务监控 CLI (Headless SSH) 已安装！"
  echo " - 程序路径  : ${DST_PY}"
  echo " - 实时查看  : python3 \"${DST_PY}\" --watch  （或 --once --json）"
fi
