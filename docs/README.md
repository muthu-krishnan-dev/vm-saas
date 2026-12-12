# Infra Management (Ansible) — InstaBox Fleet

Production-quality Ansible foundation for managing 6 InstaBox VMs, with a database-backed registry projection. This project is safe-by-default: read-only diagnostics/audits work now; mutating actions require explicit opt-in.

## Current environment (inspected 2026-12-08)
- Control node: `linux-workspace` / `worker_mgmt` (local), InstaBox ID `m_agreuihup4lcddtk2l5zwifvfe`, Ubuntu 24.04, 4 vCPU, 8 GB.
- Ansible: core 2.19.11, Python 3.13.5, config `/data/home/infra-management/ansible.cfg`.
- API-visible machines (controller key): only `linux-workspace` (running). No extra per-VM keys in `secrets/instabox/`.
- Static fleet inventory defines 6 logical hosts: the local controller plus 5 Instabox peers. Peer reachability still depends on provider state, SSH gateway/certs, and keys.
- `infra_registry` is migrated live; all 6 enabled nodes are imported. The generated inventory validates and currently matches the database.

## Project structure
```
infra-management/
├── ansible.cfg
├── Makefile
├── requirements.yml
├── policy/vms.yml
├── inventory/
│   ├── hosts.yml                # static disaster-recovery snapshot (explicit only)
│   ├── runtime_hosts.yml        # optional local-only fallback (explicit --local-only)
│   ├── instabox_dynamic.py      # optional (API-driven, multi-key)
│   ├── generated/               # versioned registry projection (YAML + JSON)
│   ├── group_vars/{all,all_servers,management,applications,databases,workers}/
│   └── host_vars/
├── db/migrations/               # infra_registry schema migrations
├── playbooks/{site,bootstrap,docker,security,diagnostics,ping,inspect}.yml
├── roles/{common,diagnostics,docker,security}/
├── scripts/{ensure-running,prepare-fleet,verify-connectivity}.sh lifecycle.py add_ssh_host.py
├── scripts/infra.py             # unified node/inventory CLI
├── scripts/infra_registry.py    # DB CRUD, lifecycle transitions, migrations
├── scripts/infra_inventory.py   # inventory generation, diff, validation, sync
├── scripts/db_migrate.py        # migration runner
├── scripts/bootstrap_registry_role.py
├── secrets/                     # NOT committed (vault pass, ssh keys, api keys)
├── logs/                        # NOT committed
├── state/                       # NOT committed
└── docs/README.md
```

## Inventory model
Logical hostnames (stable): `worker_mgmt`, `quick_forest`, `brave_galaxy`, `sleepy_crane`, `warm_brook`, `vm_lin`.
Groups: `management`, `applications`, `databases`, `workers`, `all_servers` (+ `instabox_workers` compatibility group).
- **Default inventory:** `inventory/generated/hosts.yml` (generated from Neon `infra_registry`; source of truth).
- **Disaster-recovery fallback (explicit only):** `inventory/hosts.yml` static snapshot. Do not make it the default; do not copy it over generated inventory.
- Instabox dynamic inventory is optional and explicit: `-i inventory/instabox_dynamic.py` (API keys required).
- Generated compatibility groups include `all_servers`, `compute_nodes`, `ansible_runners`, `controller_eligible`, `instabox_workers`, `management_nodes`, and `scheduling_eligible`.
- `server_role` is configurable per host; peers are placeholders until confirmed (do not guess).
- Connection settings live in host/group vars, not hardcoded in playbooks. Any provider reachable over SSH can be added.

## Phase B registry and generated inventory

Neon is the intended source of truth for VM membership; local YAML is a projection. The new `infra_registry` schema is independent of the existing `infra_control` execution-lease schema.

