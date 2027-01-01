#!/usr/bin/env bash
# SheepIt Manager installer. Run again at any time to update.
#   curl -fsSL https://raw.githubusercontent.com/jazzathedev/sheepit-manager/main/install.sh | sudo bash
set -euo pipefail

REPO=jazzathedev/sheepit-manager
APP=/opt/sheepit-manager
DATA=/var/lib/sheepit-manager
CONF=/etc/sheepit-manager
SERVICE_USER=sheepit-manager
CADDY_VERSION=2.11.9
CADDY_SHA512=0e85544340290a16ce4bfb76fe7d65e9de1bf3a6e67f5ccfff30b30d27ea4c73e078077b7bf3e58ae60b6b12e44327705287059c775bca5782e8ee85ea7edd75

say() { printf '\n==> %s\n' "$*"; }
die() { printf '\nError: %s\n' "$*" >&2; exit 1; }

usage() {
    cat <<USAGE
Usage: install.sh [options]
  --domain NAME   Serve on this domain instead of the server's IP address
  --port PORT     HTTPS port (default 443)
  --uninstall     Remove everything, including settings
USAGE
}

uninstall() {
  say "Removing SheepIt Manager"
  systemctl disable --now sheepit-manager sheepit-manager-web 2>/dev/null || true
  rm -f /etc/systemd/system/sheepit-manager.service /etc/systemd/system/sheepit-manager-web.service
  rm -f /usr/local/bin/sheepit-manager
  rm -rf "$APP" "$DATA" "$CONF" /var/lib/private/sheepit-manager-web /var/lib/sheepit-manager-web
  systemctl daemon-reload
  if id "$SERVICE_USER" >/dev/null 2>&1; then userdel "$SERVICE_USER"; fi
  say "Removed. Java and the other apt packages were left installed."
}

install_packages() {
  say "Installing packages"
  export DEBIAN_FRONTEND=noninteractive
  local apt=(apt-get -o DPkg::Lock::Timeout=300 -qq)
  "${apt[@]}" update
  # The libraries are what Blender needs to start on a server with no desktop.
  "${apt[@]}" install -y --no-install-recommends ca-certificates curl python3 tar xz-utils \
  libx11-6 libxi6 libxxf86vm1 libxfixes3 libxrender1 libxext6 libxkbcommon0 \
  libsm6 libice6 libgl1 libegl1 libgomp1 >/dev/null
}

# The SheepIt client needs Java 21 or newer, which older releases do not package.
install_java() {
  local version
  for version in 21 25; do
    # Not `grep -q`: it exits early, and pipefail turns that into a failure.
    if apt-cache policy "openjdk-$version-jre-headless" | grep 'Candidate: [0-9]' >/dev/null; then
      apt-get -o DPkg::Lock::Timeout=300 -qq install -y --no-install-recommends \
      "openjdk-$version-jre-headless" >/dev/null
      JAVA_BIN=$(dpkg -L "openjdk-$version-jre-headless" | sed -n '\|/bin/java$|p')
      [ -x "$JAVA_BIN" ] || die "Java was installed but could not be found"
      rm -rf "$APP/jre"
      return
    fi
  done
  say "Installing Java 21 from Eclipse Temurin"
  local url=https://api.adoptium.net/v3/binary/latest/21/ga/linux/x64/jre/hotspot/normal/eclipse
  local sum
  curl -fsSL --retry 3 -o "$TMP/jre.tar.gz" "$url"
  sum=$(curl -fsSL --retry 3 'https://api.adoptium.net/v3/assets/latest/21/hotspot?architecture=x64&image_type=jre&os=linux' |
  python3 -c 'import json,sys; print(json.load(sys.stdin)[0]["binary"]["package"]["checksum"])')
  echo "$sum  $TMP/jre.tar.gz" | sha256sum -c --quiet - || die "Java download is corrupt"
  rm -rf "$APP/jre"
  mkdir -p "$APP/jre"
  tar xzf "$TMP/jre.tar.gz" -C "$APP/jre" --strip-components=1 --no-same-owner
  JAVA_BIN=$APP/jre/bin/java
}

