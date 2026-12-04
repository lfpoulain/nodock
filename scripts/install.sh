#!/usr/bin/env bash
set -euo pipefail

NODOCK_HOME="${NODOCK_HOME:-/opt/nodock}"
NODOCK_USER="${NODOCK_USER:-nodock}"
# VPS mode: with a domain name, NoDock listens on 127.0.0.1 only and Caddy serves it over HTTPS.
NODOCK_DOMAIN="${NODOCK_DOMAIN:-}"
NODOCK_ALLOWED_IPS="${NODOCK_ALLOWED_IPS:-}"
if [[ -n "$NODOCK_DOMAIN" ]]; then
  NODOCK_HOST="${NODOCK_HOST:-127.0.0.1}"
  NODOCK_SECURE_COOKIES="${NODOCK_SECURE_COOKIES:-true}"
  NODOCK_FIREWALL="${NODOCK_FIREWALL:-1}"
fi
# Publication of apps through Caddy (Publication tab): on with a domain, or alone with NODOCK_PROXY=1
# (e.g. NoDock reached through a VPN, apps public).
if [[ -n "$NODOCK_DOMAIN" ]]; then
  NODOCK_PROXY="${NODOCK_PROXY:-1}"
fi
NODOCK_PROXY="${NODOCK_PROXY:-0}"
if [[ "$NODOCK_PROXY" == "1" ]]; then
  NODOCK_FIREWALL="${NODOCK_FIREWALL:-1}"
fi
NODOCK_HOST="${NODOCK_HOST:-0.0.0.0}"
NODOCK_FIREWALL="${NODOCK_FIREWALL:-0}"
NODOCK_PUBLIC_IPS="${NODOCK_PUBLIC_IPS:-}"
CADDY_MIN_MINOR=8  # handle_errors with status codes, basic_auth, log file mode: Caddy 2.8+
# Caddy's admin API listens on 127.0.0.1:2019 by default: any local process, apps included, could
# rewrite the whole proxy config (e.g. drop NODOCK_ALLOWED_IPS). With the proxy on, it is moved to
# a Unix socket only the caddy user can open. NODOCK_CADDY_ADMIN_SOCKET=0 leaves it alone.
NODOCK_CADDY_ADMIN_SOCKET="${NODOCK_CADDY_ADMIN_SOCKET:-1}"
NODOCK_HARDEN="${NODOCK_HARDEN:-1}"
# App isolation, step 1: the apps (PM2, installs, builds) run as their own user, which cannot read
# NoDock's database and secrets. NODOCK_SEPARATE_APPS=0 keeps them under the NoDock user.
NODOCK_SEPARATE_APPS="${NODOCK_SEPARATE_APPS:-1}"
NODOCK_APPS_USER="${NODOCK_APPS_USER:-nodock-apps}"
RUNNER_SOCKET="/run/nodock-runner/runner.sock"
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
NODOCK_RUNNER_SERVICE_FILE="${NODOCK_RUNNER_SERVICE_FILE:-/etc/systemd/system/nodock-runner.service}"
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

# Set KEY=VALUE in the env file, replacing an existing line (used when switching an install to VPS mode).
set_env_value() {
  local key="$1" value tmp
  value="$(quote_env "$2")"
  tmp="$(mktemp)"
  grep -v "^${key}=" "$NODOCK_ENV_FILE" >"$tmp" || true
  printf '%s=%s\n' "$key" "$value" >>"$tmp"
  cat "$tmp" >"$NODOCK_ENV_FILE"
  rm -f "$tmp"
}

if [[ -n "$NODOCK_DOMAIN" && ! "$NODOCK_DOMAIN" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ ]]; then
  echo "NODOCK_DOMAIN must be a plain host name, e.g. nodock.example.com" >&2
  exit 1
fi
if [[ -n "$NODOCK_ALLOWED_IPS" && ! "$NODOCK_ALLOWED_IPS" =~ ^[0-9A-Fa-f.:/\ ]+$ ]]; then
  echo "NODOCK_ALLOWED_IPS must list IP addresses or CIDR ranges separated by spaces" >&2
  exit 1