- Runtime DB URL: `NEON_REGISTRY_DATABASE_URL` (least-privilege `infra_registry_runtime` role).
- Migration/owner DB URL: `NEON_OWNER_DATABASE_URL`.
- Optional schema override: `INFRA_REGISTRY_SCHEMA` (default `infra_registry`).
- Generated inventory: `inventory/generated/hosts.yml` and `hosts.json`, with immutable versions under `inventory/generated/versions/` and a `current` symlink.
- `ansible.cfg` defaults to `inventory/generated/hosts.yml`. The static and runtime files are no longer loaded by default.
- Missing generated inventory should be repaired with the bootstrap sequence below; do not silently fall back to static inventory.
- Node changes enqueue `infra_registry.inventory_outbox`; `inventory sync` publishes a new version and marks processed outbox entries. A failed sync leaves the last-known-good inventory in place and records the error.

Bootstrap sequence:

```bash
# Make targets load secrets/neon-owner.env or secrets/neon-registry.env automatically.
make registry-migrate
# Set INFRA_REGISTRY_RUNTIME_PASSWORD to choose the role password, or let the helper generate one.
make registry-role

# Import the existing static fleet, write generated inventory, and validate it.
make registry-import

make inventory-status
make inventory-diff
make inventory-validate
```

For direct `python3 scripts/infra.py ...` calls, load the runtime environment first:

```bash
set -a; . secrets/neon-registry.env; set +a
```

Node operations use the unified CLI:

```bash
# Register a new SSH-reachable Instabox VM from a pasted command (parsed, never executed).
python3 scripts/infra.py node register app1 \
  --ssh-command 'ssh -p 2222 ibssh_example@ssh.instabox.sh' --sync

# Register the local controller explicitly.
python3 scripts/infra.py node register worker_mgmt \
  --ansible-connection local --ansible-host localhost --ansible-user local \
  --controller-eligible --label role=control-plane --sync

python3 scripts/infra.py node list
python3 scripts/infra.py node get quick_forest
python3 scripts/infra.py node disable quick_forest --sync
python3 scripts/infra.py node enable quick_forest --sync
python3 scripts/infra.py node maintenance quick_forest --sync
python3 scripts/infra.py node undrain quick_forest --sync
python3 scripts/infra.py node deregister quick_forest --sync
python3 scripts/infra.py node restore quick_forest --sync
```

Disabled, deregistered, and deleted nodes are excluded from generated inventory. Maintenance and draining nodes remain visible but are excluded from scheduling groups. `SLEEPING` is an availability state and is not treated as failure.

## InstaBox wake-up / SSH behavior
Idle InstaBox VMs may be paused. SSH access can wake idle-paused machines, but first connect may be slow.
- `ansible.cfg` sets reasonable SSH timeouts/retries (`ConnectTimeout=20`, attempts=3, ControlPersist, pipelining).
- Use `scripts/ensure-running.sh` / `make wake` (dynamic inventory, per-host API key) to wake/resume/start before Ansible connects. It never stops/deletes.
- Use `scripts/prepare-fleet.sh` / `make refresh-certs` to refresh short-lived SSH gateway certs.
- SSH timeout != server failure: report unreachable hosts separately (playbooks use `ignore_unreachable` and explicit messages).

## Common commands
```bash
# Inventory (default = generated from Neon infra_registry)
ansible-inventory --graph
ansible-inventory -i inventory/hosts.yml --graph            # explicit static recovery snapshot
ansible-inventory -i inventory/instabox_dynamic.py --graph  # optional dynamic (API)

# Validation
ansible-playbook --syntax-check playbooks/site.yml
ansible-playbook --syntax-check playbooks/diagnostics.yml
make syntax

# Connectivity / diagnostics (safe, read-only)
ansible -i inventory/hosts.yml all -m ping -o
ansible-playbook -i inventory/hosts.yml playbooks/ping.yml
ansible-playbook -i inventory/hosts.yml playbooks/diagnostics.yml
ansible-playbook -i inventory/hosts.yml playbooks/inspect.yml

# Dynamic fleet (uses API keys/certs; wakes as needed)
make wake && make refresh-certs && make ping
make inspect
make plan

# Check mode (no changes)
ansible-playbook -i inventory/hosts.yml playbooks/site.yml --check --diff -l worker_mgmt

# Docker (PLAN ONLY by default). Install only after review, per-host:
ansible-playbook -i inventory/hosts.yml playbooks/docker.yml -l worker_mgmt -e docker_install_enabled=true -e docker_manage_service=true --check
```

