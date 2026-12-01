"""Addresses are set once in portal.env: the templates carry placeholders and render.sh fills them."""
import os
import re
import subprocess
from pathlib import Path

import pytest

from app import config

ROOT = Path(__file__).resolve().parent.parent
DEPLOY = ROOT / "deploy"
TEMPLATES = ["hotspot-login.html", "mikrotik-hotspot.rsc", "Caddyfile-portal.snippet", "Caddyfile-lxc103"]
DESIGN_IP = re.compile(r"\b10\.20\.0\.(21|31)\b")


def write_env(tmp_path, **values):
    env = tmp_path / "portal.env"
    env.write_text("".join(f"{k}={v}\n" for k, v in values.items()))
    return env


def render(env, out):
    return subprocess.run(["bash", str(DEPLOY / "render.sh"), str(env), str(out)],
                          capture_output=True, text=True)


def test_templates_hold_no_portal_or_radius_address():
    for name in TEMPLATES + ["freeradius-rest"]:
        text = (DEPLOY / name).read_text()
        assert not DESIGN_IP.search(text), name
        assert "@" in text, name


def test_render_fills_every_template(tmp_path):
    env = write_env(tmp_path, PORTAL_ADDRESS="192.168.50.5", RADIUS_CLIENT_IP="192.168.50.6")
    r = render(env, tmp_path / "out")
    assert r.returncode == 0, r.stderr
    html = (tmp_path / "out/hotspot-login.html").read_text()
    assert "url=http://192.168.50.5/?mac=$(mac-esc)" in html and "Template:" not in html
    rsc = (tmp_path / "out/mikrotik-hotspot.rsc").read_text()
    assert ':local portal "192.168.50.5"' in rsc and ':local radius "192.168.50.6"' in rsc
    caddy = (tmp_path / "out/Caddyfile-portal.snippet").read_text()
    assert "reverse_proxy 192.168.50.5:80" in caddy
    for name in TEMPLATES:
        text = (tmp_path / "out" / name).read_text()
        assert not re.search(r"@[A-Z_]+@", text) and not DESIGN_IP.search(text), name
    assert "PORTAL_URL=http://192.168.50.5" in r.stdout


def test_render_uses_last_value_and_trims_spaces(tmp_path):
    env = tmp_path / "portal.env"
    env.write_text("PORTAL_ADDRESS=10.0.0.1\nRADIUS_CLIENT_IP=10.0.0.2\n# later edit\nPORTAL_ADDRESS= 10.0.0.9 \n")
    assert render(env, tmp_path / "out").returncode == 0
    assert "reverse_proxy 10.0.0.9:80" in (tmp_path / "out/Caddyfile-portal.snippet").read_text()


@pytest.mark.parametrize("bad", ["", "portal.media.lan", "10.0.0.256", "10.0.0.1|x", "10.0.0"])
def test_render_rejects_bad_address(tmp_path, bad):
    env = write_env(tmp_path, PORTAL_ADDRESS=bad, RADIUS_CLIENT_IP="10.0.0.2")
    r = render(env, tmp_path / "out")
    assert r.returncode != 0 and "PORTAL_ADDRESS" in r.stderr
    assert not (tmp_path / "out" / "hotspot-login.html").exists()


def test_freeradius_switch_needs_portal_url(tmp_path):
    base = {k: v for k, v in os.environ.items() if k != "PORTAL_URL"}
    r = subprocess.run(["bash", str(DEPLOY / "freeradius-switch.sh")], capture_output=True, text=True,
                       env={**base, "RADIUS_PORTAL_PASSWORD": "abc", "RADDB": str(tmp_path / "none")})
    assert r.returncode != 0 and "PORTAL_URL" in r.stderr
    r = subprocess.run(["bash", str(DEPLOY / "freeradius-switch.sh")], capture_output=True, text=True,
                       env={**base, "RADIUS_PORTAL_PASSWORD": "abc", "PORTAL_URL": "10.0.0.5",
                            "RADDB": str(tmp_path)})
    assert r.returncode != 0 and "must start with http" in r.stderr


def test_env_example_sets_every_required_address():
    text = (DEPLOY / "portal.env.example").read_text()
    for name in ("PORTAL_ADDRESS", "RADIUS_CLIENT_IP", "ADMIN_NETS", "TRUSTED_PROXIES"):
        assert re.search(rf"^{name}=\S+", text, re.M), name


def test_security_settings_are_required(monkeypatch):
    for name in ("RADIUS_CLIENT_IP", "ADMIN_NETS", "TRUSTED_PROXIES"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config, "S", config.load())
    with pytest.raises(RuntimeError) as e:
        config.require_secrets()
    for name in ("RADIUS_CLIENT_IP", "ADMIN_NETS", "TRUSTED_PROXIES"):
        assert name in str(e.value)