fi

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
  openssl \
  python3 \
  python3-pip \
  python3-venv \
  xz-utils

if ! id "$NODOCK_USER" >/dev/null 2>&1; then
  useradd --system --home "$NODOCK_HOME" --shell /usr/sbin/nologin "$NODOCK_USER"
fi
NODOCK_GROUP="$(id -gn "$NODOCK_USER")"

install -d -m 0755 "$NODOCK_HOME"

# Who runs the apps. Isolated: user nodock-apps, whose group NoDock also belongs to (to manage the
# app folders), while NoDock's own folders (data, config, logs) stay closed to it.
APPS_USER="$NODOCK_USER"
APPS_GROUP="$NODOCK_GROUP"
APPS_HOME="$NODOCK_HOME"
if [[ "$NODOCK_SEPARATE_APPS" == "1" ]]; then
  if ! id "$NODOCK_APPS_USER" >/dev/null 2>&1; then
    useradd --system --user-group --home-dir "$NODOCK_HOME/apps-home" --no-create-home \
      --shell /usr/sbin/nologin "$NODOCK_APPS_USER"
  fi
  if runuser -u "$NODOCK_APPS_USER" -- test -x "$NODOCK_HOME"; then
    APPS_USER="$NODOCK_APPS_USER"
    APPS_GROUP="$(id -gn "$NODOCK_APPS_USER")"
    APPS_HOME="$NODOCK_HOME/apps-home"
    usermod -a -G "$APPS_GROUP" "$NODOCK_USER"
    install -d -m 2750 -o "$APPS_USER" -g "$APPS_GROUP" "$APPS_HOME"
  else
    # NODOCK_HOME inside a private home folder (/home/alice/...): the apps user cannot reach it.
    echo "Warning: $NODOCK_APPS_USER cannot reach $NODOCK_HOME: apps keep running as $NODOCK_USER." >&2
    echo "         Use NODOCK_HOME=/opt/nodock to isolate the apps from NoDock." >&2
    NODOCK_SEPARATE_APPS=0
  fi
fi

install -d -m 0750 -o "$NODOCK_USER" -g "$NODOCK_GROUP" \
  "$NODOCK_HOME/config" \
  "$NODOCK_HOME/data" \
  "$LOG_DIR"
# Runtimes and tools: run by the apps, written by NoDock only.
install -d -m 0755 -o "$NODOCK_USER" -g "$NODOCK_GROUP" \
  "$NODOCK_HOME/runtimes" \
  "$NODOCK_HOME/runtimes/python" \
  "$NODOCK_HOME/tools"
install -d -m 0750 -o "$NODOCK_USER" -g "$APPS_GROUP" "$NODOCK_HOME/apps"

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

chown "$NODOCK_USER:$NODOCK_GROUP" "$NODOCK_HOME"
find "$NODOCK_HOME" -mindepth 1 -maxdepth 1 ! -name apps ! -name apps-home \
  -exec chown -R "$NODOCK_USER:$NODOCK_GROUP" {} +
chmod -R o+rX,o-w "$NODOCK_HOME/runtimes" "$NODOCK_HOME/tools"
if [[ "$NODOCK_SEPARATE_APPS" == "1" ]]; then
  # App folders: shared with the apps group, writable, new entries inheriting the group (setgid).
  chown "$NODOCK_USER:$APPS_GROUP" "$NODOCK_HOME/apps"
  chmod 2770 "$NODOCK_HOME/apps"
  chgrp -R "$APPS_GROUP" "$NODOCK_HOME/apps"
  chmod -R g+rwX "$NODOCK_HOME/apps"
  find "$NODOCK_HOME/apps" -type d -exec chmod g+s {} +
else
  chown -R "$NODOCK_USER:$NODOCK_GROUP" "$NODOCK_HOME/apps"
  chmod 0750 "$NODOCK_HOME/apps"
