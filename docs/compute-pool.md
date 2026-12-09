# Generic Compute Pool

## Model
All VMs are generic compute nodes. No permanent app role per VM.

- **Capabilities**: what a node can run (CPU/RAM/disk/runtime).
- **Labels**: metadata for selection (`general`, `compute`, `management`, `ansible-runner`; future `stateful`, `high-memory`, `always-on`).
- **Eligibility/constraints**: `enabled`, `workload_eligible`, `maintenance`, policy exclusions.
- **Preferences**: soft placement hints only.
- **Runtime state**: observed workloads/facts; never identity.

## Current pool
6 nodes (all eligible compute + ansible runners). `worker_mgmt` also management-capable. Legacy groups (`applications/databases/workers`) are compatibility preferences only.

## Adding a node
1. Provision VM / obtain SSH access.
2. Add host to `inventory/hosts.yml` under `compute_nodes` (+ optional compat group) with connection vars.
3. Create `inventory/host_vars/<name>.yml` with `node:` metadata.
4. Add to `policy/vms.yml` (MANUAL default).
5. Validate: `ansible -i inventory/hosts.yml <name> -m ping`; run `playbooks/diagnostics.yml -l <name>`.
6. Only after confirmation assign preference labels/workload eligibility.

## Removing/draining a node
1. Mark `node.maintenance: true`, `node.workload_eligible: false`.
2. Drain/migrate workloads (future scheduler); for Docker manually stop/migrate with approval.
3. Remove from scheduler eligibility; keep inventory record until decommission confirmed.
4. Revoke secrets/keys/tailscale.

## Maintenance mode
Set host var `node.maintenance: true`; placement policies must exclude maintenance nodes.
