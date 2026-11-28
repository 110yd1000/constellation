#!/usr/bin/env bash
# Fill in the deploy templates from portal.env, so every address is set in one place.
#     bash deploy/render.sh [/etc/portal/portal.env] [/etc/portal/generated]
# install.sh runs this for you; run it again after changing an address in portal.env.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ENVFILE="${1:-/etc/portal/portal.env}"
OUT="${2:-/etc/portal/generated}"
[ -f "$ENVFILE" ] || { echo "No settings file at $ENVFILE" >&2; exit 1; }

val() {  # last NAME=value line in the settings file, without surrounding spaces
    grep -E "^[[:space:]]*$1=" "$ENVFILE" | tail -n 1 | cut -d= -f2- | sed 's/^[[:space:]]*//; s/[[:space:]]*$//'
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

install -d -m 750 "$OUT"
for f in hotspot-login.html mikrotik-hotspot.rsc Caddyfile-portal.snippet; do
    sed -e "s|@PORTAL_ADDRESS@|$PORTAL_ADDRESS|g" -e "s|@RADIUS_CLIENT_IP@|$RADIUS_CLIENT_IP|g" \
        -e '/^<!-- Template: /d' -e 's|^# Template: install.sh writes the filled-in copy to .*|# Generated from portal.env by deploy/render.sh. Edit portal.env and run it again; do not edit this copy.|' \
        "$HERE/$f" > "$OUT/$f"
    if grep -q '@[A-Z_]*@' "$OUT/$f"; then
        echo "Unfilled placeholder left in $OUT/$f" >&2; exit 1
    fi
done
echo "Wrote router and Caddy files for portal $PORTAL_ADDRESS to $OUT:"
ls -1 "$OUT" | sed 's/^/  /'
[ -n "${FROM_INSTALL:-}" ] || echo "FreeRADIUS (LXC 102): PORTAL_URL=http://$PORTAL_ADDRESS RADIUS_PORTAL_PASSWORD=<RADIUS_PASS> bash freeradius-switch.sh"
