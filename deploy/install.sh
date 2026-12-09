#!/usr/bin/env bash
# Install the portal inside LXC 103. Run as root from the unpacked folder:
#     bash deploy/install.sh
# Safe to run again: it never overwrites an existing /etc/portal/portal.env.
# Test switches (used only for dry runs): DESTROOT=<dir> SKIP_APT=1 SKIP_USER=1 SKIP_SYSTEMD=1
set -euo pipefail

SRC="$(cd "$(dirname "$0")/.." && pwd)"
ROOT="${DESTROOT:-}"
APP="$ROOT/opt/portal"
ETC="$ROOT/etc/portal"
VAR="$ROOT/var/lib/portal"
UNIT="$ROOT/etc/systemd/system/portal.service"

[ "$(id -u)" -eq 0 ] || { echo "Run as root." >&2; exit 1; }

# An older install served port 80 itself; Caddy takes that port over, so stop the portal first.
WAS_ACTIVE=""
if [ -z "${SKIP_SYSTEMD:-}" ] && systemctl is-active --quiet portal 2>/dev/null; then
    WAS_ACTIVE=1
    systemctl stop portal
fi

if [ -z "${SKIP_APT:-}" ]; then
    apt-get update -q
    apt-get install -y -q python3 python3-venv openssl ca-certificates caddy
fi

if [ -z "${SKIP_USER:-}" ] && ! id portal >/dev/null 2>&1; then
    useradd --system --home-dir /opt/portal --shell /usr/sbin/nologin portal
fi

install -d "$APP" "$ETC" "$VAR"
rm -rf "$APP/app"
cp -r "$SRC/app" "$APP/app"
find "$APP/app" -name __pycache__ -type d -prune -exec rm -rf {} +
cp "$SRC/requirements.txt" "$APP/requirements.txt"

if [ ! -x "$APP/venv/bin/pip" ]; then
    python3 -m venv "$APP/venv"
fi
"$APP/venv/bin/pip" install --quiet --upgrade pip
"$APP/venv/bin/pip" install --quiet -r "$APP/requirements.txt"
"$APP/venv/bin/pip" freeze > "$APP/requirements.lock"

ENVFILE="$ETC/portal.env"
if [ ! -f "$ENVFILE" ]; then
    (umask 077; cp "$SRC/deploy/portal.env.example" "$ENVFILE")
    SESSION="$(openssl rand -hex 32)"
    RADIUS="$(openssl rand -hex 24)"
    FERNET="$("$APP/venv/bin/python" -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"
    sed -i "s|^SESSION_SECRET=.*|SESSION_SECRET=$SESSION|; s|^FERNET_KEY=.*|FERNET_KEY=$FERNET|; s|^RADIUS_PASS=.*|RADIUS_PASS=$RADIUS|" "$ENVFILE"
    echo "Created $ENVFILE with new secrets."
else
    echo "Kept your existing $ENVFILE."
    if ! grep -qE '^[[:space:]]*PORTAL_ADDRESS=' "$ENVFILE"; then  # settings file from before render.sh
        printf '\n# This machine'"'"'s LAN address (fills in the router and Caddy files)\nPORTAL_ADDRESS=10.20.0.31\n' >> "$ENVFILE"
        echo "Added PORTAL_ADDRESS=10.20.0.31 to $ENVFILE. Change it if this machine has another address."
    fi
    if ! grep -qE '^[[:space:]]*PUBLIC_URL=' "$ENVFILE"; then
        printf '\n# Public HTTPS name for the login pages; deploy/https-setup.sh fills it in\nPUBLIC_URL=\n' >> "$ENVFILE"
    fi
    # The old landing pages showed a certificate warning; empty now means the portal's own /welcome page.
    if grep -qE '^LANDING_(MEMBER|GUEST)=https://(test|guest)\.media\.lan$' "$ENVFILE"; then
        sed -i -E 's#^(LANDING_(MEMBER|GUEST))=https://(test|guest)\.media\.lan$#\1=#' "$ENVFILE"
        echo "People now land on the portal's welcome page after login (LANDING_MEMBER and LANDING_GUEST cleared)."
    fi
    if grep -qE '^MEMBER_PORTAL_URL=https://portal\.media\.lan/?$' "$ENVFILE"; then
        sed -i -E 's#^MEMBER_PORTAL_URL=.*#MEMBER_PORTAL_URL=#' "$ENVFILE"
        echo "MEMBER_PORTAL_URL cleared: the dashboard follows PUBLIC_URL once HTTPS is set up."
    fi
fi

if [ -z "${SKIP_USER:-}" ]; then
    chown -R root:portal "$ETC"
    chown portal:portal "$VAR"
    chown -R root:root "$APP"
fi
chmod 750 "$ETC" "$VAR"
chmod 640 "$ENVFILE"

if [ -z "${SKIP_SYSTEMD:-}" ]; then
    install -d "$(dirname "$UNIT")"
    cp "$SRC/deploy/portal.service" "$UNIT"
    systemctl daemon-reload
    systemctl enable portal >/dev/null 2>&1 || true
fi

# Caddy in front of the app (ports 80 and 443); also writes the router and LXC 101 files.
DESTROOT="$ROOT" bash "$SRC/deploy/caddy-apply.sh"
if [ -z "${SKIP_USER:-}" ]; then
    chown -R root:portal "$ETC/generated"
fi
if [ -n "$WAS_ACTIVE" ]; then
    systemctl start portal
fi

echo
echo "Installed. Next:"
echo "  1. Edit $ENVFILE and set LDAP_BIND_PASSWORD (the LLDAP 'portal' account password)."
echo "  2. Copy the CA certificate to $ETC/ca.crt"
echo "  3. systemctl start portal && systemctl status portal"
echo "  4. HTTPS login pages: PUBLIC_URL=https://portal.webmart.one CF_API_TOKEN=... bash deploy/https-setup.sh"
echo "  5. Router and LXC 101 Caddy files with your addresses are in $ETC/generated/"
echo "     (after changing an address in $ENVFILE, run: bash deploy/caddy-apply.sh)"
echo
echo "On LXC 102, switch FreeRADIUS with:"
PORTAL_ADDRESS="$(grep -E '^[[:space:]]*PORTAL_ADDRESS=' "$ENVFILE" | tail -n 1 | cut -d= -f2- | tr -d '[:space:]')"
RADIUS_PASS="$(grep -E '^RADIUS_PASS=' "$ENVFILE" | tail -n 1 | cut -d= -f2-)"
echo "  PORTAL_URL=http://$PORTAL_ADDRESS RADIUS_PORTAL_PASSWORD=$RADIUS_PASS bash freeradius-switch.sh"
