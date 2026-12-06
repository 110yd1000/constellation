"""Media apps on LXC 104 (apps/). No network and no Docker needed: the setup script runs with
SKIP_DOCKER, and the Jellyfin steps run against a small stand-in for Jellyfin's API."""
import json
import os
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

APPS = Path(__file__).resolve().parent.parent / "apps"
EXAMPLE = (APPS / "apps.env.example").read_text()
CLIENTS = "KAVITA_OIDC_SECRET=" + "k" * 64 + "\nAUDIOBOOKSHELF_OIDC_SECRET=" + "a" * 64 + "\n"


def setup_root(tmp_path, clients=CLIENTS, **changes):
    root = tmp_path / "root"
    etc = root / "etc/media-apps"
    etc.mkdir(parents=True)
    text = EXAMPLE
    for k, v in changes.items():
        text = re.sub(rf"^{k}=.*$", f"{k}={v}", text, flags=re.M)
    (etc / "apps.env").write_text(text)
    if clients is not None:
        (etc / "oidc-clients.env").write_text(clients)
    return root


def run_setup(root, **extra):
    env = {**os.environ, "DESTROOT": str(root), "SKIP_DOCKER": "1", **extra}
    return subprocess.run(["bash", str(APPS / "apps-setup.sh")], capture_output=True, text=True, env=env)


def test_setup_writes_files_and_keeps_secrets(tmp_path):
    root = setup_root(tmp_path)
    r = run_setup(root)
    assert r.returncode == 0, r.stderr
    secrets = root / "etc/media-apps/secrets"
    assert "New password for the LLDAP account 'jellyfin'" in r.stdout
    assert sorted(p.name for p in secrets.iterdir()) == ["admin_password", "jellyfin_ldap_password"]
    assert oct(secrets.stat().st_mode)[-3:] == "700"
    for p in list(secrets.iterdir()) + [root / "etc/media-apps/oidc-clients.env"]:
        assert oct(p.stat().st_mode)[-3:] == "400", p.name
    admin = (secrets / "admin_password").read_text()
    assert re.fullmatch(r"[A-Za-z0-9]{24}", admin)
    for d in ("jellyfin/config", "navidrome", "kavita", "audiobookshelf/metadata"):
        assert (root / "srv/apps" / d).is_dir()
    for d in ("movies", "tv", "music", "books", "audiobooks"):
        assert (root / "srv/media" / d).is_dir()
    helper = (root / "usr/local/bin/media-compose").read_text()
    assert "docker compose -p media --env-file /etc/media-apps/apps.env -f /etc/media-apps/docker-compose.yml" in helper
    assert str(tmp_path) not in helper  # real paths, not the test root

    r = run_setup(root, JELLYFIN_LDAP_PASSWORD="chosen-in-lldap")
    assert r.returncode == 0 and "New password" not in r.stdout
    assert (secrets / "admin_password").read_text() == admin  # never replaced
    assert (secrets / "jellyfin_ldap_password").read_text() == "chosen-in-lldap"


@pytest.mark.parametrize("clients", [None, "KAVITA_OIDC_SECRET=x\n"])
def test_setup_needs_the_sign_in_secrets_from_lxc102(tmp_path, clients):
    r = run_setup(setup_root(tmp_path, clients=clients))
    assert r.returncode != 0
    assert "pct pull 102 /etc/authelia/secrets/oidc-clients.env" in r.stderr


@pytest.mark.parametrize("key,bad", [
    ("DOMAIN", "webmart"), ("PROXY_ADDRESS", "10.20.0.300"), ("LDAP_HOST", "lxc102"),
    ("LDAP_BASE", "dc=media;dc=lan"), ("MEDIA_DIR", "srv/media"), ("DATA_DIR", "/srv/a pps"),
    ("NAVIDROME_IMAGE", "deluan/navidrome:latest"), ("KAVITA_IMAGE", "jvmilazz0/kavita"),
    ("JELLYFIN_LDAP_PLUGIN_VERSION", "24"), ("TZ", "Harare time"),
])
def test_bad_values_are_refused(tmp_path, key, bad):
    root = setup_root(tmp_path, **{key: bad})
    r = run_setup(root)
    assert r.returncode != 0 and key in r.stderr
    assert not (root / "etc/media-apps/secrets").exists()