fi

install -d -m 0755 "$(dirname "$NODOCK_ENV_FILE")"
# Where the current PM2 daemon lives and runs as: a change of user moves the apps to a new daemon.
OLD_PM2_HOME="$(env_file_value PM2_HOME "$NODOCK_HOME/.pm2")"
OLD_PM2_USER="$NODOCK_USER"
if [[ -f "$NODOCK_PM2_SERVICE_FILE" ]]; then
  OLD_PM2_USER="$(sed -n 's/^User=//p' "$NODOCK_PM2_SERVICE_FILE" | tail -n 1)"
  OLD_PM2_USER="${OLD_PM2_USER:-$NODOCK_USER}"
fi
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
  if [[ -n "$NODOCK_DOMAIN" ]]; then
    # Switching an existing install to VPS mode: listen locally, cookies over HTTPS only.
    set_env_value NODOCK_HOST "$NODOCK_HOST"
    set_env_value NODOCK_SECURE_COOKIES "$NODOCK_SECURE_COOKIES"
    echo "Updated NODOCK_HOST and NODOCK_SECURE_COOKIES for $NODOCK_DOMAIN"
  fi
fi
if [[ "$NODOCK_PROXY" == "1" ]]; then
  set_env_value NODOCK_PROXY "caddy"
  set_env_value NODOCK_DOMAIN "$NODOCK_DOMAIN"
  [[ -n "$NODOCK_PUBLIC_IPS" ]] && set_env_value NODOCK_PUBLIC_IPS "$NODOCK_PUBLIC_IPS"
fi
if [[ "$NODOCK_SEPARATE_APPS" == "1" ]]; then
  set_env_value NODOCK_APPS_GROUP "$APPS_GROUP"
  set_env_value NODOCK_RUNNER_SOCKET "$RUNNER_SOCKET"
  set_env_value PM2_HOME "$APPS_HOME/.pm2"
else
  set_env_value NODOCK_APPS_GROUP ""
  set_env_value NODOCK_RUNNER_SOCKET ""
  if [[ "$OLD_PM2_HOME" == "$NODOCK_HOME/apps-home/.pm2" ]]; then
    set_env_value PM2_HOME "$NODOCK_HOME/.pm2"
  fi
fi
chmod 0600 "$NODOCK_ENV_FILE"
# The env file above is private; everything written below (Caddy, units) must stay world-readable.
umask 022
NODOCK_PORT="$(env_file_value NODOCK_PORT "$NODOCK_PORT")"
NODOCK_HOST="$(env_file_value NODOCK_HOST "$NODOCK_HOST")"

