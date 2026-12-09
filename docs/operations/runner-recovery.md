# Runner Recovery (Independent)

## Objective
Recover an Ansible runner without depending on the original `worker_mgmt` VM.

## Inputs required (independent of worker_mgmt)
- Git repo: `https://github.com/muthu-krishnan-dev/vm-saas.git` (commit/branch approved by operator).
- Encrypted offline export: `state/secret-exports/<label>.tar.age` (copied off-controller).
- Age identity file (primary or offline-recovery), stored off-controller.
- (Optional) `secrets/neon.env` for Neon restore path (least-privilege credential preferred; never commit).

## Recovery steps (clean machine / new runner)

1. Install deps:
   ```bash
   sudo apt-get update
   sudo apt-get install -y git python3 python3-pip python3-venv age ansible
   python3 -m pip install --user 'psycopg[binary]>=3.2,<4'   # needed only for --source neon
   ```
2. Clone repo:
   ```bash
   git clone https://github.com/muthu-krishnan-dev/vm-saas.git infra-management
   cd infra-management
   git checkout development
   ```
3. Place recovery material locally (not in git):
   ```bash
   mkdir -p secrets/age state/secret-exports
   # copy identity -> secrets/age/<identity> (0600)
   # copy export  -> state/secret-exports/<label>.tar.age
   chmod 600 secrets/age/<identity>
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
   stat -c '%a %n' secrets/vault-pass secrets/ssh/automation_ed25519 secrets/ssh/automation_ed25519.pub secrets/ssh/known_hosts inventory/group_vars/all/vault.yml
   # expect 600 private/vault, 644 pub/known_hosts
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

## Neon restore path (optional)
```bash
set -a && source secrets/neon.env && set +a
python3 scripts/secret_restore.py --identity secrets/age/<identity> --source neon --snapshot-label <label> --dest-root . --force
```
Requires `psycopg` and network access to Neon.

## If original runner is lost
- Do **not** assume local lock state is authoritative.
- Confirm with operator no jobs are running elsewhere.
- Recover on standby/new VM using steps above.
- Use static inventory first if Instabox API credentials are unavailable.

## Security checks
- No plaintext secrets in git: `git ls-files | rg '^secrets/|vault-pass|\.key$|\.pem$'` (expect only `secrets/.gitkeep`).
- No identities in git: ensure `secrets/age/*.identity` is untracked/ignored.
- No credentials in logs/shell history; avoid printing secret values.
