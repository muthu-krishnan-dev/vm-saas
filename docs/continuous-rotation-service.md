# Continuous Rotation Service — 24/7 monitoring with rotating leadership (2026-12-13)

Operator-requested production-style service (dev lab): continuous fleet
assessments with **always exactly one leader** (`worker_mgmt` Runner A or
one eligible remote VM) and automatic leader rotation every 2–3 hours,
running until manually stopped. Implemented and started live 2026-12-13;
the first unattended rotation tick was proven the same day (below).

## Architecture (existing mechanisms only)

Per host, two detached processes (`setsid nohup`, started by the operator):

| Host | Monitor loop | Rotation driver |
|---|---|---|
| Runner A `worker_mgmt` (`instabox-linux-workspace`) | `infra.py monitor run --active-controller --leadership --leadership-wait` | `rotation_driver.py` |
| `brave_galaxy`, `quick_forest`, `sleepy_crane`, `warm_brook` | same, from `~/fleetmon/` | same, from `~/fleetmon/` |

- **Monitor loop (standby-capable):** with `--leadership-wait` the loop
  polls the existing controller-lease acquire every 5 s and does **no**
  monitoring work until it holds leadership. As leader it runs the
  normal fleet loop (all target nodes, wake episodes enabled by default
  policy `episode`). On leadership loss (heartbeat fenced out) it
  returns to standby instead of exiting — with a 6 s initial delay so
  the incoming leader's standby wins the released lease first. Without
  `--leadership-wait` behaviour is unchanged (fail-closed exit).
- **Rotation driver** (`scripts/rotation_driver.py`, new): every 30 s it
  reads the persisted `rotation_state` + lease holder. Only the driver
  on the host that **currently holds leadership**, and only when the
  persisted deadline has passed, executes one step via the existing CLI
  (`rotation run --execute --wake-policy NEXT_CANDIDATE`), which does
  least-used/no-repeat candidate selection, at most one wake, fenced
  handover, history append, and persists the next 2–3 h deadline.
  Drivers on non-leader hosts only poll DB state. Single-instance flock
  per host; SIGTERM exits cleanly.
- **Candidate pool:** the four eligible remote VMs rotate among
  themselves (`vm_lin` hard-excluded as Runner B; `worker_mgmt` is never
  a candidate because it is the local node — after the first handover,
  rotation cycles brave/quick/sleepy/warm). Runner A remains a standby:
  it re-acquires leadership automatically if every remote lease lapses
  (e.g. all guests auto-paused past lease TTL).
- **Auto-pause interplay (existing behaviour):** a paused guest freezes
  its standby/driver processes with the VM; the current leader's probes
  and the rotation wake (`NEXT_CANDIDATE`, one bounded wake) resume the
  selected candidate before transfer, and the leader's wake episodes
  resume paused targets during monitoring.

## First live tick (proof it runs unattended)

Started 2026-12-13 ~13:38Z: Runner A monitor acquired gen 8; all four
candidate standbys waiting (`lease_held`, zero writes); all five drivers
polling. Only the **first** deadline was test-controlled (set to +90 s,
Phase D precedent); the tick itself was fully automatic:

- 13:45:40Z deadline passes; Runner A driver executes rotation.
- 13:46:17Z history id 6: `worker_mgmt → warm_brook`, gen 8→9,
  `succeeded`, `wake_attempted=false` (fresh evidence from the leader's
  own fleet cycle). Next deadline persisted: 15:47:23Z (natural 2–3 h).
- Warm_brook standby acquired gen 9 and immediately ran fleet cycles
  (`nodes=6`, then per-node cycles); Runner A's loop logged
  `leadership lost (lease_lost); returning to standby` and kept waiting.
- Verified 13:49–13:50Z: all 10 processes alive (5 hosts × monitor +
  driver), exactly one leader (warm_brook gen 9, heartbeat rolling),
  all latest rows fresh, recovery jobs 0 (recovery execution is never
  invoked by monitor or driver).

## Status commands

```bash
# Who leads, generation, expiry (read-only):
python3 scripts/infra.py leadership status
python3 scripts/infra.py rotation status

# Runner A process/log tails:
tail -f state/monitor-24x7.log state/rotation-driver.log
pgrep -a -f "infra.py monitor run|rotation_driver"

# Candidate <node> (SSH as its ibssh user): processes + log tails:
pgrep -a python3
tail -f ~/fleetmon/logs/monitor.log ~/fleetmon/logs/rotation-driver.log
```

## Stop commands (manual stop, service-wide)

Drivers first (so no new rotation can start), then monitors. A rotation
step already executing in a driver child CLI finishes on its own
(≤ transfer timeout); stop monitors afterwards.

```bash
# Runner A:
kill $(cat state/rotation-driver.pid)
kill $(cat state/monitor-24x7.pid)

# Each candidate (SSH): kill $(cat ~/fleetmon/logs/rotation-driver.pid)
#                      kill $(cat ~/fleetmon/logs/monitor.pid)
```

Stopping the current leader's monitor releases its lease cleanly; the
next standby acquires within ~5 s — so to stop the *service*, stop
drivers/monitors on **all five** hosts. Restart = re-run the start
commands in Architecture (source the three env files first; candidate
start commands `cd ~/fleetmon`).

## Layout on candidates

`~/fleetmon/` = `scripts/` (current repo scripts), `secrets/` (three
Neon env files + SSH key/`known_hosts`, mode 0600), `inventory/`,
`state/` (flock files), `logs/` (`monitor.log`, `rotation-driver.log`,
pid files). User-site `psycopg` + `pyyaml` installed. Runner A runs from
the repo checkout; logs/PIDs under `state/` (gitignored).

## Limitations

- **No service manager:** processes are detached `nohup` jobs, not
  systemd units. A host reboot (or guest auto-pause frozen past lease
  TTL, after which a standby takes over) stops that host's pair until
  restarted with the commands above. No auto-restart supervision.
- **Runner A is the tilting point:** if the workspace host itself goes
  down/pauses for >300 s, a remote standby takes over (good), but
  Runner A's pair stays down until the host returns.
- **Rotation interval** is the persisted randomised 2–3 h schedule;
  selection is least-used/no-immediate-repeat over the four candidates.
  History row ids 1–6 predate/scope this service (Phases D/E + first tick).
- **Wake behaviour is the monitor's default** (`episode`): the leader
  may wake auto-paused fleet VMs while assessing them, and rotation
  wakes at most one candidate per handover under the global mutex.
- Recovery *execution* remains disabled everywhere (separate,
  simulation-only CLI; never invoked by this service). Recovery jobs
  remained 0 at first-tick verification.
