import base64
import re

# Test settings are set in conftest.py, before any app module is imported.

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app import config, db, directory, main, routeros

config.S.fernet_key = Fernet.generate_key().decode()
REAL_IP_OF = main.ip_of
MAC = "AA:BB:CC:DD:EE:01"
BASIC = {"Authorization": "Basic " + base64.b64encode(b"radius:radiuspw").decode()}


@pytest.fixture()
def client(monkeypatch):
    with TestClient(main.app) as c:
        monkeypatch.setattr(main, "ip_of", lambda r: c.test_ip)
        c.test_ip = "10.20.1.50"
        db.init()
        with db.conn() as conn:
            for t in ("signups", "guest_vouchers", "login_tokens", "member_tickets", "sessions", "audit_log"):
                conn.execute(f"DELETE FROM {t}")
        main.sec.LIMITER.hits.clear()
        yield c


def fake_dir(monkeypatch, users=None):
    state = {"users": dict(users or {}), "groups": {}, "calls": []}

    def authenticate(u, p):
        rec = state["users"].get(u)
        return set(state["groups"].get(u, [])) if rec == p else None

    monkeypatch.setattr(directory, "authenticate", authenticate)
    monkeypatch.setattr(directory, "user_exists", lambda u: u in state["users"])
    monkeypatch.setattr(directory, "create_user", lambda u, e, d: state["calls"].append("create"))
    monkeypatch.setattr(directory, "set_password",
                        lambda u, p: (state["users"].__setitem__(u, p), state["calls"].append("pw")))
    monkeypatch.setattr(directory, "add_to_group",
                        lambda u, g: state["groups"].setdefault(u, []).append(g))
    monkeypatch.setattr(directory, "remove_from_group",
                        lambda u, g: state["groups"].get(u, []).remove(g))
    monkeypatch.setattr(directory, "groups_of", lambda u: set(state["groups"].get(u, [])))
    monkeypatch.setattr(directory, "delete_user", lambda u: state["users"].pop(u, None))
    monkeypatch.setattr(directory, "list_users",
                        lambda: [{"id": u, "email": "e@x.io", "groups": state["groups"].get(u, [])}
                                 for u in state["users"]])
    return state


def token_from(html):
    m = re.search(r'name="password" value="([^"]+)"', html)
    assert m, html
    return m.group(1)


def radius(client, user, token, mac=MAC, path="authorize", extra=None):
    body = {"User-Name": {"type": "string", "value": [user]},
            "User-Password": {"type": "string", "value": [token]},
            "Calling-Station-Id": {"type": "string", "value": [mac]}}
    body.update(extra or {})
    client.test_ip = "10.20.0.21"
    try:
        return client.post(f"/internal/radius/{path}", json=body, headers=BASIC)
    finally:
        client.test_ip = "10.20.1.50"


def test_login_to_radius_accept_once(client, monkeypatch):
    st = fake_dir(monkeypatch, {"lloyd": "correct horse 1"})
    st["groups"]["lloyd"] = ["media_members", "media_internet"]
    r = client.post("/login", data={"username": "Lloyd", "password": "correct horse 1", "mac": MAC})
    assert r.status_code == 200 and "10.20.1.1/login" in r.text
    tok = token_from(r.text)
    ok = radius(client, "lloyd", tok)
    assert ok.status_code == 200
    j = ok.json()
    assert j["reply:Mikrotik-Group"] == "internet" and j["control:Auth-Type"] == "Accept"
    assert j["reply:Session-Timeout"] == 43200
    assert radius(client, "lloyd", tok).status_code == 401  # single use


def test_token_bound_to_mac_and_user(client, monkeypatch):
    st = fake_dir(monkeypatch, {"a": "passwordaaa"})
    st["groups"]["a"] = ["media_members"]
    tok = token_from(client.post("/login", data={"username": "a", "password": "passwordaaa", "mac": MAC}).text)
    assert radius(client, "a", tok, mac="AA:BB:CC:DD:EE:99").status_code == 401
    assert radius(client, "b", tok).status_code == 401
    assert radius(client, "a", tok).status_code == 200  # wrong attempts did not burn it


def test_expired_token(client, monkeypatch):
    st = fake_dir(monkeypatch, {"a": "passwordaaa"})
    st["groups"]["a"] = ["media_members"]
    tok = token_from(client.post("/login", data={"username": "a", "password": "passwordaaa", "mac": MAC}).text)
    with db.conn() as c:
        c.execute("UPDATE login_tokens SET expires_at=?", (db.now() - 1,))
    assert radius(client, "a", tok).status_code == 401


def test_wrong_password_and_lockout(client, monkeypatch):
    st = fake_dir(monkeypatch, {"a": "passwordaaa"})
    st["groups"]["a"] = ["media_members"]
    for _ in range(5):
        assert client.post("/login", data={"username": "a", "password": "nope", "mac": MAC}).status_code == 401
    r = client.post("/login", data={"username": "a", "password": "passwordaaa", "mac": MAC})
    assert r.status_code == 429


def test_lockout_is_per_address(client, monkeypatch):
    st = fake_dir(monkeypatch, {"a": "passwordaaa"})
    st["groups"]["a"] = ["media_members"]
    for _ in range(5):
        client.post("/login", data={"username": "a", "password": "nope", "mac": MAC})
    assert client.post("/login", data={"username": "a", "password": "passwordaaa", "mac": MAC}).status_code == 429
    client.test_ip = "10.20.1.77"  # another device is not locked out by the first one's failures
    assert client.post("/login", data={"username": "a", "password": "passwordaaa", "mac": MAC}).status_code == 200


def test_no_mac_no_login(client, monkeypatch):
    fake_dir(monkeypatch)
    assert client.post("/login", data={"username": "a", "password": "x", "mac": ""}).status_code == 400
    assert client.post("/guest", data={"mac": ""}).status_code == 400


def test_user_without_group_is_refused(client, monkeypatch):
    fake_dir(monkeypatch, {"a": "passwordaaa"})
    r = client.post("/login", data={"username": "a", "password": "passwordaaa", "mac": MAC})
    assert r.status_code == 403


def test_guest_flow_and_daily_limit(client, monkeypatch):
    fake_dir(monkeypatch)
    r = client.post("/guest", data={"mac": MAC})
    assert r.status_code == 200 and "http://10.20.0.31/welcome" in r.text
    tok = token_from(r.text)
    user = re.search(r'name="username" value="([^"]+)"', r.text).group(1)
    assert user.startswith("guest-")
    j = radius(client, user, tok).json()
    assert j["reply:Mikrotik-Group"] == "guest" and j["reply:Session-Timeout"] == 7200
    assert j["reply:Idle-Timeout"] == 900
    for _ in range(5):
        main.sec.LIMITER.hits.clear()
        assert client.post("/guest", data={"mac": MAC}).status_code == 200
    main.sec.LIMITER.hits.clear()
    assert client.post("/guest", data={"mac": MAC}).status_code == 429


def test_signup_approve_flow(client, monkeypatch):
    st = fake_dir(monkeypatch)
    form = {"username": "newbie", "email": "n@x.io", "phone": "+263 77 123 4567",
            "password": "a-long-password", "password2": "a-long-password"}
    r = client.post("/signup", data=form, follow_redirects=False)
    assert r.status_code == 303
    sid = r.headers["location"].rsplit("/", 1)[1]
    assert "waiting" in client.get(f"/signup/{sid}").text
    with db.conn() as c:  # the password is stored encrypted, never in clear
        raw = c.execute("SELECT password_enc FROM signups").fetchone()[0]
    assert b"a-long-password" not in raw
    # duplicate username is refused with the same generic message
    assert "not available" in client.post("/signup", data=form).text
    # admin must come from an admin device and log in
    assert client.get("/admin/signups").status_code == 403
    client.test_ip = "10.20.1.2"
    assert client.get("/admin/signups", follow_redirects=False).status_code == 303
    st["users"]["root1"] = "adminpassword1"
    st["groups"]["root1"] = ["media_admin", "media_members"]
    bad = client.post("/admin/login", data={"username": "newbie", "password": "x"})
    assert bad.status_code == 401
    ok = client.post("/admin/login", data={"username": "root1", "password": "adminpassword1"},
                     follow_redirects=False)
    assert ok.status_code == 303
    page = client.get("/admin/signups")
    assert "newbie" in page.text and "n@x.io" in page.text
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    # missing CSRF is refused
    assert client.post(f"/admin/signups/{sid}/approve", data={"internet": "1"}).status_code == 403
    r = client.post(f"/admin/signups/{sid}/approve", data={"csrf": csrf, "internet": "1"}, follow_redirects=False)
    assert r.status_code == 303 and "msg=" not in r.headers["location"]
    assert st["calls"] == ["create", "pw"]
    assert st["groups"]["newbie"] == ["media_members", "media_internet"]
    with db.conn() as c:
        row = c.execute("SELECT status, password_enc FROM signups").fetchone()
    assert row["status"] == "approved" and row["password_enc"] is None
    assert "Approved" in client.get(f"/signup/{sid}").text
    # the new user can now get an internet-tier token
    client.test_ip = "10.20.1.50"
    r = client.post("/login", data={"username": "newbie", "password": "a-long-password", "mac": MAC})
    tok = token_from(r.text)
    assert radius(client, "newbie", tok).json()["reply:Mikrotik-Group"] == "internet"


