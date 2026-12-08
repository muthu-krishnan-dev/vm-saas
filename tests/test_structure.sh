#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
fail(){ echo "FAIL: $*"; exit 1; }
pass(){ echo "PASS: $*"; }
[ -f ansible.cfg ] || fail "missing ansible.cfg"
[ -f inventory/hosts.yml ] || fail "missing inventory"
[ -f playbooks/site.yml ] || fail "missing site playbook"
for d in docs policies roles scripts tests; do [ -d "$d" ] || fail "missing $d"; done
# secrets must not be tracked
git ls-files --error-unmatch secrets/vault-pass >/dev/null 2>&1 && fail "vault-pass tracked" || pass "vault-pass not tracked"
git ls-files --error-unmatch secrets/ssh/automation_ed25519 >/dev/null 2>&1 && fail "private key tracked" || pass "private key not tracked"
# required docs
for f in docs/architecture.md docs/controller-resilience.md; do [ -f "$f" ] || fail "missing $f"; done
pass "structure ok"
