#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
PYTHON="${PYTHON:-${ROOT_DIR}/.venv/bin/python}"
cd "${ROOT_DIR}"

if [[ ! -x "${PYTHON}" ]]; then
  printf 'Python interpreter not found or not executable: %s\n' "${PYTHON}" >&2
  exit 1
fi

exec "${PYTHON}" -m pytest \
  tests/unit/test_templates_business.py \
  tests/unit/test_auto_run.py \
  tests/integration/test_real_audio_processing.py \
  -v --tb=short "$@"
