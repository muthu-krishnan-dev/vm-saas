# Operations Runbook

## Read-only checks
```bash
ansible -i inventory/hosts.yml compute_nodes -m ping -o
ansible-playbook -i inventory/hosts.yml playbooks/diagnostics.yml
./tests/test_structure.sh && python3 tests/test_inventory.py && ./tests/test_syntax.sh
python3 scripts/select_runner.py
```

## Safe preflight before changes
1. Confirm git commit and backup.
2. Acquire job lock: `./scripts/job_lock.sh <job-id> acquire <owner>`
3. Run syntax/tests.
4. Run playbook with `--check --diff --limit <canary>`.
5. Apply one node at a time (`serial: 1`).
6. Release lock.

## Wake/connectivity (InstaBox)
- Prefer `make wake && make refresh-certs && make ping` when API keys configured.
- Static gateway SSH works without API wake for reachable endpoints.
- Do not aggressive-loop SSH to paused nodes.

## Mark node maintenance
Edit `inventory/host_vars/<node>.yml`: `node.maintenance: true`, `node.workload_eligible: false`; commit.

## Controller unavailable
Use laptop/replacement runner with repo+secrets; see `docs/disaster-recovery.md`.

## Add node
See `docs/compute-pool.md`.
