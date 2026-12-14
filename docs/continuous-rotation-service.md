# Continuous Rotation Service — 24/7 monitoring with rotating leadership (2026-12-13)

Operator-requested production-style service (dev lab): continuous fleet
assessments with **always exactly one leader** (`worker_mgmt` Runner A or
one eligible remote VM) and automatic leader rotation every 2–3 hours,
running until manually stopped. Implemented and started live 2026-12-13;
the first unattended rotation tick was proven the same day (below).

> **Redesign same day (primary-only model):** the first version had the
> leader SSH-probe every VM every ~2 min. Probes reset InstaBox idle
> timers, so all VMs stayed awake together and would all hit the ~8 h
> session maximum simultaneously — after which every VM sits in cooldown
> and nobody is awake to wake anyone. The service was therefore restarted
> in the model below: **one primary awake at a time** in 2–3 h shifts
> (well under any 8 h session cap), all other VMs left to auto-pause,
> fleet status assessed **passively via Tailscale only** (no SSH probes,
> no wake episodes), the single deliberate wake happening at shift change
> via the existing rotation wake, and the primary running a bounded
> activity keeper so it does not idle-pause mid-shift.

## Architecture (existing mechanisms only)

Per host, three detached processes (`setsid nohup`, started by the operator):

| Host | Monitor loop | Rotation driver | Activity keeper |
|---|---|---|---|
| Runner A `worker_mgmt` (`instabox-linux-workspace`) | `infra.py monitor run --active-controller --leadership --leadership-wait --no-probe --tailscale-evidence --no-wake` | `rotation_driver.py` | `activity_keeper.py` |
| `brave_galaxy`, `quick_forest`, `sleepy_crane`, `warm_brook` | same, from `~/fleetmon/` | same, from `~/fleetmon/` | same, from `~/fleetmon/` |

- **Monitor loop (standby-capable, passive):** with `--leadership-wait`
  the loop polls the existing controller-lease acquire and does **no**
  monitoring work until it holds leadership. Startup standby polls every
  60 s (near-idle guests must stay near-idle; frequent DB polls are
  network activity that could reset idle timers); after an actual
  leadership loss it polls every 10 s (that guest just led and is awake).
  As leader it runs **classify-only** (`--no-probe`): no SSH probes to any
  VM, no OS/runtime collection, classification from passive Tailscale
  evidence (`--tailscale-evidence`: `tailscale status --json` read on the
  leader host, sends no traffic to guests) — alive → `AVAILABLE`,
  offline+idle-pause-possible → `SLEEPING` (paused, not failure),
  `ssh_state=skipped`. Wake episodes are disabled in the loop
  (`--no-wake`); the only wake in the system is the rotation wake at
  shift change. On leadership loss it returns to standby instead of
  exiting — with a 6 s initial delay so the incoming leader's standby
  wins the released lease first. Without `--leadership-wait` behaviour
  is unchanged (fail-closed exit).
- **Activity keeper** (`scripts/activity_keeper.py`, new): polls the
  lease holder every 30 s; **only on the leader host** it runs the repo's
  bounded activity agent (10% of one core, 256 MiB held, 170 min per
  start, hard caps 25%/512/180), stopping it within one poll of losing
  leadership. This plus the loop's constant heartbeat/DB traffic is what
  keeps the primary from idle-pausing mid-shift. (Phase B showed a much
  lighter 2%/64 MiB load alone did *not* prevent auto-pause, so this is
  empirical — see Limitations.)
- **Rotation driver** (`scripts/rotation_driver.py`): every 60 s it
  reads the persisted `rotation_state` + lease holder. Only the driver
  on the host that **currently holds leadership**, and only when the
  persisted deadline has passed, executes one step via the existing CLI
  (`rotation run --execute --wake-policy NEXT_CANDIDATE
  --transfer-timeout-seconds 300`), which does least-used/no-repeat
  candidate selection, at most one wake (the incoming primary, woken by
  one SSH trigger from the outgoing leader), fenced handover, history
  append, and persists the next 2–3 h deadline.
  Drivers on non-leader hosts only poll DB state. Single-instance flock
  per host; SIGTERM exits cleanly.
