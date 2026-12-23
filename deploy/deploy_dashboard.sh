#!/usr/bin/env bash
# Deploy dashboard + services to all fleet VMs (leader-only services).
# Run from Runner A (workspace) after building dist/.

set -euo pipefail

ROOT="/data/home/infra-management"
DASHBOARD_DIST="$ROOT/dashboard/dist"
DASHBOARD_NEXT="$ROOT/dashboard-next"
DASHBOARD_NEXT_OUT="$DASHBOARD_NEXT/out"
DEPLOY_ROOT="~/fleetmon/dashboard"
DEPLOY_ABS="/data/home/fleetmon/dashboard"
SCRIPTS="dashboard_server.py dashboard_service.py cloudflare_tunnel.py leadership.py lease.py fleet_monitor.py infra_registry.py recovery_jobs.py rotation.py app_platform.py app_platform_service.py app_ingress_reconcile.py app_dns_reconcile.py app_cloudflare.py cloudflare_api.py"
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
SCP_BASE=(-i "$KEY" -o UserKnownHostsFile="$KNOWN" -o BatchMode=yes -o ConnectTimeout=20 -o StrictHostKeyChecking=yes)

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
if [[ -f "$ROOT/secrets/cloudflare-tunnel.env" ]]; then
  # shellcheck disable=SC1090
  source "$ROOT/secrets/cloudflare-tunnel.env"
  CF_TOKEN="${CF_TOKEN:-${CLOUDFLARE_TUNNEL_TOKEN:-}}"
