#!/usr/bin/env bash
# Simple local lease/lock to prevent duplicate Ansible job execution on one runner.
# Not a distributed coordinator; coordinator will replace/extend this.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LOCK_DIR="$ROOT/state/jobs"
mkdir -p "$LOCK_DIR"
JOB_ID="${1:-}"; ACTION="${2:-acquire}" ; OWNER="${3:-$(hostname)-$$}"
[ -n "$JOB_ID" ] || { echo "usage: $0 <job-id> [acquire|release|status] [owner]"; exit 2; }
LOCK="$LOCK_DIR/$JOB_ID.lock"
case "$ACTION" in
  acquire)
    if [ -f "$LOCK" ]; then echo "LOCKED $(cat "$LOCK")"; exit 3; fi
    printf 'job_id=%s\nowner=%s\nstarted_at=%s\n' "$JOB_ID" "$OWNER" "$(date -u +%FT%TZ)" > "$LOCK"
    echo "ACQUIRED $LOCK" ;;
  release)
    rm -f "$LOCK"; echo "RELEASED $JOB_ID" ;;
  status)
    if [ -f "$LOCK" ]; then echo "LOCKED"; cat "$LOCK"; else echo "FREE"; fi ;;
  *) echo "unknown action"; exit 2 ;;
esac