def test_compose_keeps_media_read_only_and_trusts_only_caddy():
    compose = (APPS / "docker-compose.yml").read_text()
    services = re.split(r"\n  (?=\w+:\n)", compose.split("services:", 1)[1])
    names = [s.split(":", 1)[0].strip() for s in services if s.strip()]
    assert names == ["jellyfin", "navidrome", "kavita", "audiobookshelf"]
    for s in services:
        if not s.strip():
            continue
        assert "network_mode: host" in s and "restart: unless-stopped" in s
        media = [m for m in re.findall(r"- (\$\{MEDIA_DIR\}\S*)", s)]
        assert media and all(m.endswith(":ro") for m in media)
        assert "ports:" not in s
    assert "ND_EXTAUTH_TRUSTEDSOURCES: ${PROXY_ADDRESS}/32" in compose
    assert 'ND_ENABLESHARING: "false"' in compose and 'ND_ENABLEEXTERNALSERVICES: "false"' in compose
    assert 'PORT: "13378"' in compose
    for image in re.findall(r"^[A-Z]+_IMAGE=(.*)$", EXAMPLE, flags=re.M):
        assert not image.endswith(":latest")


# --- Jellyfin, against a stand-in for its API --------------------------------------------------

class FakeJellyfin(BaseHTTPRequestHandler):
    state: dict = {}

    def log_message(self, *a):
        pass

    def reply(self, code, body=None):
        raw = json.dumps(body).encode() if body is not None else b""
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"null")

    def authed(self):
        return 'Token="tok"' in self.headers.get("Authorization", "")

    def do_GET(self):
        s, p = self.state, self.path
        s["calls"].append(("GET", p))
        if p == "/System/Info/Public":
            return self.reply(200, {"StartupWizardCompleted": s["wizard_done"]})
        if p == "/Startup/User":
            return self.reply(200, {"Name": "root"})
        if not self.authed():
            return self.reply(401)
        if p == "/System/Configuration/network":
            return self.reply(200, s["network"])
        if p == "/Plugins":
            return self.reply(200, s["plugins"])
        if p.startswith("/Plugins/") and p.endswith("/Configuration"):
            return self.reply(200, s["ldap"])
        if p == "/Library/VirtualFolders":
            return self.reply(200, s["libraries"])
        if p == "/Users":
            return self.reply(200, [{"Id": u["Id"], "Name": n} for n, u in s["accounts"].items()])
        if p.startswith("/Users/"):
            who = next((u for u in s["accounts"].values() if p == "/Users/" + u["Id"]), None)
            return self.reply(200, {"Id": who["Id"], "Policy": who["Policy"]}) if who else self.reply(404)
        self.reply(404)

    def do_POST(self):
        s, p = self.state, self.path
        body = self.body()
        s["calls"].append(("POST", p))
        if p.startswith("/Startup/"):
            if s["wizard_done"]:
                return self.reply(401)
            if p == "/Startup/User":
                s["users"][body["Name"]] = body["Password"]
            if p == "/Startup/Complete":
                s["wizard_done"] = True
            return self.reply(204)
        if p == "/Users/AuthenticateByName":
            if s["users"].get(body["Username"]) == body["Pw"]:
                return self.reply(200, {"AccessToken": "tok"})
            return self.reply(401)
        if not self.authed():
            return self.reply(401)
        if p == "/System/Configuration/network":
            s["network"] = body
            return self.reply(204)
        if p.startswith("/Library/VirtualFolders?"):
            assert "name=Guest" in p and body["LibraryOptions"]["PathInfos"] == [{"Path": "/media/guest"}]
            s["libraries"].append({"Name": "Guest", "ItemId": "lib-guest", "Locations": ["/media/guest"]})
            return self.reply(204)
        if p == "/Users/New":
            u = {"Id": "u-" + body["Name"], "Password": body["Password"],
                 "Policy": {"IsAdministrator": False, "IsDisabled": False, "IsHidden": False,
                            "EnableAllFolders": True, "EnabledFolders": [], "EnableContentDeletion": True,
                            "EnableContentDownloading": True, "EnableMediaConversion": True}}
            s["accounts"][body["Name"]] = u
            s["users"][body["Name"]] = body["Password"]
            return self.reply(200, {"Id": u["Id"], "Name": body["Name"]})
        if p.endswith("/Policy"):
            who = next(u for u in s["accounts"].values() if p == f"/Users/{u['Id']}/Policy")
            who["Policy"] = body
            return self.reply(204)
        if p.endswith("/Password"):
            who = next(n for n, u in s["accounts"].items() if p == f"/Users/{u['Id']}/Password")
            s["users"][who] = body["NewPw"]
            return self.reply(204)
        if p.startswith("/Packages/Installed/LDAP%20Authentication?"):
            assert "version=24.0.0.0" in p and "assemblyGuid=958aad66" in p
            (Path(s["data"]) / "jellyfin/config/plugins/LDAP Authentication_24.0.0.0").mkdir(parents=True)
            return self.reply(204)
        if p.startswith("/Plugins/") and p.endswith("/Configuration"):
            s["ldap"] = body
            return self.reply(204)
        self.reply(404)


