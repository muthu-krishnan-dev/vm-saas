SHELL := /bin/bash
.RECIPEPREFIX := >

TTL ?= 3600
OWNER_ENV ?= secrets/neon-owner.env
REGISTRY_ENV ?= secrets/neon-registry.env

.PHONY: help list keys ping inspect wake plan apply lease lease-release lease-list refresh-certs connectivity syntax static-list static-ping static-inspect registry-migrate registry-role registry-import inventory-sync inventory-pull inventory-fresh inventory-validate inventory-diff inventory-status node-list monitoring-migrate monitoring-role monitor-status recovery-migrate recovery-status

help:
>@printf '%s\n' \
>  'make list            - generated inventory from Neon registry (default)' \
>  'make static-list     - explicit read-only static recovery snapshot' \
>  'make keys            - list configured account key files (labels only)' \
>  'make wake            - ensure remote VMs running; waits out cooldown, then retries' \
>  'make refresh-certs   - refresh InstaBox SSH certificates' \
>  'make ping            - wake + refresh certs + SSH ping the fleet' \
>  'make inspect         - wake + refresh certs + gather facts fleet-wide' \
>  'make plan            - lifecycle dry-run: what would wake/sleep (safe)' \
>  'make apply           - perform planned lifecycle actions (no delete/restart)' \
>  'make lease           - hold a VM awake: make lease VM=<name> [TTL=3600] [NOTE=...]' \
>  'make lease-release   - release leases: make lease-release VM=<name> [ID=l_...]' \
>  'make lease-list      - list active leases' \
>  'make connectivity    - read-only state/connectivity report' \
>  'make syntax          - syntax-check playbooks' \
>  'make registry-migrate - apply infra_registry migrations (owner DB URL)' \
>  'make registry-role   - create the least-privilege registry runtime role' \
>  'make registry-import - import inventory/hosts.yml into the registry and sync' \
>  'make inventory-sync  - regenerate inventory/generated from the registry' \
>  'make inventory-pull  - pull DB-published inventory to this runner (standby/new controller)' \
>  'make inventory-fresh - check (no writes) whether local inventory matches the registry' \
>  'make inventory-validate - validate generated YAML/JSON with ansible-inventory' \
>  'make inventory-diff  - show registry vs generated inventory differences' \
>  'make inventory-status - show registry inventory version and outbox status' \
>  'make node-list       - list nodes from the registry' \
>  'make monitoring-migrate - apply infra_monitoring migrations (owner DB URL)' \
>  'make monitoring-role - create the least-privilege monitoring runtime role' \
>  'make monitor-status  - fleet health summary (read-only; stale shown as UNKNOWN)' \
>  'make recovery-migrate - apply infra_control recovery-jobs migration (owner DB URL)' \
>  'make recovery-status - recovery job counts (read-only)'

list:
>python3 scripts/ensure_inventory_fresh.py
>ansible-inventory --graph

keys:
>@if compgen -G "secrets/instabox/*.key" >/dev/null; then ls -1 secrets/instabox/*.key | sed 's#.*/##; s/\.key$//'; else echo "no key files; using the controller's own credential only"; fi

wake:
>bash scripts/ensure-running.sh

plan:
>python3 scripts/lifecycle.py plan

apply:
>python3 scripts/lifecycle.py apply

lease:
>@test -n "$(VM)" || { echo "usage: make lease VM=<name-or-id> [TTL=3600] [NOTE=...]"; exit 2; }
>python3 scripts/lifecycle.py lease acquire "$(VM)" --ttl "$(TTL)" $(if $(NOTE),--note "$(NOTE)",)

lease-release:
>@test -n "$(VM)" || { echo "usage: make lease-release VM=<name-or-id> [ID=l_...]"; exit 2; }
>python3 scripts/lifecycle.py lease release "$(VM)" $(if $(ID),--id "$(ID)",)

lease-list:
>python3 scripts/lifecycle.py lease list

refresh-certs:
>bash scripts/prepare-fleet.sh

ping:
>python3 scripts/ensure_inventory_fresh.py
>bash scripts/ensure-running.sh
>bash scripts/prepare-fleet.sh
>ansible instabox_workers -m ansible.builtin.ping

inspect:
>python3 scripts/ensure_inventory_fresh.py
>bash scripts/ensure-running.sh
>bash scripts/prepare-fleet.sh
>ansible-playbook playbooks/inspect.yml

syntax:
>python3 scripts/ensure_inventory_fresh.py
>ansible-playbook --syntax-check playbooks/ping.yml
>ansible-playbook --syntax-check playbooks/inspect.yml

connectivity:
>bash scripts/verify-connectivity.sh

static-list:
>@echo "WARNING: static inventory is a read-only disaster-recovery snapshot; Neon is authoritative." >&2
>ansible-inventory -i inventory/hosts.yml --graph

static-ping:
>@echo "WARNING: static inventory is a read-only disaster-recovery snapshot; Neon is authoritative." >&2
>ansible -i inventory/hosts.yml instabox_workers -m ansible.builtin.ping

static-inspect:
>@echo "WARNING: static inventory is a read-only disaster-recovery snapshot; Neon is authoritative." >&2
>ansible-playbook -i inventory/hosts.yml playbooks/inspect.yml

registry-migrate:
>set -a; . $(OWNER_ENV); set +a; python3 scripts/db_migrate.py --db-url-env NEON_OWNER_DATABASE_URL

registry-role:
>set -a; . $(OWNER_ENV); set +a; python3 scripts/bootstrap_registry_role.py

registry-import:
>set -a; . $(REGISTRY_ENV); set +a; python3 scripts/infra.py node import-static --inventory inventory/hosts.yml --sync

inventory-sync:
>set -a; . $(REGISTRY_ENV); set +a; python3 scripts/infra.py inventory sync

inventory-pull:
>set -a; . $(REGISTRY_ENV); set +a; python3 scripts/infra.py inventory pull

inventory-fresh:
>python3 scripts/ensure_inventory_fresh.py --check

inventory-validate:
>set -a; . $(REGISTRY_ENV); set +a; python3 scripts/infra.py inventory validate

inventory-diff:
>set -a; . $(REGISTRY_ENV); set +a; python3 scripts/infra.py inventory diff

inventory-status:
>set -a; . $(REGISTRY_ENV); set +a; python3 scripts/infra.py inventory status

node-list:
>set -a; . $(REGISTRY_ENV); set +a; python3 scripts/infra.py node list

monitoring-migrate:
>set -a; . $(OWNER_ENV); set +a; python3 scripts/db_migrate.py --schema infra_monitoring --migrations-dir db/monitoring_migrations --db-url-env NEON_OWNER_DATABASE_URL

monitoring-role:
>set -a; . $(OWNER_ENV); set +a; python3 scripts/bootstrap_monitoring_role.py

monitor-status:
>set -a; . $(REGISTRY_ENV); set +a; set -a; . secrets/neon-monitoring.env; set +a; python3 scripts/infra.py monitor status

recovery-migrate:
>set -a; . $(OWNER_ENV); set +a; python3 scripts/db_migrate.py --schema infra_control --migrations-dir db/control_migrations --db-url-env NEON_OWNER_DATABASE_URL

recovery-status:
>set -a; . secrets/neon-lease.env; set +a; python3 scripts/infra.py recovery status
