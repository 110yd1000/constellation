#!/usr/bin/env bash
# Set up Immich (photos) on LXC 105 with single sign-on through Authelia. Run as root on LXC 105:
#     bash immich/immich-setup.sh [/etc/immich/immich.env]
# Before the first run (README, "Photos on LXC 105"):
#   1. cp immich/immich.env.example /etc/immich/immich.env and check it.
#   2. Copy /etc/authelia/secrets/oidc-clients.env from LXC 102 to /etc/immich/oidc-clients.env.
# Safe to run again (after changing immich.env): finished steps are skipped and the passwords made
# on the first run are kept. Needs internet (LTE) on the first run, to install Docker and pull the
# images; Immich also downloads its face and search models the first time it needs them.
# Test switches: DESTROOT, SKIP_DOCKER (write files only).
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="${DESTROOT:-}"
ETC="$ROOT/etc/immich"
ENVFILE="${1:-$ETC/immich.env}"
SECRETS="$ETC/secrets"
[ -n "$ROOT" ] || [ "$(id -u)" -eq 0 ] || { echo "Run as root." >&2; exit 1; }
[ -f "$ENVFILE" ] || { echo "No $ENVFILE yet: cp immich/immich.env.example $ENVFILE and check it." >&2; exit 1; }

val() {  # last NAME=value line, without surrounding spaces or quotes
    { grep -E "^[[:space:]]*$1=" "$ENVFILE" || true; } | tail -n 1 | cut -d= -f2- \
        | sed 's/^[[:space:]]*//; s/[[:space:]]*$//; s/^"\(.*\)"$/\1/'
}
fail() { echo "$1 in $ENVFILE $2" >&2; exit 1; }
ip_ok() {
    local IFS=. a b c d
    [[ "$1" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || return 1
    read -r a b c d <<< "$1"
    for n in "$a" "$b" "$c" "$d"; do [ "$n" -le 255 ] || return 1; done
}

# 1. Settings.
DOMAIN="$(val DOMAIN)";               [[ "$DOMAIN" =~ ^[a-z0-9-]+(\.[a-z0-9-]+)+$ ]] || fail DOMAIN "must be a domain such as webmart.one (got '$DOMAIN')."
PROXY_ADDRESS="$(val PROXY_ADDRESS)"; ip_ok "$PROXY_ADDRESS" || fail PROXY_ADDRESS "must be the IPv4 address of LXC 101 (got '$PROXY_ADDRESS')."
TZ_="$(val TZ)";                      [[ "$TZ_" =~ ^[A-Za-z_]+(/[A-Za-z0-9_+-]+)*$ ]] || fail TZ "must be a time zone such as Africa/Harare (got '$TZ_')."
UPLOAD_LOCATION="$(val UPLOAD_LOCATION)";   [[ "$UPLOAD_LOCATION" =~ ^/[A-Za-z0-9/_.-]+$ ]] || fail UPLOAD_LOCATION "must be an absolute folder path (got '$UPLOAD_LOCATION')."
DB_DATA_LOCATION="$(val DB_DATA_LOCATION)"; [[ "$DB_DATA_LOCATION" =~ ^/[A-Za-z0-9/_.-]+$ ]] || fail DB_DATA_LOCATION "must be an absolute folder path (got '$DB_DATA_LOCATION')."
VERSION="$(val IMMICH_VERSION)";      [[ "$VERSION" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail IMMICH_VERSION "must be a fixed version such as v3.1.0, not release or v3 (got '$VERSION')."
for name in VALKEY_IMAGE DATABASE_IMAGE; do
    v="$(val "$name")"
    [[ "$v" =~ ^[a-z0-9./_-]+:[A-Za-z0-9._-]+$ ]] && [[ "$v" != *:latest ]] \
        || fail "$name" "must be an image with a fixed version, such as docker.io/valkey/valkey:9 (got '$v')."
done
ADMIN_EMAIL="$(val ADMIN_EMAIL)";     [[ "$ADMIN_EMAIL" =~ ^[a-z0-9._-]+@[a-z0-9.-]+$ ]] || fail ADMIN_EMAIL "must be an email-style address such as admin@immich.invalid (got '$ADMIN_EMAIL')."

# 2. Secrets: made once, kept in $SECRETS (root only).
install -d -m 700 "$ETC" "$SECRETS"
for s in admin_password db_password; do
    if [ ! -s "$SECRETS/$s" ]; then   # letters and digits only: the database password goes into a URL-safe setting
        (umask 077; openssl rand -base64 33 | tr -dc 'A-Za-z0-9' | head -c 24 > "$SECRETS/$s")
    fi
done
(umask 077; printf 'DB_PASSWORD=%s\n' "$(cat "$SECRETS/db_password")" > "$SECRETS/db.env")
chmod 400 "$SECRETS/admin_password" "$SECRETS/db_password" "$SECRETS/db.env"
CLIENTS="$ETC/oidc-clients.env"
IMMICH_OIDC_SECRET="$({ grep -E "^IMMICH_OIDC_SECRET=" "$CLIENTS" 2>/dev/null || true; } | tail -n 1 | cut -d= -f2-)"
if [ -z "$IMMICH_OIDC_SECRET" ]; then
    cat >&2 <<EOT
$CLIENTS is missing or has no IMMICH_OIDC_SECRET. It holds the sign-in secrets that Authelia made on LXC 102.
Run sso/authelia-setup.sh on LXC 102 again (with the updated sso.env), then copy the file from the
Proxmox host shell:
    pct pull 102 /etc/authelia/secrets/oidc-clients.env /root/oidc-clients.env
    pct push 105 /root/oidc-clients.env /etc/immich/oidc-clients.env --perms 400
    rm /root/oidc-clients.env
EOT
    exit 1
fi
chmod 400 "$CLIENTS"

# 3. Folders, compose file and the immich-compose helper.
install -d -m 755 "$ROOT$UPLOAD_LOCATION"
install -d -m 700 "$ROOT$DB_DATA_LOCATION"
install -m 644 "$HERE/docker-compose.yml" "$ETC/"
ENV_ABS="$(cd "$(dirname "$ENVFILE")" && pwd)/$(basename "$ENVFILE")"; ENV_ABS="${ENV_ABS#"$ROOT"}"
install -d -m 755 "$ROOT/usr/local/bin"
cat > "$ROOT/usr/local/bin/immich-compose" <<EOT
#!/bin/sh
# docker compose for Immich (written by immich-setup.sh). Examples:
#   immich-compose ps        immich-compose logs -f immich-server        immich-compose restart immich-server
exec docker compose -p immich --env-file $ENV_ABS --env-file /etc/immich/secrets/db.env -f /etc/immich/docker-compose.yml "\$@"
EOT
chmod 755 "$ROOT/usr/local/bin/immich-compose"
[ -n "${SKIP_DOCKER:-}" ] && { echo "Files written under ${ROOT:-/} (Docker skipped)."; exit 0; }

# 4. Docker, from Docker's own repository (Debian's compose is too old for this file).
if ! docker compose version >/dev/null 2>&1; then
    echo "Installing Docker..."
    apt-get update -q
    apt-get install -y -q ca-certificates curl
    install -d -m 755 /etc/apt/keyrings
    curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc
    chmod 644 /etc/apt/keyrings/docker.asc
    # shellcheck disable=SC1091
    CODENAME="$(. /etc/os-release && echo "$VERSION_CODENAME")"
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian $CODENAME stable" \
        > /etc/apt/sources.list.d/docker.list
    apt-get update -q
    apt-get install -y -q docker-ce docker-ce-cli containerd.io docker-compose-plugin
fi
command -v python3 >/dev/null || apt-get install -y -q python3
command -v curl >/dev/null || apt-get install -y -q curl

# 5. Sign-in page reachable from here? Immich reads it when someone signs in (and once now).
if ! curl -fsS -m 10 -o /dev/null "https://auth.$DOMAIN/.well-known/openid-configuration"; then
    echo "Cannot reach https://auth.$DOMAIN from this machine. Check that LXC 105 uses the router as its" >&2
    echo "DNS server (it answers auth.$DOMAIN locally), that sso/mikrotik-sso.rsc is applied, and that Caddy and Authelia run." >&2
    exit 1
fi

# 6. Start Immich (images are pulled first, so a wrong version stops here, before any change).
echo "Downloading Immich images (first run only)..."
immich-compose pull -q
immich-compose up -d --remove-orphans

# 7. Admin account and sign-in, through Immich's own API.
echo "Configuring Immich:"
DOMAIN="$DOMAIN" ADMIN_EMAIL="$ADMIN_EMAIL" ADMIN_PASSWORD="$(cat "$SECRETS/admin_password")" \
IMMICH_OIDC_SECRET="$IMMICH_OIDC_SECRET" python3 "$HERE/configure_immich.py"

echo
echo "Done. Local admin account in Immich: $ADMIN_EMAIL, password in $SECRETS/admin_password"
echo "(open https://photos.$DOMAIN/auth/login?autoLaunch=0 if the page sends you straight to Authelia)."
echo "Next: on LXC 101 apply the updated Caddyfile-apps.snippet (sso/wildcard-cert.sh), set IMMICH_URL=https://photos.$DOMAIN"
echo "in portal.env on LXC 103, and open https://photos.$DOMAIN on a phone."
