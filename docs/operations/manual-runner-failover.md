# Manual Runner Failover (A -> B)

## Scope
Manual, operator-driven failover between two configured Ansible runners.
No automatic failover, no GCP/WebSocket coordination, no background heartbeat.

## Preconditions
- Runner A: `worker_mgmt` (`/data/home/infra-management`).
- Runner B: `vm_lin` clone (`/tmp/infra-mgmt-test` for current validation; promote to durable path before real use).
- Both on same repo commit and with restored secrets/SSH access.
- Operator has communicated that Runner A will not run jobs.

## Safety rule
**Never run the same Ansible job on A and B at the same time.** Local lock is not distributed.

## Switch A (primary) -> B (active standby)

1. On A: stop starting new jobs. Confirm no active Ansible run:
   ```bash
   cd /data/home/infra-management
   ps -ef | rg 'ansible|ansible-playbook' || true
   ./scripts/job_lock.sh <job-id> status || true
   ```
2. On A: record current commit/state (read-only):
   ```bash
   git status --short
   git rev-parse --short HEAD
   ```
3. On B: ensure repo is present and clean, then sync to approved commit:
   ```bash
   ssh -p 2222 ibssh_omeil4yks22gu5gvpqbofzozrq@ssh.instabox.sh
   cd /tmp/infra-mgmt-test
   git fetch origin
   git checkout development
   git pull --ff-only origin development
   git rev-parse --short HEAD
   ```
4. On B: verify required secrets/permissions exist (no secret values):
   ```bash
   test -r secrets/vault-pass && test -r secrets/ssh/automation_ed25519 && test -r secrets/ssh/known_hosts && echo secrets_ok
   stat -c '%a %n' secrets/vault-pass secrets/ssh/automation_ed25519
   ```
5. On B: acquire local lock before job:
   ```bash
   ./scripts/job_lock.sh <job-id> acquire "$(hostname)-manual"
   ```
6. On B: run read-only preflight first:
   ```bash
   ansible-playbook -i inventory/hosts.yml --syntax-check playbooks/ping.yml
   ansible-playbook -i inventory/hosts.yml playbooks/ping.yml --limit all
   ansible-playbook -i inventory/hosts.yml playbooks/diagnostics.yml --limit all --check
   ```
7. On B: run only the explicitly approved playbook/job. After completion release lock:
   ```bash
   ./scripts/job_lock.sh <job-id> release
   ```

## Switch back B -> A

1. On B: confirm no Ansible process and release lock:
   ```bash
   cd /tmp/infra-mgmt-test
   ps -ef | rg 'ansible|ansible-playbook' || true
   ./scripts/job_lock.sh <job-id> status || true
   ./scripts/job_lock.sh <job-id> release || true
   ```
2. On A: sync repo to same approved commit:
   ```bash
   cd /data/home/infra-management
   git fetch origin
   git checkout development
   git pull --ff-only origin development
   ```
3. On A: run same read-only preflight and acquire local lock before jobs.
4. Declare A primary again in operator communication.

## No-disruption rule
- Failover is control-plane only. Do not stop/restart managed application containers or VMs during runner switch.
- Do not run mutating playbooks during switch except the explicitly approved job after preflight.
- If a job was interrupted mid-run, inspect target state with read-only diagnostics before retrying; do not blindly rerun mutating changes.
