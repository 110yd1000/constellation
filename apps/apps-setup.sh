#!/usr/bin/env bash
# Set up the media apps on LXC 104 (Jellyfin, Navidrome, Kavita, Audiobookshelf) with single
# sign-on. Run as root on LXC 104:
#     bash apps/apps-setup.sh [/etc/media-apps/apps.env]
# Before the first run (README, "Media apps on LXC 104"):
#   1. cp apps/apps.env.example /etc/media-apps/apps.env and check it.
#   2. Copy /etc/authelia/secrets/oidc-clients.env from LXC 102 to /etc/media-apps/oidc-clients.env.
#   3. Create the read-only LLDAP account for Jellyfin (apps/lldap-jellyfin-account.md). Pass its
#      password once as JELLYFIN_LDAP_PASSWORD=..., or leave it out and the script makes one.
# Safe to run again (after changing apps.env or adding Kavita libraries): finished steps are
# skipped. Needs internet (LTE) on the first run, to install Docker, the app images and the
# Jellyfin LDAP plugin. Test switches: DESTROOT, SKIP_DOCKER (write files only).
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="${DESTROOT:-}"
ETC="$ROOT/etc/media-apps"
ENVFILE="${1:-$ETC/apps.env}"
SECRETS="$ETC/secrets"
[ -n "$ROOT" ] || [ "$(id -u)" -eq 0 ] || { echo "Run as root." >&2; exit 1; }
[ -f "$ENVFILE" ] || { echo "No $ENVFILE yet: cp apps/apps.env.example $ENVFILE and check it." >&2; exit 1; }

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
LDAP_HOST="$(val LDAP_HOST)";         ip_ok "$LDAP_HOST" || fail LDAP_HOST "must be the IPv4 address of LXC 102 (got '$LDAP_HOST')."
LDAP_PORT="$(val LDAP_PORT)";         [[ "$LDAP_PORT" =~ ^[0-9]{1,5}$ ]] || fail LDAP_PORT "must be a port number (got '$LDAP_PORT')."
LDAP_BASE="$(val LDAP_BASE)";         [[ "$LDAP_BASE" =~ ^dc=[a-z0-9-]+(,dc=[a-z0-9-]+)*$ ]] || fail LDAP_BASE "must look like dc=media,dc=lan (got '$LDAP_BASE')."
JELLYFIN_LDAP_USER="$(val JELLYFIN_LDAP_USER)"; [[ "$JELLYFIN_LDAP_USER" =~ ^[a-z0-9_.-]+$ ]] || fail JELLYFIN_LDAP_USER "must be an LLDAP user name (got '$JELLYFIN_LDAP_USER')."
MEDIA_DIR="$(val MEDIA_DIR)";         [[ "$MEDIA_DIR" =~ ^/[A-Za-z0-9/_.-]+$ ]] || fail MEDIA_DIR "must be an absolute folder path (got '$MEDIA_DIR')."
DATA_DIR="$(val DATA_DIR)";           [[ "$DATA_DIR" =~ ^/[A-Za-z0-9/_.-]+$ ]] || fail DATA_DIR "must be an absolute folder path (got '$DATA_DIR')."
TZ_="$(val TZ)";                      [[ "$TZ_" =~ ^[A-Za-z_]+(/[A-Za-z0-9_+-]+)*$ ]] || fail TZ "must be a time zone such as Africa/Harare (got '$TZ_')."
for name in JELLYFIN_IMAGE NAVIDROME_IMAGE KAVITA_IMAGE AUDIOBOOKSHELF_IMAGE; do
    v="$(val "$name")"
    [[ "$v" =~ ^[a-z0-9./_-]+:[A-Za-z0-9._-]+$ ]] && [[ "$v" != *:latest ]] \
        || fail "$name" "must be an image with a fixed version, such as deluan/navidrome:0.65.0 (got '$v')."
