# Infra Management (Ansible) — InstaBox Fleet

Production-quality Ansible foundation for managing 5 InstaBox VMs. This project is safe-by-default: read-only diagnostics/audits work now; mutating actions require explicit opt-in.

## Current environment (inspected 2026-12-08)
- Control node: `linux-workspace` / `worker_mgmt` (local), InstaBox ID `m_agreuihup4lcddtk2l5zwifvfe`, Ubuntu 24.04, 4 vCPU, 8 GB.
- Ansible: core 2.19.11, Python 3.13.5, config `/data/home/infra-management/ansible.cfg`.
- API-visible machines (controller key): only `linux-workspace` (running). No extra per-VM keys in `secrets/instabox/`.
- Static fleet inventory defines 5 logical hosts (4 peers as placeholders pending IDs/bootstrap). Peer tailnet SSH currently unreachable from this control node until IDs/keys/certs/access are confirmed.

## Project structure
```
infra-management/
├── ansible.cfg
├── Makefile
├── requirements.yml
├── policy/vms.yml
├── inventory/
│   ├── instabox_dynamic.py      # default (API-driven, multi-key)
│   ├── hosts.yml                # static fallback (5 logical hosts)
│   ├── group_vars/{all,all_servers,management,applications,databases,workers}/
│   └── host_vars/
├── playbooks/{site,bootstrap,docker,security,diagnostics,ping,inspect}.yml
├── roles/{common,diagnostics,docker,security}/
├── scripts/{ensure-running,prepare-fleet,verify-connectivity}.sh lifecycle.py
├── secrets/                     # NOT committed (vault pass, ssh keys, api keys)
├── logs/                        # NOT committed
├── state/                       # NOT committed
└── docs/README.md
```

## Inventory model
Logical hostnames (stable): `worker_mgmt`, `quick_forest`, `brave_galaxy`, `sleepy_crane`, `warm_brook`.
Groups: `management`, `applications`, `databases`, `workers`, `all_servers` (+ `instabox_workers` compatibility group).
- `server_role` is configurable per host; peers are placeholders until confirmed (do not guess).
- Connection settings live in host/group vars, not hardcoded in playbooks.

## InstaBox wake-up / SSH behavior
Idle InstaBox VMs may be paused. SSH access can wake idle-paused machines, but first connect may be slow.
- `ansible.cfg` sets reasonable SSH timeouts/retries (`ConnectTimeout=20`, attempts=3, ControlPersist, pipelining).
- Use `scripts/ensure-running.sh` / `make wake` (dynamic inventory, per-host API key) to wake/resume/start before Ansible connects. It never stops/deletes.
- Use `scripts/prepare-fleet.sh` / `make refresh-certs` to refresh short-lived SSH gateway certs.
- SSH timeout != server failure: report unreachable hosts separately (playbooks use `ignore_unreachable` and explicit messages).

## Common commands
```bash
# Inventory
ansible-inventory --graph                         # dynamic (default)
ansible-inventory -i inventory/hosts.yml --graph  # static fallback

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

## Adding a 6th VM
1. Create the InstaBox VM and confirm its ID/name/IP (or ensure API key can see it for dynamic inventory).
2. Add a logical host under the right group in `inventory/hosts.yml` (static fallback) with `ansible_host`, `instabox_id`, `instabox_name`, `server_role` (confirm role; do not guess).
3. Add/confirm per-host vars in `inventory/host_vars/<name>.yml` if needed (non-secret).
4. For dynamic inventory, place the VM's API key in `secrets/instabox/<label>.key` (chmod 600) or ensure the ambient key can list it; set metadata/IBX_INVENTORY_META as needed.
5. Ensure SSH access: install automation user/key or refresh gateway cert (`scripts/prepare-fleet.sh` / `make refresh-certs`).
6. Validate: `ansible-inventory --graph`, `ansible -i inventory/hosts.yml <name> -m ping`, then run `playbooks/diagnostics.yml -l <name> --check`.
7. Update `policy/vms.yml` only if lifecycle automation is desired (defaults are MANUAL/safe).

## Security recommendations
- Keep `secrets/` out of git; rotate vault password and SSH keys on compromise.
- Use least-privilege InstaBox API keys per VM (`machines:read` for inventory/wake checks; add write only where needed).
- Prefer SSH gateway certs over long-lived static keys where possible; keep `IdentitiesOnly` and known_hosts managed.
- Do not enable password SSH auth or open firewall rules via automation without reviewed change control.
- Pin/confirm server roles before applying role-specific configuration (especially databases).
- Run `--check --diff` before any mutating change; review plan output first.
