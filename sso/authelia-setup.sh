#!/usr/bin/env bash
# Install Authelia (single sign-on) on LXC 102, next to LLDAP. Run as root:
#     bash sso/authelia-setup.sh [/etc/authelia/sso.env]
# Before the first run:
#   1. cp sso/sso.env.example /etc/authelia/sso.env and check the addresses.
#   2. Create the read-only LLDAP account (sso/lldap-authelia-account.md). Pass its password once
#      as SSO_LDAP_PASSWORD=..., or leave it out and the script makes one and shows it.
# Safe to run again: secrets are kept, the configuration is re-rendered and Authelia restarted.
# Needs internet (LTE) only to download Authelia; offline, pass SSO_TARBALL=<path to the
# authelia-v4.39.28-linux-amd64.tar.gz file>. Test switches: DESTROOT, SKIP_USER, SKIP_SYSTEMD.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
VERSION=4.39.28
SHA256=e8ad9ff965cbf3b93138945e13cb4b7874c999c254772b2bb77952863177699c
ROOT="${DESTROOT:-}"
ENVFILE="${1:-$ROOT/etc/authelia/sso.env}"
ETC="$ROOT/etc/authelia"
SECRETS="$ETC/secrets"
[ -n "$ROOT" ] || [ "$(id -u)" -eq 0 ] || { echo "Run as root." >&2; exit 1; }
[ -f "$ENVFILE" ] || { echo "No $ENVFILE yet: cp sso/sso.env.example $ENVFILE and check it." >&2; exit 1; }

# 1. Authelia itself (pinned version, checked against its SHA-256).
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
TARBALL="${SSO_TARBALL:-}"
if [ -z "$TARBALL" ]; then
    TARBALL="$TMP/authelia.tar.gz"
    curl -fsSL -o "$TARBALL" \
        "https://github.com/authelia/authelia/releases/download/v$VERSION/authelia-v$VERSION-linux-amd64.tar.gz"
fi
echo "$SHA256  $TARBALL" | sha256sum -c --quiet - || { echo "Authelia download does not match the expected checksum." >&2; exit 1; }
tar xzf "$TARBALL" -C "$TMP" authelia authelia.service
install -D -m 755 "$TMP/authelia" "$ROOT/usr/bin/authelia"
install -D -m 644 "$TMP/authelia.service" "$ROOT/etc/systemd/system/authelia.service"

# 2. Service account.
if [ -z "${SKIP_USER:-}" ] && ! id authelia >/dev/null 2>&1; then
    useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin authelia
fi
GROUP=authelia; [ -n "${SKIP_USER:-}" ] && GROUP="$(id -gn)"

# 3. Secrets: made once, never replaced (a new storage key would make the database unreadable).
install -d -m 750 -o root -g "$GROUP" "$ETC" "$SECRETS"
secret() {  # name [value]
    local f="$SECRETS/$1"
    if [ -n "${2:-}" ]; then printf '%s' "$2" > "$f"
    elif [ ! -s "$f" ]; then openssl rand -hex 32 | tr -d '\n' > "$f"; fi
    chown root:"$GROUP" "$f"; chmod 440 "$f"
}
NEW_LDAP_PASSWORD=""
[ -s "$SECRETS/ldap_password" ] || [ -n "${SSO_LDAP_PASSWORD:-}" ] || NEW_LDAP_PASSWORD=1
secret session_secret
secret storage_encryption_key
secret jwt_secret
secret ldap_password "${SSO_LDAP_PASSWORD:-}"
secret oidc_hmac_secret

# OpenID Connect (Kavita, Audiobookshelf, Immich): a signing key, and one secret per app. Authelia keeps
# only each secret's hash; the plain secrets go to LXC 104 in oidc-clients.env (root only).
AU="$ROOT/usr/bin/authelia"
if [ ! -s "$SECRETS/oidc_jwks.pem" ]; then
    "$AU" crypto pair rsa generate --bits 4096 --directory "$TMP" >/dev/null
    install -m 440 -o root -g "$GROUP" "$TMP/private.pem" "$SECRETS/oidc_jwks.pem"
