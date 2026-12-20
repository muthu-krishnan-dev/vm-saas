#!/usr/bin/env bash
# Deploy orchestration workers (coordinator/reconciler) to fleet VMs.
# Runs from Runner A (workspace) after building dashboard-rs binaries.
# Safety: dry-run by default; requires --execute to actually SSH/deploy.
#
# Per safety policy:
#   - No live Neon migrations (disposable localhost schema only)
#   - No VM wake, no SSH into deployment VMs unless --execute is given
#   - No application deployment to real VMs
#   - Dashboard stays read-only
#   - Tests use mocks/local/disposable environments only

set -euo pipefail

ROOT="/data/home/infra-management"
DASHBOARD_RS="$ROOT/dashboard-rs"
RELEASE_DIR="$DASHBOARD_RS/target/release"
DEPLOY_ROOT="~/fleetmon/dashboard"
DEPLOY_ABS="/data/home/fleetmon/dashboard"

# VM SSH configs from registry (same as deploy_dashboard.sh)
declare -A USERS=(
  [brave_galaxy]="ibssh_fkpvrbk3xtpcixs67ojd4bqw6y"
  [quick_forest]="ibssh_u6gciiagye74duwfozbzkszyzy"
  [sleepy_crane]="ibssh_djukfdyy26w7pk2dt5c7yi7voi"
  [warm_brook]="ibssh_eg5pfpqgnskg2tv65okadea54u"
  [worker_mgmt]="local"
)

declare -A HOSTS=(
  [brave_galaxy]="ssh.instabox.sh"
  [quick_forest]="ssh.instabox.sh"
  [sleepy_crane]="ssh.instabox.sh"
  [warm_brook]="ssh.instabox.sh"
  [worker_mgmt]="localhost"
)

declare -A PORTS=(
  [brave_galaxy]=2222
  [quick_forest]=2222
  [sleepy_crane]=2222
  [warm_brook]=2222
  [worker_mgmt]=22
)

KEY="$ROOT/secrets/ssh/automation_ed25519"
KNOWN="$ROOT/secrets/ssh/known_hosts"
SSH_OPTS=(-i "$KEY" -o UserKnownHostsFile="$KNOWN" -o BatchMode=yes -o ConnectTimeout=20 -o StrictHostKeyChecking=yes)
SCP_BASE=(-i "$KEY" -o UserKnownHostsFile="$KNOWN" -o BatchMode=yes -o ConnectTimeout=20 -o StrictHostKeyChecking=yes)

EXECUTE=0
DRY_RUN=1
LEADER_ONLY=0

usage() {
  cat <<EOF
Usage: $0 [options]
  --execute          Actually perform SSH deploy (default: dry-run only)
  --dry-run          Show commands without executing (default)
  --leader-only      Deploy coordinator worker only to the leader VM
  --skip-worker      Skip worker_mgmt (Runner A) deploy
EOF
}

SKIP_WORKER=0
while [[ $# -gt 0 ]]; do
  case $1 in
    --execute) EXECUTE=1; DRY_RUN=0; shift;;
    --dry-run) DRY_RUN=1; EXECUTE=0; shift;;
    --leader-only) LEADER_ONLY=1; shift;;
    --skip-worker) SKIP_WORKER=1; shift;;
    *) echo "Unknown option: $1"; usage; exit 1;;
  esac
done

run() {
  if [[ $DRY_RUN -eq 1 ]]; then
    echo "[dry-run] + $*"
  else
    eval "$*"
  fi
}

# ── Build ────────────────────────────────────────────────────────────────

echo "Building Rust dashboard API server..."
if [[ $DRY_RUN -eq 1 ]]; then
  run "cd $DASHBOARD_RS && cargo build --release --bin fleet-dashboard"
else
  (cd "$DASHBOARD_RS" && cargo build --release --bin fleet-dashboard)
fi

echo "Building Rust coordinator worker..."
if [[ $DRY_RUN -eq 1 ]]; then
  run "cd $DASHBOARD_RS && cargo build --release --bin coordinator_worker"
else
  (cd "$DASHBOARD_RS" && cargo build --release --bin coordinator_worker)
fi

if [[ ! -f "$RELEASE_DIR/fleet-dashboard" ]]; then
  echo "ERROR: fleet-dashboard binary not found at $RELEASE_DIR/fleet-dashboard" >&2
  exit 1
fi
if [[ ! -f "$RELEASE_DIR/coordinator_worker" ]]; then
  echo "ERROR: coordinator_worker binary not found at $RELEASE_DIR/coordinator_worker" >&2
  exit 1