# systemd sandbox for both units. The services already run as an unprivileged user; this also keeps
# them (and the apps) from gaining privileges (sudo, setuid), writing to /usr, /boot or /etc, or
# touching kernel settings. NODOCK_HARDEN=0 turns it off.
HARDENING=""
if [[ "$NODOCK_HARDEN" == "1" ]]; then
  HARDENING="NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=full
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
ProtectClock=yes
ProtectHostname=yes
RestrictSUIDSGID=yes
RestrictRealtime=yes
LockPersonality=yes
CapabilityBoundingSet="
  case "$NODOCK_HOME" in
    /home/*|/root|/root/*) ;;  # the NoDock home lives under /home: other homes stay visible
    *) HARDENING="$HARDENING
ProtectHome=yes" ;;
  esac
fi

PM2_BINARY="$(env_file_value NODOCK_PM2 "$PM2_BINARY")"
PM2_HOME_DIR="$(env_file_value PM2_HOME "$NODOCK_HOME/.pm2")"
# Isolated: what NoDock and the apps create in the app folders stays writable by both (group).
NODOCK_HARDENING="$HARDENING"
if [[ "$NODOCK_SEPARATE_APPS" == "1" ]]; then
  SERVICE_UMASK=0002
  NODOCK_GROUPS="SupplementaryGroups=$APPS_GROUP"
  # NoDock marks the app folders setgid so what it writes there (runtime .env, PM2 config) belongs
  # to the apps group: RestrictSUIDSGID would refuse it. The apps themselves keep it, and run with
  # NoNewPrivileges, which ignores setuid/setgid bits anyway.
  NODOCK_HARDENING="$(printf '%s\n' "$HARDENING" | grep -vx 'RestrictSUIDSGID=yes' || true)"
else
  SERVICE_UMASK=0027
  NODOCK_GROUPS=""
fi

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
User=$APPS_USER
Group=$APPS_GROUP
WorkingDirectory=$APPS_HOME
Environment=HOME=$APPS_HOME
Environment=PM2_HOME=$PM2_HOME_DIR
Environment=PATH=$SERVICE_PATH
Environment=LANG=C.UTF-8
PIDFile=$PM2_HOME_DIR/pm2.pid
ExecStart=$PM2_BINARY ping
ExecStop=$PM2_BINARY kill
Restart=on-failure
RestartSec=5
LimitNOFILE=infinity
UMask=$SERVICE_UMASK
$HARDENING

[Install]
WantedBy=multi-user.target
EOF

# NoDock appends its output to $LOG_DIR, which the "Logs NoDock" page reads.
cat >"$NODOCK_SERVICE_FILE" <<EOF
[Unit]
Description=NoDock native app deployment dashboard
After=network-online.target nodock-pm2.service nodock-runner.service
Wants=network-online.target nodock-pm2.service

[Service]
Type=simple
User=$NODOCK_USER
Group=$NODOCK_GROUP
$NODOCK_GROUPS
EnvironmentFile=$NODOCK_ENV_FILE
WorkingDirectory=$NODOCK_HOME
ExecStart=$VENV_DIR/bin/nodock
StandardOutput=append:$LOG_DIR/nodock.out.log
StandardError=append:$LOG_DIR/nodock.err.log
Restart=always
RestartSec=3
KillSignal=SIGINT
TimeoutStopSec=30
UMask=$SERVICE_UMASK
$NODOCK_HARDENING

[Install]
WantedBy=multi-user.target
EOF

if [[ "$NODOCK_SEPARATE_APPS" == "1" ]]; then
  # nodock-runner: runs, as the apps user, the commands NoDock starts for an app (pm2, install,
  # build...). Standard library only, from a root-owned copy. NoDock reaches it through a socket
  # of the apps group; if it is down, those commands fail instead of running as NoDock.
  install -d -m 0755 -o root -g root /usr/local/lib/nodock
  install -m 0644 -o root -g root "$ROOT/nodock/runner.py" /usr/local/lib/nodock/runner.py
  cat >"$NODOCK_RUNNER_SERVICE_FILE" <<EOF
[Unit]
Description=NoDock command runner for the apps (user $APPS_USER)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$APPS_USER
Group=$APPS_GROUP
WorkingDirectory=$APPS_HOME
Environment=HOME=$APPS_HOME
Environment=PATH=$SERVICE_PATH
Environment=LANG=C.UTF-8
RuntimeDirectory=nodock-runner
RuntimeDirectoryMode=0750
ExecStart=/usr/bin/python3 -I /usr/local/lib/nodock/runner.py $RUNNER_SOCKET
Restart=always
RestartSec=2
# A PM2 daemon started through the runner must survive a restart of the runner.
KillMode=process
LimitNOFILE=infinity
UMask=$SERVICE_UMASK
$HARDENING

[Install]
WantedBy=multi-user.target
EOF
elif [[ -f "$NODOCK_RUNNER_SERVICE_FILE" ]]; then
  systemctl disable --now nodock-runner.service >/dev/null 2>&1 || true
  rm -f "$NODOCK_RUNNER_SERVICE_FILE"
fi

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
if [[ "$NODOCK_SEPARATE_APPS" == "1" ]]; then
  systemctl enable nodock-runner.service >/dev/null
fi

caddy_minor() {
  caddy version 2>/dev/null | sed -n 's/^v2\.\([0-9]*\)\..*/\1/p' | head -n 1
}