def test_defaults_live_only_in_settings_class(monkeypatch):
    for name in ("LDAP_URL", "LLDAP_HTTP", "HOTSPOT_LOGIN_URL", "GUEST_SECONDS"):
        monkeypatch.delenv(name, raising=False)
    s, d = config.load(), config.Settings()
    assert (s.ldap_url, s.lldap_http, s.hotspot_login_url, s.guest_seconds) == \
           (d.ldap_url, d.lldap_http, d.hotspot_login_url, d.guest_seconds)
    assert DESIGN_IP.pattern  # the load() body itself names no addresses:
    src = (ROOT / "app/config.py").read_text()
    assert not re.search(r"10\.20\.", src[src.index("def load()"):])


def test_bad_trusted_proxy_is_refused(monkeypatch):
    monkeypatch.setenv("TRUSTED_PROXIES", "caddy.media.lan")
    with pytest.raises(ValueError):
        config.load()


# ---- HTTPS for the public portal name (Caddy on LXC 103)

def render_with(tmp_path, cert=False, **values):
    values = {"PORTAL_ADDRESS": "10.0.0.5", "RADIUS_CLIENT_IP": "10.0.0.6", **values}
    certs = tmp_path / "certs"
    certs.mkdir(exist_ok=True)
    if cert:
        (certs / "portal.crt").write_text("x")
        (certs / "portal.key").write_text("x")
    r = subprocess.run(["bash", str(DEPLOY / "render.sh"), str(write_env(tmp_path, **values)), str(tmp_path / "out")],
                       capture_output=True, text=True, env={**os.environ, "CERT_DIR": str(certs)})
    return r, (lambda name: (tmp_path / "out" / name).read_text())


def test_without_public_url_phones_use_plain_address(tmp_path):
    r, out = render_with(tmp_path)
    assert r.returncode == 0, r.stderr
    assert "url=http://10.0.0.5/?mac=" in out("hotspot-login.html")
    caddy = out("Caddyfile-lxc103")
    assert "reverse_proxy 127.0.0.1:8080" in caddy and "https://" not in caddy and "trusted_proxies" not in caddy
    assert ':local publicHost ""' in out("mikrotik-hotspot.rsc")


def test_public_url_with_certificate_adds_https_site(tmp_path):
    r, out = render_with(tmp_path, cert=True, PUBLIC_URL="https://portal.webmart.one/",
                         TRUSTED_PROXIES="127.0.0.1, 10.0.0.11")
    assert r.returncode == 0, r.stderr
    caddy = out("Caddyfile-lxc103")
    certs = tmp_path / "certs"
    assert "https://portal.webmart.one {" in caddy
    assert f"tls {certs}/portal.crt {certs}/portal.key" in caddy
    assert "trusted_proxies static 10.0.0.11\n" in caddy and "#BEGIN" not in caddy
    assert "url=https://portal.webmart.one/?mac=$(mac-esc)" in out("hotspot-login.html")
    assert ':local publicHost "portal.webmart.one"' in out("mikrotik-hotspot.rsc")
    assert "no certificate" not in r.stdout


def test_public_url_without_certificate_stays_on_http(tmp_path):
    r, out = render_with(tmp_path, PUBLIC_URL="https://portal.webmart.one")
    assert r.returncode == 0, r.stderr
    assert "https://" not in out("Caddyfile-lxc103")
    assert "no certificate" in r.stdout and "https-setup.sh" in r.stdout


@pytest.mark.parametrize("bad", ["http://portal.webmart.one", "portal.webmart.one", "https://a b", "https://x|y"])
def test_bad_public_url_is_refused(tmp_path, bad):
    r, _ = render_with(tmp_path, PUBLIC_URL=bad)
    assert r.returncode != 0 and "PUBLIC_URL" in r.stderr


def test_bad_upstream_proxy_is_refused(tmp_path):
    r, _ = render_with(tmp_path, TRUSTED_PROXIES="caddy.media.lan")
    assert r.returncode != 0 and "TRUSTED_PROXIES" in r.stderr


# ---- Network access per tier (router script)

def test_router_script_gets_tier_lists(tmp_path):
    r, out = render_with(tmp_path, TRUSTED_PROXIES="127.0.0.1,10.0.0.11, 10.0.0.12",
                         ADMIN_NETS="10.0.1.2/32, 10.0.0.61", HOTSPOT_NET="10.0.1.0/24")
    assert r.returncode == 0, r.stderr
    rsc = out("mikrotik-hotspot.rsc")
    assert ':local hotspotNet "10.0.1.0/24"' in rsc
    assert ':local services {"10.0.0.5";"10.0.0.11";"10.0.0.12"}' in rsc
    assert ':local adminDevices {"10.0.1.2/32";"10.0.0.61"}' in rsc


def test_router_script_defaults(tmp_path):
    r, out = render_with(tmp_path)
    assert r.returncode == 0, r.stderr
    rsc = out("mikrotik-hotspot.rsc")
    assert ':local hotspotNet "10.20.1.0/24"' in rsc
    assert ':local services {"10.0.0.5"}' in rsc and ":local adminDevices {}" in rsc


