# Scaling Strategy

## Application scaling (horizontal)
- Change replica count for stateless workloads within existing pool.
- Inputs: CPU/mem, latency, queue depth, request rate, pending jobs, error rate.
- Guardrails: min/max replicas, cooldown, health checks, rollback.

## Infrastructure scaling
- Add VM to `compute_nodes`; bootstrap baseline; mark eligible.
- Remove VM: drain/cordon, migrate data, verify no workloads, then remove.
- InstaBox constraints: idle pause/wake, max-run cooldown, provider API limits.

## Do not
- Scale on CPU only.
- Auto-wake all paused nodes for health polling.
- Move stateful data without backup/replication plan.

## Future Nomad
Nomad handles workload placement/rescheduling; external coordinator handles infra capacity decisions and provider lifecycle.
