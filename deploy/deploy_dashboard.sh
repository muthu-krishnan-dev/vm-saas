#!/usr/bin/env bash
# Deploy dashboard + services to all fleet VMs (leader-only services).
# Run from Runner A (workspace) after building dist/.

set -euo pipefail

ROOT="/data/home/infra-management"
DASHBOARD_DIST="$ROOT/dashboard/dist"
DEPLOY_ROOT="~/fleetmon/dashboard"
SCRIPTS="dashboard_server.py dashboard_service.py cloudflare_tunnel.py"
SERVICES="dashboard.service cloudflare-tunnel.service"

# VM SSH configs from registry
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
SCP_OPTS=(-i "$KEY" -o UserKnownHostsFile="$KNOWN" -o BatchMode=yes -o ConnectTimeout=20 -o StrictHostKeyChecking=yes -P 2222)

usage() {
  cat <<EOF
Usage: $0 [options]
  --cloudflare-token TOKEN    Cloudflare tunnel token for platform.qzz.io
  --cloudflare-creds FILE     Alternative: credentials file + tunnel ID
  --tunnel-id UUID            Tunnel UUID (with --cloudflare-creds)
  --dashboard-user USER       Username for cookie login (default: admin)
  --dashboard-pass-hash HASH  sha256 hex password hash (or use secrets/dashboard.env)
  --skip-worker               Skip worker_mgmt (Runner A) deploy
  --dry-run                   Show commands without executing
EOF
}

CF_TOKEN=""
CF_CREDS=""
CF_TUNNEL_ID=""
DASHBOARD_USER="admin"
DASHBOARD_PASS_HASH="${DASHBOARD_PASS_HASH:-}"
SKIP_WORKER=0
DRY_RUN=0

while [[ $# -gt 0 ]]; do
  case $1 in
    --cloudflare-token) CF_TOKEN="$2"; shift 2;;
    --cloudflare-creds) CF_CREDS="$2"; shift 2;;
    --tunnel-id) CF_TUNNEL_ID="$2"; shift 2;;
    --dashboard-user) DASHBOARD_USER="$2"; shift 2;;
    --dashboard-pass-hash) DASHBOARD_PASS_HASH="$2"; shift 2;;
    --skip-worker) SKIP_WORKER=1; shift;;
    --dry-run) DRY_RUN=1; shift;;
    *) echo "Unknown option: $1"; usage; exit 1;;
  esac
done

run() {
  if [[ $DRY_RUN -eq 1 ]]; then
    echo "+ $*"
    cat >/dev/null || true
  else
    eval "$*"
  fi
}