@pytest.fixture
def jellyfin(tmp_path):
    FakeJellyfin.state = {"wizard_done": False, "users": {}, "network": {"KnownProxies": []},
                          "plugins": [], "ldap": {"LdapServer": "", "SomeOtherSetting": 7},
                          "libraries": [{"Name": "Movies", "ItemId": "lib-movies"}], "accounts": {},
                          "calls": [], "data": str(tmp_path)}
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeJellyfin)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    # The "restart" loads the plugin, as Jellyfin does after installing one.
    restart = tmp_path / "restart.py"
    restart.write_text("import sys\nopen(sys.argv[1],'a').write(sys.argv[2]+'\\n')\n")
    log = tmp_path / "restarts.log"
    env = {**os.environ, "ONLY": "jellyfin", "ADMIN_PASSWORD": "Adm1n", "JELLYFIN_URL": f"http://127.0.0.1:{srv.server_port}",
           "JELLYFIN_LDAP_PASSWORD": "ldap-pw", "JELLYFIN_LDAP_USER": "jellyfin", "LDAP_HOST": "10.20.0.21",
           "LDAP_PORT": "3890", "LDAP_BASE": "dc=media,dc=lan", "PROXY_ADDRESS": "10.20.0.11",
           "JELLYFIN_LDAP_PLUGIN_VERSION": "24.0.0.0", "DATA_DIR": str(tmp_path),
           "RESTART_CMD": f"{sys.executable} {restart} {log}",
           "GUEST_USER": "guest", "GUEST_PASSWORD": "welcome"}
    for k in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY"):
        env.pop(k, None)
    yield FakeJellyfin.state, env, log
    srv.shutdown()


def run_configure(env):
    return subprocess.run([sys.executable, "-B", str(APPS / "configure_apps.py")],
                          capture_output=True, text=True, env=env, timeout=60)


def test_jellyfin_wizard_plugin_and_ldap_settings(jellyfin, monkeypatch):
    state, env, log = jellyfin
    # The plugin "loads" when Jellyfin restarts: the stand-in lists it once restart was asked for.
    orig = FakeJellyfin.do_GET

    def do_GET(self):
        if self.path == "/Plugins" and log.exists():
            state["plugins"] = [{"Id": "958aad66-3784-4d2a-b89a-a7b6fab6e25c"}]
        return orig(self)
    monkeypatch.setattr(FakeJellyfin, "do_GET", do_GET)

    r = run_configure(env)
    assert r.returncode == 0, r.stderr + r.stdout
    assert state["users"] == {"admin": "Adm1n", "guest": "welcome"} and state["wizard_done"]
    assert state["network"]["KnownProxies"] == ["10.20.0.11"]
    assert log.read_text() == "jellyfin\n"
    ldap = state["ldap"]
    assert ldap["SomeOtherSetting"] == 7  # settings it does not manage are kept
    assert ldap["LdapServer"] == "10.20.0.21" and ldap["LdapPort"] == 3890
    assert ldap["LdapBindUser"] == "uid=jellyfin,ou=people,dc=media,dc=lan"
    assert ldap["LdapBindPassword"] == "ldap-pw" and ldap["LdapBaseDn"] == "ou=people,dc=media,dc=lan"
    assert ldap["LdapSearchFilter"] == ("(|(memberOf=cn=media_members,ou=groups,dc=media,dc=lan)"
                                        "(memberOf=cn=media_admin,ou=groups,dc=media,dc=lan))")
    assert ldap["LdapAdminFilter"] == "(memberOf=cn=media_admin,ou=groups,dc=media,dc=lan)"
    assert ldap["LdapUsernameAttribute"] == "uid" and ldap["AllowPassChange"] is False
    assert ldap["CreateUsersFromLdap"] is True

    # Second run: nothing to change, no restart, no second wizard.
    state["calls"].clear()
    r = run_configure(env)
    assert r.returncode == 0, r.stderr
    posts = [p for m, p in state["calls"] if m == "POST"]
    assert posts == ["/Users/AuthenticateByName"] * 2  # admin and guest sign-in checks; nothing written
    assert log.read_text() == "jellyfin\n"