- **Candidate pool:** the four eligible remote VMs rotate among
  themselves (`vm_lin` hard-excluded as Runner B; `worker_mgmt` is never
  a candidate because it is the local node — after the first handover,
  rotation cycles brave/quick/sleepy/warm). Runner A remains a standby:
  it re-acquires leadership automatically if every remote lease lapses
  (e.g. all guests auto-paused past lease TTL).
- **Auto-pause interplay:** secondaries are never probed or woken by the
  leader, so they idle-pause ~30 min after their last real activity and
  their processes freeze with the guest (their slow polls simply stop
  mattering while frozen; on resume they continue). At shift change the
  rotation wake resumes exactly the incoming primary before transfer;
  its standby then acquires within the 300 s transfer window. If a
  primary nevertheless pauses mid-shift, its lease expires after 300 s
  and the Runner A anchor standby (workspace host, observed awake for
  days unlike the guest VMs) acquires and its driver rotates onward at
  the already-passed deadline — self-healing, at the cost of Runner A
  briefly leading.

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

## Primary-only restart (same day, ~14:27–14:51Z)

The SSH-probing service was stopped on all hosts (lease released cleanly)
and restarted in the primary-only model above (classifier Tailscale-only
branch; `ssh_state=skipped` is the constraint-safe no-probe marker).
Restart churn burned generations 10–14 (standbys correctly failover-
acquired during gaps); the final leader is **Runner A gen 15** with
persisted state aligned (`current_controller=worker_mgmt`, generation 15,
deadline preserved 15:47:23Z). Verified after restart: warm/brave/quick/
sleepy standbys waiting, activity agent running **only** on Runner A,
leader cycles persist Tailscale-classified rows (`guest_evidence=alive`,
`ssh_state=skipped`) with zero SSH probes and zero wake episodes.
Secondary idle-pause is expected ~30 min after their last management
SSH (passive Tailscale peer state is the check — do not SSH them to
verify, that resets the very timer being observed).

### Tick proofs and race fixes (15:47Z and 16:14Z)

- **Tick 1 FAILED (history id 7, 15:53:35Z):** at the 15:47:23Z deadline
  the leader driver woke nothing (`wake_attempted=false`) because the
  selected candidate (brave) had a fresh Tailscale-classified
  `AVAILABLE` row — but Tailscale `Online` lags freezes, and brave was
  in fact paused, so it could not acquire; the ex-leader's loop meanwhile
  reacquired gen 16 after only 6 s, the 300 s takeover wait timed out,
  and the abort rescheduled (next 17:57:24Z at that point). Two fixes:
  (1) `rotation.readiness` now returns `tailscale_only_evidence` for
  `ssh_state=skipped` rows — shift change always wake-probes the
  candidate via one SSH; (2) ex-leader reacquire initial delay 6 s → 90 s
  (exceeds the 60 s startup poll cadence).
- **Polls do not block pause (measured):** sleepy_crane monotonic
  `/proc/uptime` advanced 1868 s vs 2125 s wall over 15:26:43→16:02:08Z
  with no SSH contact — it froze ~15:58Z, ~30 min after its last SSH,
  despite 30–60 s DB polls. Secondaries do go idle in this model.
- **Tick 2 SUCCEEDED (history id 8, 16:14:42Z):** deadline test-forced
  +120 s; selected quick_forest was wake-probed (`wake_attempted=true`),
  but brave's standby won the released lease race (gen 18). Execute now
  persists the **actual** takeover holder as `current_controller`
  (history detail records `selected_candidate` + `actual_controller`),
  and persisted state was aligned to brave_galaxy/gen 18 with next
  deadline 18:32:11Z. Runner A's keeper stopped its agent on loss;
  brave's keeper started its agent on acquire; Runner A's monitor
  returned to standby. Exactly one leader throughout; the selected-but-
  not-acquired candidate (quick) simply stays standby for a later shift.

## Status commands

```bash
# Who leads, generation, expiry (read-only):
python3 scripts/infra.py leadership status
python3 scripts/infra.py rotation status

# Runner A process/log tails:
tail -f state/monitor-24x7.log state/rotation-driver.log state/activity-keeper.log
pgrep -a -f "infra.py monitor run|rotation_driver|activity_keeper"

# Candidate <node> (SSH as its ibssh user — note: this wakes/resets that
# guest's idle timer; prefer passive Tailscale checks from Runner A):
pgrep -a python3
tail -f ~/fleetmon/logs/monitor.log ~/fleetmon/logs/rotation-driver.log ~/fleetmon/logs/activity-keeper.log

# Passive fleet view without touching guests (from Runner A):
tailscale status
```

