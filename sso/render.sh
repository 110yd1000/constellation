#!/usr/bin/env bash
# Fill in the single sign-on templates from sso.env, so every name and address is set in one place.
#     bash sso/render.sh [sso.env] [output folder]
# Writes authelia-configuration.yml, authelia.override.conf (LXC 102), Caddyfile-sso.snippet and
# Caddyfile-apps.snippet (LXC 101) and mikrotik-sso.rsc (router). CERT_DIR (default /etc/caddy/certs) is where
# wildcard-cert.sh puts the certificate on LXC 101; SECRETS_DIR (default /etc/authelia/secrets)
# is where authelia-setup.sh keeps the secrets on LXC 102. The setup scripts run this for you.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ENVFILE="${1:-/etc/authelia/sso.env}"
OUT="${2:-./sso-generated}"
CERT_DIR="${CERT_DIR:-/etc/caddy/certs}"
SECRETS_DIR="${SECRETS_DIR:-/etc/authelia/secrets}"
[ -f "$ENVFILE" ] || { echo "No settings file at $ENVFILE (copy sso/sso.env.example)." >&2; exit 1; }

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

DOMAIN="$(val DOMAIN)";               [[ "$DOMAIN" =~ ^[a-z0-9-]+(\.[a-z0-9-]+)+$ ]] || fail DOMAIN "must be a domain such as webmart.one (got '$DOMAIN')."
PROXY_ADDRESS="$(val PROXY_ADDRESS)"; ip_ok "$PROXY_ADDRESS" || fail PROXY_ADDRESS "must be an IPv4 address (got '$PROXY_ADDRESS')."
AUTH_ADDRESS="$(val AUTH_ADDRESS)";   ip_ok "$AUTH_ADDRESS"  || fail AUTH_ADDRESS "must be an IPv4 address (got '$AUTH_ADDRESS')."
LDAP_URL="$(val LDAP_URL)";           [[ "$LDAP_URL" =~ ^ldaps?://[A-Za-z0-9.-]+(:[0-9]+)?$ ]] || fail LDAP_URL "must look like ldap://127.0.0.1:3890 (got '$LDAP_URL')."
LDAP_BASE="$(val LDAP_BASE)";         [[ "$LDAP_BASE" =~ ^dc=[a-z0-9-]+(,dc=[a-z0-9-]+)*$ ]] || fail LDAP_BASE "must look like dc=media,dc=lan (got '$LDAP_BASE')."
LDAP_USER="$(val LDAP_USER)";         [[ "$LDAP_USER" =~ ^[a-z0-9_.-]+$ ]] || fail LDAP_USER "must be an LLDAP user name (got '$LDAP_USER')."
PORTAL_URL="$(val PORTAL_URL)";       [[ "$PORTAL_URL" =~ ^https://[a-z0-9.-]+(/[A-Za-z0-9/_.-]*)?$ ]] || fail PORTAL_URL "must be an https:// address (got '$PORTAL_URL')."
PORTAL_HOST="${PORTAL_URL#https://}"; PORTAL_HOST="${PORTAL_HOST%%/*}"
[[ "$PORTAL_HOST" == *".$DOMAIN" ]] || fail PORTAL_URL "must be under $DOMAIN, where the sign-in cookie applies (got '$PORTAL_URL')."
for name in SESSION_EXPIRATION SESSION_INACTIVITY REMEMBER_ME; do
    v="$(val "$name")"
    [[ "$v" =~ ^[0-9]+[smhdwMy]$ ]] || fail "$name" "must be a duration such as 12h or 1M (got '$v')."
    printf -v "$name" '%s' "$v"
done
HOSTS="$(val APP_HOSTS)"
HOST_LIST=""
for h in $HOSTS; do
    [[ "$h" =~ ^[a-z0-9-]+$ ]] || fail APP_HOSTS "must list plain names such as auth watch music (got '$h')."
    [ "$h" != portal ] || fail APP_HOSTS "must not list portal: the portal's own name is set by mikrotik-hotspot.rsc and points at LXC 103, not Caddy."
    HOST_LIST="${HOST_LIST:+$HOST_LIST;}\"$h\""
done
for need in auth watch music photos books audiobooks; do
    [[ " $HOSTS " == *" $need "* ]] || fail APP_HOSTS "must include $need (auth is the sign-in page; the app sites use fixed names)."
done
APPS_ADDRESS="$(val APPS_ADDRESS)";   ip_ok "$APPS_ADDRESS" || fail APPS_ADDRESS "must be the IPv4 address of LXC 104 (got '$APPS_ADDRESS')."
IMMICH_ADDRESS="$(val IMMICH_ADDRESS)"; ip_ok "$IMMICH_ADDRESS" || fail IMMICH_ADDRESS "must be the IPv4 address of LXC 105 (got '$IMMICH_ADDRESS')."

mkdir -p "$OUT"
fill() {
    sed -e "s|@DOMAIN@|$DOMAIN|g; s|@PROXY_ADDRESS@|$PROXY_ADDRESS|g; s|@AUTH_ADDRESS@|$AUTH_ADDRESS|g" \
        -e "s|@LDAP_URL@|$LDAP_URL|g; s|@LDAP_BASE@|$LDAP_BASE|g; s|@LDAP_USER@|$LDAP_USER|g" \
        -e "s|@PORTAL_URL@|$PORTAL_URL|g; s|@SESSION_EXPIRATION@|$SESSION_EXPIRATION|g" \
        -e "s|@SESSION_INACTIVITY@|$SESSION_INACTIVITY|g; s|@REMEMBER_ME@|$REMEMBER_ME|g" \
        -e "s|@CERT_DIR@|$CERT_DIR|g; s|@HOST_LIST@|$HOST_LIST|g" \
        -e "s|@IMMICH_ADDRESS@|$IMMICH_ADDRESS|g; s|@APPS_ADDRESS@|$APPS_ADDRESS|g; s|@SECRETS_DIR@|$SECRETS_DIR|g" "$HERE/$1" > "$OUT/$1"
    if grep -q '@[A-Z_]*@' "$OUT/$1"; then echo "Unfilled value left in $OUT/$1" >&2; exit 1; fi
}
for f in authelia-configuration.yml authelia.override.conf Caddyfile-sso.snippet Caddyfile-apps.snippet mikrotik-sso.rsc; do fill "$f"; done
echo "Wrote $OUT: authelia-configuration.yml authelia.override.conf Caddyfile-sso.snippet Caddyfile-apps.snippet mikrotik-sso.rsc"
