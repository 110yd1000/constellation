"""Immich on LXC 105 (immich/). No network and no Docker needed: the setup script runs with
SKIP_DOCKER, and the configuration steps run against a small stand-in for Immich's API."""
import importlib.util
import json
import os
import re
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

IMMICH = Path(__file__).resolve().parent.parent / "immich"
EXAMPLE = (IMMICH / "immich.env.example").read_text()
CLIENTS = "KAVITA_OIDC_SECRET=" + "k" * 64 + "\nIMMICH_OIDC_SECRET=" + "i" * 64 + "\n"

spec = importlib.util.spec_from_file_location("configure_immich", IMMICH / "configure_immich.py")
cfg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cfg)


def setup_root(tmp_path, clients=CLIENTS, **changes):
    root = tmp_path / "root"
    etc = root / "etc/immich"
    etc.mkdir(parents=True)
    text = EXAMPLE
    for k, v in changes.items():
        text = re.sub(rf"^{k}=.*$", f"{k}={v}", text, flags=re.M)
    (etc / "immich.env").write_text(text)
    if clients is not None:
        (etc / "oidc-clients.env").write_text(clients)
    return root


def run_setup(root):
    env = {**os.environ, "DESTROOT": str(root), "SKIP_DOCKER": "1"}
    return subprocess.run(["bash", str(IMMICH / "immich-setup.sh")], capture_output=True, text=True, env=env)


def test_setup_writes_files_and_keeps_secrets(tmp_path):
    root = setup_root(tmp_path)
    r = run_setup(root)
    assert r.returncode == 0, r.stderr
    secrets = root / "etc/immich/secrets"
    assert sorted(p.name for p in secrets.iterdir()) == ["admin_password", "db.env", "db_password"]
    assert oct(secrets.stat().st_mode)[-3:] == "700"
    for p in list(secrets.iterdir()) + [root / "etc/immich/oidc-clients.env"]:
        assert oct(p.stat().st_mode)[-3:] == "400", p.name
    admin, db = (secrets / "admin_password").read_text(), (secrets / "db_password").read_text()
    assert re.fullmatch(r"[A-Za-z0-9]{24}", admin) and re.fullmatch(r"[A-Za-z0-9]{24}", db) and admin != db
    assert (secrets / "db.env").read_text() == f"DB_PASSWORD={db}\n"
    assert (root / "srv/immich/library").is_dir() and oct((root / "srv/immich/postgres").stat().st_mode)[-3:] == "700"
    helper = (root / "usr/local/bin/immich-compose").read_text()
    assert ("docker compose -p immich --env-file /etc/immich/immich.env --env-file /etc/immich/secrets/db.env "
            "-f /etc/immich/docker-compose.yml") in helper
    assert str(tmp_path) not in helper
    assert "immich.env" not in "".join(p.name for p in secrets.iterdir())

    assert run_setup(root).returncode == 0  # again: passwords are never replaced
    assert (secrets / "admin_password").read_text() == admin and (secrets / "db_password").read_text() == db


@pytest.mark.parametrize("clients", [None, "KAVITA_OIDC_SECRET=x\n"])
def test_setup_needs_the_immich_secret_from_lxc102(tmp_path, clients):
    r = run_setup(setup_root(tmp_path, clients=clients))
    assert r.returncode != 0
    assert "pct pull 102 /etc/authelia/secrets/oidc-clients.env" in r.stderr and "pct push 105" in r.stderr


@pytest.mark.parametrize("key,bad", [
    ("DOMAIN", "webmart"), ("PROXY_ADDRESS", "10.20.0.256"), ("TZ", "Africa Harare"),
    ("UPLOAD_LOCATION", "srv/immich"), ("DB_DATA_LOCATION", "/srv/x;rm"),
    ("IMMICH_VERSION", "release"), ("IMMICH_VERSION", "v3"), ("IMMICH_VERSION", "latest"),
    ("VALKEY_IMAGE", "docker.io/valkey/valkey:latest"), ("DATABASE_IMAGE", "ghcr.io/immich-app/postgres"),
    ("ADMIN_EMAIL", "admin"),
])
def test_bad_values_are_refused(tmp_path, key, bad):
    r = run_setup(setup_root(tmp_path, **{key: bad}))
    assert r.returncode != 0 and key in r.stderr


def test_admin_address_cannot_belong_to_a_real_person():
    # Immich links a single-sign-on login to the account with the same address.
    assert "ADMIN_EMAIL=admin@immich.invalid" in EXAMPLE


