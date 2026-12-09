#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
for pb in playbooks/ping.yml playbooks/inspect.yml playbooks/diagnostics.yml playbooks/bootstrap.yml playbooks/docker.yml playbooks/security.yml playbooks/site.yml playbooks/preflight.yml playbooks/runner_bootstrap.yml; do
  ansible-playbook --syntax-check "$pb" >/dev/null
done
echo "PASS syntax"
