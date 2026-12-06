"""Sign a suspended person out of the media apps, and let them back in on restore.

Suspending removes their LLDAP groups, which stops new sign-ins. The apps keep their own login
sessions, though, so each one is also asked, through its admin API, to end them:

  Jellyfin         every device (token) of that user is logged out; nothing to undo on restore.
  Kavita           the "Login" role is taken away. Kavita checks it on every request and also
                   changes the account's security stamp, so open sessions stop at once. Restore
                   gives the role back.
  Audiobookshelf   the account is set inactive, which every request checks. Restore sets it active.

Immich has no admin call that ends another person's sessions (and deleting the account would
destroy their photos), so it is deliberately not touched; see the README.

The apps' admin account is the one apps-setup.sh made (the same password in every app), taken from
APPS_ADMIN / APPS_ADMIN_PASS or, when those are blank, NAVIDROME_ADMIN / NAVIDROME_PASS. An app
without an address or without that password is skipped. Nothing here raises: each function
returns one short problem text per app that failed, so a suspension still goes through."""
import logging

import httpx

from . import config, directory

log = logging.getLogger("portal.appsessions")

LOGIN_ROLE = "Login"


class AppError(Exception):
    pass


def _client(base: str) -> httpx.Client:
    return httpx.Client(base_url=base, timeout=8, verify=directory._tls())


def _admin() -> tuple:
    s = config.S
    return (s.apps_admin or s.navidrome_admin), (s.apps_pass or s.navidrome_pass)


def _json(r: httpx.Response):
    r.raise_for_status()
    return r.json()


def _same(a, b) -> bool:
    return str(a).lower() == str(b).lower()


# ---- Jellyfin ------------------------------------------------------------------------------

def _jf_header(token: str = "") -> dict:
    parts = 'Client="Constellation portal", Device="Portal", DeviceId="constellation-portal", Version="1"'
    if token:
        parts += f', Token="{token}"'
    return {"Authorization": "MediaBrowser " + parts}


def _jellyfin(c: httpx.Client, user: str, password: str, name: str, allow: bool) -> None:
    if allow:
        return  # signing out is not undone; the LDAP filter lets them sign in again
    me = _json(c.post("/Users/AuthenticateByName", json={"Username": user, "Pw": password},
                      headers=_jf_header()))
    token = me["AccessToken"]
    h = _jf_header(token)
    try:
        users = _json(c.get("/Users", headers=h))
        who = next((u for u in users if _same(u.get("Name", ""), name)), None)
        if not who:
            return
        devices = _json(c.get("/Devices", params={"userId": who["Id"]}, headers=h))
        ids = [d["Id"] for d in devices.get("Items", [])]
        if ids:
            r = c.request("DELETE", "/Devices", params=[("id", i) for i in ids], headers=h)
            r.raise_for_status()
    finally:
        try:
            c.post("/Sessions/Logout", headers=h)  # the portal's own sign-in is not kept
        except httpx.HTTPError:
            pass


# ---- Kavita --------------------------------------------------------------------------------

def _kavita(c: httpx.Client, user: str, password: str, name: str, allow: bool) -> None:
    me = _json(c.post("/api/Account/login", json={"username": user, "password": password}))
    h = {"Authorization": "Bearer " + me["token"]}
    members = _json(c.get("/api/Users", headers=h))
    m = next((x for x in members if _same(x.get("username", ""), name)), None)
    if not m:
        return
    roles = list(m.get("roles") or [])
    if "Admin" in roles:
        raise AppError("that is a Kavita admin")
    if allow == (LOGIN_ROLE in roles):
        return  # already as wanted
    roles = roles + [LOGIN_ROLE] if allow else [r for r in roles if r != LOGIN_ROLE]
    body = {"userId": m["id"], "username": m["username"], "roles": roles,
            "libraries": [lib["id"] for lib in (m.get("libraries") or [])],
            "ageRestriction": m.get("ageRestriction") or {"ageRating": -1, "includeUnknowns": True},
            "email": m.get("email"), "identityProvider": m.get("identityProvider", 0)}
    r = c.post("/api/Account/update", json=body, headers=h)
    r.raise_for_status()


# ---- Audiobookshelf ------------------------------------------------------------------------

def _audiobookshelf(c: httpx.Client, user: str, password: str, name: str, allow: bool) -> None:
    me = _json(c.post("/login", json={"username": user, "password": password}))
    u = me.get("user", {})
    token = u.get("accessToken") or u.get("token")
    if not token:
        raise AppError("the admin account could not sign in")
    h = {"Authorization": "Bearer " + token}
    users = _json(c.get("/api/users", headers=h))
    users = users.get("users", []) if isinstance(users, dict) else users
    m = next((x for x in users if _same(x.get("username", ""), name)), None)
    if not m:
        return
    if m.get("type") in ("root", "admin"):
        raise AppError("that is an Audiobookshelf admin")
    if bool(m.get("isActive")) == allow:
        return
    r = c.patch(f"/api/users/{m['id']}", json={"isActive": allow}, headers=h)
    r.raise_for_status()


def _apps() -> list:
    s = config.S
    return [("Jellyfin", s.jellyfin_api_url or s.jellyfin_url, _jellyfin),
            ("Kavita", s.kavita_api_url or s.kavita_url, _kavita),
            ("Audiobookshelf", s.audiobookshelf_api_url or s.audiobookshelf_url, _audiobookshelf)]


def configured() -> list:
    """Names of the apps this portal will sign people out of."""
    user, password = _admin()
    return [n for n, base, _ in _apps() if base and user and password]


def _each(username: str, allow: bool) -> tuple:
    """(apps done, problems). One app failing does not stop the others."""
    user, password = _admin()
    done, problems = [], []
    for label, base, fn in _apps():
        if not (base and user and password):
            continue
        try:
            with _client(base) as c:
                fn(c, user, password, username, allow)
            done.append(label)
        except (httpx.HTTPError, AppError, KeyError, ValueError, TypeError) as e:
            log.warning("%s: %s for %s failed: %s", label, "restore" if allow else "sign-out", username, e)
            problems.append(f"{label} ({e})")
    return done, problems


def end_sessions(username: str) -> tuple:
    return _each(username, False)


def allow_again(username: str) -> tuple:
    return _each(username, True)
