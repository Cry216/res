#!/usr/bin/env bash
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PYTHON_BIN="${PYTHON_BIN:-${PROJECT_ROOT}/.venv/bin/python}"
RUNTIME_DIR="${TECHNO1688_RUNTIME_DIR:-/tmp/techno1688-${UID}}"
DISPLAY="${DISPLAY:-:99}"
XVFB_LOG="${XVFB_LOG_PATH:-${RUNTIME_DIR}/xvfb-${UID}.log}"

mkdir -p "${RUNTIME_DIR}"
chmod 700 "${RUNTIME_DIR}"
if [[ ! -w "${RUNTIME_DIR}" ]]; then
  echo "runtime directory is not writable: ${RUNTIME_DIR}" >&2
  exit 1
fi
touch "${XVFB_LOG}"
chmod 600 "${XVFB_LOG}"

xvfb_pid=""
bot_pid=""
cleanup() {
  if [[ -n "${bot_pid}" ]]; then
    kill "${bot_pid}" 2>/dev/null || true
  fi
  if [[ -n "${xvfb_pid}" ]]; then
    kill "${xvfb_pid}" 2>/dev/null || true
  fi
}
trap cleanup EXIT INT TERM

export DISPLAY
display_reachable() {
  local display_number="${DISPLAY#:}"
  display_number="${display_number%%.*}"
  if [[ "${display_number}" =~ ^[0-9]+$ ]] && [[ -S "/tmp/.X11-unix/X${display_number}" ]]; then
    return 0
  fi
  if command -v xdpyinfo >/dev/null 2>&1; then
    xdpyinfo -display "${DISPLAY}" >/dev/null 2>&1
    return $?
  fi
  return 1
}

if ! display_reachable; then
  Xvfb "${DISPLAY}" -screen 0 1920x1080x24 -nolisten tcp >>"${XVFB_LOG}" 2>&1 &
  xvfb_pid="$!"
  for _ in $(seq 1 50); do
    if display_reachable; then
      break
    fi
    sleep 0.1
  done
  if ! display_reachable; then
    echo "Xvfb did not become reachable; see ${XVFB_LOG}" >&2
    exit 1
  fi
fi

cd "${PROJECT_ROOT}"
export PYTHONPATH="${PROJECT_ROOT}:${PROJECT_ROOT}/src${PYTHONPATH:+:${PYTHONPATH}}"
"${PYTHON_BIN}" "${PROJECT_ROOT}/run_bot.py" &
bot_pid="$!"
wait "${bot_pid}"
