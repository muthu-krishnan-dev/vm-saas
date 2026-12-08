#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
ansible-playbook --syntax-check playbooks/ping.yml >/dev/null
ansible-playbook --syntax-check playbooks/inspect.yml >/dev/null
ansible-playbook --syntax-check playbooks/diagnostics.yml >/dev/null
ansible-playbook --syntax-check playbooks/site.yml >/dev/null
echo "PASS syntax"
