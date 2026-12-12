# Activity Trial Record — warm_brook (2026-12-12, Phase B executed)

Live single-VM activity experiment per `docs/rotation-experiment.md` §5,
executed 2026-12-12 on operator instruction ("then do that"). Target:
`warm_brook` only. No other VM contacted; `vm_lin` untouched; 0 recovery
jobs throughout; VM left running at the end (endpoint check resumed it).

## Verdict

**Did not prevent auto-pause.** At 2% of one CPU core + 64 MiB held
memory, the guest's monotonic clock froze for ~18.2 min during the trial —
the signature of the provider suspending the VM at ~T+31 min despite
continuous internal activity — and normal pause returned after the agent
stopped (onset ~T+32 min post-stop). Internal CPU/memory activity at this
level does **not** reset InstaBox's inactivity timer. One trial, one load
level; higher loads are untested (see Limitations).

## Timeline (UTC, 2026-12-12)

| Time | Event |
|---|---|
| 16:35:50 | Pre-trial DB-only checks: `warm_brook` REGISTERED/enabled/eligible; latest row stale `AVAILABLE` from 06:02:19Z (auto-paused); 0 recovery jobs; no controller lease; no monitor/activity processes |
| 16:37:23 | Baseline `monitor check --os --runtime --provider-state`: `AVAILABLE`/`ok` (SSH resumed it), Docker 29.8.2, mem 477 MB, root 34%; provider state `unknown` (ambient-key `instabox ls` sees only the controller machine, not `warm_brook`) |
| 16:37:53 | Guest baseline via the start SSH: up 4:45, `/proc/uptime` = 17141.48, load 0.00 |
| 16:37:57 | Activity agent started on the VM (pid 3756): `--duration-minutes 90 --cpu-percent 2 --memory-mb 64`; initial RSS 80,540 KB |
| 16:42:29–17:22:29 | Passive Tailscale polls every 120 s (no SSH, no traffic sent by us): `Online=True` at all 21 polls — **later shown unreliable** (see Evidence) |
| 17:27:20 | First SSH since baseline (stop): agent still running; **guest monotonic had advanced only ~18 min less than wall** (below); stop accepted, state file removed |
| 17:27:25 | Guest: up 5:16, `/proc/uptime` = 19019.00, load ~0 |
| 17:33–18:06 | Post-stop passive Tailscale polls: still `Online=True`, `LastSeen` frozen at 17:20:00.1Z |
| 18:06:35 | Endpoint SSH: `/proc/uptime` = 20955.63 → monotonic delta since 17:27:25 is 1936.6 s vs 2350 s wall (**~413 s frozen**); pause onset ≈17:59:42Z (T+32 min after stop) |
| 18:06:39 | Endpoint `monitor check`: `AVAILABLE` (resumed by SSH, as expected); VM left running, trial files removed from the VM (`~/activityexp` deleted) |

## Evidence

Primary signal is guest monotonic time (`/proc/uptime`), which freezes
while the provider suspends the guest and which no SSH from us can fake:

- **Trial window:** uptime 17141.48 (16:37:53) → 19019.00 (17:27:25):
  Δ = **1877.5 s** over 2972 s wall → **~1094.5 s (18.2 min) frozen**.
  Freeze end = resume by the stop SSH (~17:27:20), so onset ≈ **17:09Z,
  T+31 min** after agent start (last external activity 16:37:53; internal
  agent activity thereafter did not reset the timer).
- **Agent's own accounting agrees:** elapsed (monotonic) 1869.4 s,
  18,063 slices, spin 36.2 s, CPU 37.8 s ≈ 2% of its *awake* elapsed —
  the process simply froze with the guest and finished after resume.
  Actual consumption at stop: RSS 80.6 MB (max 80.5 MB) for the 64 MiB
  hold + interpreter; no memory pressure (guest had ~7.5 GB free).
- **Post-stop window:** uptime Δ 1936.6 s over 2350 s wall → **~413 s
  frozen**, onset ≈17:59:42Z = T+32 min after the stop SSH — i.e. normal
  ~30 min inactivity pause returned once internal activity ceased.
- **Tailscale evidence proved unreliable here:** `Online=True` at every
  poll including deep inside both frozen intervals, and `LastSeen`
  stayed at 06:49:19.1Z through the whole trial (then jumped to
  17:20:00.1Z, inside the first freeze). Do not use this peer flag alone
  to claim a guest is awake. Passive provider `ls` was unavailable for
  this VM under the Runner A ambient key (sees only the controller).

## Limitations / what this does not show

- Single trial at 2% CPU / 64 MiB. It does not test higher loads (up to the
  agent caps 25% / 512 MiB), nor whether the provider keys on network/SSH
  activity, disk, or a CPU threshold above 2%.
- Freeze onsets are reconstructed from monotonic arithmetic anchored at
  SSH samples (±~1 min), not from a provider state-transition log (no
  per-VM provider API access from Runner A in this trial).
- The ~8 h session limit / cooldown behaviour was not approached
  (guest uptime 5:49 at endpoint could include prior awake time; suspend
  excluded) and remains unvalidated. Internal activity should not be
  assumed to affect it.
- Consequence for rotation: a candidate VM cannot be kept awake by the
  activity agent at this load; rotation handovers must budget a real wake
  (SSH resume) for sleeping candidates — exactly what the
  `NEXT_CANDIDATE` policy permits, unchanged.