## Safety guarantees
- No reboot, no container/volume deletion, no SSH config overwrite, no firewall changes.
- Docker install disabled by default (`docker_install_enabled=false`); never applied fleet-wide without explicit review.
- Security role is audit-only (`security_apply_changes=false`).
- Destructive actions require explicit confirmation/vars; playbooks are idempotent and tagged.

## Ansible Vault / secrets
- `secrets/vault-pass` is local-only (chmod 600) and ignored by git. `ansible.cfg` points `vault_password_file` to it.
- Encrypted vars: `inventory/group_vars/all/vault.yml` (already vault-encrypted).
- Never commit SSH private keys, API keys, passwords, or tokens.

Commands:
```bash
# view/edit encrypted vars (uses configured vault password file)
ansible-vault view inventory/group_vars/all/vault.yml
ansible-vault edit inventory/group_vars/all/vault.yml

# encrypt a new file
ansible-vault encrypt inventory/group_vars/all/new_secret.yml

# run with explicit password prompt (if no vault-pass file)
ansible-playbook -i inventory/hosts.yml playbooks/site.yml --ask-vault-pass
```

## Adding a VM over SSH (registry default)

The registry path is preferred once `infra_registry` is bootstrapped:

```bash
python3 scripts/infra.py node register app1 \
  --ssh-command 'ssh -p 2222 ibssh_example@ssh.instabox.sh' --sync
```

`scripts/add_ssh_host.py` registers in Neon by default and syncs generated inventory. If Neon is unavailable, `--local-only` writes `inventory/runtime_hosts.yml` as an explicit offline fallback; it does not update the registry or default inventory.

For any SSH-reachable VM (Instabox or another provider), paste the SSH command into the helper:

```bash
python3 scripts/add_ssh_host.py \
  'ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile=NUL -p 2222 ibssh_omesd4ykssjjkbjdfpqbofzozrq@ssh.instabox.sh'

python3 scripts/add_ssh_host.py --name app1 'ssh -p 22 deploy@203.0.113.10'
python3 scripts/add_ssh_host.py --local-only --name app1 'ssh -p 22 deploy@203.0.113.10'
```

- The helper only parses the command; it never connects or executes it.
- Insecure host-key options (`StrictHostKeyChecking=no`, `UserKnownHostsFile=NUL`) are ignored; the managed `secrets/ssh/known_hosts` stays authoritative.
- Host name defaults to the SSH user; use `--name` for a stable logical name.
- Default mode requires `NEON_REGISTRY_DATABASE_URL` and updates Neon + generated inventory; a failed DB/sync write does not create a local-only entry.
- `--local-only` supports `--group` (default `compute_nodes`), `--force`, `--inventory`, and `--dry-run`; `--registry` is accepted for backward compatibility and is the default.
- Re-registering the same node updates it in place by default.
- After registry registration, verify with `make inventory-diff`, `make inventory-validate`, and `ansible <name> -m ping`.

### Manual / full onboarding

