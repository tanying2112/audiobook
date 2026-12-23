#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
PYTHON="${PYTHON:-${ROOT_DIR}/.venv/bin/python}"
cd "${ROOT_DIR}"

if [[ ! -x "${PYTHON}" ]]; then
  printf 'Python interpreter not found or not executable: %s\n' "${PYTHON}" >&2
  exit 1
fi

run_test() {
  local test_path="$1"
  printf '\n=== Running %s ===\n' "${test_path}"
  "${PYTHON}" -m pytest "${test_path}" -v --tb=short
}

run_test tests/unit/test_auto_run.py
run_test tests/unit/test_templates_business.py
run_test tests/integration/test_real_audio_processing.py
