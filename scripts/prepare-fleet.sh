#!/usr/bin/env bash
# Refresh InstaBox SSH certificates for every host in the dynamic inventory,
# routing each call through the key file that owns that host.
# Read-only with respect to sandbox lifecycle: it only mints/refreshes certs.
set -uo pipefail
cd /data/home/infra-management || exit 1

mapfile -t ROWS < <(
  python3 inventory/instabox_dynamic.py --list 2>/dev/null \
    | jq -r '._meta.hostvars | to_entries[]
             | select(.value.ansible_connection == "ssh")
             | [.value.instabox_id, (.value.instabox_key_file // ""), (.value.instabox_key_label // "")] | @tsv'
)

if [ "${#ROWS[@]}" -eq 0 ]; then
  echo "No remote dynamic hosts (no key sees a peer, or the filter excludes all)."
  exit 0
fi

printf '%-32s %-14s %-10s %s\n' ID KEY STATE CERT_EXPIRES
rc=0
for row in "${ROWS[@]}"; do
  IFS=$'\t' read -r id keyfile label <<<"$row"
  if [ -n "$keyfile" ] && [ ! -r "$keyfile" ]; then
    printf '%-32s %-14s %s\n' "$id" "${label:-?}" "SKIP: key not readable"
    rc=2
    continue
  fi
  ibx() {
    if [ -n "$keyfile" ]; then
      INSTABOX_API_KEY="$(cat "$keyfile")" instabox "$@"
    else
      instabox "$@"
    fi
  }
  if ! ibx ssh-cert "$id" >/dev/null 2>&1; then
    printf '%-32s %-14s %-10s %s\n' "$id" "${label:-ambient}" "?" "FAIL: ssh-cert"
    rc=2
    continue
  fi
  info="$(ibx ssh-config "$id" --json 2>/dev/null || true)"
  state="$(ibx get "$id" --json 2>/dev/null | jq -r '.state // "?"' 2>/dev/null)"
  exp="$(printf '%s' "$info" | jq -r '.certificateExpiresAt // "?"' 2>/dev/null)"
  printf '%-32s %-14s %-10s %s\n' "$id" "${label:-ambient}" "${state:-?}" "${exp:-?}"
done
exit "$rc"
