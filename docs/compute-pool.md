# Generic Compute Pool

## Model
All VMs are generic compute nodes. No permanent app role per VM.

- **Capabilities**: what a node can run (CPU/RAM/disk/runtime).
- **Labels**: metadata for selection (`general`, `compute`, `management`, `ansible-runner`; future `stateful`, `high-memory`, `always-on`).
- **Eligibility/constraints**: `enabled`, `workload_eligible`/`schedulingEligible`, `maintenanceMode`, policy exclusions.
- **Preferences**: soft placement hints only.
- **Runtime state**: observed workloads/facts; never identity.

## Phase C: Lifecycle, Desired State, Scheduling, Policy

### Lifecycle state machine
Nodes have a validated lifecycle state with enforced transitions:

```text
REGISTERED → AVAILABLE → BUSY / DRAINING / MAINTENANCE / DISABLED / DEREGISTERED
    ↑           ↓            ↓          ↓             ↓              ↓
    └───────────┴────────────┴──────────┴─────────────┴──────────────┘
```

CLI for transitions:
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

## Current pool
6 nodes (all eligible compute + ansible runners). `worker_mgmt` also management-capable. Legacy groups (`applications/databases/workers`) are compatibility preferences only.

## Adding a node
1. Provision VM / obtain SSH access.
2. Register it in Neon with `python3 scripts/add_ssh_host.py --name <name> '<ssh command>'` (default; syncs generated inventory) or `python3 scripts/infra.py node register ... --sync`. Use `--local-only` only for an explicit offline/disaster-recovery fallback; do not edit generated inventory by hand.
3. Create `inventory/host_vars/<name>.yml` with `node:` metadata.
4. Add to `policy/vms.yml` (MANUAL default).
5. Validate: `make inventory-diff`, `make inventory-validate`, `ansible <name> -m ping`; run `playbooks/diagnostics.yml -l <name>`.
6. Only after confirmation assign preference labels/workload eligibility.

## Removing/draining a node
1. Drain first if it runs workloads: `python3 scripts/infra.py node drain <name> --sync` (syncs by default).
2. Remove from the fleet: `python3 scripts/remove_ssh_host.py <name>` — deregisters in Neon (soft delete) and syncs generated inventory on that runner; other runners converge on next `make inventory-pull` / auto-pull. Undo with `python3 scripts/infra.py node restore <name>`.
3. Or hide without deregistering: `--disable`; or permanently erase the registry row: `--purge --confirm <name>`.
4. Only after decommission is confirmed: revoke secrets/keys/tailscale on the VM itself. Removal never deletes the provider VM, SSH keys, known_hosts, or host_vars.

## Sync
Neon is the source of truth; generated inventory is gitignored per-runner state. Writes sync locally by default (`--no-sync` defers to the outbox); reads via Make auto-pull when stale. See "Sync model" in `docs/README.md`.

## Maintenance mode
Set host var `node.maintenance: true`; placement policies must exclude maintenance nodes.