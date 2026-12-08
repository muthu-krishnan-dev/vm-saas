# Architecture

## Principle
All InstaBox VMs are generic compute resources in one pool. No permanent per-VM app role. Workload placement is policy-driven (future scheduler), not hardcoded.

## Layers
1. **Application runtime**: containers/workloads on eligible nodes (none deployed now).
2. **Workload scheduling (future)**: Nomad/control plane decides placement using labels/resources/constraints.
3. **Infrastructure configuration**: Ansible (idempotent, versioned in Git) configures nodes; does not act as runtime scheduler.
4. **Monitoring/coordination (future)**: always-on GCP coordinator triggers approved automation; not a runtime dependency.
5. **Management interfaces**: laptop/WSL, any eligible Ansible runner, or future GCP runner.

## Node model
- Capabilities: what node can run (docker runtime, cpu/mem/disk).
- Labels: metadata (`general`, `management`, `ansible-runner`, future `stateful`, `high-memory`).
- Eligibility/constraints: `enabled`, `workload_eligible`, `maintenance`.
- Preferences: `preferred_workloads` / policy preferred labels.
- Runtime state: discovered facts (containers/services), never treated as identity.

## Current inventory (discovered 2026-12-08)
6 reachable Debian 13.7 VMs, 4 vCPU / ~8GB RAM / 16GB root / 20GB data, Docker 29.8.2 + Compose v5.6.0, no containers/images/volumes. `worker_mgmt` is current on-demand controller (linux-workspace). `vm_lin` added as generic unassigned compute node.

## Controller independence
No application runtime depends on Ansible controller. Controller offline => existing workloads keep running; only config execution unavailable. Config/secrets must be recoverable outside controller.