fi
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

  if [[ $name == "worker_mgmt" ]]; then
    local ssh_cmd="bash -lc"
    local local_mode=1
  else
    local ssh_cmd="ssh ${SSH_OPTS[@]} -p $port $user@$host"
    local scp_cmd="scp ${SCP_BASE[@]} -P $port"
    local local_mode=0
  fi

  # Create directories
  run "$ssh_cmd 'mkdir -p $DEPLOY_ROOT/scripts $DEPLOY_ROOT/dashboard/dist $DEPLOY_ROOT/dashboard/next-dist $DEPLOY_ROOT/secrets $DEPLOY_ROOT/state $DEPLOY_ROOT/logs'"

  # Ensure Python runtime dependencies for controller helpers
  run "$ssh_cmd 'python3 -c \"import cryptography, psycopg, yaml\" 2>/dev/null || python3 -m pip install --user --break-system-packages --quiet --disable-pip-version-check cryptography \"psycopg[binary]\" pyyaml'"

  if [[ $local_mode -eq 1 ]]; then
    run "cp $DASHBOARD_DIST/index.html $DASHBOARD_DIST/login.html $DASHBOARD_DIST/app.css $DASHBOARD_DIST/app.js $DEPLOY_ROOT/dashboard/dist/"
    run "cp -r $DASHBOARD_NEXT_OUT/. $DEPLOY_ROOT/dashboard/next-dist/"
    for s in $SCRIPTS; do run "cp $ROOT/scripts/$s $DEPLOY_ROOT/scripts/"; done
    for s in $SCRIPTS; do run "chmod +x $DEPLOY_ROOT/scripts/$s"; done
    run "mkdir -p $DEPLOY_ROOT/playbooks"
    cp $ROOT/playbooks/*.yml $DEPLOY_ROOT/playbooks/
    run "mkdir -p $DEPLOY_ROOT/dashboard-rs/target/release"
    if [[ -f "$ROOT/dashboard-rs/target/release/fleet-dashboard" ]]; then
      run "cp $ROOT/dashboard-rs/target/release/fleet-dashboard $DEPLOY_ROOT/dashboard-rs/target/release/"
      run "chmod +x $DEPLOY_ROOT/dashboard-rs/target/release/fleet-dashboard"
    fi
    for secret in neon-registry.env neon-monitoring.env neon-lease.env; do run "cp $ROOT/secrets/$secret $DEPLOY_ROOT/secrets/"; done
    if [[ -f "$ROOT/secrets/dashboard.env" ]]; then run "cp $ROOT/secrets/dashboard.env $DEPLOY_ROOT/secrets/"; fi
    if [[ -f "$ROOT/secrets/cloudflare-tunnel.env" ]]; then run "cp $ROOT/secrets/cloudflare-tunnel.env $DEPLOY_ROOT/secrets/"; fi
    run "cp $KEY $KNOWN $DEPLOY_ROOT/secrets/"
  else
    # Copy legacy dashboard assets for rollback, then the Next.js frontend export
    run "$scp_cmd $DASHBOARD_DIST/index.html $DASHBOARD_DIST/login.html $DASHBOARD_DIST/app.css $DASHBOARD_DIST/app.js $user@$host:$DEPLOY_ROOT/dashboard/dist/"
    run "$scp_cmd -r $DASHBOARD_NEXT_OUT/. $user@$host:$DEPLOY_ROOT/dashboard/next-dist/"

    # Copy scripts
    for s in $SCRIPTS; do
      run "$scp_cmd $ROOT/scripts/$s $user@$host:$DEPLOY_ROOT/scripts/"
    done
    for s in $SCRIPTS; do
      run "$ssh_cmd 'chmod +x $DEPLOY_ROOT/scripts/$s'"
    done

    # Copy Rust dashboard binary (preferred runtime) - safe replace (scp to temp, then mv)
    run "$ssh_cmd 'mkdir -p $DEPLOY_ROOT/dashboard-rs/target/release'"
    if [[ -f "$ROOT/dashboard-rs/target/release/fleet-dashboard" ]]; then
      run "$scp_cmd $ROOT/dashboard-rs/target/release/fleet-dashboard $user@$host:$DEPLOY_ROOT/dashboard-rs/target/release/fleet-dashboard.new"
      run "$ssh_cmd 'mv -f $DEPLOY_ROOT/dashboard-rs/target/release/fleet-dashboard.new $DEPLOY_ROOT/dashboard-rs/target/release/fleet-dashboard && chmod +x $DEPLOY_ROOT/dashboard-rs/target/release/fleet-dashboard'"
    fi

    # Copy orchestration playbooks (consumed by the coordinator executor)
    run "$ssh_cmd 'mkdir -p $DEPLOY_ROOT/playbooks'"
    run "$scp_cmd $ROOT/playbooks/*.yml $user@$host:$DEPLOY_ROOT/playbooks/"

    # Copy secrets (neon envs + SSH key + known_hosts)
    for secret in neon-registry.env neon-monitoring.env neon-lease.env; do
      run "$scp_cmd $ROOT/secrets/$secret $user@$host:$DEPLOY_ROOT/secrets/"
    done
    if [[ -f "$ROOT/secrets/dashboard.env" ]]; then
      run "$scp_cmd $ROOT/secrets/dashboard.env $user@$host:$DEPLOY_ROOT/secrets/"
    fi
    if [[ -f "$ROOT/secrets/cloudflare-tunnel.env" ]]; then
      run "$scp_cmd $ROOT/secrets/cloudflare-tunnel.env $user@$host:$DEPLOY_ROOT/secrets/"
    fi
    run "$scp_cmd $KEY $KNOWN $user@$host:$DEPLOY_ROOT/secrets/"
  fi

  local auth_env="Environment=DASHBOARD_USER=$DASHBOARD_USER"
  if [[ -f "$ROOT/secrets/dashboard.env" ]]; then
    auth_env="EnvironmentFile=$DEPLOY_ABS/secrets/dashboard.env"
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
WorkingDirectory=$DEPLOY_ABS
Environment=DASHBOARD_TOKEN=${DASHBOARD_TOKEN:-}
Environment=DASHBOARD_STATIC_DIR=$DEPLOY_ABS/dashboard/next-dist
$auth_env
ExecStart=$DEPLOY_ABS/scripts/dashboard_service.py --host 127.0.0.1 --port 8099
Restart=on-failure
RestartSec=5
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
SVC

  if [[ -n "${CF_TOKEN:-}" ]]; then
  cat <<SVC | run "$ssh_cmd 'sudo tee /etc/systemd/system/cloudflare-tunnel.service >/dev/null'"
[Unit]
Description=Cloudflare Tunnel for Fleet Dashboard (leader-only)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=user
WorkingDirectory=$DEPLOY_ABS
ExecStart=$DEPLOY_ABS/scripts/cloudflare_tunnel.py --token ${CF_TOKEN} --poll-seconds 30
Restart=on-failure
RestartSec=5
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
SVC
    run "$ssh_cmd 'sudo systemctl daemon-reload'"
    run "$ssh_cmd 'sudo systemctl enable --now cloudflare-tunnel.service'"
  else
    echo "Skipping cloudflare tunnel deploy (no token provided; existing service left unchanged)" >&2
  fi

  # Install cloudflared if not present
  run "$ssh_cmd 'if ! command -v cloudflared >/dev/null 2>&1; then echo \"Installing cloudflared...\"; curl -fsSL https://pkg.cloudflare.com/cloudflare-main.gpg | sudo tee /usr/share/keyrings/cloudflare-main.gpg >/dev/null; echo \"deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared noble main\" | sudo tee /etc/apt/sources.list.d/cloudflared.list >/dev/null; sudo apt-get update && sudo apt-get install -y cloudflared; else echo \"cloudflared already installed\"; fi'"
  run "$ssh_cmd 'sudo systemctl daemon-reload'"
  run "$ssh_cmd 'sudo systemctl enable --now dashboard.service'"
  run "$ssh_cmd 'sudo systemctl restart dashboard.service'"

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

echo "Building Next.js dashboard export..."
if [[ $DRY_RUN -eq 1 ]]; then
  run "cd $DASHBOARD_NEXT && npm ci --no-audit --no-fund && npm run build"
else
  (cd "$DASHBOARD_NEXT" && npm ci --no-audit --no-fund && npm run build)
fi

echo "Building Rust dashboard backend..."
if [[ $DRY_RUN -eq 1 ]]; then
  run "cd $ROOT/dashboard-rs && cargo build --release"
else
  (cd "$ROOT/dashboard-rs" && cargo build --release)
fi
if [[ $DRY_RUN -eq 0 && ! -f "$DASHBOARD_NEXT_OUT/index.html" ]]; then
  echo "Next.js export missing: $DASHBOARD_NEXT_OUT/index.html" >&2
  exit 1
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