1. Create the VM with the provider and confirm its SSH host/port/user (and ID/name if it is Instabox).
2. Prefer `python3 scripts/infra.py node register ... --sync` or the default `scripts/add_ssh_host.py` registry mode. Use `--local-only` only for offline/disaster recovery, and treat `inventory/hosts.yml` as a read-only recovery snapshot.
3. Add/confirm per-host vars in `inventory/host_vars/<name>.yml` if needed (non-secret roles/metadata).
4. For optional Instabox dynamic inventory, place the VM's API key in `secrets/instabox/<label>.key` (chmod 600); dynamic is not required for SSH-only use.
5. Ensure SSH access: authorize the existing automation public key (`secrets/ssh/automation_ed25519.pub`) on the VM, or refresh the gateway cert for Instabox (`scripts/prepare-fleet.sh` / `make refresh-certs`).
6. Validate: `ansible-inventory --graph`, `ansible <name> -m ping`, then run `playbooks/diagnostics.yml -l <name> --check`.
7. Update `policy/vms.yml` only if lifecycle automation is desired (defaults are MANUAL/safe).

## Fresh clone / bootstrap

Generated inventory is intentionally gitignored. A fresh clone has no usable default inventory until it is created from the registry:

```bash
# Owner credentials are only for migrations/role setup.
set -a; . secrets/neon-owner.env; set +a
make registry-migrate
make registry-role

# Runtime credentials are enough for normal registration and inventory sync.
set -a; . secrets/neon-registry.env; set +a
make inventory-sync
make inventory-validate
make inventory-diff
ansible-inventory --graph
```

Credential roles are distinct: `NEON_OWNER_DATABASE_URL` runs migrations and role bootstrap; `NEON_REGISTRY_DATABASE_URL` is the least-privilege runtime registry credential; Ansible Vault protects playbook secrets; the Age recovery identity is the off-host secret-backup recovery key. Do not substitute one for another.

## Optional DB integration tests

`tests/test_infra_registry_integration.py` is opt-in and refuses the real `infra_registry` schema by default. It needs a disposable schema (or isolated test database) whose role can create schemas:

```bash
INFRA_REGISTRY_INTEGRATION_TEST=1 \
NEON_REGISTRY_DATABASE_URL=... \
python3 tests/test_infra_registry_integration.py
```

The offline suite remains `./tests/run_all.sh` and skips integration tests unless explicitly enabled.

## Phase C — Node membership, lifecycle, capabilities, labels, eligibility

Phase C builds on the Phase B registry to provide a complete node state machine, desired-vs-observed model, scheduling engine, and policy automation.

### Lifecycle state machine

Nodes have a validated lifecycle state with enforced transitions:

```text
REGISTERED → AVAILABLE → BUSY / DRAINING / MAINTENANCE / DISABLED / DEREGISTERED
    ↑           ↓            ↓          ↓             ↓              ↓
    └───────────┴────────────┴──────────┴─────────────┴──────────────┘
```

Allowed transitions (from `python3 scripts/infra.py node transitions <node>`):

- `REGISTERED` → `AVAILABLE`, `DISABLED`, `MAINTENANCE`, `DEREGISTERED`
- `AVAILABLE` → `BUSY`, `DRAINING`, `MAINTENANCE`, `DISABLED`, `SUSPECT`, `DEREGISTERED`
- `BUSY` → `AVAILABLE`, `DRAINING`, `MAINTENANCE`, `SUSPECT`, `DISABLED`, `DEREGISTERED`
- `DRAINING` → `AVAILABLE`, `MAINTENANCE`, `DISABLED`, `DEREGISTERED`
- `MAINTENANCE` → `REGISTERED`, `AVAILABLE`, `DISABLED`, `DEREGISTERED`
- `SLEEPING` → `AVAILABLE`, `SUSPECT`, `DISABLED`, `DEREGISTERED`
- `SUSPECT` → `AVAILABLE`, `UNAVAILABLE`, `DISABLED`, `DEREGISTERED`
- `UNAVAILABLE` → `SUSPECT`, `DISABLED`, `DEREGISTERED`
- `DISABLED` → `REGISTERED`, `AVAILABLE`, `MAINTENANCE`, `DEREGISTERED`
- `DEREGISTERED` → `REGISTERED` (restore)

CLI commands for lifecycle transitions:

```bash
python3 scripts/infra.py node transitions vm_lin          # show valid transitions
python3 scripts/infra.py node set-available vm_lin        # REGISTERED → AVAILABLE
python3 scripts/infra.py node set-busy vm_lin             # AVAILABLE → BUSY
python3 scripts/infra.py node drain vm_lin                # AVAILABLE → DRAINING
python3 scripts/infra.py node undrain vm_lin              # DRAINING → AVAILABLE
python3 scripts/infra.py node enter-maintenance vm_lin    # → MAINTENANCE
python3 scripts/infra.py node exit-maintenance vm_lin     # MAINTENANCE → REGISTERED
python3 scripts/infra.py node set-sleeping vm_lin         # → SLEEPING (from AVAILABLE/SLEEPING)
python3 scripts/infra.py node set-suspect vm_lin          # → SUSPECT (from AVAILABLE/BUSY)
python3 scripts/infra.py node set-unavailable vm_lin      # → UNAVAILABLE (from SUSPECT)
python3 scripts/infra.py node enable vm_lin               # DISABLED → REGISTERED
python3 scripts/infra.py node disable vm_lin              # → DISABLED
python3 scripts/infra.py node deregister vm_lin           # → DEREGISTERED
python3 scripts/infra.py node restore vm_lin              # DEREGISTERED → REGISTERED
```

Invalid transitions are rejected with a clear error message.

### Desired vs observed state

Nodes track both observed (current) and desired (intent) state. Drift is detected and reported.

```bash
# Set desired state
python3 scripts/infra.py node desired vm_lin --desired-lifecycle-state AVAILABLE --desired-enabled

# View drift across all nodes
python3 scripts/infra.py node drift

# Apply desired state to observed (with optional dry-run)
python3 scripts/infra.py node apply-desired vm_lin
python3 scripts/infra.py node apply-desired vm_lin --dry-run

# Clear desired state fields
python3 scripts/infra.py node clear-desired vm_lin --field lifecycle_state
```

Node output includes `desired` and `drift` sections when applicable.

### Scheduling / placement engine

Find eligible nodes for a workload by capabilities, labels, and resource requirements:

```bash
# List all eligible nodes (with optional filters)
python3 scripts/infra.py node schedule --capability CONTAINER_RUNTIME --all
python3 scripts/infra.py node schedule --label role=worker --all
python3 scripts/infra.py node schedule --min-cpu 4 --min-memory-mb 8192 --all

# Select a single node (best-fit by resources)
python3 scripts/infra.py node schedule --capability CONTAINER_RUNTIME
python3 scripts/infra.py node schedule --capability CONTAINER_RUNTIME --strategy random
```

Eligibility criteria:
- Node must be `enabled` and `schedulingEligible`
- Lifecycle state must be operational (`REGISTERED`, `AVAILABLE`, `BUSY`)
- Not in `maintenanceMode`
- Capabilities must be a superset of required
- Labels must match all required key=value pairs
- Resources must meet minimum CPU/memory thresholds

### Policy automation

Policies are JSON rules that match nodes and apply actions. Example policy file:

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

```bash
# Match nodes (dry-run safe)
python3 scripts/infra.py node policy match --policy-file policy.json

# Apply action to matching nodes (with optional dry-run)
python3 scripts/infra.py node policy apply --policy-file policy.json --action-file action.json
python3 scripts/infra.py node policy apply --policy-file policy.json --action-file action.json --dry-run
```

Action examples:

```json
{
  "type": "set_lifecycle_state",
  "state": "AVAILABLE",
  "reason": "policy: promote registered nodes to available"
}
```

```json
{
  "type": "set_desired_state",
  "desired": { "lifecycleState": "AVAILABLE" }
}
```

Operators: `eq`, `ne`, `in`, `not_in`, `gt`, `lt`, `gte`, `lte`, `contains`, `exists`.