def test_compose_closes_everything_but_the_web_port_and_trusts_only_caddy():
    text = (IMMICH / "docker-compose.yml").read_text()
    assert re.findall(r'^\s+- "(\d+:\d+)"$', text, flags=re.M) == ["2283:2283"]
    assert "IMMICH_TRUSTED_PROXIES: ${PROXY_ADDRESS}" in text
    assert ":latest" not in text and "${IMMICH_VERSION:?" in text
    assert text.count("DB_PASSWORD:?") == 2 and "network_mode" not in text


# ---- configuration against a stand-in Immich

class FakeImmich(BaseHTTPRequestHandler):
    state: dict = {}

    def log_message(self, *a):
        pass

    def reply(self, status, body=None):
        raw = json.dumps(body if body is not None else {}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def authed(self):
        return self.headers.get("Authorization") == "Bearer tok-1"

    def do_GET(self):
        st = self.state
        if self.path == "/api/server/ping":
            return self.reply(200, {"res": "pong"})
        if self.path == "/api/server/config":
            return self.reply(200, {"isInitialized": "admin" in st})
        if self.path == "/api/system-config":
            return self.reply(200, st["config"]) if self.authed() else self.reply(401)
        self.reply(404)

    def do_POST(self):
        st, b = self.state, self.body()
        if self.path == "/api/auth/admin-sign-up" and "admin" not in st:
            st["admin"] = (b["email"], b["password"])
            return self.reply(201, {"email": b["email"]})
        if self.path == "/api/auth/login":
            if st.get("admin") == (b.get("email"), b.get("password")):
                return self.reply(201, {"accessToken": "tok-1"})
            return self.reply(401, {"message": "Incorrect email or password"})
        self.reply(404)

    def do_PUT(self):
        if self.path == "/api/system-config" and self.authed():
            self.state["config"] = self.body()
            self.state["puts"] = self.state.get("puts", 0) + 1
            return self.reply(200, self.state["config"])
        self.reply(401)


@pytest.fixture
def immich():
    FakeImmich.state = {"config": {"server": {"externalDomain": "", "loginPageMessage": "Hi", "publicUsers": True},
                                   "oauth": {"enabled": False, "roleClaim": "immich_role", "clientId": ""},
                                   "ffmpeg": {"crf": 23}, "map": {"enabled": True, "lightStyle": "x"}}}
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeImmich)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}", FakeImmich.state
    srv.shutdown()


def run(base, password="pw-" + "x" * 20):
    return cfg.configure(base, "webmart.one", "admin@immich.invalid", password, "i" * 64)


def test_admin_claimed_and_single_sign_on_configured(immich):
    base, state = immich
    assert run(base) == ["admin account created", "sign-in through Authelia and settings applied"]
    assert state["admin"][0] == "admin@immich.invalid"
    oauth = state["config"]["oauth"]
    assert oauth["enabled"] and oauth["issuerUrl"] == "https://auth.webmart.one" and oauth["clientId"] == "immich"
    assert oauth["clientSecret"] == "i" * 64 and oauth["scope"] == "openid email profile"
    assert oauth["tokenEndpointAuthMethod"] == "client_secret_post" and oauth["autoRegister"] is True
    assert oauth["autoLaunch"] is False and oauth["roleClaim"] == "immich_role"  # untouched settings stay
    assert state["config"]["server"]["externalDomain"] == "https://photos.webmart.one"
    assert state["config"]["server"]["loginPageMessage"] == "Hi" and state["config"]["ffmpeg"] == {"crf": 23}
    assert state["config"]["newVersionCheck"] == {"enabled": False} and state["config"]["map"]["enabled"] is False
    assert state["config"]["map"]["lightStyle"] == "x" and state["config"]["passwordLogin"] == {"enabled": True}


def test_running_again_changes_nothing(immich):
    base, state = immich
    run(base)
    puts = state["puts"]
    assert run(base) == ["already configured"] and state["puts"] == puts
    state["config"]["oauth"]["clientSecret"] = "changed"  # drift is put right again
    assert run(base) == ["sign-in through Authelia and settings applied"] and state["puts"] == puts + 1


def test_existing_admin_with_another_password_is_explained(immich):
    base, state = immich
    state["admin"] = ("admin@immich.invalid", "someone-elses")
    with pytest.raises(cfg.Fail) as e:
        run(base)
    assert "admin@immich.invalid" in str(e.value) and "set up Immich before" in str(e.value)
    assert "config" in state and state["config"]["oauth"]["enabled"] is False  # nothing changed


def test_differs_and_merge_helpers():
    assert not cfg.differs({"a": {"b": 1, "c": 2}}, {"a": {"b": 1}})
    assert cfg.differs({"a": {"b": 1}}, {"a": {"b": 2}}) and cfg.differs({}, {"a": {"b": 1}})
    assert cfg.merged({"a": {"b": 1, "c": 2}, "d": 3}, {"a": {"b": 9}}) == {"a": {"b": 9, "c": 2}, "d": 3}