## Stop commands (manual stop, service-wide)

Drivers first (so no new rotation can start), then keepers (stops any
activity agent), then monitors. A rotation step already executing in a
driver child CLI finishes on its own (≤ transfer timeout); stop monitors
afterwards.

```bash
# Runner A:
kill $(cat state/rotation-driver.pid)
kill $(cat state/activity-keeper.pid)
kill $(cat state/monitor-24x7.pid)

# Each candidate (SSH): kill $(cat ~/fleetmon/logs/rotation-driver.pid)
#                      kill $(cat ~/fleetmon/logs/activity-keeper.pid)
#                      kill $(cat ~/fleetmon/logs/monitor.pid)
```

Stopping the current leader's monitor releases its lease cleanly; the
next standby acquires within its poll interval (≤60 s startup / ≤10 s
after leading) — so to stop the *service*, stop
drivers/keepers/monitors on **all five** hosts. Restart = re-run the start
commands in Architecture (source the three env files first; candidate
start commands `cd ~/fleetmon`).

## Layout on candidates

`~/fleetmon/` = `scripts/` (current repo scripts), `secrets/` (three
Neon env files + SSH key/`known_hosts`, mode 0600), `inventory/`,
`state/` (flock files), `logs/` (`monitor.log`, `rotation-driver.log`,
`activity-keeper.log`, pid files). User-site `psycopg` + `pyyaml`
installed; Tailscale present on all guests and used passively by the
leader. Runner A runs from the repo checkout; logs/PIDs under `state/`
(gitignored).

## Limitations

- **No service manager:** processes are detached `nohup` jobs, not
  systemd units. A host reboot (or guest auto-pause frozen past lease
  TTL, after which a standby takes over) stops that host's trio until
  restarted with the commands above. No auto-restart supervision.
- **Runner A is the tilting point:** if the workspace host itself goes
  down/pauses for >300 s, a remote standby takes over (good), but
  Runner A's pair stays down until the host returns.
- **Rotation interval** is the persisted randomised 2–3 h schedule;
  selection is least-used/no-immediate-repeat over the four candidates.
  History row ids 1–6 predate/scope this service (Phases D/E + first tick).
- **Wake behaviour:** the loop never wakes anyone (`--no-wake`); the
  only wake is rotation's single bounded candidate wake at shift change.
  A provider-stopped VM is classified from evidence like any other and
  is never SSH-probed in this model (so `provider_stopped` SSH-gateway
  detection is not exercised — Tailscale-offline + idle-pause-possible
  reads `SLEEPING`).
- **Primary idle-pause prevention is empirical:** 10%/256 MiB activity
  plus constant DB/network traffic *should* keep the primary awake, but
  Phase B proved light internal activity alone does not reset InstaBox's
  idle timer. If a primary pauses mid-shift anyway, failover relies on
  the Runner A anchor standby (workspace host) acquiring after lease
  expiry and rotating onward; a paused primary's own processes resume
  frozen and rejoin as standby when rotation wakes it for a later shift.
- **Tailscale evidence lag:** control-plane `Online` can lag a guest
  freeze (Phase B observed `Online=True` persisting through a freeze
  with `LastSeen` static), so secondary `SLEEPING` classification may
  trail the real pause by some minutes. Availability here means
  "guest present on the tailnet", not SSH/Docker health (not collected
  in no-probe mode).
- **8 h session assumption:** shifts are 2–3 h and paused guests are
  assumed not to burn session/cooldown time while suspended; if the
  provider instead counts wall-clock since creation, a VM could still
  hit its cap while paused — in that case it would fail its rotation
  wake and the ex-leader's driver abort path reschedules/keeps the
  current leader, which the operator would need to resolve by creating
  a fresh replacement VM (out of scope here).
- Recovery *execution* remains disabled everywhere (separate,
  simulation-only CLI; never invoked by this service). Recovery jobs
  remained 0 at first-tick verification.

## Overnight freeze 2026-12-13/14 — root cause and self-SSH keepalive fix