def test_jellyfin_admin_password_mismatch_is_explained(jellyfin):
    state, env, _ = jellyfin
    state["wizard_done"] = True
    state["users"] = {"admin": "something-else"}
    r = run_configure(env)
    assert r.returncode != 0
    assert "jellyfin: PROBLEM" in r.stderr and "admin_password" in r.stderr
    assert not any(p.startswith("/Startup") for _, p in state["calls"])


def test_jellyfin_guest_sees_only_the_guest_library_and_changes_nothing(jellyfin, monkeypatch):
    state, env, log = jellyfin
    state["wizard_done"] = True
    state["users"] = {"admin": "Adm1n"}
    state["plugins"] = [{"Id": "958aad66-3784-4d2a-b89a-a7b6fab6e25c"}]
    r = run_configure(env)
    assert r.returncode == 0, r.stderr + r.stdout
    assert [lib["Name"] for lib in state["libraries"]] == ["Movies", "Guest"]
    p = state["accounts"]["guest"]["Policy"]
    assert p["EnabledFolders"] == ["lib-guest"] and p["EnableAllFolders"] is False
    assert p["IsAdministrator"] is False and p["IsHidden"] is True
    assert p["EnableContentDeletion"] is False and p["EnableContentDownloading"] is False
    assert p["EnableMediaConversion"] is False
    assert "EnableLyricManagement" not in p  # settings this Jellyfin does not have are not invented
    assert state["users"]["guest"] == "welcome"

    # Run again: nothing is written for the guest. A changed password is put right.
    state["calls"].clear()
    assert run_configure(env).returncode == 0
    assert not [c for c in state["calls"] if c[0] == "POST" and (c[1].endswith("/Policy") or "VirtualFolders" in c[1]
                                                                 or c[1] in ("/Users/New",) or c[1].endswith("/Password"))]
    env2 = {**env, "GUEST_PASSWORD": "new-pass-1"}
    assert run_configure(env2).returncode == 0 and state["users"]["guest"] == "new-pass-1"
    state["accounts"]["guest"]["Policy"]["EnableAllFolders"] = True  # drift is put right
    assert run_configure(env2).returncode == 0
    assert state["accounts"]["guest"]["Policy"]["EnableAllFolders"] is False


def test_jellyfin_without_a_guest_password_makes_no_guest_account(jellyfin):
    state, env, _ = jellyfin
    state["wizard_done"] = True
    state["users"] = {"admin": "Adm1n"}
    state["plugins"] = [{"Id": "958aad66-3784-4d2a-b89a-a7b6fab6e25c"}]
    r = run_configure({**env, "GUEST_PASSWORD": ""})
    assert r.returncode == 0 and state["accounts"] == {} and len(state["libraries"]) == 1


@pytest.mark.parametrize("key,bad", [("GUEST_JELLYFIN_USER", "Guest User"), ("GUEST_JELLYFIN_USER", "ab"),
                                     ("GUEST_JELLYFIN_PASSWORD", "no spaces"), ("GUEST_JELLYFIN_PASSWORD", "abc")])
def test_bad_guest_settings_are_refused(tmp_path, key, bad):
    r = run_setup(setup_root(tmp_path, **{key: bad}))
    assert r.returncode != 0 and key in r.stderr


def test_old_settings_file_without_guest_lines_still_works(tmp_path):
    root = setup_root(tmp_path)
    env_file = root / "etc/media-apps/apps.env"
    env_file.write_text("".join(l + "\n" for l in env_file.read_text().splitlines() if "GUEST_JELLYFIN" not in l))
    assert run_setup(root).returncode == 0
    assert (root / "srv/media/guest").is_dir()
