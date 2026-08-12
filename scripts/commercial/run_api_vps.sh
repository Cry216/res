#!/usr/bin/env bash
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PYTHON_BIN="${PYTHON_BIN:-${PROJECT_ROOT}/.venv/bin/python}"
API_HOST="127.0.0.1"
API_PORT="${API_PORT:-8000}"
DISPLAY="${DISPLAY:-:99}"

runtime_user_category="other"
if [[ "$(id -un)" == "bot1688" ]]; then
  runtime_user_category="bot1688"
fi

display_configured="no"
display_category="missing"
x_socket_present="no"
x_display_reachable="no"
final_safe_reason="none"

if [[ -n "${DISPLAY}" ]]; then
  display_configured="yes"
  display_category="configured_other"
  if [[ "${DISPLAY}" == ":99" ]]; then
    display_category="xvfb_99"
  fi

  if [[ "${DISPLAY}" =~ ^:([0-9]+)(\.[0-9]+)?$ ]]; then
    display_number="${BASH_REMATCH[1]}"
    if [[ -S "/tmp/.X11-unix/X${display_number}" ]]; then
      x_socket_present="yes"
    fi
  fi

  if command -v xdpyinfo >/dev/null 2>&1 \
    && xdpyinfo -display "${DISPLAY}" >/dev/null 2>&1; then
    x_display_reachable="yes"
  fi
fi

if [[ "${runtime_user_category}" != "bot1688" ]]; then
  final_safe_reason="auth_api_runtime_user_invalid"
elif [[ "${display_configured}" != "yes" || "${x_display_reachable}" != "yes" ]]; then
  final_safe_reason="auth_browser_display_unavailable"
elif [[ ! -x "${PYTHON_BIN}" ]]; then
  final_safe_reason="auth_api_python_unavailable"
fi

echo \
  "auth_api_display_preflight" \
  "runtime_user_category=${runtime_user_category}" \
  "display_configured=${display_configured}" \
  "display_category=${display_category}" \
  "api_bind_category=loopback_ipv4" \
  "x_display_reachable=${x_display_reachable}" \
  "x_socket_present=${x_socket_present}" \
  "final_safe_reason=${final_safe_reason}"

if [[ "${final_safe_reason}" != "none" ]]; then
  exit 78
fi

cd "${PROJECT_ROOT}"
export DISPLAY
export PYTHONPATH="${PROJECT_ROOT}:${PROJECT_ROOT}/src${PYTHONPATH:+:${PYTHONPATH}}"

exec "${PYTHON_BIN}" -B -m uvicorn app.api.main:app \
  --host "${API_HOST}" \
  --port "${API_PORT}" \
  --proxy-headers \
  --forwarded-allow-ips "127.0.0.1" \
  --workers 1
