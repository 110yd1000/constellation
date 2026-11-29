"""HTTPS login pages: proxy handling, redirects, the router handoff link and the welcome page."""
import re
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from app import config, db, main
from test_flow import MAC, client, fake_dir, radius  # noqa: F401 (client is a fixture)

PUB = "https://portal.webmart.one"
REAL_IP_OF = main.ip_of


class _Req:
    def __init__(self, peer, xff=None, proto=None):
        self.client = type("C", (), {"host": peer})()
        self.headers = {}
        if xff:
            self.headers["x-forwarded-for"] = xff
        if proto:
            self.headers["x-forwarded-proto"] = proto


def test_client_address_through_two_proxies():
    # local Caddy only: the address it added
    assert REAL_IP_OF(_Req("127.0.0.1", "10.20.1.60")) == "10.20.1.60"
    # LXC 101 Caddy -> local Caddy: skip the trusted hop, ignore what the client wrote
    assert REAL_IP_OF(_Req("127.0.0.1", "6.6.6.6, 10.20.1.60, 10.20.0.11")) == "10.20.1.60"
    # a client talking to the app directly cannot spoof anything
    assert REAL_IP_OF(_Req("10.20.1.70", "10.20.1.2")) == "10.20.1.70"
    # FreeRADIUS through the local Caddy keeps its own address for the source check
    assert REAL_IP_OF(_Req("127.0.0.1", "10.20.0.21")) == "10.20.0.21"


def test_https_is_only_believed_from_a_proxy():
    assert main.is_https(_Req("127.0.0.1", proto="https"))
    assert main.is_https(_Req("10.20.0.11", proto="https"))
    assert not main.is_https(_Req("127.0.0.1", proto="http"))
    assert not main.is_https(_Req("10.20.1.50", proto="https"))  # a client claiming https


@pytest.fixture()
def pub(client, monkeypatch):
    monkeypatch.setattr(config.S, "public_url", PUB)
    return client


