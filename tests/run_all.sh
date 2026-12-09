#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
./tests/test_structure.sh
python3 tests/test_inventory.py
./tests/test_syntax.sh
./tests/test_runner_selection.sh
./scripts/job_lock.sh ci-test status >/dev/null
echo "PASS all tests"
