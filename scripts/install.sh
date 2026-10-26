#!/usr/bin/env bash
set -euo pipefail

NODOCK_HOME="${NODOCK_HOME:-/opt/nodock}"
NODOCK_USER="${NODOCK_USER:-nodock}"
NODOCK_HOST="${NODOCK_HOST:-0.0.0.0}"
NODOCK_PORT="${NODOCK_PORT:-8080}"
NODOCK_ADMIN_USER="${NODOCK_ADMIN_USER:-admin}"
NODOCK_ADMIN_PASSWORD="${NODOCK_ADMIN_PASSWORD:-}"
GENERATED_PASSWORD=0
NODOCK_APP_PORT_MIN="${NODOCK_APP_PORT_MIN:-18000}"
NODOCK_APP_PORT_MAX="${NODOCK_APP_PORT_MAX:-18999}"
NODOCK_SNAPSHOT_PREDEPLOY_RETENTION="${NODOCK_SNAPSHOT_PREDEPLOY_RETENTION:-5}"
NODOCK_SECURE_COOKIES="${NODOCK_SECURE_COOKIES:-false}"
NODOCK_ENV_FILE="${NODOCK_ENV_FILE:-/etc/nodock/nodock.env}"
NODOCK_SERVICE_FILE="${NODOCK_SERVICE_FILE:-/etc/systemd/system/nodock.service}"
NODOCK_PM2_SERVICE_FILE="${NODOCK_PM2_SERVICE_FILE:-/etc/systemd/system/nodock-pm2.service}"
NODOCK_LOGROTATE_FILE="${NODOCK_LOGROTATE_FILE:-/etc/logrotate.d/nodock}"
NODOCK_START_SERVICE="${NODOCK_START_SERVICE:-1}"

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV_DIR="${NODOCK_VENV_DIR:-$NODOCK_HOME/venv}"
SERVICE_PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
LOG_DIR="$NODOCK_HOME/logs"

quote_env() {
  local value="$1"
  value="${value//\\/\\\\}"
  value="${value//\"/\\\"}"
  printf '"%s"' "$value"
}

# Value of KEY in the existing env file (surrounding quotes removed), else the default.
env_file_value() {
  local key="$1" default="$2" value=""
  if [[ -f "$NODOCK_ENV_FILE" ]]; then
    value="$(sed -n "s/^${key}=//p" "$NODOCK_ENV_FILE" | tail -n 1)"
    value="${value#\"}"
    value="${value%\"}"
  fi
  printf '%s' "${value:-$default}"
}

if [[ "$(id -u)" -ne 0 ]]; then
  echo "This installer must run as root." >&2
  echo "Example: sudo env NODOCK_ADMIN_PASSWORD='change-me' bash scripts/install.sh" >&2
  exit 1
fi

if ! command -v apt-get >/dev/null 2>&1; then
  echo "This installer targets Debian/Ubuntu systems with apt-get." >&2
  exit 1
fi

echo "Installing NoDock from: $ROOT"
echo "NoDock home: $NODOCK_HOME"

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y \
  bash \
  build-essential \
  ca-certificates \
  curl \
  git \
  logrotate \
  nodejs \
  npm \
  python3 \
  python3-pip \
  python3-venv \
  xz-utils

if ! id "$NODOCK_USER" >/dev/null 2>&1; then
  useradd --system --home "$NODOCK_HOME" --shell /usr/sbin/nologin "$NODOCK_USER"
fi
NODOCK_GROUP="$(id -gn "$NODOCK_USER")"

install -d -m 0755 "$NODOCK_HOME"
install -d -m 0750 -o "$NODOCK_USER" -g "$NODOCK_GROUP" \
  "$NODOCK_HOME/apps" \
  "$NODOCK_HOME/config" \
  "$NODOCK_HOME/data" \
  "$LOG_DIR" \
  "$NODOCK_HOME/runtimes" \
  "$NODOCK_HOME/runtimes/python" \
  "$NODOCK_HOME/tools"

if ! command -v pm2 >/dev/null 2>&1; then
  npm install -g pm2
  hash -r
fi
PM2_BINARY="${NODOCK_PM2:-$(command -v pm2)}"

if [[ ! -x "$VENV_DIR/bin/python" ]]; then
  python3 -m venv "$VENV_DIR"
fi

"$VENV_DIR/bin/python" -m pip install --upgrade pip wheel
# setuptools reuses build/ and would ship files that were removed from the repository.
rm -rf "$ROOT/build"
"$VENV_DIR/bin/python" -m pip install -c "$ROOT/requirements.lock" "$ROOT"

chown -R "$NODOCK_USER:$NODOCK_GROUP" "$NODOCK_HOME"

install -d -m 0755 "$(dirname "$NODOCK_ENV_FILE")"
if [[ ! -f "$NODOCK_ENV_FILE" ]]; then
  # No password given: generate one rather than shipping a guessable admin/admin. Shown once at the end.
  if [[ -z "$NODOCK_ADMIN_PASSWORD" ]]; then
    NODOCK_ADMIN_PASSWORD="$(head -c 24 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | cut -c1-16)"
    GENERATED_PASSWORD=1
  fi
  umask 077
  cat >"$NODOCK_ENV_FILE" <<EOF
