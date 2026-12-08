#!/usr/bin/env bash
# Read-only fleet report. Uses each host's own API key for `instabox get`
# (never wakes anything) and checks that a gateway certificate exists.
set -uo pipefail
cd /data/home/infra-management || exit 1

mapfile -t ROWS < <(
  python3 inventory/instabox_dynamic.py --list 2>/dev/null \
    | jq -r '._meta.hostvars | to_entries[]
             | select(.value.ansible_connection == "ssh")
             | [.value.instabox_id, .value.instabox_name, (.value.instabox_key_file // ""),
                (.value.instabox_key_label // "")] | @tsv'
)

if [ "${#ROWS[@]}" -eq 0 ]; then
  echo "No remote dynamic hosts (no key sees a peer, or the filter excludes all)."
  exit 0
fi

printf '%-32s %-30s %-10s %-10s %-24s %-9s %-9s %s\n' \
  ID NAME KEY STATE COOLDOWN RUNTIME REMAIN CERT

for row in "${ROWS[@]}"; do
  IFS=$'\t' read -r id name keyfile label <<<"$row"
  key="${label:-ambient}"
  if [ -n "$keyfile" ] && [ ! -r "$keyfile" ]; then
    printf '%-32s %-30s %-10s %s\n' "$id" "$name" "$key" "no-key-read"
    continue
  fi
  ibx() {
    if [ -n "$keyfile" ]; then
      INSTABOX_API_KEY="$(cat "$keyfile")" instabox "$@"
    else
      instabox "$@"
    fi
  }
  data="$(ibx get "$id" --json 2>/dev/null || true)"
  if [ -z "$data" ]; then
    printf '%-32s %-30s %-10s %s\n' "$id" "$name" "$key" "no-access"
    continue
  fi
  state="$(jq -r '.state // "?"' <<<"$data")"
  cooldown="$(jq -r '.cooldownUntil // "-"' <<<"$data")"
  maxrun="$(jq -r '.maxRunMinutes // empty' <<<"$data")"
  started="$(jq -r '.runStartedAt // empty' <<<"$data")"
  runtime="-"; remain="-"
  if [ "$state" = "running" ] && [ -n "$started" ] && [ -n "$maxrun" ]; then
    s="$(date -d "$started" +%s 2>/dev/null || echo 0)"
    n="$(date +%s)"
    if [ "$s" -gt 0 ]; then
      runtime=$(( (n - s) / 60 ))
      remain=$(( maxrun - runtime )); [ "$remain" -lt 0 ] && remain=0
    fi
  fi
  cert="no"
  [ -f "/data/home/.config/instabox/ssh/${id}-cert.pub" ] && cert="yes"
  printf '%-32s %-30s %-10s %-10s %-24s %-9s %-9s %s\n' \
    "$id" "$name" "$key" "$state" "$cooldown" "$runtime" "$remain" "$cert"
done
