#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
out=$(python3 scripts/select_runner.py)
echo "$out" | grep -q '"count": 6'
echo "$out" | grep -q 'worker_mgmt'
echo "PASS runner selection"
