#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
./scripts/job_lock.sh test-ci-release release >/dev/null 2>&1 || true
./scripts/job_lock.sh test-ci acquire owner1 | grep -q ACQUIRED
./scripts/job_lock.sh test-ci acquire owner2 >/tmp/lock2.out 2>&1 && exit 1 || grep -q LOCKED /tmp/lock2.out
./scripts/job_lock.sh test-ci release | grep -q RELEASED
./scripts/job_lock.sh test-ci status | grep -q FREE
echo "PASS job lock"
