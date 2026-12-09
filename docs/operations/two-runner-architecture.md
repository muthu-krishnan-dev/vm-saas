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
- Same Ansible playbooks/roles/inventory definitions (`inventory/hosts.yml` same graph).
- Same repo-relative `ansible.cfg` (portable).
- Both have required SSH/Vault secrets restored with correct permissions (0600 key/vault-pass).
- Both passed read-only validation against all 6 hosts using static inventory.
- Both can use the distributed lease DB with the least-privilege `infra_lease_runtime` credential.

## What differs
- A is the current primary; B is the manually activated standby.
- Recovery artifacts: A has the primary and offline-recovery Age identities, `secrets/age/recipients.txt`, runtime/owner/lease Neon env files, and the encrypted export. B has only the primary Age identity and the least-privilege runtime/lease env files; the offline-recovery identity is intentionally not on B. An encrypted off-host copy is stored in private repo `muthu-krishnan-dev/vm-saas-recovery`.
- Dynamic inventory: default `./inventory/instabox_dynamic.py` requires an Instabox-scoped API credential. A's ambient credential sees only 1 machine; B has no dynamic credential yet. **Static inventory works on both** (`-i inventory/hosts.yml`). Adding a scoped key for B is a manual operator step and remains optional; the key must never be committed or printed.
- Logs/state are local per runner (`logs/`, `state/` gitignored).

## Independent operation (validated)
Run from repo root on the selected runner.

```bash
ansible-playbook -i inventory/hosts.yml --syntax-check playbooks/ping.yml
ansible-playbook -i inventory/hosts.yml --syntax-check playbooks/diagnostics.yml
ansible-inventory -i inventory/hosts.yml --graph
ansible-playbook -i inventory/hosts.yml playbooks/ping.yml --limit all
ansible-playbook -i inventory/hosts.yml playbooks/diagnostics.yml --limit all --check
```

Observed result (both A and B): ping `ok=2 failed=0 unreachable=0` on all 6 hosts; diagnostics `ok=3 changed=0 failed=0` on all 6 hosts.

## Distributed execution lease
Use `scripts/run_with_lease.py` around mutating jobs (see `docs/operations/execution-leases.md`):

```bash
set -a && . secrets/neon-lease.env && set +a
python3 scripts/run_with_lease.py --scope fleet --runner-id "$(hostname)" --ttl 300 -- \
  ansible-playbook -i inventory/hosts.yml <playbook> --limit <targets>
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

## Limitations (important)
- No automatic failover, health election, background heartbeat, or central queue.
- Lease loss is detected before the next task; a remote module already in flight is not rolled back.
- Dynamic inventory still depends on an Instabox API credential; static inventory is the verified fallback.
- `infra_lease_runtime` can acquire/renew/release any scope; scope discipline is operational, not per-scope authorization.
- The main `vm-saas` repo is intentionally public while B pulls without a stored GitHub credential. No tracked secrets are present; inventory naming is treated as non-secret.
- `neon_service` remains an accepted residual risk: it has `CREATEROLE`/`CREATEDB` and `neon_superuser` membership but owns no objects; operator chose to leave it unchanged.

## Generic compute-pool compatibility
- Inventory host_vars mark all 6 hosts `ansible_runner_eligible: true`; roles are generic (`worker_mgmt`, `applications`, `databases`, `workers`, `unassigned`) and not permanent app-role assumptions.
- New VMs can be added via `inventory/hosts.yml` + `inventory/host_vars/<name>.yml` (and/or dynamic inventory when credentials exist).
- Maintenance/eligibility metadata is represented in host_vars/policy docs; selection/locks must respect it.
- Docker role is opt-in (`playbooks/docker.yml`, `roles/docker`); not required for runner bootstrap.
- Design leaves room for Podman/Nomad later (not implemented).
