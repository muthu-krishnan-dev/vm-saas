#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
ansible-inventory -i inventory/hosts.yml --graph >/tmp/inv_graph.txt
grep -q 'compute_nodes' /tmp/inv_graph.txt
grep -q 'ansible_runners' /tmp/inv_graph.txt
grep -q 'worker_mgmt' /tmp/inv_graph.txt
grep -q 'vm_lin' /tmp/inv_graph.txt
echo "PASS inventory graph"
