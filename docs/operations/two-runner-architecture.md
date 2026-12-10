# Two-Runner Ansible Architecture (Manual Failover)

## Status
Validated design/operations state: **two independent runners, manual failover, distributed execution lease available**.
This is **not** automatic failover (no health election, no background heartbeat, no auto-promotion).

## Runners

| Role | Host | Repo path | Branch/commit (validated) | Ansible | Python | age |
|---|---|---|---|---|---:|---:|---:|
| Primary (A) | `worker_mgmt` (local workspace) | `/data/home/infra-management` | `development` @ current validated commit | 2.19.11 | 3.13.5 | 1.2.1 |
| Standby (B) | `vm_lin` (gateway SSH) | `/opt/infra-management` (durable) | `development` @ current validated commit | 2.19.11 | 3.13.5 | 1.2.1 |

## What is identical
- Same Git repo, branch, and validated commit.
- Same Ansible playbooks/roles plus registry-generated inventory (`inventory/generated/hosts.yml`) after `make inventory-sync`.
- Same repo-relative `ansible.cfg` (portable).
- Both have required SSH/Vault secrets restored with correct permissions (0600 key/vault-pass).
- Both passed read-only validation against all 6 hosts; static inventory remains an explicit disaster-recovery snapshot.
- Both can use the distributed lease DB with the least-privilege `infra_lease_runtime` credential.
- Both have Phase C registry features: lifecycle state machine, desired vs observed state, scheduling engine, policy automation.
- Phase D monitoring runs **only on the active controller** (`monitor run --active-controller`, Runner A). Runner B refuses via `INFRA_MONITOR_ROLE=standby` and must not poll; see `docs/monitoring.md`.

## What differs
- A is the current primary; B is the manually activated standby.
- Recovery artifacts: A has the primary and offline-recovery Age identities, `secrets/age/recipients.txt`, runtime/owner/lease Neon env files, and the encrypted export. B has only the primary Age identity and the least-privilege runtime/lease env files; the offline-recovery identity is intentionally not on B. An encrypted off-host copy is stored in private repo `muthu-krishnan-dev/vm-saas-recovery`.
- Inventory: default is registry-generated (`inventory/generated/hosts.yml`), so each runner needs `secrets/neon-registry.env` and a `make inventory-sync` after clone/refresh. Static `inventory/hosts.yml` is an explicit read-only disaster-recovery fallback. Optional dynamic `./inventory/instabox_dynamic.py` needs an Instabox-scoped API credential; A's ambient credential sees only 1 machine and B has no dynamic credential yet. Adding a scoped key for B is a manual operator step and remains optional; the key must never be committed or printed.
- Logs/state are local per runner (`logs/`, `state/` gitignored).

## Independent operation (validated)
Run from repo root on the selected runner.

```bash
make inventory-sync
make inventory-validate
ansible-playbook --syntax-check playbooks/ping.yml
ansible-playbook --syntax-check playbooks/diagnostics.yml
ansible-inventory --graph
ansible-playbook playbooks/ping.yml --limit all
ansible-playbook playbooks/diagnostics.yml --limit all --check
# Explicit recovery snapshot only while the registry is unavailable:
ansible-inventory -i inventory/hosts.yml --graph
```

Observed result (both A and B): ping `ok=2 failed=0 unreachable=0` on all 6 hosts; diagnostics `ok=3 changed=0 failed=0` on all 6 hosts.

## Phase C: Lifecycle, Desired State, Scheduling, Policy

### Lifecycle state machine
Nodes have a validated lifecycle state with enforced transitions:

```text
REGISTERED → AVAILABLE → BUSY / DRAINING / MAINTENANCE / DISABLED / DEREGISTERED
    ↑           ↓            ↓          ↓             ↓              ↓
    └───────────┴────────────┴──────────┴─────────────┴──────────────┘
```

CLI for transitions (available on both runners):
```bash
python3 scripts/infra.py node transitions <node>
python3 scripts/infra.py node set-available <node>
python3 scripts/infra.py node set-busy <node>
python3 scripts/infra.py node drain <node>
python3 scripts/infra.py node undrain <node>
python3 scripts/infra.py node enter-maintenance <node>
python3 scripts/infra.py node exit-maintenance <node>
python3 scripts/infra.py node set-sleeping <node>
python3 scripts/infra.py node set-suspect <node>
python3 scripts/infra.py node set-unavailable <node>
python3 scripts/infra.py node enable <node>
python3 scripts/infra.py node disable <node>
python3 scripts/infra.py node deregister <node>
python3 scripts/infra.py node restore <node>
```

### Desired vs observed state
Nodes track both observed (current) and desired (intent) state. Drift is detected and reported.

```bash
python3 scripts/infra.py node desired <node> --desired-lifecycle-state AVAILABLE --desired-enabled
python3 scripts/infra.py node drift
python3 scripts/infra.py node apply-desired <node>
python3 scripts/infra.py node apply-desired <node> --dry-run
python3 scripts/infra.py node clear-desired <node> --field lifecycle_state
```

### Scheduling / placement engine
Find eligible nodes for a workload by capabilities, labels, and resource requirements:

```bash
# List all eligible nodes
python3 scripts/infra.py node schedule --capability CONTAINER_RUNTIME --all
python3 scripts/infra.py node schedule --label role=worker --all
python3 scripts/infra.py node schedule --min-cpu 4 --min-memory-mb 8192 --all

# Select single node (best-fit by resources)
python3 scripts/infra.py node schedule --capability CONTAINER_RUNTIME
python3 scripts/infra.py node schedule --capability CONTAINER_RUNTIME --strategy random
```