deploy_vm() {
  local name=$1 user=${USERS[$name]} host=${HOSTS[$name]} port=${PORTS[$name]}
  echo "=== Deploying to $name ($user@$host:$port) ==="

  if [[ $name == "worker_mgmt" && $SKIP_WORKER -eq 1 ]]; then
    echo "Skipping worker_mgmt (--skip-worker)"
    return
  fi

  local ssh_cmd="ssh ${SSH_OPTS[@]} -p $port $user@$host"
  local scp_cmd="scp ${SCP_OPTS[@]}"

  # Create directories
  run "$ssh_cmd 'mkdir -p $DEPLOY_ROOT/scripts $DEPLOY_ROOT/dashboard $DEPLOY_ROOT/secrets $DEPLOY_ROOT/state $DEPLOY_ROOT/logs'"

  # Copy dashboard assets
  run "$scp_cmd $DASHBOARD_DIST/index.html $DASHBOARD_DIST/login.html $DASHBOARD_DIST/app.css $DASHBOARD_DIST/app.js $user@$host:$DEPLOY_ROOT/dashboard/"

  # Copy scripts
  for s in $SCRIPTS; do
    run "$scp_cmd $ROOT/scripts/$s $user@$host:$DEPLOY_ROOT/scripts/"
  done

  # Copy secrets (neon envs + SSH key + known_hosts)
  for secret in neon-registry.env neon-monitoring.env neon-lease.env; do
    run "$scp_cmd $ROOT/secrets/$secret $user@$host:$DEPLOY_ROOT/secrets/"
  done
  if [[ -f "$ROOT/secrets/dashboard.env" ]]; then
    run "$scp_cmd $ROOT/secrets/dashboard.env $user@$host:$DEPLOY_ROOT/secrets/"
  fi
  run "$scp_cmd $KEY $KNOWN $user@$host:$DEPLOY_ROOT/secrets/"

  local auth_env="Environment=DASHBOARD_USER=$DASHBOARD_USER"
  if [[ -f "$ROOT/secrets/dashboard.env" ]]; then
    auth_env="EnvironmentFile=/home/user/fleetmon/dashboard/secrets/dashboard.env"
  elif [[ -n "$DASHBOARD_PASS_HASH" ]]; then
    auth_env+=$'\n'"Environment=DASHBOARD_PASS_HASH=$DASHBOARD_PASS_HASH"
  fi

  # Create systemd service files (with sudo)
  cat <<SVC | run "$ssh_cmd 'sudo tee /etc/systemd/system/dashboard.service >/dev/null'"
[Unit]
Description=Fleet Dashboard (leader-only)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=user
WorkingDirectory=/home/user/fleetmon/dashboard
Environment=DASHBOARD_TOKEN=${DASHBOARD_TOKEN:-}
$auth_env
ExecStart=/home/user/fleetmon/dashboard/scripts/dashboard_service.py --host 127.0.0.1 --port 8099
Restart=on-failure
RestartSec=5
StandardOutput=append:/home/user/fleetmon/dashboard/logs/dashboard-service.log
StandardError=append:/home/user/fleetmon/dashboard/logs/dashboard-service.log

[Install]
WantedBy=multi-user.target
SVC

  cat <<SVC | run "$ssh_cmd 'sudo tee /etc/systemd/system/cloudflare-tunnel.service >/dev/null'"
[Unit]
Description=Cloudflare Tunnel for Fleet Dashboard (leader-only)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=user
WorkingDirectory=/home/user/fleetmon/dashboard
ExecStart=/home/user/fleetmon/dashboard/scripts/cloudflare_tunnel.py --token ${CF_TOKEN:-} --poll-seconds 30
Restart=on-failure
RestartSec=5
StandardOutput=append:/home/user/fleetmon/dashboard/logs/cloudflare-tunnel.log
StandardError=append:/home/user/fleetmon/dashboard/logs/cloudflare-tunnel.log

[Install]
WantedBy=multi-user.target
SVC

  # Install cloudflared if not present
  run "$ssh_cmd 'if ! command -v cloudflared >/dev/null 2>&1; then echo \"Installing cloudflared...\"; curl -fsSL https://pkg.cloudflare.com/cloudflare-main.gpg | sudo tee /usr/share/keyrings/cloudflare-main.gpg >/dev/null; echo \"deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared noble main\" | sudo tee /etc/apt/sources.list.d/cloudflared.list >/dev/null; sudo apt-get update && sudo apt-get install -y cloudflared; else echo \"cloudflared already installed\"; fi'"
  run "$ssh_cmd 'sudo systemctl daemon-reload'"
  run "$ssh_cmd 'sudo systemctl enable --now dashboard.service'"
  run "$ssh_cmd 'sudo systemctl enable --now cloudflare-tunnel.service'"

  echo "Deployed to $name"
}

if [[ ! "$DASHBOARD_USER" =~ ^[A-Za-z0-9_.-]+$ ]]; then
  echo "DASHBOARD_USER may only contain letters, digits, dot, dash and underscore" >&2
  exit 1
fi
if [[ -n "$DASHBOARD_PASS_HASH" && "$DASHBOARD_PASS_HASH" != \$2*
      && ! "$DASHBOARD_PASS_HASH" =~ ^[[:xdigit:]]{64}$ ]]; then
  echo "DASHBOARD_PASS_HASH must be sha256 hex; use secrets/dashboard.env for bcrypt" >&2
  exit 1
fi
if [[ -n "$DASHBOARD_PASS_HASH" && "$DASHBOARD_PASS_HASH" == \$2*
      && ! -f "$ROOT/secrets/dashboard.env" ]]; then
  echo "bcrypt hashes must be supplied in secrets/dashboard.env (shell escaping)" >&2
  exit 1
fi
if [[ -f "$ROOT/secrets/dashboard.env" ]]; then
  echo "Dashboard password login: enabled via secrets/dashboard.env"
elif [[ -n "$DASHBOARD_PASS_HASH" ]]; then
  echo "Dashboard password login: enabled for user $DASHBOARD_USER"
else
  echo "Dashboard password login: disabled"
fi

if [[ -z ${DASHBOARD_TOKEN:-} && -z "$DASHBOARD_PASS_HASH"
      && ! -f "$ROOT/secrets/dashboard.env" ]]; then
  DASHBOARD_TOKEN=$(openssl rand -hex 32)
  echo "Generated legacy DASHBOARD_TOKEN (stored in the systemd unit)"
  export DASHBOARD_TOKEN
fi

# Deploy to all VMs
for name in brave_galaxy quick_forest sleepy_crane warm_brook worker_mgmt; do
  deploy_vm "$name"
done

echo "=== Deployment complete ==="
echo "Access via Cloudflare tunnel at https://platform.qzz.io (sign in with the configured username/password)"
if [[ -n ${DASHBOARD_TOKEN:-} ]]; then
  echo "Legacy token access is also enabled; retrieve it from the dashboard.service unit on the VM if needed"
fi
echo "Local preview: ssh to any VM and curl http://127.0.0.1:8099/api/healthz"