done
GUEST_USER="$(val GUEST_JELLYFIN_USER)"; GUEST_USER="${GUEST_USER:-guest}"; [[ "$GUEST_USER" =~ ^[a-z0-9]{3,20}$ ]] || fail GUEST_JELLYFIN_USER "must be 3-20 lowercase letters or digits (got '$GUEST_USER')."
GUEST_PASSWORD="$(val GUEST_JELLYFIN_PASSWORD)"; [[ -z "$GUEST_PASSWORD" || "$GUEST_PASSWORD" =~ ^[A-Za-z0-9._-]{4,40}$ ]] || fail GUEST_JELLYFIN_PASSWORD "must be empty (no guest account) or 4-40 letters, digits, . _ - (got '$GUEST_PASSWORD')."
PLUGIN="$(val JELLYFIN_LDAP_PLUGIN_VERSION)"; [[ "$PLUGIN" =~ ^[0-9]+(\.[0-9]+){3}$ ]] || fail JELLYFIN_LDAP_PLUGIN_VERSION "must look like 24.0.0.0 (got '$PLUGIN')."

# 2. Secrets: made once, kept in $SECRETS (root only).
install -d -m 700 "$ETC" "$SECRETS"
if [ ! -s "$SECRETS/admin_password" ]; then
    (umask 077; openssl rand -base64 24 | tr -d '/+=\n' | head -c 24 > "$SECRETS/admin_password")
fi
NEW_LDAP_PASSWORD=""
if [ -n "${JELLYFIN_LDAP_PASSWORD:-}" ]; then
    # Replace atomically: the existing secret is mode 0400 on repeat runs.
    tmp="$SECRETS/.jellyfin_ldap_password.$$"
    (umask 077; printf '%s' "$JELLYFIN_LDAP_PASSWORD" > "$tmp")
    mv -f "$tmp" "$SECRETS/jellyfin_ldap_password"
elif [ ! -s "$SECRETS/jellyfin_ldap_password" ]; then
    (umask 077; openssl rand -base64 24 | tr -d '/+=\n' | head -c 24 > "$SECRETS/jellyfin_ldap_password")
    NEW_LDAP_PASSWORD=1
fi
chmod 400 "$SECRETS/admin_password" "$SECRETS/jellyfin_ldap_password"
CLIENTS="$ETC/oidc-clients.env"
clientval() { { grep -E "^$1=" "$CLIENTS" 2>/dev/null || true; } | tail -n 1 | cut -d= -f2-; }
KAVITA_OIDC_SECRET="$(clientval KAVITA_OIDC_SECRET)"
AUDIOBOOKSHELF_OIDC_SECRET="$(clientval AUDIOBOOKSHELF_OIDC_SECRET)"
if [ -z "$KAVITA_OIDC_SECRET" ] || [ -z "$AUDIOBOOKSHELF_OIDC_SECRET" ]; then
    cat >&2 <<EOF
$CLIENTS is missing or incomplete. It holds the sign-in secrets that Authelia made on LXC 102.
Copy it from the Proxmox host shell:
    pct pull 102 /etc/authelia/secrets/oidc-clients.env /root/oidc-clients.env
    pct push 104 /root/oidc-clients.env /etc/media-apps/oidc-clients.env --perms 400
    rm /root/oidc-clients.env
(Run sso/authelia-setup.sh on LXC 102 first if that file does not exist there.)
EOF
    exit 1
fi
chmod 400 "$CLIENTS"

# 3. Folders, compose files and the media-compose helper.
install -d -m 755 "$ROOT$DATA_DIR" "$ROOT$MEDIA_DIR"
for d in jellyfin/config jellyfin/cache navidrome kavita audiobookshelf/config audiobookshelf/metadata; do
    install -d -m 750 "$ROOT$DATA_DIR/$d"
