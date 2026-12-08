#!/usr/bin/env bash
# Ensure every remote sandbox in the dynamic inventory is running before Ansible
# connects, routing each lifecycle call through that host's own API key.
# Explicitly handles every lifecycle state, so behaviour does not depend on any
# side effect an SSH connection may or may not have.
#
# Non-destructive: only wake/resume/start. Never stops, restarts or deletes.
# Exit codes: 0 all running, 2 something unavailable/failed, 3 blocked by cooldown.
#
# Env:
#   IBX_WAKE_MODE=auto|off     off skips this preflight entirely (default auto)
#   IBX_WAIT_COOLDOWN=1        wait out a max-run cooldown, then retry (default 1)
#   IBX_MAX_COOLDOWN_WAIT=7200 cap the cooldown wait in seconds; 0 = no cap
#   IBX_COOLDOWN_BUFFER=10     extra seconds after cooldown before retrying
#   IBX_WAKE_TIMEOUT=180       per-host seconds to reach running
#   IBX_WAKE_POLL=5            seconds between state polls
#   DRY_RUN=1                  print planned actions, change nothing
set -uo pipefail
cd /data/home/infra-management || exit 1

[ "${IBX_WAKE_MODE:-auto}" = "off" ] && { echo "ensure-running: disabled (IBX_WAKE_MODE=off)"; exit 0; }
DRY_RUN="${DRY_RUN:-0}"
WAIT_COOLDOWN="${IBX_WAIT_COOLDOWN:-1}"
TIMEOUT="${IBX_WAKE_TIMEOUT:-180}"
POLL="${IBX_WAKE_POLL:-5}"
COOLDOWN_BUFFER="${IBX_COOLDOWN_BUFFER:-10}"
MAX_COOLDOWN_WAIT="${IBX_MAX_COOLDOWN_WAIT:-7200}"
now() { date +%s; }

mapfile -t ROWS < <(
  python3 inventory/instabox_dynamic.py --list 2>/dev/null \
    | jq -r '._meta.hostvars | to_entries[]
             | select(.value.ansible_connection == "ssh")
             | [.value.instabox_id, (.value.instabox_key_file // "")] | @tsv'
)

if [ "${#ROWS[@]}" -eq 0 ]; then
  echo "ensure-running: no remote dynamic hosts (the key sees only the controller, or the filter excludes all)"
  exit 0
fi

rc=0
for row in "${ROWS[@]}"; do
  IFS=$'\t' read -r id keyfile <<<"$row"
  if [ -n "$keyfile" ] && [ ! -r "$keyfile" ]; then
    echo "FAIL     $id: key file not readable ($keyfile)"
    rc=2; continue
  fi
  ibx() {
    if [ -n "$keyfile" ]; then
      INSTABOX_API_KEY="$(cat "$keyfile")" instabox "$@"
    else
      instabox "$@"
    fi
  }

  deadline=$(( $(now) + TIMEOUT ))
  while :; do
    if ! data="$(ibx get "$id" --json 2>/dev/null)"; then
      echo "FAIL     $id: not visible with its key (needs machines:read)"
      rc=2; break
    fi
    state="$(jq -r '.state // "unknown"' <<<"$data")"
    cooldown="$(jq -r '.cooldownUntil // empty' <<<"$data")"

    case "$state" in
      running)
        echo "OK       $id: running"; break ;;
      paused|pausing)
        if [ -n "$cooldown" ]; then
          cd_epoch="$(date -d "$cooldown" +%s 2>/dev/null || echo 0)"
          if [ "$cd_epoch" -gt "$(now)" ]; then
            if [ "$WAIT_COOLDOWN" = "1" ]; then
              sleep_s=$(( cd_epoch - $(now) + COOLDOWN_BUFFER ))
              if [ "$MAX_COOLDOWN_WAIT" -gt 0 ] && [ "$sleep_s" -gt "$MAX_COOLDOWN_WAIT" ]; then
                echo "BLOCKED  $id: cooldown until $cooldown exceeds IBX_MAX_COOLDOWN_WAIT=${MAX_COOLDOWN_WAIT}s"
                rc=3; break
              fi
              echo "WAIT     $id: max-run cooldown until $cooldown, sleeping ${sleep_s}s then retrying"
              sleep "$sleep_s"
              deadline=$(( $(now) + TIMEOUT ))
              continue
            fi
            echo "BLOCKED  $id: max-run cooldown until $cooldown (IBX_WAIT_COOLDOWN=1 to wait)"
            rc=3; break
          fi
        fi
        if [ "$DRY_RUN" = "1" ]; then echo "DRY      $id: would wake (paused)"; break; fi
        echo "WAKE     $id: paused -> wake"
        ibx wake "$id" >/dev/null 2>&1 || true
        ;;
      suspended)
        if [ "$DRY_RUN" = "1" ]; then echo "DRY      $id: would resume (suspended)"; break; fi
        echo "RESUME   $id: suspended -> resume"
        ibx resume "$id" >/dev/null 2>&1 || true
        ;;
      stopped)
        if [ "$DRY_RUN" = "1" ]; then echo "DRY      $id: would start (stopped)"; break; fi
        echo "START    $id: stopped -> start"
        ibx start "$id" >/dev/null 2>&1 || true
        ;;
      starting|resuming|pausing|creating)
        echo "WAIT     $id: $state"; sleep "$POLL" ;;
      failed)
        echo "FAIL     $id: state=failed (manual: instabox restart $id)"
        rc=2; break ;;
      *)
        echo "WAIT     $id: state=$state"; sleep "$POLL" ;;
    esac

    if [ "$(now)" -ge "$deadline" ]; then
      echo "FAIL     $id: timeout after ${TIMEOUT}s (state=$state)"
      rc=2; break
    fi
  done
done
exit "$rc"
