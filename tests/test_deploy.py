"""Addresses are set once in portal.env: the templates carry placeholders and render.sh fills them."""
import os
import re
import subprocess
from pathlib import Path

import pytest

from app import config

ROOT = Path(__file__).resolve().parent.parent
DEPLOY = ROOT / "deploy"
TEMPLATES = ["hotspot-login.html", "mikrotik-hotspot.rsc", "Caddyfile-portal.snippet"]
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