**Incident.** Brave led gen 18 from 16:14Z and froze ~17:02–17:07Z
(Tailscale LastSeen for all four guests clustered 17:07–17:09Z; latest
rows stopped ~17:01Z) **despite its keeper agent running** (pid 10619,
guest-time elapsed 2222 s measured after thaw). Runner A's sandbox also
auto-paused ~17:0xZ until ~01:17Z (~8.25 h). On resume Runner A acquired
gen 20, its driver executed the overdue tick (history id 9,
`brave_galaxy -> warm_brook`, gen 20→21, warm woken 01:18:14Z, acquired
01:19:20Z). Before that, warm's gen-21 monitor wrote **zero**
observations: its DB connection had died during the freeze and the loop
retried the same dead connection forever (`connection is closed`).

**Root cause.** Outbound DB polling and agent CPU/memory load do **not**
reset a guest's idle-pause timer. The only signal proven to reset/resume
a guest is an *inbound* SSH connection (the earlier probing model kept
guests awake; rotation wake-probes resume them). Hairpin feasibility was
tested on warm (warm→itself via `ssh.instabox.sh:2222` with the deployed
automation key): `self-ssh-ok`, rc=0.

**Fixes (this commit).**

1. **Keeper self-SSH keepalive** (`activity_keeper.py`): while leader,
   the keeper SSHes *its own guest* (`true`, deployed
   `secrets/ssh/automation_ed25519` + `secrets/ssh/known_hosts`,
   `BatchMode=yes`) every `--keepalive-seconds` (default 300; subprocess
   timeout `--keepalive-timeout` 40). Self-connection is resolved from
   the registry (`metadata.instabox_name == hostname`, ssh-type,
   non-localhost only; Runner A resolves to *disabled* — its registry
   connection is local). Standbys never self-SSH, so paused secondaries
   are never woken by it. First attempt fires immediately on becoming
   leader.
2. **Monitor store reconnect** (`infra.py`): a cycle failure now closes
   and recreates the monitoring store connection before backoff, so a
   thawed guest recovers instead of spinning on a dead connection.
3. **Rotation holder mapping** (`rotation.py`): takeover holder→node
   matching is now `instabox-`-prefix-insensitive. Runner A's hostname
   `instabox-linux-workspace` vs registry `instabox_name=linux-workspace`
   previously mis-recorded `actual_controller` (history id 10 recorded
   `brave_galaxy` while Runner A held gen 24). `rotation.py` is invoked
   one-shot by the driver, so deploying it needed no process restarts.

**Deployment.** `infra.py` + `activity_keeper.py` copied to all four
guests' `~/fleetmon/scripts/`; monitors/keepers restarted (brave ~01:33Z,
quick ~01:37Z, sleepy ~01:39Z, warm 01:40Z — Runner A grabbed gen 22 in
warm's restart gap; Runner A then restarted with a 70 s gap so a guest
took leadership: brave gen 23 at 01:41:05Z). `rotation.py` deployed to
all guests afterwards (no restarts).

**Proof (no external SSH to brave after 01:44:30Z).** Passive DB watch
only: brave stayed gen 23, lease `renewed_at` advancing and
`node_health_latest` cycling at 02:03Z, 02:12Z and 02:21Z — past the
~35 min idle threshold with no external contact. Brave's keeper log
shows **24× self-SSH keepalive rc=0** at 300 s intervals; agent pid 11115
ran 7409 s guest-time and stopped cleanly on leadership loss
(`stopping agent ... (not leader)`). The 03:43:51Z tick then executed
unattended from brave's driver (history id 10, 03:44:43Z, succeeded,
gen 23→24, wake attempted; selected candidate brave because persisted
`current_controller` was still stale `warm_brook`/gen 21 — the shipped
mismatch tolerance then recorded the actual holder). Runner A's standby
won the released lease (60 s startup poll vs brave's 90 s after-loss
delay); Runner A leads gen 24 and is writing rows. Next tick persisted:
**2026-12-14 06:26:54Z**. Persisted `current_controller=brave_galaxy`
still lags the actual leader (gens 22–24 were standby-acquired, not
rotation transfers); the next successful tick re-syncs it via fix 3.

**Tests.** Keeper 8 tests (5 new: resolution, localhost refusal, argv,
due logic); keeper+rotation 50 PASS; full `tests/run_all.sh` PASS;
gated rotation integration PASS on disposable `postgres:16` at
`127.0.0.1:15432` (container removed after). Caveat: the 300 s keepalive
interval is empirically proven only for brave's ~2 h shift; secondaries
still freeze by design when not leader.
