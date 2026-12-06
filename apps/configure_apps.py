#!/usr/bin/env python3
"""Configure the media apps on LXC 104 once their containers are running.

Run by apps-setup.sh; safe to run again. For each app it first claims the admin account (so the
first visitor can never become admin), then turns on single sign-on:

  Navidrome       admin account; sign-in by Authelia is set in docker-compose.yml (ExtAuth).
  Kavita          admin account, Authelia OpenID Connect (accounts created on first sign-in).
  Audiobookshelf  admin (root) account, Authelia OpenID Connect (accounts created on first sign-in).
  Jellyfin        first-run wizard, LDAP plugin pointed at LLDAP, Caddy as a known proxy.

Settings come from the environment (apps-setup.sh exports apps.env and the secrets):
  DOMAIN, PROXY_ADDRESS, LDAP_HOST, LDAP_PORT, LDAP_BASE, JELLYFIN_LDAP_USER,
  JELLYFIN_LDAP_PASSWORD, JELLYFIN_LDAP_PLUGIN_VERSION, ADMIN_PASSWORD, KAVITA_OIDC_SECRET,
  AUDIOBOOKSHELF_OIDC_SECRET, DATA_DIR, and RESTART_CMD (run as RESTART_CMD <service>).
Optional: ADMIN_USER (default admin), ONLY (space-separated app names), *_URL overrides.
Only the Python standard library is used.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

LDAP_PLUGIN_ID = "958aad66-3784-4d2a-b89a-a7b6fab6e25c"
LDAP_PLUGIN_NAME = "LDAP Authentication"


class Fail(Exception):
    pass


def env(name: str, default: str | None = None) -> str:
    v = os.environ.get(name, default)
    if v is None or v == "":
        raise Fail(f"{name} is not set")
    return v


def call(method: str, url: str, body=None, headers: dict | None = None, form: bool = False):
    """HTTP request; returns (status, parsed JSON or text). Never raises for HTTP errors."""
    data = None
    h = {"Accept": "application/json"}
    h.update(headers or {})
    if body is not None:
        if form:
            data = urllib.parse.urlencode(body).encode()
            h["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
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


def wait_for(name: str, url: str, seconds: int = 180) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            status, _ = call("GET", url)
            if status < 500:
                return
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(2)
    raise Fail(f"{name} did not answer at {url} within {seconds} s (docker compose logs {name})")


def restart(service: str) -> None:
    cmd = shlex.split(env("RESTART_CMD")) + [service]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL)


def say(app: str, msg: str) -> None:
    print(f"  {app}: {msg}", flush=True)


# --- Navidrome ---------------------------------------------------------------------------------

def navidrome(user: str, password: str) -> None:
    base = os.environ.get("NAVIDROME_URL", "http://127.0.0.1:4533")
    wait_for("navidrome", base + "/ping")
    status, _ = call("POST", base + "/auth/createAdmin", {"username": user, "password": password})
    if status == 200:
        say("Navidrome", f"admin account '{user}' created")
    status, _ = call("POST", base + "/auth/login", {"username": user, "password": password})
    if status != 200:
        raise Fail(f"Navidrome already has an admin, and '{user}' with the saved password cannot "
                   "sign in. Reset that account's password in Navidrome to the one in "
                   "/etc/media-apps/secrets/admin_password, then run this again.")
    say("Navidrome", "admin account checked; web player signs in through Authelia")


# --- Kavita ------------------------------------------------------------------------------------

def kavita(user: str, password: str) -> None:
    base = os.environ.get("KAVITA_URL", "http://127.0.0.1:5000")
    domain, secret = env("DOMAIN"), env("KAVITA_OIDC_SECRET")
    wait_for("kavita", base + "/api/health")

    # 1. Admin account first: Kavita lets whoever registers first become admin.
    status, _ = call("POST", base + "/api/Account/register",
                     {"username": user, "password": password, "email": "admin@localhost"})
    if status == 200:
        say("Kavita", f"admin account '{user}' created")

    # 2. Authority, client and trusted proxy live in appsettings.json and need a restart.
    path = os.path.join(env("DATA_DIR"), "kavita", "appsettings.json")
    with open(path, encoding="utf-8-sig") as f:
        settings = json.load(f)
    oidc = {"Authority": f"https://auth.{domain}", "ClientId": "kavita", "Secret": secret,
            "CustomScopes": []}
    proxies = [env("PROXY_ADDRESS")]
    current = settings.get("OpenIdConnectSettings") or {}
    # Kavita adds its own keys here (such as "Enabled"), so compare only the ones set above.
    if any(current.get(k) != v for k, v in oidc.items()) or settings.get("KnownProxies") != proxies:
        settings["OpenIdConnectSettings"] = {**current, **oidc}
        settings["KnownProxies"] = proxies
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=2)
        os.replace(tmp, path)
        say("Kavita", "sign-in settings written; restarting")
        restart("kavita")
        time.sleep(3)
        wait_for("kavita", base + "/api/health")

    # 3. The rest is in Kavita's database, through its API as the admin.
    status, me = call("POST", base + "/api/Account/login", {"username": user, "password": password})
    if status != 200 or not isinstance(me, dict) or not me.get("token"):
        raise Fail(f"Kavita: '{user}' with the saved password cannot sign in. Reset that "
                   "account's password in Kavita to the one in /etc/media-apps/secrets/"
                   "admin_password, then run this again.")
    auth = {"Authorization": "Bearer " + me["token"]}
    status, libraries = call("GET", base + "/api/Library/libraries", headers=auth)
    library_ids = sorted(lib["id"] for lib in libraries) if status == 200 else []
    status, server = call("GET", base + "/api/settings", headers=auth)
    if status != 200:
        raise Fail(f"Kavita: reading settings failed ({status})")
    cfg = server["oidcConfig"]
    cfg.update({
        "providerName": "your media account",
        "provisionAccounts": True,          # first sign-in creates the Kavita account
        "requireVerifiedEmail": True,
        "syncUserSettings": False,          # roles and libraries below, not from Authelia
        "autoLogin": True,                  # straight to the sign-in page (admins: add
                                            # ?skipAutoLogin=true to use the password form)
        "disablePasswordAuthentication": False,
        "defaultRoles": ["Login", "Download", "Bookmark"],
        "defaultLibraries": library_ids,
    })
    status, _ = call("POST", base + "/api/settings", server, headers=auth)
    if status != 200:
        raise Fail(f"Kavita: saving settings failed ({status})")
    status, public = call("GET", base + "/api/settings/oidc")
    if not (status == 200 and public.get("enabled")):
        raise Fail(f"Kavita: sign-in through https://auth.{domain} is not active. Check that "
                   f"LXC 104 can open https://auth.{domain}/.well-known/openid-configuration")
    say("Kavita", f"sign-in through Authelia on; new accounts get {len(library_ids)} "
                  "existing libraries (run again after adding libraries)")


# --- Audiobookshelf ----------------------------------------------------------------------------

def audiobookshelf(user: str, password: str) -> None:
    base = os.environ.get("AUDIOBOOKSHELF_URL", "http://127.0.0.1:13378")
    domain, secret = env("DOMAIN"), env("AUDIOBOOKSHELF_OIDC_SECRET")
    wait_for("audiobookshelf", base + "/status")
    status, info = call("GET", base + "/status")
    if status == 200 and not info.get("isInit"):
        status, _ = call("POST", base + "/init", {"newRoot": {"username": user, "password": password}})
        if status != 200:
            raise Fail(f"Audiobookshelf: creating the admin account failed ({status})")
        say("Audiobookshelf", f"admin account '{user}' created")
    status, me = call("POST", base + "/login", {"username": user, "password": password})
    token = None
    if status == 200 and isinstance(me, dict):
        token = me.get("user", {}).get("accessToken") or me.get("user", {}).get("token")
    if not token:
        raise Fail(f"Audiobookshelf: '{user}' with the saved password cannot sign in. Reset "
                   "that account's password in Audiobookshelf to the one in /etc/media-apps/"
                   "secrets/admin_password, then run this again.")
    issuer = f"https://auth.{domain}"
    body = {
        "authActiveAuthMethods": ["local", "openid"],
        "authOpenIDIssuerURL": issuer,
        "authOpenIDAuthorizationURL": issuer + "/api/oidc/authorization",
        "authOpenIDTokenURL": issuer + "/api/oidc/token",
        "authOpenIDUserInfoURL": issuer + "/api/oidc/userinfo",
        "authOpenIDJwksURL": issuer + "/jwks.json",
        "authOpenIDLogoutURL": None,
        "authOpenIDTokenSigningAlgorithm": "RS256",
        "authOpenIDClientID": "audiobookshelf",
        "authOpenIDClientSecret": secret,
        "authOpenIDButtonText": "Sign in with your media account",
        "authOpenIDAutoLaunch": True,       # admins: /login?autoLaunch=0 for the password form
        "authOpenIDAutoRegister": True,     # first sign-in creates the account (type "user")
        "authOpenIDMatchExistingBy": None,  # never take over an existing account by name
        "authOpenIDMobileRedirectURIs": ["audiobookshelf://oauth"],
        # Return addresses are /auth/openid/... at the site root (Caddy serves it there). Left
        # unset, Audiobookshelf sends "undefined/auth/openid/callback" and Authelia refuses it.
        "authOpenIDSubfolderForRedirectURLs": "",
        "authOpenIDGroupClaim": "",
        "authOpenIDAdvancedPermsClaim": "",
    }
    status, out = call("PATCH", base + "/api/auth-settings", body,
                       headers={"Authorization": "Bearer " + token})
    if status != 200:
        raise Fail(f"Audiobookshelf: saving sign-in settings failed ({status}: {out})")
    status, info = call("GET", base + "/status")
    if "openid" not in (info or {}).get("authMethods", []):
        raise Fail("Audiobookshelf: sign-in through Authelia did not switch on")
    say("Audiobookshelf", "sign-in through Authelia on (the phone app too)")


# --- Jellyfin ----------------------------------------------------------------------------------

def jellyfin_auth(token: str | None = None) -> dict:
    parts = 'Client="media-setup", Device="LXC 104", DeviceId="media-setup", Version="1"'
    if token:
        parts += f', Token="{token}"'
    return {"Authorization": "MediaBrowser " + parts}


def jellyfin_ldap_config(current: dict) -> dict:
    base = env("LDAP_BASE")
    members = f"cn=media_members,ou=groups,{base}"
    admins = f"cn=media_admin,ou=groups,{base}"
    cfg = dict(current or {})
    cfg.update({
        "LdapServer": env("LDAP_HOST"),
        "LdapPort": int(env("LDAP_PORT", "3890")),
        "UseSsl": False,
        "UseStartTls": False,
        "SkipSslVerify": False,
        "LdapBindUser": f"uid={env('JELLYFIN_LDAP_USER')},ou=people,{base}",
        "LdapBindPassword": env("JELLYFIN_LDAP_PASSWORD"),
        "LdapBaseDn": f"ou=people,{base}",
        "LdapSearchFilter": f"(|(memberOf={members})(memberOf={admins}))",
        "LdapAdminBaseDn": "",
        "LdapAdminFilter": f"(memberOf={admins})",
        "EnableLdapAdminFilterMemberUid": False,
        "LdapSearchAttributes": "uid, mail",
        "LdapUidAttribute": "uid",
        "LdapUsernameAttribute": "uid",     # LLDAP's cn is the display name, not the login
        "LdapPasswordAttribute": "userPassword",
        "CreateUsersFromLdap": True,
        "AllowPassChange": False,           # passwords are reset by admins in the portal
        "EnableAllFolders": True,
        "EnabledFolders": [],
        "EnableLdapProfileImageSync": False,
        "PasswordResetUrl": "",
    })
    return cfg


GUEST_LIBRARY = "Guest"
# What the guest account may not do. Only settings this Jellyfin version has are touched.
GUEST_POLICY = {
    "IsAdministrator": False, "IsDisabled": False, "IsHidden": True,
    "EnableAllFolders": False,
    "EnableContentDeletion": False, "EnableContentDownloading": False,
    "EnableRemoteControlOfOtherUsers": False, "EnableSharedDeviceControl": False,
    "EnableMediaConversion": False, "EnableLiveTvAccess": False, "EnableLiveTvManagement": False,
    "EnablePublicSharing": False, "EnableCollectionManagement": False,
    "EnableSubtitleManagement": False, "EnableLyricManagement": False,
}


def jellyfin_guest(base: str, h: dict) -> None:
    """The guest account: watches only the Guest library (/media/guest), changes nothing.
    Its password is public: the portal shows it to guests on their welcome page."""
    name, password = os.environ.get("GUEST_USER", "guest"), os.environ.get("GUEST_PASSWORD", "")
    if not password:
        say("Jellyfin", "no guest account (GUEST_JELLYFIN_PASSWORD is empty)")
        return
    status, folders = call("GET", base + "/Library/VirtualFolders", headers=h)
    if status != 200:
        raise Fail(f"Jellyfin: cannot list libraries ({status})")
    lib = next((f for f in folders if f.get("Name") == GUEST_LIBRARY), None)
    if lib is None:
        q = urllib.parse.urlencode({"name": GUEST_LIBRARY, "refreshLibrary": "true"})
        status, out = call("POST", f"{base}/Library/VirtualFolders?{q}",
                           {"LibraryOptions": {"PathInfos": [{"Path": "/media/guest"}]}}, headers=h)
        if status not in (200, 204):
            raise Fail(f"Jellyfin: creating the Guest library failed ({status}: {out})")
        status, folders = call("GET", base + "/Library/VirtualFolders", headers=h)
        lib = next((f for f in folders if f.get("Name") == GUEST_LIBRARY), None)
        if lib is None:
            raise Fail("Jellyfin: the Guest library did not appear")
        say("Jellyfin", "Guest library created (put films for guests in /srv/media/guest)")
    status, users = call("GET", base + "/Users", headers=h)
    account = next((u for u in users if u.get("Name", "").lower() == name.lower()), None) if status == 200 else None
    if account is None:
        status, account = call("POST", base + "/Users/New", {"Name": name, "Password": password}, headers=h)
        if status != 200 or not isinstance(account, dict):
            raise Fail(f"Jellyfin: creating the guest account '{name}' failed ({status}: {account})")
        say("Jellyfin", f"guest account '{name}' created")
    else:
        status, _ = call("POST", base + "/Users/AuthenticateByName",
                         {"Username": name, "Pw": password}, headers=jellyfin_auth())
        if status != 200:
            status, out = call("POST", f"{base}/Users/{account['Id']}/Password", {"NewPw": password}, headers=h)
            if status not in (200, 204):
                raise Fail(f"Jellyfin: setting the guest password failed ({status}: {out})")
            say("Jellyfin", f"guest account '{name}': password set to GUEST_JELLYFIN_PASSWORD")
    status, full = call("GET", f"{base}/Users/{account['Id']}", headers=h)
    policy = (full or {}).get("Policy") if status == 200 else None
    if not isinstance(policy, dict):
        raise Fail(f"Jellyfin: cannot read the guest account's rights ({status})")
    wanted = {k: v for k, v in GUEST_POLICY.items() if k in policy}
    wanted["EnabledFolders"] = [lib["ItemId"]]
    if any(policy.get(k) != v for k, v in wanted.items()):
        status, out = call("POST", f"{base}/Users/{account['Id']}/Policy", {**policy, **wanted}, headers=h)
        if status not in (200, 204):
            raise Fail(f"Jellyfin: limiting the guest account failed ({status}: {out})")
        say("Jellyfin", "guest account limited to the Guest library")


def jellyfin(user: str, password: str) -> None:
    base = os.environ.get("JELLYFIN_URL", "http://127.0.0.1:8096")
    wait_for("jellyfin", base + "/System/Info/Public")
    status, info = call("GET", base + "/System/Info/Public")
    if status == 200 and not info.get("StartupWizardCompleted"):
        h = jellyfin_auth()
        call("POST", base + "/Startup/Configuration",
             {"ServerName": "Media", "UICulture": "en-US", "MetadataCountryCode": "ZW",
              "PreferredMetadataLanguage": "en"}, headers=h)
        call("GET", base + "/Startup/User", headers=h)
        status, out = call("POST", base + "/Startup/User", {"Name": user, "Password": password}, headers=h)
        if status not in (200, 204):
            raise Fail(f"Jellyfin: creating the admin account failed ({status}: {out})")
        call("POST", base + "/Startup/RemoteAccess", {"EnableRemoteAccess": True}, headers=h)
        status, _ = call("POST", base + "/Startup/Complete", headers=h)
        if status not in (200, 204):
            raise Fail(f"Jellyfin: finishing the first-run wizard failed ({status})")
        say("Jellyfin", f"first-run wizard done, admin account '{user}' created")

    status, me = call("POST", base + "/Users/AuthenticateByName",
                      {"Username": user, "Pw": password}, headers=jellyfin_auth())
    if status != 200 or not me.get("AccessToken"):
        raise Fail(f"Jellyfin: '{user}' with the saved password cannot sign in. Reset that "
                   "account's password in Jellyfin to the one in /etc/media-apps/secrets/"
                   "admin_password, then run this again.")
    h = jellyfin_auth(me["AccessToken"])

    # Caddy is the proxy: Jellyfin then sees phones' real addresses (for LAN detection and logs).
    status, net = call("GET", base + "/System/Configuration/network", headers=h)
    proxies = [env("PROXY_ADDRESS")]
    if status == 200 and net.get("KnownProxies") != proxies:
        net["KnownProxies"] = proxies
        call("POST", base + "/System/Configuration/network", net, headers=h)
        say("Jellyfin", "Caddy set as known proxy (applies after the next restart)")

    jellyfin_guest(base, h)

    # LDAP plugin: install from the official repository (needs internet the first time).
    def plugin():
        status, plugins = call("GET", base + "/Plugins", headers=h)
        for p in plugins if status == 200 else []:
            if p.get("Id", "").replace("-", "") == LDAP_PLUGIN_ID.replace("-", ""):
                return p
        return None

    p = plugin()
    version = env("JELLYFIN_LDAP_PLUGIN_VERSION")
    if p is None:
        q = urllib.parse.urlencode({"assemblyGuid": LDAP_PLUGIN_ID, "version": version})
        status, out = call("POST", f"{base}/Packages/Installed/{urllib.parse.quote(LDAP_PLUGIN_NAME)}?{q}",
                           headers=h)
        if status not in (200, 204):
            raise Fail(f"Jellyfin: installing the LDAP plugin {version} failed ({status}: {out}). "
                       "It downloads from repo.jellyfin.org, so LXC 104 needs internet for this step.")
        # The download runs in the background; it is done when the plugin folder appears.
        folder = os.path.join(env("DATA_DIR"), "jellyfin", "config", "plugins")
        for _ in range(60):
            time.sleep(2)
            if os.path.isdir(folder) and any(d.startswith(LDAP_PLUGIN_NAME) for d in os.listdir(folder)):
                break
        else:
            raise Fail(f"Jellyfin: the LDAP plugin did not download within 2 minutes (is there "
                       f"internet?). Nothing is in {folder} yet.")
        say("Jellyfin", f"LDAP plugin {version} installed; restarting")
        restart("jellyfin")
        time.sleep(5)
        wait_for("jellyfin", base + "/System/Info/Public")
        status, me = call("POST", base + "/Users/AuthenticateByName",
                          {"Username": user, "Pw": password}, headers=jellyfin_auth())
        h = jellyfin_auth(me["AccessToken"])
        p = plugin()
        if p is None:
            raise Fail("Jellyfin: the LDAP plugin did not load after the restart "
                       "(docker compose logs jellyfin)")

    status, current = call("GET", f"{base}/Plugins/{LDAP_PLUGIN_ID}/Configuration", headers=h)
    wanted = jellyfin_ldap_config(current if status == 200 and isinstance(current, dict) else {})
    if wanted != current:
        status, out = call("POST", f"{base}/Plugins/{LDAP_PLUGIN_ID}/Configuration", wanted, headers=h)
        if status not in (200, 204):
            raise Fail(f"Jellyfin: saving the LDAP settings failed ({status}: {out})")
        say("Jellyfin", "LDAP plugin pointed at LLDAP (members and admins)")
    say("Jellyfin", "members sign in with their media username and password")


APPS = {"navidrome": navidrome, "kavita": kavita, "audiobookshelf": audiobookshelf,
        "jellyfin": jellyfin}


def main() -> int:
    only = os.environ.get("ONLY", "").split() or list(APPS)
    user = os.environ.get("ADMIN_USER", "admin")
    failed = []
    for name in only:
        if name not in APPS:
            print(f"Unknown app '{name}' in ONLY", file=sys.stderr)
            return 2
        try:
            APPS[name](user, env("ADMIN_PASSWORD"))
        except Fail as e:
            failed.append(name)
            print(f"  {name}: PROBLEM: {e}", file=sys.stderr, flush=True)
        except (urllib.error.URLError, OSError, KeyError, ValueError, subprocess.CalledProcessError) as e:
            failed.append(name)
            print(f"  {name}: PROBLEM: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
    if failed:
        print("Not finished: " + " ".join(failed) + ". Fix the problem above and run apps-setup.sh "
              "again (finished steps are skipped).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
