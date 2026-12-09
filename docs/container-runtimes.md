# Container Runtime Abstraction

## Current state
- Docker Engine 29.8.2 + Docker Compose v5.6.0 installed on all 6 nodes.
- Podman: not installed.
- Existing containers/images/volumes: none observed (2026-12-08).

## Design
Separate concerns:
- OS baseline (packages/time/dirs/users): `roles/common`.
- Runtime install/config: `roles/docker` (future `roles/podman`).
- Workload deployment: future scheduler/job specs, not Ansible ad-hoc.
- Lifecycle ops: explicit playbooks with approvals.

## Docker (current)
- Safe defaults: no data-root change, no Docker TCP API exposure, no auto user docker-group grant, no restart without impact check.
- Config changes (log rotation/storage driver) require canary + explicit approval.
- Existing workloads/volumes must be preserved.

## Podman (future, not installed now)
- Introduce only with explicit approval and clear use case.
- Keep runtime-specific tasks isolated.
- Verify Nomad Podman driver maturity/limitations before selecting.

## Portability notes
- Prefer OCI images/compose specs where possible.
- Avoid Docker-only assumptions in workload metadata (`runtime: docker|podman` field).
- Some features differ (compose behavior, rootless model, Nomad driver support, volume plugins, networking). Document per workload.
