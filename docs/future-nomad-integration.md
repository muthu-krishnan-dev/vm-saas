# Future Nomad Integration (Design Only - not installed)

## Why
Nomad can schedule Docker workloads across generic pool nodes using constraints/resources/health checks.

## Prerequisites
- Stable baseline on all nodes; Docker validated.
- Decide always-on quorum (Nomad servers need stable control plane; do not place servers on sleep-prone nodes).
- Networking/service discovery plan (Consul optional or Nomad-native patterns).
- Persistent storage plan for stateful services.
- Backup/restore tested.
- InstaBox sleep behavior confirmed; no auto-sleep for active Nomad clients/servers.

## Proposed layout
- 2-3 always-on control nodes (can be GCP + InstaBox always-on) run Nomad servers.
- Eligible compute nodes run Nomad clients when awake/eligible.
- Node meta/labels map from `node.labels` inventory metadata.

## Drivers
- Docker task driver: mature, first-class.
- Podman: verify current Nomad driver/plugin status and limitations before adoption; do not assume parity.

## Stateful workloads
- Prefer managed/external storage or pinned always-on node with backup/replication.
- Distinguish restart on another node vs data migration/reattach/restore.

## Migration phases
1. Read-only inventory labels + baseline.
2. Install Nomad on canary control/client pair (approved later).
3. Run stateless test job.
4. Add constraints/health checks.
5. Evaluate autoscaling (app first, infra second).
