# Future Always-On GCP Coordinator (Design Only)

## Role
Always-on control/trigger point. Not required for application runtime.

Can provide: monitoring endpoint, scheduler trigger, webhook receiver, job queue/coordinator, UI, fallback Ansible runner.

## Integration
GCP coordinator -> selects runner (GCP or eligible InstaBox VM) -> executes approved Ansible job by commit SHA -> stores result/log pointer.

## Must not
- be sole source of secrets/config
- be required for running app containers
- directly mutate infra without audited job/lease

## Needed before implementation
- GCP VM hardened baseline
- secret manager/Vault access model
- coordinator DB/state store
- provider API credentials (least privilege)
- job/lease schema and audit log sink
