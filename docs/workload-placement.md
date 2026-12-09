# Workload Placement & Resource Policies (Design)

## Principle
Placement is by workload requirements + node capabilities/labels/availability, not fixed VM identity. Ansible configures infra; a scheduler (future Nomad) handles runtime placement/reconciliation.

## Workload metadata (policy)
See `policies/workloads/*.yml`. Fields: name, type, runtime, resources (cpu/mem), placement (eligible/preferred/excluded labels, maintenance exclusion), scaling (min/max), healthcheck, restart, priority, stateful, storage constraints.

## Placement inputs
- Node labels/capabilities/resources/maintenance/eligibility.
- Workload constraints/preferences.
- Availability (idle-paused risk, always-on requirement).
- Current utilization (future metrics).

## Rules
- No stateful workload on sleep-eligible node unless explicitly approved with proven persistence/backup.
- Maintenance nodes excluded from new placement.
- Scale apps horizontally before adding infra.
- Do not auto-migrate persistent data.

## Scaling (future)
- App scaling: adjust replicas within pool (Nomad autoscaler or approved automation).
- Infra scaling: add/remove node; drain before removal; verify provider API.
- Signals: CPU/mem, latency, queue depth, request rate, pending jobs, capacity. Never CPU-only.