def test_approval_resumes_after_failure(client, monkeypatch):
    st = fake_dir(monkeypatch)
    form = {"username": "retry", "email": "r@x.io", "phone": "0771234567",
            "password": "a-long-password", "password2": "a-long-password"}
    sid = client.post("/signup", data=form, follow_redirects=False).headers["location"].rsplit("/", 1)[1]
    boom = {"on": True}

    def flaky(u, g):
        if boom["on"]:
            raise directory.DirectoryError("group missing")
        st["groups"].setdefault(u, []).append(g)

    monkeypatch.setattr(directory, "add_to_group", flaky)
    from app import services
    assert "group missing" in services.approve(sid, "root1", False)
    with db.conn() as c:
        row = c.execute("SELECT status, stage, error FROM signups").fetchone()
    assert (row["status"], row["stage"]) == ("pending", 4) and "group missing" in row["error"]  # groups last
    boom["on"] = False
    assert services.approve(sid, "root1", False) is None
    assert st["calls"] == ["create", "pw"]  # earlier steps were not repeated


def test_signup_validation(client, monkeypatch):
    fake_dir(monkeypatch)
    base = {"username": "ok-user", "email": "n@x.io", "phone": "0771234567",
            "password": "a-long-password", "password2": "a-long-password"}
    for bad in ({"username": "admin"}, {"username": "guest-abc"}, {"username": "9bad"},
                {"email": "nope"}, {"email": "admin@immich.invalid"}, {"email": "a@printer.lan"},
                {"email": "a@host.LOCALHOST"}, {"phone": "12"}, {"password": "short", "password2": "short"},
                {"password2": "different-pass"}):
        main.sec.LIMITER.hits.clear()
        r = client.post("/signup", data={**base, **bad})
        assert r.status_code == 400, bad
    main.sec.LIMITER.hits.clear()
    assert client.post("/signup", data=base, follow_redirects=False).status_code == 303


def test_radius_endpoints_are_protected(client):
    body = {"User-Name": "a", "User-Password": "b"}
    assert client.post("/internal/radius/authorize", json=body, headers=BASIC).status_code == 403  # wrong IP
    client.test_ip = "10.20.0.21"
    assert client.post("/internal/radius/authorize", json=body).status_code == 403  # no password
    wrong = {"Authorization": "Basic " + base64.b64encode(b"radius:bad").decode()}
    assert client.post("/internal/radius/authorize", json=body, headers=wrong).status_code == 403


def test_accounting_and_admin_ip_from_session(client, monkeypatch):
    st = fake_dir(monkeypatch, {"boss": "adminpassword1"})
    st["groups"]["boss"] = ["media_admin", "media_members"]
    tok = token_from(client.post("/login", data={"username": "boss", "password": "adminpassword1",
                                                 "mac": MAC}).text)
    j = radius(client, "boss", tok).json()
    assert j["reply:Mikrotik-Group"] == "admin" and "reply:Session-Timeout" not in j
    # A later login on the same MAC must not change the tier attributed to this session.
    st["groups"]["boss"] = ["media_members"]
    client.post("/login", data={"username": "boss", "password": "adminpassword1", "mac": MAC})
    acct = {"Acct-Session-Id": "81700001", "Framed-IP-Address": "10.20.1.77",
            "Class": {"type": "octets", "value": [main.sec.hash_token(tok)]},
            "Acct-Status-Type": {"type": "integer", "value": ["Start"]}}
    assert radius(client, "boss", "", path="accounting", extra=acct).status_code == 200
    # a device with a live admin session may open the admin pages
    client.test_ip = "10.20.1.77"
    assert client.get("/admin/login").status_code == 200
    client.test_ip = "10.20.1.78"
    assert client.get("/admin/login").status_code == 403
    interim = {**acct, "Acct-Status-Type": 3, "Acct-Input-Octets": 1000, "Acct-Output-Octets": 5000,
               "Acct-Output-Gigawords": 1}
    assert radius(client, "boss", "", path="accounting", extra=interim).status_code == 200
    with db.conn() as c:
        row = c.execute("SELECT * FROM sessions").fetchone()
    assert row["tier"] == "admin" and row["bytes_out"] == 5000 + (1 << 32) and row["stop_at"] is None
    # Simulate a newer Interim being processed before a delayed Stop packet arrives.
    with db.conn() as c:
        c.execute("UPDATE sessions SET updated_at=? WHERE acct_session_id='81700001'", (db.now() + 10,))
    stop = {**acct, "Acct-Status-Type": "Stop", "Acct-Delay-Time": {"type": "integer", "value": ["5"]}}
    radius(client, "boss", "", path="accounting", extra=stop)
    # A delayed Interim-Update after Stop must not reopen the session.
    radius(client, "boss", "", path="accounting", extra=interim)
    with db.conn() as c:
        stopped = c.execute("SELECT stop_at FROM sessions WHERE acct_session_id='81700001'").fetchone()
    assert stopped["stop_at"] is not None
    client.test_ip = "10.20.1.77"
    assert client.get("/admin/login").status_code == 403  # session ended


def test_user_admin_actions(client, monkeypatch):
    st = fake_dir(monkeypatch, {"root1": "adminpassword1", "bob": "bobpassword12"})
    st["groups"].update({"root1": ["media_admin"], "bob": ["media_members"]})
    client.test_ip = "10.20.1.2"
    client.post("/admin/login", data={"username": "root1", "password": "adminpassword1"})
    page = client.get("/admin/users")
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    client.post("/admin/users/bob/internet", data={"csrf": csrf, "on": "1"})
    assert "media_internet" in st["groups"]["bob"]
    client.post("/admin/users/bob/password", data={"csrf": csrf, "new_password": "brand-new-password"})
    assert st["users"]["bob"] == "brand-new-password"
    assert client.post("/admin/users/root1/delete", data={"csrf": csrf}).status_code == 403  # not yourself
    client.post("/admin/users/bob/delete", data={"csrf": csrf})
    assert "bob" not in st["users"]


def test_kick_session(client, monkeypatch):
    st = fake_dir(monkeypatch, {"root1": "adminpassword1"})
    st["groups"]["root1"] = ["media_admin"]
    client.test_ip = "10.20.1.2"
    client.post("/admin/login", data={"username": "root1", "password": "adminpassword1"})
    csrf = re.search(r'name="csrf" value="([^"]+)"', client.get("/admin/users").text)
    csrf = csrf.group(1) if csrf else main.sec.new_token()
    with db.conn() as c:
        c.execute("INSERT INTO sessions(acct_session_id,username,mac,ip,tier,start_at,updated_at) "
                  "VALUES('s1','bob','aabbccddee01','10.20.1.60','member',?,?)", (db.now(), db.now()))
    page = client.get("/admin/sessions")
    assert "bob" in page.text
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    r = client.post("/admin/sessions/kick", data={"csrf": csrf, "username": "bob", "mac": "aabbccddee01"},
                    follow_redirects=False)
    assert r.status_code == 303 and "not configured" in client.get(r.headers["location"]).text  # router not set up yet
    monkeypatch.setattr(routeros, "kick", lambda u, m: 1)
    r = client.post("/admin/sessions/kick", data={"csrf": csrf, "username": "bob", "mac": "aabbccddee01"},
                    follow_redirects=False)
    assert "Disconnected 1" in client.get(r.headers["location"]).text


def test_public_pages(client):
    assert client.get("/healthz").json() == {"status": "ok"}
    assert "Log in" in client.get("/", params={"mac": MAC}).text
    assert "neverssl" in client.get("/").text
    assert client.get("/ca").status_code == 200
    assert client.get("/ca.crt").status_code == 404  # no CA file in the test setup
    assert client.get("/docs").status_code == 404


def test_purge_wipes_old_data(client):
    from app import services
    with db.conn() as c:
        c.execute("INSERT INTO signups(id,username,email,phone,password_enc,created_at) VALUES('x','old','a@b.cc','1234567',x'00',?)",
                  (db.now() - 40 * 86400,))
    services.purge()
    with db.conn() as c:
        row = c.execute("SELECT status, password_enc FROM signups WHERE id='x'").fetchone()
    assert row["status"] == "rejected" and row["password_enc"] is None


