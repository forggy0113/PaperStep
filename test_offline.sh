#!/usr/bin/env bash
# Git Bash on Windows. Run from the project root without ambient credentials.
set -euo pipefail
tmp=${TEMP:-${TMP:?Set TEMP or TMP to a writable directory}}
cmd=(-m unittest -v "$@")
if [[ ${1:-} == ui ]]; then cmd=(-m tests.ui_smoke); fi
env -i SystemRoot="$SYSTEMROOT" TEMP="$tmp" TMP="$tmp" USERPROFILE="$USERPROFILE" PYTHONUTF8=1 \
  UV_PROJECT_ENVIRONMENT="${UV_PROJECT_ENVIRONMENT:-.venv}" UV_NO_ENV_FILE=1 UV_PYTHON_DOWNLOADS=never \
  "$(command -v uv)" run --offline --no-sync --no-env-file python -u -B "${cmd[@]}" 2>&1 | tr -d '\r' || {
    status=$?
    printf 'Offline %s failed (exit %d)\n' "${1:-unittest}" "$status" >&2
    exit "$status"
  }
