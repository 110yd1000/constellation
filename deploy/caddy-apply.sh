#!/usr/bin/env bash
# Write /etc/caddy/Caddyfile on LXC 103 from portal.env and reload Caddy. Run as root:
#     bash deploy/caddy-apply.sh
# install.sh and https-setup.sh run it for you. Test switches: DESTROOT=<dir> SKIP_SYSTEMD=1
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="${DESTROOT:-}"
ETC="$ROOT/etc/portal"
CADDYFILE="$ROOT/etc/caddy/Caddyfile"
export CERT_DIR="${CERT_DIR:-$ROOT/etc/caddy/certs}"

FROM_INSTALL=1 bash "$HERE/render.sh" "$ETC/portal.env" "$ETC/generated"
install -d "$(dirname "$CADDYFILE")"
if [ -f "$CADDYFILE" ] && [ ! -f "$CADDYFILE.orig" ] && ! grep -q '127.0.0.1:8080' "$CADDYFILE"; then
    cp "$CADDYFILE" "$CADDYFILE.orig"  # the package's sample file, kept once
fi
# In a dry run the certificate paths point into DESTROOT; on the real machine they are /etc/caddy/certs.
cp "$ETC/generated/Caddyfile-lxc103" "$CADDYFILE.new"

if [ -z "${SKIP_SYSTEMD:-}" ]; then
    if ! caddy validate --adapter caddyfile --config "$CADDYFILE.new" >/dev/null 2>&1; then
        caddy validate --adapter caddyfile --config "$CADDYFILE.new" 2>&1 | tail -5 || true
        rm -f "$CADDYFILE.new"
        echo "The new Caddyfile did not validate; the old one is still in use." >&2
        exit 1
    fi
fi
mv "$CADDYFILE.new" "$CADDYFILE"
if [ -z "${SKIP_SYSTEMD:-}" ]; then
    systemctl enable caddy >/dev/null 2>&1 || true
    systemctl reload caddy 2>/dev/null || systemctl restart caddy
fi
if grep -q '^https://' "$CADDYFILE"; then
    echo "Caddy serves HTTP on port 80 and HTTPS for $(grep -m1 '^https://' "$CADDYFILE" | cut -d' ' -f1)."
else
    echo "Caddy serves plain HTTP on port 80 (no HTTPS certificate yet)."
fi