# Add a line to the Caddyfile once; the packaged example page is replaced.
caddy_import() {
  local file="$1"
  if [[ ! -f /etc/caddy/Caddyfile ]] || grep -q "/usr/share/caddy" /etc/caddy/Caddyfile; then
    echo "import $file" >/etc/caddy/Caddyfile
  elif ! grep -qxF "import $file" /etc/caddy/Caddyfile; then
    printf '\nimport %s\n' "$file" >>/etc/caddy/Caddyfile
  fi
}

# Move the admin API to a private Unix socket. Prints "changed" when the Caddyfile was modified: the
# running Caddy then has to be restarted, since `caddy reload` would talk to the new address.
# An admin directive already in the global options is the admin's choice and is kept.
caddy_admin_socket() {
  local caddyfile=/etc/caddy/Caddyfile home socket first
  home="$(getent passwd caddy | cut -d: -f6)"
  home="${home:-/var/lib/caddy}"
  socket="unix/$home/admin.sock|0600"
  first="$(grep -vE '^[[:space:]]*(#.*)?$' "$caddyfile" | head -n 1 | tr -d '[:space:]')"
  if [[ "$first" == "{" ]]; then
    # Global options block: look for an admin directive before its closing brace.
    local admin
    admin="$(awk 'NR==1,/^}/' <(grep -vE '^[[:space:]]*(#.*)?$' "$caddyfile") | grep -E '^[[:space:]]*admin([[:space:]]|$)' || true)"
    if [[ -n "$admin" ]]; then
      [[ "$admin" == *"$socket"* ]] || echo "Caddy: keeping the admin directive already in $caddyfile" >&2
      return 0
    fi
    awk -v line="	admin $socket" '!done && /^[[:space:]]*\{[[:space:]]*$/ {print; print line; done=1; next} {print}' \
      "$caddyfile" >"$caddyfile.nodock-tmp"
  else
    { printf '{\n\tadmin %s\n}\n\n' "$socket"; cat "$caddyfile"; } >"$caddyfile.nodock-tmp"
  fi
  chmod 0644 "$caddyfile.nodock-tmp"
  mv "$caddyfile.nodock-tmp" "$caddyfile"
  echo changed
}

if [[ "$NODOCK_PROXY" == "1" ]]; then
  # Caddy from its official repository: distributions ship versions too old for the publication
  # features (2.6 on Ubuntu 24.04).
  if [[ "$(caddy_minor)" =~ ^[0-9]+$ ]] && (( $(caddy_minor) >= CADDY_MIN_MINOR )); then
    echo "Caddy $(caddy version | cut -d' ' -f1) already installed"
  else
    apt-get install -y debian-keyring debian-archive-keyring apt-transport-https gnupg
    curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/gpg.key \
      | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
    chmod 0644 /usr/share/keyrings/caddy-stable-archive-keyring.gpg
    curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt \
      >/etc/apt/sources.list.d/caddy-stable.list
    apt-get update
    apt-get install -y caddy
  fi
  install -d -m 0755 /etc/caddy

  if [[ -n "$NODOCK_DOMAIN" ]]; then
    # NoDock itself: Let's Encrypt certificate for the domain, forwarded to 127.0.0.1.
    CADDY_SITE=/etc/caddy/nodock.caddy
    {
      echo "$NODOCK_DOMAIN {"
      echo "  encode zstd gzip"
      if [[ -n "$NODOCK_ALLOWED_IPS" ]]; then
        echo "  @outside not remote_ip $NODOCK_ALLOWED_IPS"
        echo "  abort @outside"
      fi
      echo "  reverse_proxy 127.0.0.1:$NODOCK_PORT"
      echo "}"
    } >"$CADDY_SITE"
    chmod 0644 "$CADDY_SITE"
    caddy_import "$CADDY_SITE"
  fi

  # Published apps. NoDock (unprivileged) writes only a JSON list in its home; the root-owned
  # nodock-proxy.path unit runs a root-owned copy of nodock/proxy_apply.py, which checks the list,
  # writes nodock-apps.caddy and reloads Caddy.
  PROXY_SPEC="$NODOCK_HOME/config/proxy/sites.json"
  install -d -m 0750 -o "$NODOCK_USER" -g "$NODOCK_GROUP" "$NODOCK_HOME/config/proxy"
  install -d -m 0755 -o root -g root /usr/local/lib/nodock
  install -m 0644 -o root -g root "$ROOT/nodock/proxy_apply.py" /usr/local/lib/nodock/proxy-apply.py
  cat >/etc/nodock/proxy.conf <<EOF
