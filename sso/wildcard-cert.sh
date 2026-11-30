#!/usr/bin/env bash
# Trusted certificate for every app name (*.DOMAIN from sso.env) on LXC 101, plus the Caddy
# single sign-on snippet. Let's Encrypt proves the domain through a DNS record at Cloudflare, so
# nothing has to be reachable from the internet; LXC 101 needs outbound HTTPS (LTE) only to get
# and renew the certificate. Renewal is automatic (certbot.timer); a hook copies it to Caddy.
# Run as root on LXC 101:
#     CF_API_TOKEN=<token> LE_EMAIL=<your email> bash sso/wildcard-cert.sh [/etc/caddy/sso.env]
# The token needs only "Zone > DNS > Edit" on your zone (the same kind as for the portal).
# Later runs (to re-render the snippet after editing sso.env) can leave CF_API_TOKEN out.
# Test switches: SKIP_APT, SKIP_CERTBOT, SKIP_SYSTEMD, DESTROOT.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="${DESTROOT:-}"
ENVFILE="${1:-$ROOT/etc/caddy/sso.env}"
CERT_DIR="$ROOT/etc/caddy/certs"
SNIPPET="$ROOT/etc/caddy/sso/Caddyfile-sso.snippet"
CADDYFILE="$ROOT/etc/caddy/Caddyfile"
[ -n "$ROOT" ] || [ "$(id -u)" -eq 0 ] || { echo "Run as root." >&2; exit 1; }
[ -f "$ENVFILE" ] || { echo "No $ENVFILE yet: copy sso.env from LXC 102 (or sso/sso.env.example)." >&2; exit 1; }
DOMAIN="$({ grep -E '^[[:space:]]*DOMAIN=' "$ENVFILE" || true; } | tail -n 1 | cut -d= -f2- | tr -d '[:space:]"')"
[[ "$DOMAIN" =~ ^[a-z0-9-]+(\.[a-z0-9-]+)+$ ]] || { echo "DOMAIN in $ENVFILE must be a domain such as webmart.one." >&2; exit 1; }
NAME="wildcard.$DOMAIN"

if [ -z "${SKIP_CERTBOT:-}" ]; then
    if [ -z "${SKIP_APT:-}" ]; then
        apt-get update -q
        apt-get install -y -q certbot python3-certbot-dns-cloudflare
    fi
    CREDS=/etc/letsencrypt/cloudflare-sso.ini
    if [ -n "${CF_API_TOKEN:-}" ]; then
        install -d -m 700 /etc/letsencrypt
        (umask 077; printf 'dns_cloudflare_api_token = %s\n' "$CF_API_TOKEN" > "$CREDS")
    fi
    [ -s "$CREDS" ] || { echo "Set CF_API_TOKEN (Cloudflare token with Zone > DNS > Edit on $DOMAIN)." >&2; exit 1; }

    HOOK=/etc/letsencrypt/renewal-hooks/deploy/sso-caddy.sh
    install -d /etc/letsencrypt/renewal-hooks/deploy
    cat > "$HOOK" <<HOOKEOF
#!/bin/sh
# Copy the renewed *.$DOMAIN certificate to Caddy (which cannot read /etc/letsencrypt) and reload it.
set -e
LIVE="\${RENEWED_LINEAGE:-/etc/letsencrypt/live/$NAME}"
case "\$LIVE" in */$NAME) ;; *) exit 0 ;; esac
install -d -m 755 -o root -g caddy /etc/caddy/certs
install -m 644 -o root -g caddy "\$LIVE/fullchain.pem" /etc/caddy/certs/wildcard.crt
install -m 640 -o root -g caddy "\$LIVE/privkey.pem" /etc/caddy/certs/wildcard.key
systemctl reload caddy 2>/dev/null || systemctl restart caddy
HOOKEOF
    chmod 755 "$HOOK"

    if [ -n "${LE_EMAIL:-}" ]; then ACCOUNT=(-m "$LE_EMAIL"); else ACCOUNT=(--register-unsafely-without-email); fi
    certbot certonly --non-interactive --agree-tos "${ACCOUNT[@]}" \
        --dns-cloudflare --dns-cloudflare-credentials "$CREDS" --dns-cloudflare-propagation-seconds 30 \
        --keep-until-expiring --cert-name "$NAME" -d "*.$DOMAIN"
    RENEWED_LINEAGE="/etc/letsencrypt/live/$NAME" "$HOOK"
    systemctl enable --now certbot.timer >/dev/null 2>&1 || true
fi

# The snippet, rendered for this machine's certificate folder.
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
CERT_DIR=/etc/caddy/certs bash "$HERE/render.sh" "$ENVFILE" "$TMP" >/dev/null
install -D -m 644 "$TMP/Caddyfile-sso.snippet" "$SNIPPET"

IMPORT="import /etc/caddy/sso/Caddyfile-sso.snippet"
if [ -f "$CADDYFILE" ] && grep -qF "$IMPORT" "$CADDYFILE"; then
    if [ -z "${SKIP_SYSTEMD:-}" ]; then
        caddy validate --adapter caddyfile --config "$CADDYFILE" >/dev/null
        systemctl reload caddy
    fi
    echo "Single sign-on snippet updated and Caddy reloaded. Test: open https://auth.$DOMAIN"
else
    echo "Certificate and snippet are ready. Add this line near the top of $CADDYFILE"
    echo "(after the global options block, if there is one), then: systemctl reload caddy"
    echo "    $IMPORT"
fi
echo "Check renewal works with: certbot renew --dry-run"