def test_pending_user_sees_waiting_message(client, monkeypatch):
    fake_dir(monkeypatch)
    form = {"username": "waiter", "email": "w@x.io", "phone": "0771234567",
            "password": "a-long-password", "password2": "a-long-password"}
    assert client.post("/signup", data=form, follow_redirects=False).status_code == 303
    r = client.post("/login", data={"username": "waiter", "password": "a-long-password", "mac": MAC})
    assert r.status_code == 403 and "waiting for an administrator" in r.text
    # a wrong password gets the normal message, so the pending state cannot be probed
    r = client.post("/login", data={"username": "waiter", "password": "guess-guess-1", "mac": MAC})
    assert r.status_code == 401 and "waiting" not in r.text
    # waiting messages do not count toward the lockout
    for _ in range(6):
        client.post("/login", data={"username": "waiter", "password": "a-long-password", "mac": MAC})
    assert client.post("/login", data={"username": "waiter", "password": "a-long-password",
                                       "mac": MAC}).status_code == 403


class _Req:
    def __init__(self, peer, xff=None):
        self.client = type("C", (), {"host": peer})()
        self.headers = {"x-forwarded-for": xff} if xff else {}


def test_client_address_behind_caddy():
    # direct connection: header is ignored, so it cannot be spoofed
    assert REAL_IP_OF(_Req("10.20.1.50", "10.20.1.2")) == "10.20.1.50"
    # from Caddy: use the last entry, which Caddy added itself
    assert REAL_IP_OF(_Req("10.20.0.11", "10.20.1.2, 10.20.1.60")) == "10.20.1.60"
    assert REAL_IP_OF(_Req("10.20.0.11")) == "10.20.0.11"


def test_suspend_restore_and_audit(client, monkeypatch):
    st = fake_dir(monkeypatch, {"root1": "adminpassword1", "bob": "bobpassword12"})
    st["groups"].update({"root1": ["media_admin"], "bob": ["media_members", "media_internet"]})
    client.test_ip = "10.20.1.2"
    client.post("/admin/login", data={"username": "root1", "password": "adminpassword1"})
    csrf = re.search(r'name="csrf" value="([^"]+)"', client.get("/admin/users").text).group(1)
    kicked = []
    monkeypatch.setattr(routeros, "kick", lambda u, m="": kicked.append(u) or 2)
    r = client.post("/admin/users/bob/suspend", data={"csrf": csrf, "reason": "test"}, follow_redirects=False)
    assert "Suspended" in client.get(r.headers["location"]).text and kicked == ["bob"]
    assert st["groups"]["bob"] == []
    assert "Suspended" in client.get("/admin/users").text
    # a second suspend does not overwrite the saved groups
    client.post("/admin/users/bob/suspend", data={"csrf": csrf}, follow_redirects=False)
    # the login page says suspended, not "not active yet"
    r = client.post("/login", data={"username": "bob", "password": "bobpassword12", "mac": MAC})
    assert r.status_code == 403 and "suspended" in r.text
    # admins cannot be suspended
    r = client.post("/admin/users/root1/suspend", data={"csrf": csrf}, follow_redirects=False)
    assert r.status_code == 403
    client.post("/admin/users/bob/unsuspend", data={"csrf": csrf})
    assert sorted(st["groups"]["bob"]) == ["media_internet", "media_members"]
    r = client.post("/login", data={"username": "bob", "password": "bobpassword12", "mac": MAC})
    assert r.status_code == 200
    page = client.get("/admin/audit?who=bob")
    assert "suspend" in page.text and "unsuspend" in page.text
    assert "root1" not in client.get("/admin/audit?action=login").text.split("<table>")[1]


def test_admin_pages_only_through_caddy(client, monkeypatch):
    """With ADMIN_VIA_PROXY on, plain HTTP straight to the portal never reaches the admin pages."""
    monkeypatch.setattr(config.S, "admin_via_proxy", True)
    client.test_ip = "10.20.1.2"  # an allowed admin device...
    assert client.get("/admin/login").status_code == 403  # ...but not coming through Caddy
    monkeypatch.setattr(config.S, "trusted_proxies", ["testclient"])  # TestClient's peer name
    assert client.get("/admin/login").status_code == 403  # through a proxy, but plain HTTP
    assert client.get("/admin/login", headers={"x-forwarded-proto": "https"}).status_code == 200


def test_session_cookie_is_https_only():
    assert config.S.__class__().cookie_secure is True
    assert config.S.__class__().admin_via_proxy is True


def test_lockout_is_per_device(client, monkeypatch):
    """Wrong guesses from one device do not lock the account out on another device."""
    st = fake_dir(monkeypatch, {"a": "passwordaaa"})
    st["groups"]["a"] = ["media_members"]
    client.test_ip = "10.20.1.66"
    for _ in range(5):
        client.post("/login", data={"username": "a", "password": "nope", "mac": MAC})
    assert client.post("/login", data={"username": "a", "password": "passwordaaa",
                                       "mac": MAC}).status_code == 429
    client.test_ip = "10.20.1.50"
    assert client.post("/login", data={"username": "a", "password": "passwordaaa",
                                       "mac": "AA:BB:CC:DD:EE:02"}).status_code == 200


