# Disaster Recovery / Controller Independence

## Backups (required)
- Git remote (GitHub/GitLab/private) for this repo. Repo must be pushable from laptop/alternate runner.
- Encrypted secret backup outside InstaBox: `vault-pass` (or rekey), SSH private key(s), provider API keys, known_hosts policy.
- Export inventory facts/log snapshots when needed (`logs/` not authoritative).

## If Ansible controller (worker_mgmt) offline
- Running apps/containers on other nodes continue.
- SSH to nodes still works (gateway/tailscale as available).
- No new Ansible changes until runner available.

## If controller permanently lost
1. Clone repo from Git remote to laptop/WSL or replacement VM.
2. Restore secrets into `secrets/` with correct permissions (0600).
3. Use `inventory/hosts.yml` static fallback.
4. Run `ansible -i inventory/hosts.yml all_servers -m ping`.
5. Resume operations; designate new runner/controller via host vars.

## Laptop/WSL recovery
```bash
git clone <repo>
cd infra-management
# restore secrets/vault-pass and secrets/ssh/automation_ed25519 (0600)
ansible -i inventory/hosts.yml compute_nodes -m ping
ansible-playbook -i inventory/hosts.yml playbooks/diagnostics.yml
```

## GCP replacement runner
- Install Ansible + Python + git.
- Pull same repo commit.
- Inject secrets from secret manager.
- Run same playbooks with job ID/lock.

## Node loss
- Classify: paused/unreachable/suspended/deleted/OS failure.
- Do not delete data/containers on other nodes.
- Mark node maintenance/unavailable; rebuild from baseline if replaced.