Eligibility criteria:
- Node must be `enabled` and `schedulingEligible`
- Lifecycle state operational (`REGISTERED`, `AVAILABLE`, `BUSY`)
- Not in `maintenanceMode`
- Capabilities ⊇ required
- Labels match all required key=value pairs
- Resources meet minimum CPU/memory thresholds

### Policy automation
Policies are JSON rules that match nodes and apply actions.

```bash
# Match nodes (dry-run safe)
python3 scripts/infra.py node policy match --policy-file policy.json

# Apply action to matching nodes (with optional dry-run)
python3 scripts/infra.py node policy apply --policy-file policy.json --action-file action.json
python3 scripts/infra.py node policy apply --policy-file policy.json --action-file action.json --dry-run
```

Policy example (match compute nodes in REGISTERED state, exclude control-plane):
```json
{
  "all": [
    {"field": "labels.compute", "operator": "eq", "value": "true"},
    {"field": "lifecycleState", "operator": "eq", "value": "REGISTERED"}
  ],
  "none": [
    {"field": "labels.role", "operator": "eq", "value": "control-plane"}
  ]
}
```

Action examples:
```json
{ "type": "set_lifecycle_state", "state": "AVAILABLE", "reason": "policy: promote registered nodes to available" }
```
```json
{ "type": "set_desired_state", "desired": { "lifecycleState": "AVAILABLE" } }
```

Operators: `eq`, `ne`, `in`, `not_in`, `gt`, `lt`, `gte`, `lte`, `contains`, `exists`.
Field paths: `labels.key`, `lifecycleState`, `enabled`, `schedulingEligible`, `capabilities`, `resources.cpuCores`, etc.

## Fleet-list convergence (DB sync, not git)

Generated inventory is gitignored, so `git pull` never transfers added/removed VMs between runners — Neon does:

- Writes on either runner (`add_ssh_host.py` default, `remove_ssh_host.py`, any mutating `infra.py node ...`) commit to Neon and sync that runner's inventory by default (`--no-sync` defers; the outbox reconciles later).
- `make list|syntax|ping|inspect` auto-pull the DB-published inventory when the local copy is stale/missing (`scripts/ensure_inventory_fresh.py`); DB down + local copy present → last-known-good with a warning.
- Explicit convergence: `make inventory-pull` (installs the published version) and `make inventory-fresh` (check only). `make inventory-sync` regenerates/publishes a new version.
- New-controller bootstrap: clone/pull repo → restore secrets (`neon-registry.env`, SSH key, vault-pass) → `make inventory-pull && make inventory-validate`. The same fleet list as the primary appears without copying files.

## Distributed execution lease
Use `scripts/run_with_lease.py` around mutating jobs (see `docs/operations/execution-leases.md`):

```bash
set -a && . secrets/neon-lease.env && set +a
python3 scripts/run_with_lease.py --scope fleet --runner-id "$(hostname)" --ttl 300 -- \
  ansible-playbook <playbook> --limit <targets>
```

- DB tables: `infra_control.execution_leases`, `infra_control.execution_audit`.
- Role: `infra_lease_runtime` (least privilege; no DELETE).
- The Ansible callback `lease_guard` exits with code 86 before the next task if the lease is lost/expired.
- The wrapper kills the child process group on loss; it cannot undo an already-running remote module.

## Operational rules
- Use the lease for every mutating job. **Do not run the same job from A and B concurrently.**
- Runner A is primary. Runner B is manually activated standby; promotion is an operator decision.
- `scripts/job_lock.sh` remains a same-runner local guard only; it is not cross-runner authority.
- `scripts/select_runner.py` is a decision aid only; it does not claim/lease/transfer execution.
- Do not run mutating jobs when the lease DB is unavailable; read-only diagnostics are acceptable.
- Phase C lifecycle transitions (set-available, drain, maintenance, etc.) are mutating operations; run them under the lease.

## Limitations (important)
- No automatic failover, health election, background heartbeat, or central queue.
- Lease loss is detected before the next task; a remote module already in flight is not rolled back.
- Dynamic inventory still depends on an Instabox API credential; registry-generated inventory is the default and verified path. Static inventory is an explicit recovery fallback.
- `infra_lease_runtime` can acquire/renew/release any scope; scope discipline is operational, not per-scope authorization.
- The main `vm-saas` repo is intentionally public while B pulls without a stored GitHub credential. No tracked secrets are present; inventory naming is treated as non-secret.
- `neon_service` remains an accepted residual risk: it has `CREATEROLE`/`CREATEDB` and `neon_superuser` membership but owns no objects; operator chose to leave it unchanged.

## Generic compute-pool compatibility
- Inventory host_vars mark all 6 hosts `ansible_runner_eligible: true`; roles are generic (`worker_mgmt`, `applications`, `databases`, `workers`, `unassigned`) and not permanent app-role assumptions.
- New VMs are registered in Neon with `scripts/add_ssh_host.py` (default) or `infra.py node register --sync`; `--local-only` is an explicit offline fallback. Dynamic inventory remains optional when credentials exist.
- Maintenance/eligibility metadata is represented in host_vars/policy docs; selection/locks must respect it.
- Docker role is opt-in (`playbooks/docker.yml`, `roles/docker`); not required for runner bootstrap.
- Design leaves room for Podman/Nomad later (not implemented).
- Phase C scheduling engine uses `schedulingEligible`, `enabled`, `maintenanceMode`, capabilities, labels, and resources from registry.