# Read by /usr/local/lib/nodock/proxy-apply.py (root). Written by scripts/install.sh.
SPEC=$PROXY_SPEC
OUTPUT=/etc/caddy/nodock-apps.caddy
STATUS=/var/lib/nodock-proxy/status.json
LOG_DIR=/var/log/caddy/nodock
GROUP=$NODOCK_GROUP
CADDY=$(command -v caddy)
CADDYFILE=/etc/caddy/Caddyfile
RESERVED_HOSTS=$NODOCK_DOMAIN
RESERVED_PORTS=$NODOCK_PORT
EOF
  chmod 0644 /etc/nodock/proxy.conf
  if [[ ! -f /etc/caddy/nodock-apps.caddy ]]; then
    echo "# Generated by NoDock: published apps appear here." >/etc/caddy/nodock-apps.caddy
    chmod 0644 /etc/caddy/nodock-apps.caddy
  fi
  caddy_import /etc/caddy/nodock-apps.caddy

  cat >/etc/systemd/system/nodock-proxy.service <<EOF
[Unit]
Description=Apply the NoDock app publications to Caddy
After=caddy.service

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -I /usr/local/lib/nodock/proxy-apply.py /etc/nodock/proxy.conf
StateDirectory=nodock-proxy
StateDirectoryMode=0755
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ReadWritePaths=/etc/caddy /var/log/caddy
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
EOF
  cat >/etc/systemd/system/nodock-proxy.path <<EOF
[Unit]
Description=Watch the NoDock app publications

[Path]
PathChanged=$PROXY_SPEC
Unit=nodock-proxy.service

[Install]
WantedBy=multi-user.target
EOF
  install -d -m 0755 /var/log/caddy
  chown caddy:caddy /var/log/caddy 2>/dev/null || true
  set_env_value NODOCK_CADDY "$(command -v caddy)"
  systemctl daemon-reload
  systemctl enable caddy nodock-proxy.path >/dev/null
  systemctl restart nodock-proxy.path
  CADDY_ADMIN_CHANGED=""
  if [[ "$NODOCK_CADDY_ADMIN_SOCKET" == "1" ]]; then
    CADDY_ADMIN_CHANGED="$(caddy_admin_socket)"
  fi
  runuser -u caddy -- caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
  if [[ "$CADDY_ADMIN_CHANGED" == "changed" ]]; then
    echo "Caddy: admin API moved to a Unix socket, restarting Caddy"
    systemctl restart caddy
  else
    systemctl reload-or-restart caddy
  fi
  # Apply the current list now (also after a NoDock update).
  systemctl start nodock-proxy.service || echo "Publication: see systemctl status nodock-proxy" >&2
fi