done
for d in movies tv music books audiobooks guest; do install -d -m 755 "$ROOT$MEDIA_DIR/$d"; done
install -m 644 "$HERE/docker-compose.yml" "$HERE/docker-compose.gpu.yml" "$ETC/"
FILES=(-f /etc/media-apps/docker-compose.yml)
GPU_LINE=""
if [ -e /dev/dri/renderD128 ]; then
    FILES+=(-f /etc/media-apps/docker-compose.gpu.yml)
    GPU_LINE="export RENDER_GID=$(stat -c %g /dev/dri/renderD128)"
    GPU_NOTE="Jellyfin can use the GPU (/dev/dri) for transcoding."
else
    GPU_NOTE="No /dev/dri in LXC 104: Jellyfin will transcode on the CPU (README, \"GPU transcoding\" under the LXC 104 section)."
fi
ENV_ABS="$(cd "$(dirname "$ENVFILE")" && pwd)/$(basename "$ENVFILE")"; ENV_ABS="${ENV_ABS#"$ROOT"}"
install -d -m 755 "$ROOT/usr/local/bin"
cat > "$ROOT/usr/local/bin/media-compose" <<EOF
#!/bin/sh
# docker compose for the media apps (written by apps-setup.sh). Examples:
#   media-compose ps        media-compose logs -f jellyfin        media-compose restart kavita
$GPU_LINE
exec docker compose -p media --env-file $ENV_ABS ${FILES[*]} "\$@"
EOF
chmod 755 "$ROOT/usr/local/bin/media-compose"

if [ -n "$NEW_LDAP_PASSWORD" ]; then
    echo
    echo "New password for the LLDAP account '$JELLYFIN_LDAP_USER' (Jellyfin):"
    echo "    $(cat "$SECRETS/jellyfin_ldap_password")"
    echo "Set it in LLDAP now (apps/lldap-jellyfin-account.md). It is stored in $SECRETS/jellyfin_ldap_password."
fi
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

# 5. Start the apps (images are pulled first, so a wrong version stops here, before any change).
echo "Downloading app images (first run only)..."
media-compose pull -q
media-compose up -d --remove-orphans

# 6. Admin accounts and sign-in, through each app's own API.
echo "Configuring the apps:"
ADMIN_PASSWORD="$(cat "$SECRETS/admin_password")" \
JELLYFIN_LDAP_PASSWORD="$(cat "$SECRETS/jellyfin_ldap_password")" \
KAVITA_OIDC_SECRET="$KAVITA_OIDC_SECRET" AUDIOBOOKSHELF_OIDC_SECRET="$AUDIOBOOKSHELF_OIDC_SECRET" \
DOMAIN="$DOMAIN" PROXY_ADDRESS="$PROXY_ADDRESS" LDAP_HOST="$LDAP_HOST" LDAP_PORT="$LDAP_PORT" \
GUEST_USER="$GUEST_USER" GUEST_PASSWORD="$GUEST_PASSWORD" \
LDAP_BASE="$LDAP_BASE" JELLYFIN_LDAP_USER="$JELLYFIN_LDAP_USER" JELLYFIN_LDAP_PLUGIN_VERSION="$PLUGIN" \
DATA_DIR="$DATA_DIR" RESTART_CMD="media-compose restart" \
    python3 "$HERE/configure_apps.py"

echo
echo "Done. $GPU_NOTE"
echo "Local admin account in every app: admin, password in $SECRETS/admin_password"
echo "For the portal (it creates each member's Navidrome account on approval), set in portal.env on LXC 103:"
echo "    NAVIDROME_URL=https://music.$DOMAIN"
echo "    NAVIDROME_API_URL=http://$(hostname -I 2>/dev/null | awk '{print $1}'):4533   NAVIDROME_ADMIN=admin   NAVIDROME_PASS=<that password>"
echo "Next: on LXC 101 add 'import /etc/caddy/sso/Caddyfile-apps.snippet' below the sso import"
echo "and run sso/wildcard-cert.sh again. Then open https://music.$DOMAIN on a phone."
