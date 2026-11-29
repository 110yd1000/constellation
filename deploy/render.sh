#!/usr/bin/env bash
# Fill in the deploy templates from portal.env, so every address is set in one place.
#     bash deploy/render.sh [/etc/portal/portal.env] [/etc/portal/generated]
# CERT_DIR (default /etc/caddy/certs): the HTTPS site is added to Caddy only once portal.crt is there.
# install.sh runs this for you; run it again after changing an address in portal.env.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ENVFILE="${1:-/etc/portal/portal.env}"
OUT="${2:-/etc/portal/generated}"
[ -f "$ENVFILE" ] || { echo "No settings file at $ENVFILE" >&2; exit 1; }

val() {  # last NAME=value line in the settings file, without surrounding spaces
    { grep -E "^[[:space:]]*$1=" "$ENVFILE" || true; } | tail -n 1 | cut -d= -f2- | sed 's/^[[:space:]]*//; s/[[:space:]]*$//'
}
ip_ok() {  # dotted IPv4 address, each part 0-255
    local IFS=. a b c d
    [[ "$1" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || return 1
    read -r a b c d <<< "$1"
    for n in "$a" "$b" "$c" "$d"; do [ "$n" -le 255 ] || return 1; done
}

PORTAL_ADDRESS="$(val PORTAL_ADDRESS)"
RADIUS_CLIENT_IP="$(val RADIUS_CLIENT_IP)"
for name in PORTAL_ADDRESS RADIUS_CLIENT_IP; do
    ip_ok "${!name}" || { echo "$name in $ENVFILE must be an IPv4 address (got '${!name}')." >&2; exit 1; }
done
PUBLIC_URL="$(val PUBLIC_URL)"; PUBLIC_URL="${PUBLIC_URL%/}"
PUBLIC_HOST=""
if [ -n "$PUBLIC_URL" ]; then
    [[ "$PUBLIC_URL" =~ ^https://[a-z0-9.-]+$ ]] || { echo "PUBLIC_URL in $ENVFILE must look like https://portal.example.com (got '$PUBLIC_URL')." >&2; exit 1; }
    PUBLIC_HOST="${PUBLIC_URL#https://}"
fi
LOGIN_URL="${PUBLIC_URL:-http://$PORTAL_ADDRESS}"
UPSTREAM=""
IFS=, read -ra proxies <<< "$(val TRUSTED_PROXIES)"
for p in "${proxies[@]}"; do
    p="$(echo "$p" | tr -d '[:space:]')"
    [ -z "$p" ] || [ "$p" = "127.0.0.1" ] && continue
    ip_ok "$p" || { echo "TRUSTED_PROXIES in $ENVFILE must list IPv4 addresses (got '$p')." >&2; exit 1; }
    UPSTREAM="${UPSTREAM:+$UPSTREAM }$p"
done
CERT_DIR="${CERT_DIR:-/etc/caddy/certs}"
HAVE_CERT=""
[ -n "$PUBLIC_HOST" ] && [ -f "$CERT_DIR/portal.crt" ] && [ -f "$CERT_DIR/portal.key" ] && HAVE_CERT=1

install -d -m 750 "$OUT"
for f in hotspot-login.html mikrotik-hotspot.rsc Caddyfile-portal.snippet Caddyfile-lxc103; do
    drop=()
    [ -n "$UPSTREAM" ] || drop+=(-e '/^#BEGIN-PROXIES/,/^#END-PROXIES/d')
    [ -n "$HAVE_CERT" ] || drop+=(-e '/^#BEGIN-PUBLIC/,/^#END-PUBLIC/d')
    sed "${drop[@]}" -e '/^#BEGIN-/d' -e '/^#END-/d' \
        -e "s|@PORTAL_ADDRESS@|$PORTAL_ADDRESS|g" -e "s|@RADIUS_CLIENT_IP@|$RADIUS_CLIENT_IP|g" \
        -e "s|@LOGIN_URL@|$LOGIN_URL|g" -e "s|@PUBLIC_HOST@|$PUBLIC_HOST|g" \
        -e "s|@UPSTREAM_PROXIES@|$UPSTREAM|g" -e "s|@CERT_DIR@|$CERT_DIR|g" \
        -e '/^<!-- Template: /d' -e 's|^# Template: install.sh writes the filled-in copy to .*|# Generated from portal.env by deploy/render.sh. Edit portal.env and run it again; do not edit this copy.|' \
        "$HERE/$f" > "$OUT/$f"
    if grep -q '@[A-Z_]*@' "$OUT/$f"; then
        echo "Unfilled placeholder left in $OUT/$f" >&2; exit 1
    fi
done
echo "Wrote router and Caddy files for portal $PORTAL_ADDRESS (phones open $LOGIN_URL) to $OUT:"
if [ -n "$PUBLIC_HOST" ] && [ -z "$HAVE_CERT" ]; then
    echo "  Note: no certificate in $CERT_DIR yet, so Caddy serves plain HTTP only. Run deploy/https-setup.sh."
    echo "  Until then the router sends phones to $LOGIN_URL, which will not open: run https-setup.sh before applying the router file."
fi
ls -1 "$OUT" | sed 's/^/  /'
[ -n "${FROM_INSTALL:-}" ] || echo "FreeRADIUS (LXC 102): PORTAL_URL=http://$PORTAL_ADDRESS RADIUS_PORTAL_PASSWORD=<RADIUS_PASS> bash freeradius-switch.sh"
