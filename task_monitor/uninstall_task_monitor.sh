#!/usr/bin/env bash
set -euo pipefail

TARGET_DIR="${HOME}/mcp-gui-workspace/antigravity-task-monitor"
DST_PY="${TARGET_DIR}/task_monitor.py"
OS_UNAME="$(uname -s)"

if [[ -f "${DST_PY}" ]] && command -v python3 >/dev/null 2>&1; then
  python3 "${DST_PY}" --quit >/dev/null 2>&1 || true
  sleep 0.3
fi

if [[ "${OS_UNAME}" == "Darwin" ]]; then
  PLIST_FILE="${HOME}/Library/LaunchAgents/com.antigravity.task-monitor.plist"
  if [[ -f "${PLIST_FILE}" ]]; then
    launchctl unload "${PLIST_FILE}" >/dev/null 2>&1 || true
    rm -f "${PLIST_FILE}"
  fi
else
  rm -f "${HOME}/.config/autostart/antigravity-task-monitor.desktop"
fi

rm -rf "${TARGET_DIR}"
echo "Antigravity 置顶任务监控浮窗已卸载清理完毕。"
