SHELL := /bin/bash
.RECIPEPREFIX := >

TTL ?= 3600

.PHONY: help list keys ping inspect wake plan apply lease lease-release lease-list refresh-certs connectivity syntax static-list static-ping static-inspect

help:
>@printf '%s\n' \
>  'make list            - live inventory (API-driven; dynamic is the default)' \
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
>  'make static-list     - inventory from the static hosts.yml fallback'

list:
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
>bash scripts/ensure-running.sh
>bash scripts/prepare-fleet.sh
>ansible instabox_workers -m ansible.builtin.ping

inspect:
>bash scripts/ensure-running.sh
>bash scripts/prepare-fleet.sh
>ansible-playbook playbooks/inspect.yml

syntax:
>ansible-playbook --syntax-check playbooks/ping.yml
>ansible-playbook --syntax-check playbooks/inspect.yml

connectivity:
>bash scripts/verify-connectivity.sh

static-list:
>ansible-inventory -i inventory/hosts.yml --graph

static-ping:
>ansible -i inventory/hosts.yml instabox_workers -m ansible.builtin.ping

static-inspect:
>ansible-playbook -i inventory/hosts.yml playbooks/inspect.yml