Field paths: `labels.key`, `lifecycleState`, `enabled`, `schedulingEligible`, `capabilities`, `resources.cpuCores`, etc.

## Phase D Part 1 — monitoring (read-only)

Lightweight sleeping-aware fleet monitoring (observer only, active
controller only): `python3 scripts/infra.py monitor status|nodes|node|events|check|run`.
Data lands in the separate Neon `infra_monitoring` schema; sleeping,
maintenance and disabled nodes are never SSH-probed, and stale observations
render as UNKNOWN. Full design: `docs/monitoring.md`. Supervised multi-VM
operation on Runner A (eligibility, soak config, operator procedure):
`docs/fleet-monitoring-readiness.md`.

## Sync model — DB is the source of truth, every runner converges

Neon `infra_registry` is authoritative; `inventory/generated/` is a per-runner
projection and is **gitignored**, so git pulls never carry fleet membership
between controllers. Convergence works over the DB, not git:

### Writes (any machine)

Every mutating `infra.py node ...` command writes the DB **and syncs the local
generated inventory by default** (`--sync` is the default; `--no-sync` defers).
This covers register/update/labels/capabilities/connection and all lifecycle
transitions, desired-state apply, and policy apply. A failed sync after a
successful DB write leaves an outbox entry pending; the next sync/pull
reconciles it — nothing is lost, just not yet projected.

- Add: `python3 scripts/add_ssh_host.py --name app1 'ssh -p 2222 user@host'`
  (registry default; `--local-only` is the explicit offline fallback, later
  promoted with `node import-runtime --sync`).
- Remove: `python3 scripts/remove_ssh_host.py app1` (soft deregister +
  sync; undo with `node restore`), `--disable` to hide without deregistering,
  or `--purge --confirm app1` (`infra.py node delete --confirm app1`) to
  hard-delete the registry row. Removal never deletes the provider VM, keys,
  known_hosts, `host_vars/`, or the static recovery snapshot.

### Reads (standby / new controller after primary failure)

`make list|syntax|ping|inspect` first run `scripts/ensure_inventory_fresh.py`:

- DB reachable + local stale/missing → **auto-pull** the DB-published
  inventory version (or reconcile pending outbox) onto this runner. No manual
  step, no new version minted for a clean pull.
- DB unreachable + local inventory exists → warn and use last-known-good.
- `make inventory-fresh` checks without writing (exit 2 when stale);
  `make inventory-pull` pulls explicitly; `make inventory-sync` regenerates
  and publishes a new version (use after bulk/import changes).

So after the primary adds a VM, a standby controller with restored secrets
(`secrets/neon-registry.env`, SSH key, vault-pass) converges with simply
`make inventory-pull` — or any `make` read target. Direct `ansible` calls
bypass the freshness guard; prefer the Make targets, or run
`make inventory-pull` first. Do not run sync/pull concurrently from two
runners (same lease discipline as mutating jobs).

## Optional DB integration tests

`tests/test_infra_registry_integration.py` is opt-in and refuses the real `infra_registry` schema by default. It needs a disposable schema (or isolated test database) whose role can create schemas:

```bash
INFRA_REGISTRY_INTEGRATION_TEST=1 \
NEON_REGISTRY_DATABASE_URL=... \
python3 tests/test_infra_registry_integration.py
```

The offline suite remains `./tests/run_all.sh` and skips integration tests unless explicitly enabled.

## Security recommendations
- Keep `secrets/` out of git; rotate vault password and SSH keys on compromise.
- Use least-privilege InstaBox API keys per VM (`machines:read` for inventory/wake checks; add write only where needed).
- Prefer SSH gateway certs over long-lived static keys where possible; keep `IdentitiesOnly` and known_hosts managed.
- Do not enable password SSH auth or open firewall rules via automation without reviewed change control.
- Pin/confirm server roles before applying role-specific configuration (especially databases).
- Run `--check --diff` before any mutating change; review plan output first.