fi

# ── Deploy ───────────────────────────────────────────────────────────────

deploy_vm() {
  local name=$1 user=${USERS[$name]} host=${HOSTS[$name]} port=${PORTS[$name]}

  if [[ $name == "worker_mgmt" && $SKIP_WORKER -eq 1 ]]; then
    echo "Skipping worker_mgmt (--skip-worker)"
    return
  fi

  echo "=== Deploying orchestration workers to $name ($user@$host:$port) ==="

  if [[ $name == "worker_mgmt" ]]; then
    local ssh_cmd="bash -lc"
    local local_mode=1
  else
    local ssh_cmd="ssh ${SSH_OPTS[@]} -p $port $user@$host"
    local scp_cmd="scp ${SCP_BASE[@]} -P $port"
    local local_mode=0
  fi

  # Create directories
  run "$ssh_cmd 'mkdir -p $DEPLOY_ROOT/dashboard-rs/target/release $DEPLOY_ROOT/secrets $DEPLOY_ROOT/logs $DEPLOY_ROOT/state /etc/systemd/system'"

  if [[ $local_mode -eq 1 ]]; then
    run "cp $RELEASE_DIR/fleet-dashboard $RELEASE_DIR/coordinator_worker $DEPLOY_ROOT/dashboard-rs/target/release/"
    run "chmod +x $DEPLOY_ROOT/dashboard-rs/target/release/fleet-dashboard $DEPLOY_ROOT/dashboard-rs/target/release/coordinator_worker"
  else
    run "$scp_cmd $ROOT/scripts/*.py $user@$host:$DEPLOY_ROOT/scripts/"
    run "$scp_cmd $RELEASE_DIR/fleet-dashboard $RELEASE_DIR/coordinator_worker $user@$host:$DEPLOY_ROOT/dashboard-rs/target/release/"
    run "$ssh_cmd 'chmod +x $DEPLOY_ROOT/dashboard-rs/target/release/fleet-dashboard $DEPLOY_ROOT/dashboard-rs/target/release/coordinator_worker'"
  fi

  # Install systemd units
  run "$ssh_cmd 'sudo tee /etc/systemd/system/dashboard-api.service >/dev/null' < $ROOT/deploy/systemd/dashboard-api.service"
  run "$ssh_cmd 'sudo tee /etc/systemd/system/coordinator-worker.service >/dev/null' < $ROOT/deploy/systemd/coordinator-worker.service"
  run "$ssh_cmd 'sudo tee /etc/systemd/system/app-platform.service >/dev/null' < $ROOT/deploy/systemd/app-platform.service"
  run "$ssh_cmd 'sudo systemctl daemon-reload'"

  # Enable + start dashboard API (read-only, always on)
  run "$ssh_cmd 'sudo systemctl enable --now dashboard-api.service'"

  # Coordinator worker: leader-only service. Start only on the leader VM.
  # The worker uses fenced leadership (execution_leases scope=controller) so
  # only the lease holder will actually execute operations.
  if [[ $LEADER_ONLY -eq 1 || $name == "sleepy_crane" ]]; then
    run "$ssh_cmd 'sudo systemctl enable --now coordinator-worker.service'"
    run "$ssh_cmd 'sudo systemctl enable --now app-platform.service'"
  else
    run "$ssh_cmd 'sudo systemctl disable --now coordinator-worker.service 2>/dev/null || true'"
    run "$ssh_cmd 'sudo systemctl disable --now app-platform.service 2>/dev/null || true'"
  fi

  echo "Deployed orchestration workers to $name"
}

# Determine target VMs
if [[ $LEADER_ONLY -eq 1 ]]; then
  VMS=("sleepy_crane")
else
  VMS=(brave_galaxy quick_forest sleepy_crane warm_brook worker_mgmt)
fi

for name in "${VMS[@]}"; do
  deploy_vm "$name"
done

echo "=== Orchestration worker deployment complete ==="
echo "Dashboard API:  dashboard-api.service (read-only, on all VMs)"
echo "Coordinator:    coordinator-worker.service (leader-fenced, on leader VM)"
echo "App platform:  app-platform.service (leader-fenced bridge + ingress reconcile)"
echo "Verify:         curl http://<vm>:8099/api/v1/applications  (requires auth)"
echo "Logs:           journalctl -u dashboard-api.service -u coordinator-worker.service -u app-platform.service"
