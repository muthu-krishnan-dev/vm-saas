# Two-Runner Ansible Architecture (Manual)

## Status
Validated design/operations state: **two independent runners configured, manual failover only**.
This is **not** complete redundancy (no distributed lock/lease, no automatic failover, no health election).

## Runners

| Role | Host | InstaBox machine | Repo path | Branch/commit (validated) | Ansible | Python | age |
|---|---|---|---|---|---:|---:|---:|
| Primary (A) | `worker_mgmt` (`instabox-linux-workspace`, local) | `m_agreuihup4lcddtk2l5zwifvfe` | `/data/home/infra-management` | `development` @ `6737954` | 2.19.11 | 3.13.5 | 1.2.1 |
| Standby (B) | `vm_lin` (`instabox-vm-lin`) | reachable via gateway SSH | `/tmp/infra-mgmt-test` (temporary test location) | `development` @ `6737954` | 2.19.11 | 3.13.5 | 1.2.1 |

## What is identical
- Same Git repo and commit (`development` @ `6737954`).
- Same Ansible playbooks/roles/inventory definitions (`inventory/hosts.yml` same graph).
- Same repo-relative `ansible.cfg` (portable).
- Both have required SSH/Vault secrets restored with correct permissions (0600 key/vault-pass).
- Both passed read-only validation against all 6 hosts using static inventory.

## What differs (actual)
- Location: A is persistent workspace; B clone is in `/tmp/infra-mgmt-test` (non-durable).
- Recovery artifacts: A has `secrets/neon.env`, both age identities, `secrets/age/recipients.txt`, `secrets/instabox/README.md`. B has only `primary.identity` plus restored SSH/vault/known_hosts; missing `neon.env`, offline-recovery identity, recipients file, instabox key material.
- Dynamic inventory: default `./inventory/instabox_dynamic.py` requires Instabox API key/ambient auth. A has no `*.key` files but runs in controller context; B emits dynamic inventory error without keys/auth. **Static inventory works on both** (`-i inventory/hosts.yml`).
- Logs/state are local per runner (`logs/`, `state/` gitignored).

## Independent operation (validated)
Run from repo root on the selected runner.

```bash
# syntax (deterministic; static inventory avoids dynamic API dependency)
ansible-playbook -i inventory/hosts.yml --syntax-check playbooks/ping.yml
ansible-playbook -i inventory/hosts.yml --syntax-check playbooks/diagnostics.yml

# inventory
ansible-inventory -i inventory/hosts.yml --graph

# read-only connectivity / diagnostics
ansible-playbook -i inventory/hosts.yml playbooks/ping.yml --limit all
ansible-playbook -i inventory/hosts.yml playbooks/diagnostics.yml --limit all --check
```

Observed result (both A and B): ping `ok=2 failed=0 unreachable=0` on all 6 hosts; diagnostics `ok=3 changed=0 failed=0` on all 6 hosts.

## Operational rules (manual)
- **Only one runner executes infrastructure jobs at a time.**
- **Runner A is primary. Runner B is manually activated standby.**
- Before any job, operator confirms no other operator/job is using the other runner.
- Use local lock on the active runner as a same-runner guard only (see limitations).
- Do not run the same job from A and B concurrently.

## Limitations (important)
- `scripts/job_lock.sh` is a **local file lock** under `state/jobs` on one runner only. It does **not** prevent simultaneous execution across different VMs.
- `scripts/select_runner.py` is a decision aid only; it does not claim/lease/transfer execution.
- No shared lease, no fencing token, no central queue, no automatic failover.
- Dynamic inventory depends on Instabox API credentials/context; static inventory is the verified fallback.
- Runner B test location is temporary (`/tmp/infra-mgmt-test`) until promoted to a durable path.

## Generic compute-pool compatibility
- Inventory host_vars mark all 6 hosts `ansible_runner_eligible: true`; roles are generic (`worker_mgmt`, `applications`, `databases`, `workers`, `unassigned`) and not permanent app-role assumptions.
- New VMs can be added via `inventory/hosts.yml` + `inventory/host_vars/<name>.yml` (and/or dynamic inventory when credentials exist).
- Maintenance/eligibility metadata is represented in host_vars/policy docs (`maintenance_mode`/priority patterns documented); selection/locks must respect it when used.
- Docker role is opt-in (`playbooks/docker.yml`, `roles/docker`); not required for runner bootstrap.
- Design leaves room for Podman/Nomad later (no Nomad/Podman implemented now).
