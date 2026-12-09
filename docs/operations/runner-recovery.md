# Runner Recovery (Independent)

## Objective
Recover an Ansible runner without depending on the original `worker_mgmt` VM.

## Inputs required (independent of worker_mgmt)
- Git repo: `https://github.com/muthu-krishnan-dev/vm-saas.git` (commit/branch approved by operator).
- Encrypted offline export: `state/secret-exports/<label>.tar.age`; current off-host copy is in private repo `muthu-krishnan-dev/vm-saas-recovery`.
- Age identity file (primary or offline-recovery), stored off-controller; never in the recovery repo.
- Least-privilege runtime credential: `secrets/neon.env` for Neon restore.
- Least-privilege lease credential: `secrets/neon-lease.env` for distributed jobs.
- Instabox-scoped org Secret `INSTABOX_API_KEY` (if dynamic inventory is required; never copy or print keys).

## Recovery steps (clean machine / new runner)

1. Install deps:
   ```bash
   sudo apt-get update
   sudo apt-get install -y git python3 python3-pip python3-venv age ansible
   python3 -m pip install --user --break-system-packages 'psycopg[binary]>=3.2,<4'
   ```
2. Clone repo:
   ```bash
   sudo install -d -o "$USER" -g "$USER" -m 0755 /opt/infra-management
   git clone https://github.com/muthu-krishnan-dev/vm-saas.git /opt/infra-management
   cd /opt/infra-management
   git checkout development
   chmod 700 secrets state 2>/dev/null || true
   ```
3. Place recovery material locally (not in git):
   ```bash
   mkdir -p secrets/age state/secret-exports
   # copy identity -> secrets/age/<identity> (0600)
   # copy export  -> state/secret-exports/<label>.tar.age (0600)
   # copy runtime/lease env files from the approved secret manager (0600)
   chmod 600 secrets/age/<identity> state/secret-exports/<label>.tar.age secrets/neon.env secrets/neon-lease.env
   ```
4. Restore secrets:
   ```bash
   python3 scripts/secret_restore.py \
     --identity secrets/age/<identity> \
     --source export \
     --export-file state/secret-exports/<label>.tar.age \
     --dest-root . --force
   ```
5. Verify permissions (no secret values):
   ```bash
   stat -c '%a %n' secrets/vault-pass secrets/ssh/automation_ed25519 secrets/ssh/automation_ed25519.pub secrets/ssh/known_hosts inventory/group_vars/all/vault.yml secrets/neon.env secrets/neon-lease.env
   # expect 600 private/vault/env, 644 pub/known_hosts
   ```
6. Verify vault decrypt and Ansible:
   ```bash
   ansible-vault view --vault-password-file secrets/vault-pass inventory/group_vars/all/vault.yml >/dev/null && echo vault_ok
   ansible-playbook -i inventory/hosts.yml --syntax-check playbooks/ping.yml
   ```
7. Read-only fleet validation:
   ```bash
   ansible-playbook -i inventory/hosts.yml playbooks/ping.yml --limit all
   ansible-playbook -i inventory/hosts.yml playbooks/diagnostics.yml --limit all --check
   ```
8. Lease validation:
   ```bash
   set -a && . secrets/neon-lease.env && set +a
   python3 tests/test_lease.py
   ```

## Neon restore path (optional)
```bash
set -a && source secrets/neon.env && set +a
python3 scripts/secret_restore.py --identity secrets/age/<identity> --source neon --snapshot-label <label> --dest-root . --force
```
Requires `psycopg` and network access to Neon. The runtime role is least privilege; it is not the owner.

## Owner credential
`secrets/neon-owner.env` is break-glass admin material and is **not** copied to standby runners.
Routine backup/restore uses `secrets/neon.env`; routine jobs use `secrets/neon-lease.env`.

## Dynamic inventory
- Preferred: select the Instabox org Secret `INSTABOX_API_KEY` for the runner; `inventory/instabox_dynamic.py` reads the placeholder via the Instabox proxy.
- Fallback: static `inventory/hosts.yml`.
- Do not write API keys into repo files, command lines, logs, or chat.

## If original runner is lost
- Do **not** assume local lock state is authoritative.
- Check `python3 scripts/lease.py list` and confirm with operator no jobs are running.
- Recover on standby/new VM using steps above.
- Use static inventory first if Instabox API credentials are unavailable.
- Do not take over an unexpired lease; wait for expiry unless the holder is confirmed dead and the lease is explicitly aborted.

## Security checks
- No plaintext secrets in git: `git ls-files | rg '^secrets/|vault-pass|\.key$|\.pem$'` (expect only `secrets/.gitkeep`).
- No identities in git: ensure `secrets/age/*.identity` is untracked/ignored.
- No credentials in logs/shell history; avoid printing secret values.
