# Manual Runner Failover (A -> B)

## Scope
Manual, operator-driven failover between the two Ansible runners.
No automatic failover, no GCP/WebSocket coordination, no background heartbeat.

## Preconditions
- Runner A: `worker_mgmt` (`/data/home/infra-management`).
- Runner B: `vm_lin` (`/opt/infra-management`).
- Both on the same approved commit with restored secrets/SSH access and `secrets/neon-lease.env`.
- Operator confirms Runner A will not start new jobs.

## Safety rule
Use the distributed lease for mutating jobs; never run the same job on A and B at the same time.
`scripts/job_lock.sh` is only a same-runner local guard.

## Switch A (primary) -> B (active standby)

1. On A: stop starting new jobs. Confirm no active Ansible run:
   ```bash
   cd /data/home/infra-management
   ps -ef | rg 'ansible|ansible-playbook' || true
   python3 scripts/lease.py list
   ```
2. On A: record current commit/state (read-only):
   ```bash
   git status --short
   git rev-parse --short HEAD
   ```
3. On B: sync the durable repo to the approved commit:
   ```bash
   cd /opt/infra-management
   git fetch origin
   git checkout development
   git pull --ff-only origin development
   git rev-parse --short HEAD
   ```
4. On B: verify required secrets/permissions exist (no secret values):
   ```bash
   test -r secrets/vault-pass && test -r secrets/ssh/automation_ed25519 && test -r secrets/ssh/known_hosts && echo secrets_ok
   test -r secrets/neon-lease.env && echo lease_credential_ok
   stat -c '%a %n' secrets/vault-pass secrets/ssh/automation_ed25519 secrets/neon-lease.env
   ```
5. On B: run read-only preflight first:
   ```bash
   ansible-playbook -i inventory/hosts.yml --syntax-check playbooks/ping.yml
   ansible-playbook -i inventory/hosts.yml playbooks/ping.yml --limit all
   ansible-playbook -i inventory/hosts.yml playbooks/diagnostics.yml --limit all --check
   ```
6. On B: run the approved job under the distributed lease:
   ```bash
   set -a && . secrets/neon-lease.env && set +a
   python3 scripts/run_with_lease.py --scope fleet --runner-id "$(hostname)" --ttl 300 -- \
     ansible-playbook -i inventory/hosts.yml <approved-playbook> --limit <targets>
   ```
   The wrapper acquires, renews, guards, and releases the lease. It exits 76 on lease loss.

## Switch back B -> A

1. On B: confirm no Ansible process and no held lease:
   ```bash
   ps -ef | rg 'ansible|ansible-playbook' || true
   python3 scripts/lease.py list
   ```
2. On A: sync repo to the same approved commit:
   ```bash
   cd /data/home/infra-management
   git fetch origin
   git checkout development
   git pull --ff-only origin development
   ```
3. On A: run the same read-only preflight and use `run_with_lease.py` for mutating jobs.
4. Declare A primary again in operator communication.

## No-disruption rule
- Failover is control-plane only. Do not stop/restart managed application containers or VMs during runner switch.
- Do not run mutating playbooks during switch except the explicitly approved job after preflight.
- If a job was interrupted, inspect target state with read-only diagnostics before retrying; do not blindly rerun mutating changes.
- A lease cannot roll back a remote module already running; keep mutating tasks short and idempotent.
