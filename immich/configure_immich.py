#!/usr/bin/env python3
"""Configure Immich once its containers are running (run by immich-setup.sh; safe to run again).

  1. Claims the local administrator account, so the first visitor can never become admin.
  2. Turns on sign-in through Authelia (OpenID Connect). Accounts are made on first sign-in.
  3. Sets the public address, and switches off what needs the internet (update check, map tiles).

Settings come from the environment: DOMAIN, ADMIN_PASSWORD, IMMICH_OIDC_SECRET; optional
ADMIN_EMAIL (default admin@immich.invalid) and IMMICH_URL (default http://127.0.0.1:2283).
Only the Python standard library is used.
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request


class Fail(Exception):
    pass


def env(name: str, default: str | None = None) -> str:
    v = os.environ.get(name, default)
    if v is None or v == "":
        raise Fail(f"{name} is not set")
    return v


def call(method: str, url: str, body=None, token: str | None = None):
    """HTTP request; returns (status, parsed JSON or text). Never raises for HTTP errors."""
    h = {"Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    if token:
        h["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    text = raw.decode("utf-8", "replace")
    try:
        return status, json.loads(text) if text.strip() else None
    except ValueError:
        return status, text


def wait_for(url: str, seconds: int = 300) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            status, _ = call("GET", url)
            if status < 500:
                return
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(3)
    raise Fail(f"Immich did not start within {seconds} seconds (see: immich-compose logs immich-server)")


def wanted_settings(domain: str, oidc_secret: str) -> dict:
    return {
        "oauth": {
            "enabled": True,
            "issuerUrl": f"https://auth.{domain}",
            "clientId": "immich",
            "clientSecret": oidc_secret,
            "scope": "openid email profile",
            "buttonText": "Sign in with Authelia",
            "autoRegister": True,       # Authelia only lets media_members and media_admin through
            "autoLaunch": False,        # the password form stays reachable for the local admin
            "tokenEndpointAuthMethod": "client_secret_post",
            "signingAlgorithm": "RS256",
            "profileSigningAlgorithm": "none",
            "storageLabelClaim": "preferred_username",
            "mobileOverrideEnabled": False,
        },
        "passwordLogin": {"enabled": True},
        "server": {"externalDomain": f"https://photos.{domain}"},
        "newVersionCheck": {"enabled": False},
        "map": {"enabled": False},     # the map loads tiles from the internet
    }


def differs(current, wanted) -> bool:
    """True when any wanted value is missing or different in the current settings."""
    if isinstance(wanted, dict):
        return not isinstance(current, dict) or any(differs(current.get(k), v) for k, v in wanted.items())
    return current != wanted


def merged(current: dict, wanted: dict) -> dict:
    out = dict(current)
    for k, v in wanted.items():
        out[k] = merged(current.get(k, {}), v) if isinstance(v, dict) and isinstance(current.get(k), dict) else v
    return out


def configure(base: str, domain: str, email: str, password: str, oidc_secret: str) -> list[str]:
    done = []
    wait_for(f"{base}/api/server/ping")
    status, cfg = call("GET", f"{base}/api/server/config")
    if status != 200 or not isinstance(cfg, dict):
        raise Fail(f"Immich server config unreadable ({status})")
    if not cfg.get("isInitialized"):
        status, body = call("POST", f"{base}/api/auth/admin-sign-up",
                            {"email": email, "name": "Administrator", "password": password})
        if status >= 300:
            raise Fail(f"Could not create the Immich admin account ({status}): {str(body)[:200]}")
        done.append("admin account created")
    status, body = call("POST", f"{base}/api/auth/login", {"email": email, "password": password})
    if status >= 300 or not isinstance(body, dict) or not body.get("accessToken"):
        raise Fail(f"Immich admin sign-in as {email} failed ({status}). Someone set up Immich before this "
                   "script, or the admin password was changed: reset it in Immich, or empty /srv/immich/postgres "
                   "and start again if nothing is stored yet.")
    token = body["accessToken"]
    status, current = call("GET", f"{base}/api/system-config", token=token)
    if status != 200 or not isinstance(current, dict):
        raise Fail(f"Could not read Immich settings ({status})")
    wanted = wanted_settings(domain, oidc_secret)
    if differs(current, wanted):
        status, body = call("PUT", f"{base}/api/system-config", merged(current, wanted), token=token)
        if status >= 300:
            raise Fail(f"Immich refused the settings ({status}): {str(body)[:200]}")
        done.append("sign-in through Authelia and settings applied")
    return done or ["already configured"]


def main() -> int:
    try:
        done = configure(os.environ.get("IMMICH_URL", "http://127.0.0.1:2283").rstrip("/"),
                         env("DOMAIN"), env("ADMIN_EMAIL", "admin@immich.invalid"),
                         env("ADMIN_PASSWORD"), env("IMMICH_OIDC_SECRET"))
    except Fail as e:
        print(f"  immich: FAILED: {e}", file=sys.stderr)
        return 1
    print("  immich: " + ", ".join(done))
    return 0


if __name__ == "__main__":
    sys.exit(main())
