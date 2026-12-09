# Runner bootstrap (independent Ansible controller)

## Goal
Make any eligible VM able to run Ansible against the same inventory after approved bootstrap, without depending on `worker_mgmt`.

## Preconditions (operator)
- Private repo access (GitHub auth) on target machine.
- `secrets/neon.env` (least-privilege backup/restore) and `secrets/neon-lease.env` (distributed lease) available locally on target (not in git).
- Offline export file and Age identity available locally on target (not in git/Neon).
- Age identity available locally on target (not in git/Neon).
- Do not store secrets in git. Do not print secret values.

## Manual bootstrap (safe sequence)
```bash
# on target VM (approved)
sudo apt-get update && sudo apt-get install -y git python3 python3-pip python3-venv age
# install ansible per platform policy (pip/user/apt) then:
git clone https://github.com/muthu-krishnan-dev/vm-saas.git /opt/infra-management
cd /opt/infra-management
python3 -m pip install --user --break-system-packages 'psycopg[binary]>=3.2,<4'
# place Age identity + offline export/runtime env/lease env under secrets/ (0600), then:
python3 scripts/secret_restore.py \
  --identity secrets/age/<identity> --source export --export-file <offline-export.tar.age> --dest-root . --force
# or --source neon with NEON_DATABASE_URL loaded from secrets/neon.env
```

## Validation (read-only)
```bash
cd /opt/infra-management
ansible-playbook --syntax-check playbooks/ping.yml
ansible-playbook playbooks/ping.yml --limit all
ansible-playbook playbooks/diagnostics.yml --limit all --check
```

## Notes
- `ansible.cfg` uses repo-relative paths; run Ansible from repo root.
- `inventory/instabox_dynamic.py` needs Instabox API keys in `secrets/instabox/*.key` for dynamic wake/list; static `inventory/hosts.yml` works for SSH-only checks when endpoints are reachable.
- Job lock is local-only (`state/jobs`); use `scripts/run_with_lease.py` for cross-runner mutating jobs.
- Dynamic inventory preferred auth is the Instabox-scoped org Secret `INSTABOX_API_KEY`; never copy/print keys. Static inventory is the fallback.