@pytest.mark.parametrize("key,bad", [
    ("HOTSPOT_NET", "10.20.1.0"), ("HOTSPOT_NET", "10.20.1.0/33"), ("HOTSPOT_NET", "wifi"),
    ("HOTSPOT_NET", "10.20.1.0/24|x"), ("ADMIN_NETS", "laptop"), ("ADMIN_NETS", "10.0.1.2/40"),
])
def test_bad_tier_network_is_refused(tmp_path, key, bad):
    r, _ = render_with(tmp_path, **{key: bad})
    assert r.returncode != 0 and key in r.stderr


def test_router_script_enforces_tiers():
    rsc = (DEPLOY / "mikrotik-hotspot.rsc").read_text()
    # each tier's profile puts the device in its own address list
    assert ':foreach t in={"guest";"member";"internet";"admin"} do={' in rsc
    assert 'address-list=("media-" . $t)' in rsc
    rules = [l for l in rsc.splitlines() if l.startswith("/ip firewall filter add chain=media-tiers")]
    assert len(rules) == 6 and "action=drop" in rules[-1]
    assert "chain=media-tier-check" in rsc and "media tiers: no active tier" in rsc
    assert "jump-target=media-tier-check" in rsc
    assert "src-address-list=media-admin action=accept" in rsc
    assert "src-address-list=media-internet dst-address-list=!media-private" in rsc
    assert "dst-address-list=media-services protocol=tcp dst-port=80,443" in rsc
    assert "jump-target=media-tiers" in rsc and "src-address=$hotspotNet" in rsc


def test_router_script_can_be_imported_again():
    """A second /import must not fail on existing items or replace the secrets set on the router."""
    check_import_again((DEPLOY / "mikrotik-hotspot.rsc").read_text())


GUARDED = ("radius", "user", "user group", "ip hotspot user profile")  # added once, then only set
REPLACED = ("ip hotspot walled-garden ip", "ip dns static", "ip firewall filter", "ip firewall address-list")
ADD = re.compile(r"/(" + "|".join(sorted(GUARDED + REPLACED, key=len, reverse=True)) + r") add\b")


def check_import_again(text):
    lines = text.splitlines()
    for i, line in enumerate(lines):
        for m in ADD.finditer(line):
            kind = m.group(1)
            if kind in GUARDED:
                guard = line if ":if" in line[:m.start()] else lines[i - 1]
                assert re.search(r":if \(\[:len \[/" + kind + r" find (name|comment)=", guard) and "] = 0) do={" in guard, line
            else:
                assert any(l.startswith(f"/{kind} remove [find where comment") for l in lines[:i]), line


@pytest.mark.parametrize("old,new", [
    ("/ip dns static remove [find where comment=\"media portal\"]", ""),
    (":if ([:len [/user group find name=portal-kick]] = 0) do={ /user group add", "/user group add"),
    ("/ip firewall address-list remove [find where comment=\"media tiers\"]", ""),
])
def test_import_check_catches_unguarded_add(old, new):
    text = (DEPLOY / "mikrotik-hotspot.rsc").read_text()
    assert old in text
    with pytest.raises(AssertionError):
        check_import_again(text.replace(old, new))


def test_caddy_apply_installs_caddyfile(tmp_path):
    root = tmp_path / "root"
    (root / "etc/portal").mkdir(parents=True)
    (root / "etc/caddy").mkdir(parents=True)
    (root / "etc/caddy/Caddyfile").write_text(":80 { respond \"package sample\" }\n")
    write_env(root / "etc/portal", PORTAL_ADDRESS="10.0.0.5", RADIUS_CLIENT_IP="10.0.0.6",
              PUBLIC_URL="https://portal.webmart.one")
    env = {**os.environ, "DESTROOT": str(root), "SKIP_SYSTEMD": "1"}
    env.pop("CERT_DIR", None)
    run = lambda: subprocess.run(["bash", str(DEPLOY / "caddy-apply.sh")], capture_output=True, text=True, env=env)
    r = run()
    assert r.returncode == 0, r.stderr
    assert "plain HTTP" in r.stdout
    assert "package sample" in (root / "etc/caddy/Caddyfile.orig").read_text()
    assert "reverse_proxy 127.0.0.1:8080" in (root / "etc/caddy/Caddyfile").read_text()
    certs = root / "etc/caddy/certs"
    certs.mkdir()
    (certs / "portal.crt").write_text("x")
    (certs / "portal.key").write_text("x")
    r = run()
    assert r.returncode == 0, r.stderr
    assert "HTTPS for https://portal.webmart.one" in r.stdout
    assert "package sample" in (root / "etc/caddy/Caddyfile.orig").read_text()  # backup kept, not overwritten