def test_wifi_guesses_do_not_lock_admin_login(client, monkeypatch):
    st = fake_dir(monkeypatch, {"root1": "adminpassword1"})
    st["groups"]["root1"] = ["media_admin"]
    for _ in range(6):
        client.post("/login", data={"username": "root1", "password": "nope", "mac": MAC})
    client.test_ip = "10.20.1.2"
    r = client.post("/admin/login", data={"username": "root1", "password": "adminpassword1"},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/admin/signups"


def test_access_changes_disconnect_live_sessions(client, monkeypatch):
    st = fake_dir(monkeypatch, {"root1": "adminpassword1", "bob": "bobpassword12"})
    st["groups"].update({"root1": ["media_admin"], "bob": ["media_members", "media_internet"]})
    kicked = []
    monkeypatch.setattr(routeros, "kick", lambda u, m="": kicked.append(u) or 2)
    client.test_ip = "10.20.1.2"
    client.post("/admin/login", data={"username": "root1", "password": "adminpassword1"})
    csrf = re.search(r'name="csrf" value="([^"]+)"', client.get("/admin/users").text).group(1)
    r = client.post("/admin/users/bob/internet", data={"csrf": csrf, "on": "0"}, follow_redirects=False)
    assert kicked == ["bob"] and "Disconnected 2" in client.get(r.headers["location"]).text
    r = client.post("/admin/users/bob/delete", data={"csrf": csrf}, follow_redirects=False)
    assert kicked == ["bob", "bob"] and "Disconnected 2" in client.get(r.headers["location"]).text


def test_access_change_without_router_says_so(client, monkeypatch):
    st = fake_dir(monkeypatch, {"root1": "adminpassword1", "bob": "bobpassword12"})
    st["groups"].update({"root1": ["media_admin"], "bob": ["media_members"]})
    client.test_ip = "10.20.1.2"
    client.post("/admin/login", data={"username": "root1", "password": "adminpassword1"})
    csrf = re.search(r'name="csrf" value="([^"]+)"', client.get("/admin/users").text).group(1)
    r = client.post("/admin/users/bob/delete", data={"csrf": csrf}, follow_redirects=False)
    assert "bob" not in st["users"] and "next login" in client.get(r.headers["location"]).text


def test_suspend_router_failure_still_suspends(client, monkeypatch):
    st = fake_dir(monkeypatch, {"root1": "adminpassword1", "bob": "bobpassword12"})
    st["groups"].update({"root1": ["media_admin"], "bob": ["media_members"]})
    client.test_ip = "10.20.1.2"
    client.post("/admin/login", data={"username": "root1", "password": "adminpassword1"})
    csrf = re.search(r'name="csrf" value="([^"]+)"', client.get("/admin/users").text).group(1)
    r = client.post("/admin/users/bob/suspend", data={"csrf": csrf}, follow_redirects=False)
    assert "not cut" in client.get(r.headers["location"]).text and st["groups"]["bob"] == []


def test_kick_without_mac_removes_every_device(monkeypatch):
    calls = []

    class FakeClient:
        def __init__(self, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def get(self, path):
            return httpx.Response(200, json=[
                {".id": "*1", "user": "bob", "mac-address": "AA:BB:CC:DD:EE:01"},
                {".id": "*2", "user": "bob", "mac-address": "AA:BB:CC:DD:EE:02"},
                {".id": "*3", "user": "amy", "mac-address": "AA:BB:CC:DD:EE:03"}],
                request=httpx.Request("GET", "https://r" + path))
        def delete(self, path):
            calls.append(path)
            return httpx.Response(204, request=httpx.Request("DELETE", "https://r" + path))

    monkeypatch.setattr(config.S, "router_url", "https://10.20.0.1")
    monkeypatch.setattr(config.S, "router_pass", "x")
    monkeypatch.setattr(routeros.httpx, "Client", FakeClient)
    assert routeros.kick("bob") == 2 and calls == ["/rest/ip/hotspot/active/*1",
                                                       "/rest/ip/hotspot/active/*2"]
    calls.clear()
    assert routeros.kick("bob", "aabbccddee02") == 1 and calls == ["/rest/ip/hotspot/active/*2"]


def test_member_handoff_claims_one_use_ticket_and_shows_configured_services(client, monkeypatch):
    st = fake_dir(monkeypatch, {"member1": "member-password"})
    st["groups"]["member1"] = ["media_members"]
    monkeypatch.setattr(config.S, "jellyfin_url", "https://jellyfin.media.lan")
    monkeypatch.setattr(config.S, "immich_url", "")
    r = client.post("/login", data={"username": "member1", "password": "member-password", "mac": MAC})
    assert r.status_code == 200
    dst = re.search(r'name="dst" value="([^"]+)"', r.text).group(1)
    assert "/member/claim?ticket=" in dst
    ticket = dst.split("ticket=", 1)[1]
    page = client.get("/member/claim", params={"ticket": ticket})
    assert page.status_code == 200 and "Welcome, member1" in page.text
    assert "https://jellyfin.media.lan" in page.text
    assert "Immich" not in page.text
    replay = client.get("/member/claim", params={"ticket": ticket})
    assert replay.status_code == 401


def test_member_dashboard_rechecks_directory_and_can_disconnect_own_device(client, monkeypatch):
    st = fake_dir(monkeypatch, {"member1": "member-password"})
    st["groups"]["member1"] = ["media_members"]
    r = client.post("/login", data={"username": "member1", "password": "member-password", "mac": MAC})
    dst = re.search(r'name="dst" value="([^"]+)"', r.text).group(1)
    ticket = dst.split("ticket=", 1)[1]
    assert client.get("/member/claim", params={"ticket": ticket}).status_code == 200
    normalized = MAC.replace(":", "").lower()
    with db.conn() as c:
        c.execute("INSERT INTO sessions(acct_session_id,username,mac,ip,tier,start_at,updated_at) "
                  "VALUES('member-session','member1',?,'10.20.1.50','member',?,?)",
                  (normalized, db.now(), db.now()))
    kicked = []
    monkeypatch.setattr(routeros, "kick", lambda u, mac="": kicked.append((u, mac)) or 1)
    page = client.get("/member")
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    assert "this device" in page.text
    r = client.post("/member/sessions/disconnect",
                    data={"csrf": csrf, "mac": normalized}, follow_redirects=False)
    assert r.status_code == 200 and "Disconnect this device?" in r.text and kicked == []  # asks first
    r = client.post("/member/sessions/disconnect",
                    data={"csrf": csrf, "mac": normalized, "confirm": "1"}, follow_redirects=False)
    assert r.status_code == 303 and kicked == [("member1", normalized)]
    st["groups"]["member1"] = []
    assert client.get("/member").status_code == 403


def test_guest_handoff_does_not_create_member_ticket(client):
    r = client.post("/guest", data={"mac": MAC})
    assert r.status_code == 200 and "http://10.20.0.31/welcome" in r.text
    with db.conn() as c:
        assert c.execute("SELECT COUNT(*) FROM member_tickets").fetchone()[0] == 0


def test_member_ticket_claim_requires_https_proxy(client, monkeypatch):
    st = fake_dir(monkeypatch, {"member1": "member-password"})
    st["groups"]["member1"] = ["media_members"]
    r = client.post("/login", data={"username": "member1", "password": "member-password", "mac": MAC})
    dst = re.search(r'name="dst" value="([^"]+)"', r.text).group(1)
    ticket = dst.split("ticket=", 1)[1]
    monkeypatch.setattr(config.S, "admin_via_proxy", True)
    assert client.get("/member/claim", params={"ticket": ticket}).status_code == 403


def _member_login(client, st, user, password):
    r = client.post("/login", data={"username": user, "password": password, "mac": MAC})
    ticket = re.search(r'name="dst" value="[^"]*ticket=([^"]+)"', r.text).group(1)
    assert client.get("/member/claim", params={"ticket": ticket}, follow_redirects=False).status_code == 303


def test_member_usage_shows_download_and_upload_the_right_way_round(client, monkeypatch):
    st = fake_dir(monkeypatch, {"member1": "member-password"})
    st["groups"]["member1"] = ["media_members"]
    _member_login(client, st, "member1", "member-password")
    with db.conn() as c:  # a streaming phone: little sent (Input), a lot received (Output)
        c.execute("INSERT INTO sessions(acct_session_id,username,mac,ip,tier,start_at,updated_at,bytes_in,bytes_out) "
                  "VALUES('s-usage','member1','aabbccddee01','10.20.1.50','member',?,?,?,?)",
                  (db.now(), db.now(), 3 * 1024 ** 2, 2 * 1024 ** 3))
    page = client.get("/member").text
    down = re.search(r"↓ ([^/<]+?) / ↑ ([^<]+?)</span>", page)
    assert down and "GB" in down.group(1) and "MB" in down.group(2)


def test_admin_and_member_sessions_do_not_end_each_other(client, monkeypatch):
    st = fake_dir(monkeypatch, {"root1": "adminpassword1"})
    st["groups"]["root1"] = ["media_admin"]
    client.test_ip = "10.20.1.2"
    client.post("/admin/login", data={"username": "root1", "password": "adminpassword1"})
    assert client.get("/admin/users").status_code == 200
    # the admin joins the Wi-Fi and opens the member page in the same browser
    _member_login(client, st, "root1", "adminpassword1")
    assert client.get("/member").status_code == 200
    users = client.get("/admin/users")
    assert users.status_code == 200 and "Log out (root1)" in users.text  # admin session survived
    # signing out of the member page keeps the admin signed in
    mcsrf = re.search(r'action="/member/logout".*?name="csrf" value="([^"]+)"', client.get("/member").text, re.S).group(1)
    client.post("/member/logout", data={"csrf": mcsrf})
    assert client.get("/member", follow_redirects=False).status_code == 303
    assert client.get("/admin/users", follow_redirects=False).status_code == 200
    # and the other way round: admin log-in and log-out leave the member page alone
    _member_login(client, st, "root1", "adminpassword1")
    page = client.get("/admin/users")
    acsrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    client.post("/admin/logout", data={"csrf": acsrf})
    assert client.get("/admin/users", follow_redirects=False).status_code == 303
    assert client.get("/member").status_code == 200
    client.post("/admin/login", data={"username": "root1", "password": "adminpassword1"})
    assert client.get("/member").status_code == 200


# ---- bug 3: members already online can sign in to the member page

def test_member_login_form_and_sign_out(client, monkeypatch):
    st = fake_dir(monkeypatch, {"amy": "amy-password1", "dana": "dana-password1", "newbie": "newbie-pass1"})
    st["groups"].update({"amy": ["media_members"], "dana": [], "newbie": []})
    assert client.get("/member", follow_redirects=False).headers["location"] == "/member/login"
    assert "Member sign-in" in client.get("/member/login").text
    r = client.post("/member/login", data={"username": "amy", "password": "wrong"})
    assert r.status_code == 401 and "Wrong username or password" in r.text
    with db.conn() as c:
        c.execute("INSERT INTO suspensions(username,prev_groups,by_admin,reason,created_at) "
                  "VALUES('dana','media_members','root','x',?)", (db.now(),))
    assert "suspended" in client.post("/member/login", data={"username": "dana", "password": "dana-password1"}).text
    r = client.post("/member/login", data={"username": "newbie", "password": "newbie-pass1"})
    assert r.status_code == 403 and "does not have member access" in r.text
    r = client.post("/member/login", data={"username": " Amy ", "password": "amy-password1"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/member"
    page = client.get("/member")
    assert page.status_code == 200 and "Welcome, amy" in page.text
    assert client.get("/member/login", follow_redirects=False).headers["location"] == "/member"
    with db.conn() as c:
        assert c.execute("SELECT COUNT(*) FROM audit_log WHERE action='member-login' AND target='amy'").fetchone()[0] == 1
    csrf = re.search(r'action="/member/logout".*?name="csrf" value="([^"]+)"', page.text, re.S).group(1)
    r = client.post("/member/logout", data={"csrf": csrf}, follow_redirects=False)
    assert r.headers["location"] == "/member/login?out=1"
    assert "You are signed out" in client.get("/member/login?out=1").text


def test_member_login_locks_after_wrong_passwords(client, monkeypatch):
    st = fake_dir(monkeypatch, {"amy": "amy-password1"})
    st["groups"]["amy"] = ["media_members"]
    for _ in range(5):
        client.post("/member/login", data={"username": "amy", "password": "wrong"})
    r = client.post("/member/login", data={"username": "amy", "password": "amy-password1"})
    assert r.status_code == 429 and 'href="/member/login"' in r.text


def test_member_login_needs_https(client, monkeypatch):
    monkeypatch.setattr(config.S, "admin_via_proxy", True)
    assert client.get("/member/login").status_code == 403
    assert client.post("/member/login", data={"username": "a", "password": "b"}).status_code == 403


def test_expired_ticket_points_to_member_login(client):
    r = client.get("/member/claim", params={"ticket": "nope"})
    assert r.status_code == 401 and "member page" in r.text and 'href="/member/login"' in r.text


# ---- bug 4: the device in your hand is marked and needs confirming

def test_other_devices_disconnect_without_confirmation(client, monkeypatch):
    st = fake_dir(monkeypatch, {"amy": "amy-password1"})
    st["groups"]["amy"] = ["media_members"]
    client.post("/member/login", data={"username": "amy", "password": "amy-password1"})
    with db.conn() as c:
        c.execute("INSERT INTO sessions(acct_session_id,username,mac,ip,tier,start_at,updated_at) "
                  "VALUES('tv','amy','aabbcc000001','10.20.1.99','member',?,?)", (db.now(), db.now()))
    kicked = []
    monkeypatch.setattr(routeros, "kick", lambda u, mac="": kicked.append(mac) or 1)
    page = client.get("/member")
    assert "this device" not in page.text  # the TV is not the phone making the request
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    r = client.post("/member/sessions/disconnect", data={"csrf": csrf, "mac": "aabbcc000001"}, follow_redirects=False)
    assert r.status_code == 303 and kicked == ["aabbcc000001"]


# ---- admin pages re-check LLDAP on every request

def test_admin_access_withdrawn_takes_effect_at_once(client, monkeypatch):
    st = fake_dir(monkeypatch, {"root1": "adminpassword1"})
    st["groups"]["root1"] = ["media_admin"]
    client.test_ip = "10.20.1.2"
    client.post("/admin/login", data={"username": "root1", "password": "adminpassword1"})
    assert client.get("/admin/users").status_code == 200
    st["groups"]["root1"] = ["media_members"]  # removed from media_admin in LLDAP
    r = client.get("/admin/users")
    assert r.status_code == 403 and "Admin access withdrawn" in r.text
    st["groups"]["root1"] = ["media_admin"]  # the session itself was ended, not just refused once
    assert client.get("/admin/users", follow_redirects=False).headers["location"] == "/admin/login"
    with db.conn() as c:
        assert c.execute("SELECT COUNT(*) FROM audit_log WHERE action='admin-access-withdrawn'").fetchone()[0] == 1


def test_admin_pages_fail_closed_when_lldap_is_down(client, monkeypatch):
    st = fake_dir(monkeypatch, {"root1": "adminpassword1"})
    st["groups"]["root1"] = ["media_admin"]
    client.test_ip = "10.20.1.2"
    client.post("/admin/login", data={"username": "root1", "password": "adminpassword1"})

    def down(u):
        raise directory.DirectoryError("down")
    monkeypatch.setattr(directory, "groups_of", down)
    r = client.get("/admin/users")
    assert r.status_code == 503 and "LLDAP did not answer" in r.text


def test_admin_logout_returns_to_admin_login(client, monkeypatch):
    st = fake_dir(monkeypatch, {"root1": "adminpassword1"})
    st["groups"]["root1"] = ["media_admin"]
    client.test_ip = "10.20.1.2"
    client.post("/admin/login", data={"username": "root1", "password": "adminpassword1"})
    page = client.get("/admin/signups")
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    r = client.post("/admin/logout", data={"csrf": csrf}, follow_redirects=False)
    assert r.headers["location"] == "/admin/login"


# ---- messages cannot be injected through the URL

def test_url_text_is_never_shown_as_a_portal_message(client, monkeypatch):
    st = fake_dir(monkeypatch, {"root1": "adminpassword1"})
    st["groups"]["root1"] = ["media_admin"]
    client.test_ip = "10.20.1.2"
    client.post("/admin/login", data={"username": "root1", "password": "adminpassword1"})
    _member_login(client, st, "root1", "adminpassword1")
    bait = "Your account will be deleted - call 0771 000 000"
    for page in ("/member", "/admin/users", "/admin/signups", "/admin/sessions"):
        assert "0771 000 000" not in client.get(page, params={"msg": bait}).text, page


def test_action_messages_show_once(client, monkeypatch):
    st = fake_dir(monkeypatch, {"amy": "amy-password1"})
    st["groups"]["amy"] = ["media_members"]
    client.post("/member/login", data={"username": "amy", "password": "amy-password1"})
    with db.conn() as c:
        c.execute("INSERT INTO sessions(acct_session_id,username,mac,ip,tier,start_at,updated_at) "
                  "VALUES('tv','amy','aabbcc000001','10.20.1.99','member',?,?)", (db.now(), db.now()))
    monkeypatch.setattr(routeros, "kick", lambda u, mac="": 1)
    csrf = re.search(r'name="csrf" value="([^"]+)"', client.get("/member").text).group(1)
    r = client.post("/member/sessions/disconnect", data={"csrf": csrf, "mac": "aabbcc000001"}, follow_redirects=False)
    assert r.headers["location"] == "/member"  # nothing in the URL
    assert "Disconnected 1 device session(s)." in client.get("/member").text
    assert "Disconnected 1" not in client.get("/member").text  # gone after it has been shown


# ---- service catalogue

def test_catalogue_cards_in_order_with_descriptions(client, monkeypatch):
    st = fake_dir(monkeypatch, {"amy": "amy-password1"})
    st["groups"]["amy"] = ["media_members"]
    for k, v in {"jellyfin_url": "https://jellyfin.media.lan", "navidrome_url": "https://music.media.lan",
                 "audiobookshelf_url": "https://books.media.lan", "kavita_url": "",
                 "immich_url": "https://photos.media.lan", "nextcloud_url": ""}.items():
        monkeypatch.setattr(config.S, k, v)
    client.post("/member/login", data={"username": "amy", "password": "amy-password1"})
    page = client.get("/member").text
    names = re.findall(r'class="service" href="[^"]+"[^>]*><b>([^<]+)</b><span class="mut">([^<]+)</span>', page)
    assert names == [("Jellyfin", "Films and TV"), ("Navidrome", "Music"),
                     ("Audiobookshelf", "Audiobooks and podcasts"), ("Immich", "Photo backup")]
    assert "Kavita" not in page and "Nextcloud" not in page  # blank URLs stay hidden


def test_guest_jellyfin_link_only_for_guests(client, monkeypatch):
    monkeypatch.setattr(config.S, "guest_jellyfin_url", "https://jellyfin.media.lan")
    with db.conn() as c:
        c.execute("INSERT INTO sessions(acct_session_id,username,mac,ip,tier,start_at,updated_at) "
                  "VALUES('g','guest-1','aabbcc000002',?,'guest',?,?)", (client.test_ip, db.now(), db.now()))
    page = client.get("/welcome").text
    assert "Open Jellyfin" in page and 'href="https://jellyfin.media.lan"' in page
    with db.conn() as c:
        c.execute("UPDATE sessions SET tier='member', username='amy'")
    assert "Open Jellyfin" not in client.get("/welcome").text  # members use their dashboard
    monkeypatch.setattr(config.S, "guest_jellyfin_url", "")
    with db.conn() as c:
        c.execute("UPDATE sessions SET tier='guest'")
    assert "Open Jellyfin" not in client.get("/welcome").text


def test_guest_welcome_shows_the_guest_sign_in_only_when_set(client, monkeypatch):
    monkeypatch.setattr(config.S, "guest_jellyfin_url", "https://watch.webmart.one")
    monkeypatch.setattr(config.S, "guest_jellyfin_user", "guest")
    with db.conn() as c:
        c.execute("INSERT INTO sessions(acct_session_id,username,mac,ip,tier,start_at,updated_at) "
                  "VALUES('g','guest-1','aabbcc000002',?,'guest',?,?)", (client.test_ip, db.now(), db.now()))
    monkeypatch.setattr(config.S, "guest_jellyfin_password", "")
    assert "password" not in client.get("/welcome").text.split("Open Jellyfin")[0].split("Watch something")[1]
    monkeypatch.setattr(config.S, "guest_jellyfin_password", "lets-watch")
    page = client.get("/welcome").text
    assert "<b>guest</b>" in page and "<b>lets-watch</b>" in page


def test_app_domain_fills_blank_links_and_hand_set_ones_win(monkeypatch):
    for k in ("JELLYFIN_URL", "NAVIDROME_URL", "AUDIOBOOKSHELF_URL", "KAVITA_URL", "IMMICH_URL",
              "GUEST_JELLYFIN_URL", "NEXTCLOUD_URL", "NAVIDROME_API_URL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("APP_DOMAIN", "webmart.one")
    monkeypatch.setenv("KAVITA_URL", "https://kavita.example.com/")
    s = config.load()
    assert (s.jellyfin_url, s.navidrome_url, s.audiobookshelf_url, s.immich_url) == (
        "https://watch.webmart.one", "https://music.webmart.one", "https://audiobooks.webmart.one",
        "https://photos.webmart.one")
    assert s.kavita_url == "https://kavita.example.com" and s.guest_jellyfin_url == "https://watch.webmart.one"
    assert s.nextcloud_url == "" and s.navidrome_api_url == ""  # no admin login configured: no account sync
    monkeypatch.setenv("APP_DOMAIN", "webmart")
    with pytest.raises(ValueError):
        config.load()
    monkeypatch.delenv("APP_DOMAIN")
    assert config.load().jellyfin_url == ""


def test_navidrome_calls_trust_the_media_ca(tmp_path, monkeypatch):
    import ssl
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    import datetime as dt
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Media LAN test CA")])
    now = dt.datetime.now(dt.timezone.utc)
    ca = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
          .serial_number(1).not_valid_before(now).not_valid_after(now + dt.timedelta(days=1))
          .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True).sign(key, hashes.SHA256()))
    path = tmp_path / "ca.crt"
    path.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    monkeypatch.setattr(config.S, "ca_file", str(path))
    subjects = [c["subject"] for c in directory._tls().get_ca_certs()]
    assert ((("commonName", "Media LAN test CA"),),) in subjects
    monkeypatch.setattr(config.S, "ca_file", str(tmp_path / "missing.crt"))
    assert isinstance(directory._tls(), ssl.SSLContext)  # no media CA yet: system CAs only



def test_admin_logout_requires_post_and_csrf(client, monkeypatch):
    st = fake_dir(monkeypatch, {"root1": "adminpassword1"})
    st["groups"]["root1"] = ["media_admin"]
    client.test_ip = "10.20.1.2"
    client.post("/admin/login", data={"username": "root1", "password": "adminpassword1"})
    page = client.get("/admin/signups")
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    assert client.get("/admin/logout").status_code == 405
    assert client.post("/admin/logout").status_code == 403
    assert client.post("/admin/logout", data={"csrf": csrf}, follow_redirects=False).status_code == 303



def test_navidrome_password_vault_rotates_and_restores(monkeypatch, client):
    from app import services
    config.S.navidrome_api_url = "http://navidrome.test"
    changed = []
    monkeypatch.setattr(directory, "navidrome_update_password", lambda u, p: changed.append((u, p)))
    with db.conn() as c:
        c.execute("INSERT INTO navidrome_credentials(username,password_enc,suspended,updated_at) "
                  "VALUES(?,?,0,?)", ("vault-user", main.sec.encrypt("original-password"), db.now()))
    services.suspend_navidrome("vault-user")
    assert len(changed) == 1 and changed[0][0] == "vault-user"
    assert changed[0][1] != "original-password"
    with db.conn() as c:
        row = c.execute("SELECT password_enc,suspended FROM navidrome_credentials WHERE username=?",
                        ("vault-user",)).fetchone()
    assert row["suspended"] == 1
    assert main.sec.decrypt(row["password_enc"]) == "original-password"
    services.restore_navidrome("vault-user")
    assert changed[-1] == ("vault-user", "original-password")
    with db.conn() as c:
        row = c.execute("SELECT suspended FROM navidrome_credentials WHERE username=?",
                        ("vault-user",)).fetchone()
    assert row["suspended"] == 0
    config.S.navidrome_api_url = ""


def test_member_approved_before_credentials_were_tracked(monkeypatch, client):
    """No saved row: reset updates the existing account; suspend locks it; unsuspend asks for a reset."""
    from app import services
    config.S.navidrome_api_url = "http://navidrome.test"
    changed, exists = [], {"old-member": True, "no-account": False}
    monkeypatch.setattr(directory, "navidrome_update_password", lambda u, p: changed.append((u, p)))
    monkeypatch.setattr(directory, "navidrome_exists", lambda u: exists[u])

    services.suspend_navidrome("no-account")           # nothing to lock, must not fail
    services.update_navidrome_password("no-account", "x" * 12)
    assert changed == []

    services.suspend_navidrome("old-member")
    assert len(changed) == 1 and changed[0][1] != ""
    with db.conn() as c:
        row = c.execute("SELECT password_enc,suspended FROM navidrome_credentials WHERE username=?",
                        ("old-member",)).fetchone()
    assert row["suspended"] == 1 and main.sec.decrypt(row["password_enc"]) == ""
    note = services.restore_navidrome("old-member")
    assert "reset their password" in note and len(changed) == 1  # the locked password stays until reset
    services.update_navidrome_password("old-member", "brand-new-pass")
    assert changed[-1] == ("old-member", "brand-new-pass")
    with db.conn() as c:
        row = c.execute("SELECT suspended FROM navidrome_credentials WHERE username=?", ("old-member",)).fetchone()
    assert row["suspended"] == 0
    config.S.navidrome_api_url = ""


def test_router_disconnect_accepts_the_routers_self_signed_certificate(monkeypatch):
    seen = {}

    class FakeClient:
        def __init__(self, **kw):
            seen.update(kw)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, path):
            class R:
                def raise_for_status(self): pass
                def json(self): return []
            return R()

    monkeypatch.setattr(config.S, "router_url", "https://10.20.0.1", raising=False)
    monkeypatch.setattr(config.S, "router_pass", "x", raising=False)
    monkeypatch.setattr(routeros.httpx, "Client", FakeClient)
    assert routeros.kick("bob") == 0 and seen["verify"] is False


def _admin(client, st):
    st["users"]["root1"] = "adminpassword1"
    st["groups"]["root1"] = ["media_admin"]
    client.test_ip = "10.20.1.2"
    client.post("/admin/login", data={"username": "root1", "password": "adminpassword1"})
    return re.search(r'name="csrf" value="([^"]+)"', client.get("/admin/users").text).group(1)


def test_suspended_user_cannot_get_back_in_through_internet_group(client, monkeypatch):
    st = fake_dir(monkeypatch, {"gus": "guspassword12"})
    st["groups"]["gus"] = ["media_members", "media_internet"]
    csrf = _admin(client, st)
    monkeypatch.setattr(routeros, "kick", lambda u, m="": 0)
    r = client.post("/admin/users/gus/suspend", data={"csrf": csrf})
    # the button is hidden and the route refuses
    assert "/admin/users/gus/internet" not in client.get("/admin/users").text
    r = client.post("/admin/users/gus/internet", data={"csrf": csrf, "on": "1"})  # follows the redirect
    assert st["groups"]["gus"] == [] and "Restore access first" in r.text
    # even if the group is added behind the portal's back, sign-in stays refused
    st["groups"]["gus"] = ["media_internet"]
    client.test_ip = "10.20.1.50"
    r = client.post("/login", data={"username": "gus", "password": "guspassword12", "mac": MAC})
    assert r.status_code == 403 and "suspended" in r.text
    r = client.post("/member/login", data={"username": "gus", "password": "guspassword12"})
    assert r.status_code in (401, 403) and "ember/dashboard" not in r.text
    client.test_ip = "10.20.1.2"
    client.post("/admin/users/gus/unsuspend", data={"csrf": csrf})


def test_service_accounts_cannot_be_changed_from_the_users_page(client, monkeypatch):
    st = fake_dir(monkeypatch, {"authelia": "x" * 14, "jellyfin": "y" * 14, "bob": "bobpassword12"})
    st["groups"]["authelia"] = ["lldap_strict_readonly"]
    st["groups"]["jellyfin"] = ["lldap_password_manager"]
    st["groups"]["bob"] = ["media_members"]
    csrf = _admin(client, st)
    monkeypatch.setattr(routeros, "kick", lambda u, m="": 0)
    for name in ("authelia", "jellyfin"):
        for act, data in (("delete", {}), ("suspend", {}), ("internet", {"on": "1"}),
                          ("password", {"new_password": "brand-new-password"})):
            r = client.post(f"/admin/users/{name}/{act}", data={"csrf": csrf, **data})
            assert r.status_code == 403, (name, act)
        assert name in st["users"] and st["users"][name] in ("x" * 14, "y" * 14)
    assert "media_internet" not in st["groups"]["authelia"]
    assert client.post("/admin/users/admin/delete", data={"csrf": csrf}).status_code == 403
    assert "Service account" in client.get("/admin/users").text
    # normal users still work
    client.post("/admin/users/bob/delete", data={"csrf": csrf})
    assert "bob" not in st["users"]


def _old_signup(sid, name, stage):
    with db.conn() as c:
        c.execute("INSERT INTO signups(id,username,email,phone,password_enc,stage,created_at) "
                  "VALUES(?,?,'a@b.cc','1234567',x'00',?,?)", (sid, name, stage, db.now() - 40 * 86400))


def _status(sid):
    with db.conn() as c:
        return c.execute("SELECT status,password_enc FROM signups WHERE id=?", (sid,)).fetchone()


def test_expired_signup_removes_the_half_made_account(client, monkeypatch):
    from app import services
    st = fake_dir(monkeypatch, {"half": "pw-pw-pw-pw", "navi": "pw-pw-pw-pw"})
    deleted = []
    monkeypatch.setattr(directory, "navidrome_delete", lambda u: deleted.append(u))
    _old_signup("s0", "never-made", 0)
    _old_signup("s3", "half", 3)
    _old_signup("s4", "navi", 4)
    services.purge()
    assert all(_status(s)["status"] == "rejected" and _status(s)["password_enc"] is None
               for s in ("s0", "s3", "s4"))
    assert "half" not in st["users"] and "navi" not in st["users"]
    assert deleted == ["navi"]


def test_expired_signup_stays_pending_when_cleanup_fails_then_retries(client, monkeypatch):
    from app import services
    st = fake_dir(monkeypatch, {"half": "pw-pw-pw-pw"})
    real = directory.delete_user

    def broken(u):
        raise directory.DirectoryError("LLDAP down")
    monkeypatch.setattr(directory, "delete_user", broken)
    _old_signup("s3", "half", 3)
    services.purge()
    assert _status("s3")["status"] == "pending" and "half" in st["users"]
    monkeypatch.setattr(directory, "delete_user", real)
    services.purge()
    assert _status("s3")["status"] == "rejected" and "half" not in st["users"]


def test_password_reset_reports_a_navidrome_failure_and_audits_it(client, monkeypatch):
    from app import services
    st = fake_dir(monkeypatch, {"bob": "bobpassword12"})
    st["groups"]["bob"] = ["media_members"]
    csrf = _admin(client, st)

    def fail(u, p):
        raise directory.DirectoryError("Navidrome unreachable")
    monkeypatch.setattr(services, "update_navidrome_password", fail)
    page = client.post("/admin/users/bob/password",
                       data={"csrf": csrf, "new_password": "brand-new-password"}).text
    assert st["users"]["bob"] == "brand-new-password"
    assert "sign-in password was changed" in page and "Navidrome unreachable" in page
    assert "Navidrome not updated" in client.get("/admin/audit?who=bob").text
    # the normal path is unchanged
    monkeypatch.setattr(services, "update_navidrome_password", lambda u, p: None)
    r = client.post("/admin/users/bob/password", data={"csrf": csrf, "new_password": "another-new-password"})
    assert "Done." in r.text


# ---- signing suspended people out of the apps

class FakeApps:
    """Jellyfin, Kavita and Audiobookshelf as far as the portal talks to them."""

    def __init__(self):
        self.log = []
        self.down = set()
        self.kavita = {"id": 7, "username": "gus", "roles": ["Pleb", "Login", "Download"],
                       "libraries": [{"id": 1}, {"id": 2}], "email": "g@x.io", "identityProvider": 1,
                       "ageRestriction": {"ageRating": -1, "includeUnknowns": True}}
        self.abs = {"id": "u1", "username": "gus", "type": "user", "isActive": True}
        self.devices = ["tv", "phone"]

    def handler(self, request):
        import json as _json
        host, path, m = request.url.host, request.url.path, request.method
        body = _json.loads(request.content) if request.content else None
        if host in self.down:
            return httpx.Response(503)
        self.log.append((host, m, path))
        if host == "jf":
            if path == "/Users/AuthenticateByName":
                return httpx.Response(200, json={"AccessToken": "jt"})
            if path == "/Users":
                return httpx.Response(200, json=[{"Name": "Gus", "Id": "ju1"}, {"Name": "other", "Id": "ju2"}])
            if path == "/Devices" and m == "GET":
                assert request.url.params["userId"] == "ju1"
                return httpx.Response(200, json={"Items": [{"Id": d} for d in self.devices]})
            if path == "/Devices" and m == "DELETE":
                self.deleted = request.url.params.get_list("id")
                self.devices = []
                return httpx.Response(204)
            return httpx.Response(204)
        if host == "kv":
            if path == "/api/Account/login":
                return httpx.Response(200, json={"token": "kt"})
            if path == "/api/Users":
                return httpx.Response(200, json=[self.kavita, {"id": 1, "username": "admin", "roles": ["Admin"]}])
            if path == "/api/Account/update":
                assert body["userId"] == 7 and body["libraries"] == [1, 2] and body["identityProvider"] == 1
                self.kavita["roles"] = body["roles"]
                return httpx.Response(200)
        if host == "ab":
            if path == "/login":
                return httpx.Response(200, json={"user": {"accessToken": "at"}})
            if path == "/api/users":
                return httpx.Response(200, json={"users": [self.abs]})
            if path == "/api/users/u1":
                self.abs["isActive"] = body["isActive"]
                return httpx.Response(200, json={})
        return httpx.Response(404)


def _fake_apps(monkeypatch):
    from app import appsessions
    fa = FakeApps()
    monkeypatch.setattr(appsessions, "_client",
                        lambda base: httpx.Client(base_url=base, transport=httpx.MockTransport(fa.handler)))
    for k, v in (("jellyfin_api_url", "http://jf"), ("kavita_api_url", "http://kv"),
                 ("audiobookshelf_api_url", "http://ab"), ("apps_admin", "admin"), ("apps_pass", "pw")):
        monkeypatch.setattr(config.S, k, v)
    return fa


def test_suspend_signs_the_person_out_of_the_apps_and_restore_lets_them_back(client, monkeypatch):
    fa = _fake_apps(monkeypatch)
    st = fake_dir(monkeypatch, {"gus": "guspassword12"})
    st["groups"]["gus"] = ["media_members"]
    csrf = _admin(client, st)
    monkeypatch.setattr(routeros, "kick", lambda u, m="": 0)
    page = client.post("/admin/users/gus/suspend", data={"csrf": csrf}).text
    assert "Signed out of Jellyfin, Kavita, Audiobookshelf" in page and "NOT signed out" not in page
    assert fa.deleted == ["tv", "phone"] and fa.devices == []
    assert "Login" not in fa.kavita["roles"] and fa.kavita["roles"] == ["Pleb", "Download"]
    assert fa.abs["isActive"] is False
    assert "app-signout" in client.get("/admin/audit?who=gus").text
    page = client.post("/admin/users/gus/unsuspend", data={"csrf": csrf}).text
    assert "Access restored" in page
    assert "Login" in fa.kavita["roles"] and fa.abs["isActive"] is True
    with db.conn() as c:
        assert c.execute("SELECT 1 FROM suspensions WHERE username='gus'").fetchone() is None


def test_one_app_being_down_does_not_stop_the_suspension_and_can_be_retried(client, monkeypatch):
    fa = _fake_apps(monkeypatch)
    fa.down.add("kv")
    st = fake_dir(monkeypatch, {"gus": "guspassword12"})
    st["groups"]["gus"] = ["media_members"]
    csrf = _admin(client, st)
    monkeypatch.setattr(routeros, "kick", lambda u, m="": 0)
    page = client.post("/admin/users/gus/suspend", data={"csrf": csrf}).text
    assert "Signed out of Jellyfin, Audiobookshelf" in page and "NOT signed out of Kavita" in page
    assert st["groups"]["gus"] == [] and "Login" in fa.kavita["roles"]
    fa.down.clear()
    page = client.post("/admin/users/gus/suspend", data={"csrf": csrf}).text  # again
    assert "Signed out of Jellyfin, Kavita, Audiobookshelf" in page and "Login" not in fa.kavita["roles"]
    # restore fails for one app: the person stays suspended and the button can be pressed again
    fa.down.add("ab")
    page = client.post("/admin/users/gus/unsuspend", data={"csrf": csrf}).text
    assert "Press Restore access again" in page and "Audiobookshelf" in page
    assert st["groups"]["gus"] == []  # nothing was restored while an app could not be re-enabled
    with db.conn() as c:
        assert c.execute("SELECT 1 FROM suspensions WHERE username='gus'").fetchone() is not None
    client.test_ip = "10.20.1.50"
    r = client.post("/login", data={"username": "gus", "password": "guspassword12", "mac": MAC})
    assert r.status_code == 403 and "suspended" in r.text
    client.test_ip = "10.20.1.2"
    fa.down.clear()
    assert "Access restored" in client.post("/admin/users/gus/unsuspend", data={"csrf": csrf}).text
    assert fa.abs["isActive"] is True and "Login" in fa.kavita["roles"]


def test_apps_without_an_address_or_admin_password_are_skipped(monkeypatch):
    from app import appsessions
    for k in ("jellyfin_api_url", "kavita_api_url", "audiobookshelf_api_url", "jellyfin_url", "kavita_url",
              "audiobookshelf_url", "apps_admin", "apps_pass", "navidrome_admin", "navidrome_pass"):
        monkeypatch.setattr(config.S, k, "")
    assert appsessions.configured() == [] and appsessions.end_sessions("gus") == ([], [])
    monkeypatch.setattr(config.S, "kavita_url", "https://books.example")
    assert appsessions.configured() == []          # no password yet
    monkeypatch.setattr(config.S, "navidrome_admin", "admin")
    monkeypatch.setattr(config.S, "navidrome_pass", "x")
    assert appsessions.configured() == ["Kavita"]  # falls back to the Navidrome admin account


def test_app_admins_and_missing_accounts_are_left_alone(monkeypatch):
    from app import appsessions
    fa = _fake_apps(monkeypatch)
    assert appsessions.end_sessions("nobody") == (["Jellyfin", "Kavita", "Audiobookshelf"], [])
    assert fa.kavita["roles"] == ["Pleb", "Login", "Download"] and fa.abs["isActive"] is True
    done, problems = appsessions.end_sessions("admin")
    assert any("Kavita" in p and "admin" in p for p in problems)


def test_approval_gives_access_only_when_every_step_is_done(client, monkeypatch):
    from app import services
    st = fake_dir(monkeypatch)
    nd = {"fail": True}

    def navidrome(u, p, e):
        if nd["fail"]:
            raise directory.DirectoryError("Navidrome unreachable")
    monkeypatch.setattr(directory, "navidrome_create", navidrome)
    form = {"username": "ola", "email": "ola@x.io", "phone": "0771234567",
            "password": "ola-password-1", "password2": "ola-password-1"}
    sid = client.post("/signup", data=form, follow_redirects=False).headers["location"].rsplit("/", 1)[1]
    assert "Navidrome unreachable" in services.approve(sid, "root1", True)
    assert st["groups"].get("ola") is None  # no group, so no access anywhere yet
    r = client.post("/login", data={"username": "ola", "password": "ola-password-1", "mac": MAC})
    assert r.status_code == 403 and "waiting for an administrator" in r.text
    r = client.post("/member/login", data={"username": "ola", "password": "ola-password-1"})
    assert r.status_code == 403 and "waiting for an administrator" in r.text
    nd["fail"] = False
    assert services.approve(sid, "root1", True) is None
    assert st["groups"]["ola"] == ["media_members", "media_internet"] and st["calls"] == ["create", "pw"]
    r = client.post("/login", data={"username": "ola", "password": "ola-password-1", "mac": MAC})
    assert r.status_code == 200


def test_approval_of_a_row_from_the_old_order_still_finishes(client, monkeypatch):
    from app import services
    st = fake_dir(monkeypatch, {"vic": "vic-password-1"})
    st["groups"]["vic"] = ["media_members"]  # old stage 3: groups added, Navidrome not yet
    made = []
    monkeypatch.setattr(directory, "navidrome_create", lambda u, p, e: made.append(u))
    with db.conn() as c:
        c.execute("INSERT INTO signups(id,username,email,phone,password_enc,stage,created_at) VALUES(?,?,?,?,?,?,?)",
                  ("old1", "vic", "vic@x.io", "0771234567", main.sec.encrypt("vic-password-1"), 3, db.now()))
    assert services.approve("old1", "root1", False) is None
    assert made == ["vic"] and st["groups"]["vic"] == ["media_members"]  # no duplicate group


def test_approval_refuses_a_reserved_email_and_the_page_flags_app_admin_emails(client, monkeypatch):
    from app import services
    st = fake_dir(monkeypatch)
    monkeypatch.setattr(config.S, "protected_emails", ["boss@gmail.com"])
    with db.conn() as c:
        for sid, name, mail in (("r1", "eve", "admin@immich.invalid"), ("r2", "mal", "Boss@Gmail.com"),
                                ("r3", "fine", "fine@x.io")):
            c.execute("INSERT INTO signups(id,username,email,phone,password_enc,created_at) VALUES(?,?,?,?,?,?)",
                      (sid, name, mail, "0771234567", main.sec.encrypt("long-password-1"), db.now()))
    assert "reserved" in services.approve("r1", "root1", False) and "eve" not in st["users"]
    _admin(client, st)
    page = client.get("/admin/signups").text
    assert page.count("Do not approve unless you know this person") == 1  # only mal (r1 has no flag, r3 is fine)
    assert "mal" in page.split("Do not approve")[0].split("<div class=\"card\">")[-1]


# ---- pre-deployment hardening

def test_ldap_failures_are_directory_errors_not_wrong_passwords(client, monkeypatch):
    from ldap3.core.exceptions import LDAPSocketSendError

    class Boom:
        def __init__(self, *a, **k):
            pass

        def bind(self):
            raise LDAPSocketSendError("reset")

        def unbind(self):
            pass
    monkeypatch.setattr(directory, "Connection", Boom)
    with pytest.raises(directory.DirectoryError):
        directory.authenticate("bob", "whatever-password")
    with pytest.raises(directory.DirectoryError):
        directory.groups_of("bob")
    r = client.post("/login", data={"username": "bob", "password": "whatever-password", "mac": MAC})
    assert r.status_code == 503
    with db.conn() as c:
        assert c.execute("SELECT COUNT(*) FROM audit_log WHERE action='login-failed'").fetchone()[0] == 0


def test_unauthenticated_input_cannot_bloat_the_audit_log(client, monkeypatch):
    fake_dir(monkeypatch)
    client.post("/login", data={"username": "x" * 5000, "password": "p", "mac": MAC})
    with db.conn() as c:
        longest = c.execute("SELECT MAX(LENGTH(target)) FROM audit_log").fetchone()[0]
    assert longest <= 64


def test_a_reused_accounting_id_after_a_router_reboot_is_a_new_session(client, monkeypatch):
    monkeypatch.setattr(db, "now", lambda: CLOCK2["t"])
    CLOCK2["t"] = 1_900_000_000

    def acct(status, ip="10.20.1.50"):
        body = {"Acct-Status-Type": {"value": [status]}, "Acct-Session-Id": {"value": ["81a00001"]},
                "User-Name": {"value": ["sam"]}, "Calling-Station-Id": {"value": [MAC.replace(":", "-")]}}
        if ip:
            body["Framed-IP-Address"] = {"value": [ip]}
        client.test_ip = "10.20.0.21"
        r = client.post("/internal/radius/accounting", json=body, headers=BASIC)
        assert r.status_code == 200
    acct("Start")
    CLOCK2["t"] += 60
    acct("Stop")
    CLOCK2["t"] += 3600
    acct("Start", "10.20.1.77")  # after the reboot the router counts from the same number again
    CLOCK2["t"] += 300
    acct("Interim-Update", ip="")  # an interim without an address keeps the known one
    with db.conn() as c:
        row = c.execute("SELECT ip, stop_at FROM sessions WHERE acct_session_id='81a00001'").fetchone()
    assert row["stop_at"] is None and row["ip"] == "10.20.1.77"


CLOCK2 = {"t": 0}


def test_router_answers_that_are_not_a_list_are_router_errors(monkeypatch):
    monkeypatch.setattr(config.S, "router_url", "http://r")
    monkeypatch.setattr(config.S, "router_pass", "x")
    real = httpx.Client
    monkeypatch.setattr(routeros.httpx, "Client", lambda **k: real(
        base_url=k["base_url"], transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"error": 1}))))
    with pytest.raises(routeros.RouterError):
        routeros.kick("sam")


def test_deleting_a_user_also_signs_them_out_of_the_apps(client, monkeypatch):
    fa = _fake_apps(monkeypatch)
    st = fake_dir(monkeypatch, {"gus": "guspassword12"})
    st["groups"]["gus"] = ["media_members"]
    csrf = _admin(client, st)
    monkeypatch.setattr(routeros, "kick", lambda u, m="": 0)
    page = client.post("/admin/users/gus/delete", data={"csrf": csrf}).text
    assert "gus" not in st["users"] and "Signed out of Jellyfin, Kavita, Audiobookshelf" in page
    assert fa.deleted == ["tv", "phone"] and fa.abs["isActive"] is False


def test_expiry_leaves_a_request_whose_approval_had_finished(client, monkeypatch):
    from app import services
    fake_dir(monkeypatch, {"done": "pw-pw-pw-pw"})
    _old_signup("fin", "done", 5)
    services.purge()
    assert _status("fin")["status"] == "pending"