def test_password_pages_redirect_to_https(pub):
    r = pub.get(f"/?mac={MAC}", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] in (f"{PUB}/?mac={MAC}", f"{PUB}/?mac={MAC.replace(':', '%3A')}")
    for path in ("/signup", "/welcome", "/ca", "/signup/abc", "/admin/login"):
        r = pub.get(path, follow_redirects=False)
        assert r.status_code == 302 and r.headers["location"] == PUB + path, path
    r = pub.post("/login", data={"username": "a", "password": "secret", "mac": MAC}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == PUB + "/"
    r = pub.post("/signup", data={"username": "a"}, follow_redirects=False)
    assert r.headers["location"] == PUB + "/signup"


def test_plain_http_still_serves_radius_health_and_ca_file(pub):
    assert pub.get("/healthz").status_code == 200
    assert pub.get("/ca.crt", follow_redirects=False).status_code == 404  # no file in tests, but no redirect
    r = radius(pub, "nobody", "x")
    assert r.status_code == 401  # reached the app: refused, not redirected


def test_https_requests_are_served(pub, monkeypatch):
    monkeypatch.setattr(config.S, "trusted_proxies", ["testclient"])
    r = pub.get(f"/?mac={MAC}", headers={"x-forwarded-proto": "https"}, follow_redirects=False)
    assert r.status_code == 200 and "Log in" in r.text


def test_handoff_is_a_link_over_https(pub, monkeypatch):
    monkeypatch.setattr(config.S, "trusted_proxies", ["testclient"])
    monkeypatch.setattr(config.S, "handoff_method", "get")
    monkeypatch.setattr(config.S, "member_portal_url", PUB)
    st = fake_dir(monkeypatch, {"amy": "amypassword1"})
    st["groups"]["amy"] = ["media_members"]
    r = pub.post("/login", data={"username": "amy", "password": "amypassword1", "mac": MAC},
                 headers={"x-forwarded-proto": "https"})
    assert r.status_code == 200 and "<form" not in r.text
    href = re.search(r'id="hs" href="([^"]+)"', r.text).group(1).replace("&amp;", "&")
    u = urlparse(href)
    assert f"{u.scheme}://{u.netloc}{u.path}" == config.S.hotspot_login_url
    q = parse_qs(u.query)
    assert q["username"] == ["amy"] and q["dst"][0].startswith(PUB + "/member/claim?ticket=")
    assert "location.replace(" in r.text
    # the token in the link is the one RADIUS accepts
    j = radius(pub, "amy", q["password"][0]).json()
    assert j["reply:Mikrotik-Group"] == "member"
    # and the member ticket opens the dashboard over HTTPS
    claim = urlparse(q["dst"][0])
    r = pub.get(claim.path + "?" + claim.query, headers={"x-forwarded-proto": "https"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/member"


def test_member_pages_need_https(pub, monkeypatch):
    monkeypatch.setattr(config.S, "admin_via_proxy", True)
    r = pub.get("/member/claim?ticket=abc", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == PUB + "/member/claim?ticket=abc"
    r = pub.post("/member/logout", data={"csrf": "x"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == PUB + "/member"
    monkeypatch.setattr(config.S, "public_url", "")  # no public name: plain HTTP is refused, not redirected
    assert pub.get("/member", follow_redirects=False).status_code == 403


def test_welcome_page(client, monkeypatch):
    r = client.get("/welcome")
    assert r.status_code == 200 and "You're online" in r.text and "Signed in as" not in r.text
    assert "http://10.20.0.31/ca" in r.text and "Done" in r.text
    with db.conn() as c:
        c.execute("INSERT INTO sessions(acct_session_id,username,mac,ip,tier,start_at,updated_at) "
                  "VALUES('w1','zoe',?,?,?,?,?)", (MAC, "10.20.1.50", "guest", db.now(), db.now()))
    r = client.get("/welcome")
    assert "<b>zoe</b>" in r.text and "2 hours" in r.text and "/member" not in r.text
    with db.conn() as c:
        c.execute("UPDATE sessions SET tier='member', username='ann'")
    monkeypatch.setattr(config.S, "member_portal_url", PUB)
    r = client.get("/welcome")
    assert "<b>ann</b>" in r.text and f'href="{PUB}/member"' in r.text


def test_ca_and_status_pages_suit_the_sign_in_window(client, monkeypatch):
    r = client.get("/ca")
    assert "http://10.20.0.31/ca" in r.text and "sign-in window" in r.text
    monkeypatch.setattr(config.S, "public_url", "")
    with db.conn() as c:
        c.execute("INSERT INTO signups(id,username,email,phone,password_enc,created_at) VALUES(?,?,?,?,?,?)",
                  ("S1", "pat", "p@x.io", "+263771234567", b"x", db.now()))
    r = client.get("/signup/S1")
    assert "Bookmark" not in r.text and "don't need to keep this page" in r.text


def test_settings_derive_from_public_url(monkeypatch):
    monkeypatch.setenv("PUBLIC_URL", PUB + "/")
    monkeypatch.delenv("LANDING_GUEST", raising=False)
    monkeypatch.delenv("MEMBER_PORTAL_URL", raising=False)
    monkeypatch.delenv("HANDOFF_METHOD", raising=False)
    s = config.load()
    assert s.public_url == PUB and s.landing_guest == PUB + "/welcome" and s.handoff_method == "get"
    assert s.member_portal_url == PUB
    monkeypatch.setenv("PUBLIC_URL", "")
    s = config.load()
    assert s.landing_guest == "http://10.20.0.31/welcome" and s.handoff_method == "post"
    assert s.member_portal_url == "https://portal.media.lan"
    monkeypatch.setenv("MEMBER_PORTAL_URL", "https://dash.example.org/")
    assert config.load().member_portal_url == "https://dash.example.org"
    monkeypatch.setenv("HANDOFF_METHOD", "post")
    monkeypatch.setenv("PUBLIC_URL", PUB)
    assert config.load().handoff_method == "post"
    for bad in ("http://portal.webmart.one", "https://portal.webmart.one/path", "portal.webmart.one"):
        monkeypatch.setenv("PUBLIC_URL", bad)
        with pytest.raises(ValueError):
            config.load()


def test_portal_address_is_required(monkeypatch):
    monkeypatch.delenv("PORTAL_ADDRESS", raising=False)
    monkeypatch.setattr(config, "S", config.load())
    with pytest.raises(RuntimeError, match="PORTAL_ADDRESS"):
        config.require_secrets()