NODOCK_HOME=$(quote_env "$NODOCK_HOME")
NODOCK_HOST=$(quote_env "$NODOCK_HOST")
NODOCK_PORT=$(quote_env "$NODOCK_PORT")
NODOCK_ADMIN_USER=$(quote_env "$NODOCK_ADMIN_USER")
NODOCK_ADMIN_PASSWORD=$(quote_env "$NODOCK_ADMIN_PASSWORD")
NODOCK_APP_PORT_MIN=$(quote_env "$NODOCK_APP_PORT_MIN")
NODOCK_APP_PORT_MAX=$(quote_env "$NODOCK_APP_PORT_MAX")
NODOCK_PM2=$(quote_env "$PM2_BINARY")
NODOCK_SECURE_COOKIES=$(quote_env "$NODOCK_SECURE_COOKIES")
NODOCK_SNAPSHOT_PREDEPLOY_RETENTION=$(quote_env "$NODOCK_SNAPSHOT_PREDEPLOY_RETENTION")
PM2_HOME=$(quote_env "$NODOCK_HOME/.pm2")
PATH=$(quote_env "$SERVICE_PATH")
EOF
  echo "Created $NODOCK_ENV_FILE"
else
  echo "Keeping existing $NODOCK_ENV_FILE"
fi
chmod 0600 "$NODOCK_ENV_FILE"

PM2_BINARY="$(env_file_value NODOCK_PM2 "$PM2_BINARY")"
PM2_HOME_DIR="$(env_file_value PM2_HOME "$NODOCK_HOME/.pm2")"

# PM2 runs in its own unit with a minimal environment: the apps never inherit the NoDock
# secrets of the env file, and restarting NoDock does not stop them. At boot, NoDock starts
# every app whose desired state is "running" ($APP/.nodock/desired-state.json). This replaces
# `pm2 startup` + `pm2 resurrect`, which would also restart the apps stopped on purpose.
cat >"$NODOCK_PM2_SERVICE_FILE" <<EOF
[Unit]
Description=PM2 daemon running the NoDock apps
After=network-online.target
Wants=network-online.target

[Service]
Type=forking
User=$NODOCK_USER
Group=$NODOCK_GROUP
WorkingDirectory=$NODOCK_HOME
Environment=HOME=$NODOCK_HOME
Environment=PM2_HOME=$PM2_HOME_DIR
Environment=PATH=$SERVICE_PATH
Environment=LANG=C.UTF-8
PIDFile=$PM2_HOME_DIR/pm2.pid
ExecStart=$PM2_BINARY ping
ExecStop=$PM2_BINARY kill
Restart=on-failure
RestartSec=5
LimitNOFILE=infinity

[Install]
WantedBy=multi-user.target
EOF

# NoDock appends its output to $LOG_DIR, which the "Logs NoDock" page reads.
cat >"$NODOCK_SERVICE_FILE" <<EOF
[Unit]
Description=NoDock native app deployment dashboard
After=network-online.target nodock-pm2.service
Wants=network-online.target nodock-pm2.service

[Service]
Type=simple
User=$NODOCK_USER
Group=$NODOCK_GROUP
EnvironmentFile=$NODOCK_ENV_FILE
WorkingDirectory=$NODOCK_HOME
ExecStart=$VENV_DIR/bin/nodock
StandardOutput=append:$LOG_DIR/nodock.out.log
StandardError=append:$LOG_DIR/nodock.err.log
Restart=always
RestartSec=3
KillSignal=SIGINT
TimeoutStopSec=30

[Install]
WantedBy=multi-user.target
EOF

cat >"$NODOCK_LOGROTATE_FILE" <<EOF
$LOG_DIR/nodock.out.log $LOG_DIR/nodock.err.log {
  weekly
  rotate 8
  compress
  delaycompress
  missingok
  notifempty
  copytruncate
}
EOF

systemctl daemon-reload
systemctl enable nodock-pm2.service nodock.service >/dev/null

if [[ "$NODOCK_START_SERVICE" == "1" ]]; then
  if ! systemctl is-active --quiet nodock-pm2.service; then
    # A PM2 daemon started by an older NoDock runs inside the NoDock service and holds its
    # environment: replace it once. NoDock then restarts the apps that should run.
    systemctl stop nodock.service || true
    runuser -u "$NODOCK_USER" -- env -i HOME="$NODOCK_HOME" PM2_HOME="$PM2_HOME_DIR" PATH="$SERVICE_PATH" \
      "$PM2_BINARY" kill >/dev/null 2>&1 || true
    systemctl start nodock-pm2.service
  fi
  systemctl restart nodock.service
fi

echo
echo "NoDock installed."
echo "  services: systemctl status nodock nodock-pm2"
echo "  logs:     $LOG_DIR/nodock.err.log"
echo "  config:   $NODOCK_ENV_FILE"
echo "  data:     $NODOCK_HOME"
echo "  url:      http://127.0.0.1:$NODOCK_PORT"
if [[ "$NODOCK_HOST" == "0.0.0.0" ]]; then
  echo "  lan:      http://<server-ip>:$NODOCK_PORT"
fi
if [[ "$GENERATED_PASSWORD" == "1" ]]; then
  echo
  echo "  login:    $NODOCK_ADMIN_USER / $NODOCK_ADMIN_PASSWORD"
  echo "            generated password: note it, then change it in Parametres > Compte administrateur."
fi