fi
chown root:"$GROUP" "$SECRETS/oidc_jwks.pem"; chmod 440 "$SECRETS/oidc_jwks.pem"
CLIENTS_ENV="$SECRETS/oidc-clients.env"
touch "$CLIENTS_ENV"; chown root:root "$CLIENTS_ENV"; chmod 400 "$CLIENTS_ENV"
for client in kavita audiobookshelf immich; do
    var="$(echo "$client" | tr '[:lower:]' '[:upper:]')_OIDC_SECRET"
    if [ ! -s "$SECRETS/oidc_$client.hash" ] || ! grep -q "^$var=" "$CLIENTS_ENV"; then
        out="$("$AU" crypto hash generate pbkdf2 --variant sha512 --random --random.length 64 --random.charset alphanumeric)"
        plain="$(printf '%s\n' "$out" | sed -n 's/^Random Password: //p')"
        hash="$(printf '%s\n' "$out" | sed -n 's/^Digest: //p')"
        [ -n "$plain" ] && [ -n "$hash" ] || { echo "Could not make the $client secret." >&2; exit 1; }
        printf '%s' "$hash" > "$SECRETS/oidc_$client.hash"
        { grep -v "^$var=" "$CLIENTS_ENV" || true; echo "$var=$plain"; } > "$TMP/clients.env"
        cat "$TMP/clients.env" > "$CLIENTS_ENV"
    fi
    chown root:"$GROUP" "$SECRETS/oidc_$client.hash"; chmod 440 "$SECRETS/oidc_$client.hash"
done

# 4. Configuration from sso.env.
SECRETS_DIR=/etc/authelia/secrets bash "$HERE/render.sh" "$ENVFILE" "$TMP/out" >/dev/null
# For validation (and DESTROOT test installs) the secret paths must point at the real files.
SECRETS_DIR="$SECRETS" bash "$HERE/render.sh" "$ENVFILE" "$TMP/check" >/dev/null
install -m 440 -o root -g "$GROUP" "$TMP/out/authelia-configuration.yml" "$ETC/configuration.yml"
install -D -m 644 "$TMP/out/authelia.override.conf" "$ROOT/etc/systemd/system/authelia.service.d/override.conf"
install -d -m 755 "$ETC/generated"
install -m 644 "$TMP/out/mikrotik-sso.rsc" "$ETC/generated/mikrotik-sso.rsc"
install -m 644 "$TMP/out/Caddyfile-sso.snippet" "$ETC/generated/Caddyfile-sso.snippet"
install -m 644 "$TMP/out/Caddyfile-apps.snippet" "$ETC/generated/Caddyfile-apps.snippet"

export AUTHELIA_SESSION_SECRET_FILE="$SECRETS/session_secret"
export AUTHELIA_STORAGE_ENCRYPTION_KEY_FILE="$SECRETS/storage_encryption_key"
export AUTHELIA_IDENTITY_VALIDATION_RESET_PASSWORD_JWT_SECRET_FILE="$SECRETS/jwt_secret"
export AUTHELIA_AUTHENTICATION_BACKEND_LDAP_PASSWORD_FILE="$SECRETS/ldap_password"
export AUTHELIA_IDENTITY_PROVIDERS_OIDC_HMAC_SECRET_FILE="$SECRETS/oidc_hmac_secret"
export X_AUTHELIA_CONFIG_FILTERS=template
"$AU" validate-config --config "$TMP/check/authelia-configuration.yml"

if [ -n "$NEW_LDAP_PASSWORD" ]; then
    echo
    echo "New password for the LLDAP account '$(grep -E '^[[:space:]]*LDAP_USER=' "$ENVFILE" | tail -n 1 | cut -d= -f2- | tr -d '[:space:]\"')':"
    echo "    $(cat "$SECRETS/ldap_password")"
    echo "Set it in LLDAP now (sso/lldap-authelia-account.md). It is stored in $SECRETS/ldap_password."
fi

# 5. Start it.
[ -n "${SKIP_SYSTEMD:-}" ] && { echo "Files installed under ${ROOT:-/} (systemd skipped)."; exit 0; }
systemctl daemon-reload
systemctl enable authelia >/dev/null
systemctl restart authelia
ADDR="$(grep -E '^[[:space:]]*AUTH_ADDRESS=' "$ENVFILE" | tail -n 1 | cut -d= -f2- | tr -d '[:space:]\"')"
for _ in $(seq 1 15); do
    curl -fsS "http://$ADDR:9091/api/health" >/dev/null 2>&1 && break
    sleep 1
done
if ! curl -fsS "http://$ADDR:9091/api/health" >/dev/null 2>&1; then
    echo "Authelia did not start. Last log lines:" >&2
    journalctl -u authelia -n 20 --no-pager >&2 || true
    echo "If the log mentions LDAP 'Invalid Credentials', set the password above for the LLDAP account and run this again." >&2
    exit 1
fi
echo
echo "Authelia $VERSION is running on $ADDR:9091. Next:"
echo "  1. On LXC 101: copy sso.env to /etc/caddy/sso.env and run sso/wildcard-cert.sh."
echo "  2. Router: apply $ETC/generated/mikrotik-sso.rsc"
echo "  For the apps on LXC 104, copy $CLIENTS_ENV there as /etc/media-apps/oidc-clients.env"
echo "  (README, \"Media apps on LXC 104\")."
echo "  3. Open https://auth.$(grep -E '^[[:space:]]*DOMAIN=' "$ENVFILE" | tail -n 1 | cut -d= -f2- | tr -d '[:space:]\"') on a phone on the Wi-Fi and sign in."