install_caddy() {
  if [ -x "$APP/caddy" ] && "$APP/caddy" version | grep "^v$CADDY_VERSION " >/dev/null; then return; fi
  say "Installing Caddy $CADDY_VERSION"
  curl -fsSL --retry 3 -o "$TMP/caddy.tar.gz" \
  "https://github.com/caddyserver/caddy/releases/download/v$CADDY_VERSION/caddy_${CADDY_VERSION}_linux_amd64.tar.gz"
  echo "$CADDY_SHA512  $TMP/caddy.tar.gz" | sha512sum -c --quiet - || die "Caddy download is corrupt"
  tar xzf "$TMP/caddy.tar.gz" -C "$TMP" caddy
  install -m 755 "$TMP/caddy" "$APP/caddy"
}

install_app() {
  local source
  source=$(dirname "$(readlink -f "${BASH_SOURCE[0]:-/}")")
  if [ ! -f "$source/manager.py" ]; then
    say "Downloading SheepIt Manager"
    curl -fsSL --retry 3 "https://codeload.github.com/$REPO/tar.gz/refs/heads/main" | tar xz -C "$TMP"
    source=$TMP/sheepit-manager-main
  fi
  install -d -m 755 "$APP/web"
  install -m 644 "$source/manager.py" "$APP/manager.py"
  install -m 644 "$source"/web/* "$APP/web/"
  rm -rf "$APP/shim"
  cp -r "$source/shim" "$APP/shim"
  chown -R root:root "$APP/shim"
  chmod -R u=rwX,go=rX "$APP/shim"
  install -m 755 "$source/install.sh" "$APP/install.sh"
  install -m 755 "$source/sheepit-manager" /usr/local/bin/sheepit-manager
}

# Prints the address to serve on, and whether the internet can reach it directly.
detect_address() {
    python3 - <<'PY'
import ipaddress, socket
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.connect(("1.1.1.1", 53))
ip = s.getsockname()[0]
print(ip, "public" if ipaddress.ip_address(ip).is_global else "private")
PY
}

write_caddyfile() {
  local reach=public site issuers
  if [ -n "$DOMAIN" ]; then
    HOST=$DOMAIN
  else
    read -r HOST reach < <(detect_address) || die "Could not work out this server's IP address"
  fi
  site=https://$HOST
  [ "$PORT" = 443 ] || site=$site:$PORT
  URL=$site
  
  # Let's Encrypt only issues certificates for IP addresses on its short-lived profile.
  # The self-signed issuer is a fallback so the page still loads if that fails.
  issuers='        issuer internal'
  if [ "$reach" = public ]; then
    local profile=''
    [ -n "$DOMAIN" ] || profile=$' {\n            profile shortlived\n        }'
    issuers="        issuer acme$profile"$'\n'"$issuers"
  fi
  
  {
    echo '{'
    echo '    admin off'
    echo '    skip_install_trust'
    echo "    default_sni $HOST"
    [ "$PORT" = 443 ] || echo '    auto_https disable_redirects'
    echo '}'
    echo
    echo "$site {"
    echo '    tls {'
    echo "$issuers"
    echo '    }'
    echo '    encode'
    echo '    reverse_proxy 127.0.0.1:8377'
    echo '}'
  } > "$CONF/Caddyfile"
  chmod 644 "$CONF/Caddyfile"
  printf 'DOMAIN=%s\nPORT=%s\nURL=%s\n' "$DOMAIN" "$PORT" "$URL" > "$CONF/install.env"
}

write_services() {
    cat > /etc/systemd/system/sheepit-manager.service <<UNIT
[Unit]
Description=SheepIt Manager
After=network-online.target
Wants=network-online.target

[Service]
User=$SERVICE_USER
Environment=SHEEPIT_DATA=$DATA
Environment=SHEEPIT_JAVA=$JAVA_BIN
Environment=PYTHONUNBUFFERED=1
ExecStart=/usr/bin/python3 $APP/manager.py
Restart=always
RestartSec=5
# The manager asks the client to quit cleanly before it exits.
KillMode=mixed
TimeoutStopSec=30
# A render that runs out of memory must not take the manager down with it.
OOMPolicy=continue
StateDirectory=sheepit-manager
StateDirectoryMode=0700
UMask=0077
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
UNIT
  
    cat > /etc/systemd/system/sheepit-manager-web.service <<UNIT
[Unit]
Description=HTTPS for SheepIt Manager
After=network-online.target
Wants=network-online.target

[Service]
DynamicUser=true
StateDirectory=sheepit-manager-web
Environment=XDG_DATA_HOME=/var/lib/sheepit-manager-web
Environment=XDG_CONFIG_HOME=/var/lib/sheepit-manager-web
ExecStart=$APP/caddy run --config $CONF/Caddyfile
Restart=always
RestartSec=5
AmbientCapabilities=CAP_NET_BIND_SERVICE
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
NoNewPrivileges=true
ProtectHome=true

[Install]
WantedBy=multi-user.target
UNIT
  systemctl daemon-reload
}

check_ports() {
  local ports=("$PORT") port
  [ "$PORT" != 443 ] || ports+=(80)
  systemctl stop sheepit-manager-web 2>/dev/null || true
  for port in "${ports[@]}"; do
    if [ -n "$(ss -Hltn "sport = :$port")" ]; then
      systemctl start sheepit-manager-web 2>/dev/null || true
      die "Port $port is already in use. Free it, or pick another port with --port 8443"
    fi
  done
}

open_firewall() {
  if command -v ufw >/dev/null && ufw status | grep '^Status: active' >/dev/null; then
    say "Opening the firewall"
    ufw allow "$PORT/tcp" >/dev/null
    [ "$PORT" != 443 ] || ufw allow 80/tcp >/dev/null
  fi
}

wait_until_up() {
  local _
  say "Waiting for the web page and its certificate"
  for _ in $(seq 45); do
    if curl -fsS -o /dev/null --max-time 5 "$URL/" 2>/dev/null; then TRUSTED=yes; return; fi
    sleep 1
  done
  if curl -fsSk -o /dev/null --max-time 5 "$URL/" 2>/dev/null; then TRUSTED=no; return; fi
  die "The web page did not come up. Check: journalctl -u sheepit-manager -u sheepit-manager-web"
}

main() {
  local DOMAIN='' PORT=443 HOST='' URL='' JAVA_BIN='' TRUSTED='' PASSWORD=''
  [ "$(id -u)" = 0 ] || die "Run this as root (add sudo)"
  # shellcheck source=/dev/null
  if [ -f "$CONF/install.env" ]; then . "$CONF/install.env"; fi
  while [ $# -gt 0 ]; do
    case $1 in
      --domain) DOMAIN=${2:?--domain needs a value}; shift 2 ;;
      --port) PORT=${2:?--port needs a value}; shift 2 ;;
      --uninstall) uninstall; exit ;;
      -h|--help) usage; exit ;;
      *) usage; die "Unknown option $1" ;;
    esac
  done
  [[ $PORT =~ ^[0-9]{1,5}$ ]] || die "Invalid port"
  [[ $DOMAIN =~ ^[A-Za-z0-9.-]*$ ]] || die "Invalid domain"
  [ "$(uname -m)" = x86_64 ] || die "SheepIt only supports x86_64 Linux"
  command -v apt-get >/dev/null || die "Only Debian and Ubuntu are supported"
  command -v systemctl >/dev/null || die "systemd is required"
  
  TMP=$(mktemp -d)
  trap 'rm -rf "$TMP"' EXIT
  
  check_ports
  install_packages
  install -d -m 755 "$APP" "$CONF"
  install_java
  install_caddy
  install_app
  id "$SERVICE_USER" >/dev/null 2>&1 ||
  useradd --system --home-dir "$DATA" --no-create-home --shell /usr/sbin/nologin "$SERVICE_USER"
  install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 700 "$DATA"
  write_caddyfile
  write_services
  if [ ! -f "$DATA/auth.json" ]; then
    PASSWORD=$(python3 -c 'import secrets; a="abcdefghjkmnpqrstuvwxyz23456789"; print("-".join("".join(secrets.choice(a) for _ in range(5)) for _ in range(4)))')
    printf '%s\n' "$PASSWORD" | sheepit-manager set-password
  fi
  open_firewall
  systemctl enable -q sheepit-manager sheepit-manager-web
  systemctl restart sheepit-manager sheepit-manager-web
  wait_until_up
  
  printf '\nSheepIt Manager is ready.\n\n  Address:   %s\n' "$URL"
  if [ -n "$PASSWORD" ]; then
    printf '  Password:  %s\n\nSave the password now, it is not shown again.\n' "$PASSWORD"
  else
    printf '  Password:  unchanged (reset it with: sheepit-manager password)\n'
  fi
  if [ "$TRUSTED" = no ]; then
    printf '\nThere is no trusted certificate yet, so your browser will show a warning.\n'
  fi
}

main "$@"
