# Node Configuration Schema

Host vars (`inventory/host_vars/<host>.yml`):

```yaml
server_role: compute            # human label, not scheduler truth
role_confirmed: false
node:
  enabled: true
  maintenance: false
  workload_eligible: true
  ansible_runner_eligible: true
  labels: [general, compute]
  preferred_workloads: []
  runtimes: [docker]            # future: [docker, podman]
  resources:
    cpu_cores: 4
    memory_mb: 7964
    root_disk_gb: 16
    data_disk_gb: 20
  availability:
    provider: instabox
    idle_pause_possible: true
    always_on_required: false
    wake_method: ssh-or-provider-api
  reservations: {}
  notes: ""
```

Policy files under `policies/workloads/` define workload requirements separately.
