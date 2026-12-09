# Current Infrastructure (discovered 2026-12-08, read-only)

## Scope
6 InstaBox VMs reachable over SSH gateway; all Ansible-managed in static inventory.

| Host | InstaBox name | ID | Role/label (current) | OS | CPU/RAM | Disk | Docker/Compose | Containers | Tailscale | Uptime (snapshot) |
|---|---|---|---|---|---:|---:|---|---|---|---:|
| worker_mgmt | linux-workspace | m_agreuihup4lcddtk2l5zwifvfe | management/controller, generic compute+runner | Debian 13.7 | 4 / 7.8Gi | 16G root 34%, 20G data 22% | 29.8.2 / v5.6.0 | none | 100.73.14.117 | 11h52m |
| quick_forest | instabox-quick-forest-3791 | unknown | generic compute+runner (placeholder app pref) | Debian 13.7 | 4 / 7.8Gi | 16G 34%, 20G 21% | 29.8.2 / v5.6.0 | none | 100.84.29.32 | 8h18m |
| brave_galaxy | instabox-brave-galaxy-1363 | unknown | generic compute+runner (placeholder app pref) | Debian 13.7 | 4 / 7.8Gi | 16G 34%, 20G 21% | 29.8.2 / v5.6.0 | none | 100.77.234.96 | 2h14m |
| sleepy_crane | instabox-sleepy-crane-7940 | unknown | generic compute+runner (placeholder db pref) | Debian 13.7 | 4 / 7.8Gi | 16G 34%, 20G 21% | 29.8.2 / v5.6.0 | none | 100.103.94.81 | 2h42m |
| warm_brook | instabox-warm-brook-3886 | unknown | generic compute+runner (placeholder worker pref) | Debian 13.7 | 4 / 7.8Gi | 16G 34%, 20G 22% | 29.8.2 / v5.6.0 | none | 100.79.255.43 | 3h51m |
| vm_lin | instabox-vm-lin | unknown | generic compute+runner (unassigned) | Debian 13.7 | 4 / 7.8Gi | 16G 34%, 20G 21% | 29.8.2 / v5.6.0 | none | 100.104.255.93 | 41m |

## Observations
- No running containers/images/volumes observed.
- Docker/Compose present on all nodes; Podman not installed.
- SSH gateway access works for all 6; dynamic Instabox API inventory currently sees only controller.
- Memory healthy on all nodes (available ~6.5-7.3Gi). No swap pressure observed.
- Xvnc localhost:5901 observed on some nodes (instabox image default); no public app ports observed.
- Existing Ansible controller is `worker_mgmt` (on-demand, may pause).

## Gaps / risks
- No off-controller backup of repo/secrets.
- InstaBox per-VM IDs/API keys not fully recorded.
- Legacy role groups remain as compatibility preferences only; should not be treated as fixed app placement.
