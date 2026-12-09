# Disaster Recovery / Controller Independence

## Backups (required)
- Git remote (GitHub/GitLab/private) for this repo. Repo must be pushable from laptop/alternate runner.
- Encrypted secret backup outside InstaBox and outside Neon: `vault-pass` (or rekey), SSH private key(s), provider API keys, known_hosts policy. Current off-host copy is in private repo `muthu-krishnan-dev/vm-saas-recovery`; Age identities remain in separate offline custody.
- Export inventory facts/log snapshots when needed (`logs/` not authoritative).

## If Ansible controller (worker_mgmt) offline
- Running apps/containers on other nodes continue.
- SSH to nodes still works (gateway/tailscale as available).
- No new Ansible changes until runner available.

## If controller permanently lost
1. Clone repo from Git remote to laptop/WSL or replacement VM.
2. Restore secrets from private repo `vm-saas-recovery` (or another approved off-host copy) into `secrets/` with correct permissions (0600).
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

## Secret backup (Neon + Age) — implemented

### What is backed up (encrypted client-side)
- `secrets/vault-pass`
- `secrets/ssh/automation_ed25519`
- `secrets/ssh/automation_ed25519.pub`
- `secrets/ssh/known_hosts`
- `inventory/group_vars/all/vault.yml` (already Ansible-vault encrypted; stored as encrypted backup payload too)

No plaintext is sent to Neon. Neon stores only ciphertext (`BYTEA`), hashes, and metadata in schema `infra_secrets`.

### Local prerequisites (not in git)
- `secrets/neon.env` (0600) — contains the least-privilege `NEON_DATABASE_URL` for backup/restore.
- `secrets/neon-owner.env` (0600) — break-glass owner credential; not copied to standby runners.
- `secrets/neon-lease.env` (0600) — least-privilege lease credential for distributed execution.
- `secrets/age/recipients.txt` — public recipients only.
- Age private identities (offline, separate locations): primary + offline-recovery. **Never store identities in Neon/git.**

### Backup command
```bash
cd /data/home/infra-management
set -a && source secrets/neon.env && set +a
python3 scripts/secret_backup.py --label infra-secrets-$(date -u +%Y%m%dT%H%M%SZ) --git-commit "$(git rev-parse --short HEAD)"
```
Outputs an encrypted offline export: `state/secret-exports/<label>.tar.age` (ignored by git). Copy this export off-controller; the current external copy is in private repo `muthu-krishnan-dev/vm-saas-recovery`.

### Restore (outline)
1. Recover offline export (`*.tar.age`) or read ciphertext from Neon `infra_secrets` (requires DB credential).
2. Decrypt with an age private identity held off-host: `age -d -i <identity> -o <out.tar> <export.tar.age>`.
3. Extract payload files and restore with safe perms (`0600` for keys/vault-pass, `0644` for pub/known_hosts).
4. Validate: `ansible --version`, `ansible-playbook playbooks/ping.yml --limit local_machine --check` (or approved equivalent).

### Rotation
- Add new recipient, re-run backup (new version rows + new snapshot), keep old versions.
- Routine backup/restore uses `infra_secrets_runtime` (`secrets/neon.env`), not the owner.
- The former exposed owner credential was rotated; the new owner credential is break-glass only in `secrets/neon-owner.env`.
- Rotate SSH/vault secrets via normal change process, then create a new backup snapshot.

### Recovery scenarios
- Controller lost: Git clone + offline export + age identity.
- Neon unavailable: offline export + age identity.
- One age identity lost: other recipient identity can decrypt; current recipients file contains 2 recipients.
- Neon credential lost: reset in Neon console; do not store in DB/Git.