if [[ "$NODOCK_FIREWALL" == "1" ]]; then
  # Only SSH, HTTP and HTTPS stay open: NoDock's port and the app ports (18000-18999) are closed
  # from outside. The SSH ports come from sshd so this cannot lock you out.
  apt-get install -y ufw
  SSH_PORTS="$(sshd -T 2>/dev/null | awk '$1 == "port" {print $2}' | sort -u)"
  # A rule that already covers an SSH port (e.g. limited to the admin's IP) is kept as is:
  # adding "allow <port>/tcp" would open that port to everyone.
  ufw_has_rule_for_port() {
    local port="$1" names="$1(/tcp)?"
    [[ "$port" == "22" ]] && names="$names|OpenSSH"
    ufw show added 2>/dev/null | grep -qE "(^| )($names)( |\$)|port $port( |\$)"
  }
  for port in ${SSH_PORTS:-22}; do
    if ufw_has_rule_for_port "$port"; then
      echo "Firewall: keeping the existing rule for SSH port $port"
    else
      ufw allow "$port/tcp" comment "SSH" >/dev/null
    fi
  done
  ufw allow 80/tcp comment "HTTP (Caddy)" >/dev/null
  ufw allow 443/tcp comment "HTTPS (Caddy)" >/dev/null
  if ip link show tailscale0 >/dev/null 2>&1; then
    # NoDock reached through Tailscale: the private network stays open.
    ufw allow in on tailscale0 comment "Tailscale" >/dev/null
  fi
  if ! ufw status | grep -q "Status: active"; then
    ufw default deny incoming >/dev/null
    ufw default allow outgoing >/dev/null
    ufw --force enable >/dev/null
  fi
  echo "Firewall: open ports are SSH (${SSH_PORTS:-22}), 80 and 443."
fi

if [[ "$NODOCK_START_SERVICE" == "1" ]]; then
  if [[ "$NODOCK_SEPARATE_APPS" == "1" ]]; then
    systemctl restart nodock-runner.service
  fi
  if [[ "$OLD_PM2_USER" != "$APPS_USER" || "$OLD_PM2_HOME" != "$PM2_HOME_DIR" ]] \
    || ! systemctl is-active --quiet nodock-pm2.service; then
    # New PM2 daemon (first install, apps moved to their own user, or a daemon started by an older
    # NoDock inside its own service): stop the previous one. NoDock then restarts, as the right
    # user, the apps that should run (their desired state), so they stop for a few seconds.
    systemctl stop nodock.service || true
    systemctl stop nodock-pm2.service || true
    if id "$OLD_PM2_USER" >/dev/null 2>&1; then
      runuser -u "$OLD_PM2_USER" -- env -i HOME="$NODOCK_HOME" PM2_HOME="$OLD_PM2_HOME" PATH="$SERVICE_PATH" \
        "$PM2_BINARY" kill >/dev/null 2>&1 || true
    fi
    systemctl start nodock-pm2.service
  fi
  systemctl restart nodock.service
fi

echo
echo "NoDock installed."
if [[ "$NODOCK_SEPARATE_APPS" == "1" ]]; then
  echo "  services: systemctl status nodock nodock-pm2 nodock-runner"
  echo "  apps run as: $APPS_USER (no access to NoDock's data and secrets)"
else
  echo "  services: systemctl status nodock nodock-pm2"
fi
echo "  logs:     $LOG_DIR/nodock.err.log"
echo "  config:   $NODOCK_ENV_FILE"
echo "  data:     $NODOCK_HOME"
echo "  url:      http://127.0.0.1:$NODOCK_PORT"
if [[ -n "$NODOCK_DOMAIN" ]]; then
  echo "  public:   https://$NODOCK_DOMAIN  (the DNS record must point to this server)"
  echo "            then enable the 2FA in Parametres > Double authentification."
elif [[ "$NODOCK_HOST" == "0.0.0.0" ]]; then
  echo "  lan:      http://<server-ip>:$NODOCK_PORT"
fi
if [[ "$NODOCK_PROXY" == "1" ]]; then
  echo "  apps:     publish each app from its Publication tab (Caddy, HTTPS)."
  echo "            status: systemctl status nodock-proxy.path nodock-proxy caddy"
fi
if [[ "$GENERATED_PASSWORD" == "1" ]]; then
  echo
  echo "  login:    $NODOCK_ADMIN_USER / $NODOCK_ADMIN_PASSWORD"
  echo "            generated password: note it, then change it in Parametres > Compte administrateur."
fi
