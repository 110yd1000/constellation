#!/usr/bin/env bash
# HTTPS for the portal's public name (PUBLIC_URL in portal.env) with a free Let's Encrypt certificate.
# The certificate is proven through a DNS record at Cloudflare, so nothing has to be reachable from the
# internet; LXC 103 only needs outbound HTTPS (over the LTE link) to Let's Encrypt and Cloudflare.
# Renewal is automatic (certbot.timer, twice a day; it renews about 30 days before expiry).
#
# Run once on LXC 103 as root, after install.sh:
#     PUBLIC_URL=https://portal.webmart.one CF_API_TOKEN=<Cloudflare API token> LE_EMAIL=<your email> \
#         bash deploy/https-setup.sh
# PUBLIC_URL is written to portal.env only after the certificate works, so the portal never sends
# phones to an HTTPS address that cannot open yet. Later runs can leave PUBLIC_URL out.
# The token needs only "Zone > DNS > Edit" on the one zone (webmart.one). LE_EMAIL is optional;
# Let's Encrypt uses it for expiry warnings. Test switches: SKIP_APT=1
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ENVFILE=/etc/portal/portal.env
[ "$(id -u)" -eq 0 ] || { echo "Run as root." >&2; exit 1; }
[ -f "$ENVFILE" ] || { echo "Run deploy/install.sh first." >&2; exit 1; }
: "${CF_API_TOKEN:?Set CF_API_TOKEN to a Cloudflare API token with Zone > DNS > Edit on your zone}"

PUBLIC_URL="${PUBLIC_URL:-$({ grep -E '^[[:space:]]*PUBLIC_URL=' "$ENVFILE" || true; } | tail -n 1 | cut -d= -f2- | tr -d '[:space:]')}"
PUBLIC_URL="${PUBLIC_URL%/}"
[[ "$PUBLIC_URL" =~ ^https://[a-z0-9.-]+$ ]] || { echo "Set PUBLIC_URL, for example PUBLIC_URL=https://portal.webmart.one" >&2; exit 1; }
HOST="${PUBLIC_URL#https://}"

if [ -z "${SKIP_APT:-}" ]; then
    apt-get update -q
    apt-get install -y -q certbot python3-certbot-dns-cloudflare
fi

CREDS=/etc/letsencrypt/cloudflare-portal.ini
install -d -m 700 /etc/letsencrypt
umask 077
printf 'dns_cloudflare_api_token = %s\n' "$CF_API_TOKEN" > "$CREDS"
chmod 600 "$CREDS"
umask 022

HOOK=/etc/letsencrypt/renewal-hooks/deploy/portal-caddy.sh
install -d /etc/letsencrypt/renewal-hooks/deploy
cat > "$HOOK" <<HOOKEOF
#!/bin/sh
# Copy the renewed certificate to Caddy (which cannot read /etc/letsencrypt) and reload it.
set -e
LIVE="\${RENEWED_LINEAGE:-/etc/letsencrypt/live/$HOST}"
case "\$LIVE" in */$HOST) ;; *) exit 0 ;; esac
# 755: the portal reads the (public) certificate to warn admins before it expires; the key stays 640
install -d -m 755 -o root -g caddy /etc/caddy/certs
install -m 644 -o root -g caddy "\$LIVE/fullchain.pem" /etc/caddy/certs/portal.crt
install -m 640 -o root -g caddy "\$LIVE/privkey.pem" /etc/caddy/certs/portal.key
systemctl reload caddy 2>/dev/null || systemctl restart caddy
HOOKEOF
chmod 755 "$HOOK"

if [ -n "${LE_EMAIL:-}" ]; then ACCOUNT=(-m "$LE_EMAIL"); else ACCOUNT=(--register-unsafely-without-email); fi
certbot certonly --non-interactive --agree-tos "${ACCOUNT[@]}" \
    --dns-cloudflare --dns-cloudflare-credentials "$CREDS" --dns-cloudflare-propagation-seconds 30 \
    --keep-until-expiring -d "$HOST"

RENEWED_LINEAGE="/etc/letsencrypt/live/$HOST" "$HOOK"

# The certificate works: switch the portal to HTTPS.
if grep -qE '^[[:space:]]*PUBLIC_URL=' "$ENVFILE"; then
    sed -i -E "s#^[[:space:]]*PUBLIC_URL=.*#PUBLIC_URL=$PUBLIC_URL#" "$ENVFILE"
else
    printf '\nPUBLIC_URL=%s\n' "$PUBLIC_URL" >> "$ENVFILE"
fi
bash "$HERE/caddy-apply.sh"
systemctl restart portal

systemctl enable --now certbot.timer >/dev/null 2>&1 || true
echo
echo "HTTPS is ready at $PUBLIC_URL. Next:"
echo "  1. Apply the regenerated router file: /etc/portal/generated/mikrotik-hotspot.rsc"
echo "     and upload /etc/portal/generated/hotspot-login.html as hotspot/login.html."
echo "  2. Optional: at Cloudflare add an A record $HOST -> $(grep -E '^[[:space:]]*PORTAL_ADDRESS=' "$ENVFILE" | tail -n 1 | cut -d= -f2- | tr -d '[:space:]') (DNS only)"
echo "     so remote admins on Tailscale can reach it too."
echo "  3. Check renewal works: certbot renew --dry-run"
