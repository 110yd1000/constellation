"""Single sign-on templates and setup scripts (sso/). No network; Authelia itself is optional:
set SSO_TARBALL to the release tarball to also run its own config check."""
import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

SSO = Path(__file__).resolve().parent.parent / "sso"
EXAMPLE = (SSO / "sso.env.example").read_text()
OUTPUTS = ["authelia-configuration.yml", "authelia.override.conf", "Caddyfile-sso.snippet", "mikrotik-sso.rsc"]


def env_file(tmp_path, **changes):
    text = EXAMPLE
    for k, v in changes.items():
        text, n = re.subn(rf"^{k}=.*$", f"{k}={v}", text, flags=re.M)
        if not n:
            text += f"\n{k}={v}\n"
    p = tmp_path / "sso.env"
    p.write_text(text)
    return p


def render(tmp_path, **changes):
    out = tmp_path / "out"
    r = subprocess.run(["bash", str(SSO / "render.sh"), str(env_file(tmp_path, **changes)), str(out)],
                       capture_output=True, text=True, env={**os.environ, "CERT_DIR": "/etc/caddy/certs"})
    return r, out


def test_example_renders_completely(tmp_path):
    r, out = render(tmp_path)
    assert r.returncode == 0, r.stderr
    for name in OUTPUTS:
        assert not re.search(r"@[A-Z_]+@", (out / name).read_text()), name  # no @PLACEHOLDER@ left
    conf = (out / "authelia-configuration.yml").read_text()
    assert "address: 'tcp://10.20.0.21:9091/'" in conf
    assert "user: 'uid=authelia,ou=people,dc=media,dc=lan'" in conf
    assert "- domain: '*.webmart.one'" in conf and "authelia_url: 'https://auth.webmart.one'" in conf
    assert "default_redirection_url: 'https://portal.webmart.one/member'" in conf
    assert "remember_me: '1M'" in conf


def test_policy_is_passwords_only_offline_and_deny_by_default(tmp_path):
    _, out = render(tmp_path)
    conf = (out / "authelia-configuration.yml").read_text()
    assert re.search(r"totp:\n  disable: true", conf) and re.search(r"webauthn:\n  disable: true", conf)
    assert "disable_startup_check: true" in conf          # never calls an internet time server
    assert "default_policy: deny" in conf and "policy: bypass" not in conf
    assert "'group:media_members'" in conf and "'group:media_admin'" in conf and "policy: one_factor" in conf
    assert re.search(r"password_reset:\n    disable: true", conf)
    assert "secret" not in re.sub(r"#.*", "", conf).replace("_secret", "")  # secrets live in files only


def test_caddy_strips_browser_headers_before_asking_authelia(tmp_path):
    _, out = render(tmp_path)
    snip = (out / "Caddyfile-sso.snippet").read_text()
    sso = snip[snip.index("(sso) {"):]
    strip = snip[snip.index("(sso_strip) {"):snip.index("}", snip.index("(sso_strip) {"))]
    for h in ("Remote-User", "Remote-Groups", "Remote-Email", "Remote-Name"):
        assert f"request_header -{h}" in strip
        assert sso.index(f"request_header -{h}") < sso.index("forward_auth 10.20.0.21:9091")
    # Remote-Name can be empty, which old Caddy turns into placeholder text: never copied
    copied = re.search(r"copy_headers (.*)", snip).group(1).split()
    assert copied == ["Remote-User", "Remote-Groups", "Remote-Email"]
    assert "uri /api/authz/forward-auth" in snip
    assert "tls /etc/caddy/certs/wildcard.crt /etc/caddy/certs/wildcard.key" in snip
    assert "https://auth.webmart.one {" in snip


def test_router_names_every_app_host(tmp_path):
    _, out = render(tmp_path, APP_HOSTS='"auth watch music"', PROXY_ADDRESS="10.9.8.7")
    rsc = (out / "mikrotik-sso.rsc").read_text()
    assert ':foreach h in={"auth";"watch";"music"} do={' in rsc
    assert ':local proxy "10.9.8.7"' in rsc and '($h . ".webmart.one")' in rsc
    override = (out / "authelia.override.conf").read_text()
    assert "IPAddressAllow=localhost 10.9.8.7" in override


@pytest.mark.parametrize("key,bad", [
    ("DOMAIN", "webmart"), ("DOMAIN", "webmart.one|x"), ("DOMAIN", "Webmart.one"),
    ("PROXY_ADDRESS", "10.20.0.256"), ("AUTH_ADDRESS", "auth.media.lan"),
    ("LDAP_URL", "http://127.0.0.1:17170"), ("LDAP_BASE", "dc=media;dc=lan"), ("LDAP_USER", "auth elia"),
    ("PORTAL_URL", "http://portal.webmart.one"), ("PORTAL_URL", "https://portal.example.org/member"),
    ("SESSION_EXPIRATION", "12 hours"), ("REMEMBER_ME", "forever"),
    ("APP_HOSTS", '"watch music"'), ("APP_HOSTS", '"auth wa|tch"'),
])
def test_bad_values_are_refused(tmp_path, key, bad):
    r, out = render(tmp_path, **{key: bad})
    assert r.returncode != 0 and key in r.stderr
    assert not (out / "authelia-configuration.yml").exists()


def test_missing_settings_file(tmp_path):
    r = subprocess.run(["bash", str(SSO / "render.sh"), str(tmp_path / "nope.env"), str(tmp_path / "o")],
                       capture_output=True, text=True)
    assert r.returncode != 0 and "sso.env.example" in r.stderr


def run_setup(root, tarball, **extra):
    env = {**os.environ, "DESTROOT": str(root), "SKIP_USER": "1", "SKIP_SYSTEMD": "1",
           "SSO_TARBALL": str(tarball), **extra}
    return subprocess.run(["bash", str(SSO / "authelia-setup.sh")], capture_output=True, text=True, env=env)


def test_setup_refuses_a_tarball_that_fails_the_checksum(tmp_path):
    root = tmp_path / "root"
    (root / "etc/authelia").mkdir(parents=True)
    (root / "etc/authelia/sso.env").write_text(EXAMPLE)
    fake = tmp_path / "authelia.tar.gz"
    with tarfile.open(fake, "w:gz") as t:
        (tmp_path / "authelia").write_text("#!/bin/sh\necho fake\n")
        t.add(tmp_path / "authelia", arcname="authelia")
    r = run_setup(root, fake)
    assert r.returncode != 0 and "checksum" in r.stderr
    assert not (root / "usr/bin/authelia").exists()


REAL = os.environ.get("SSO_TARBALL", "")


@pytest.mark.skipif(not (REAL and Path(REAL).is_file()), reason="set SSO_TARBALL to the 4.39.28 release tarball")
def test_setup_installs_validates_and_keeps_secrets(tmp_path):
    root = tmp_path / "root"
    (root / "etc/authelia").mkdir(parents=True)
    (root / "etc/authelia/sso.env").write_text(EXAMPLE)
    r = run_setup(root, REAL)
    assert r.returncode == 0, r.stderr + r.stdout
    assert "Configuration parsed and loaded successfully" in r.stdout and "New password" in r.stdout
    secrets = root / "etc/authelia/secrets"
    names = sorted(p.name for p in secrets.iterdir())
    assert names == ["jwt_secret", "ldap_password", "session_secret", "storage_encryption_key"]
    assert all(oct(p.stat().st_mode)[-3:] == "440" for p in secrets.iterdir())
    key = (secrets / "storage_encryption_key").read_text()
    r = run_setup(root, REAL, SSO_LDAP_PASSWORD="chosen-by-admin")
    assert r.returncode == 0 and "New password" not in r.stdout
    assert (secrets / "storage_encryption_key").read_text() == key  # never replaced
    assert (secrets / "ldap_password").read_text() == "chosen-by-admin"
    assert (root / "etc/authelia/generated/mikrotik-sso.rsc").is_file()
    assert "AUTHELIA_AUTHENTICATION_BACKEND_LDAP_PASSWORD_FILE" in \
        (root / "etc/systemd/system/authelia.service.d/override.conf").read_text()


def test_wildcard_script_installs_snippet_and_explains_import(tmp_path):
    root = tmp_path / "root"
    (root / "etc/caddy").mkdir(parents=True)
    (root / "etc/caddy/sso.env").write_text(EXAMPLE)
    env = {**os.environ, "DESTROOT": str(root), "SKIP_CERTBOT": "1", "SKIP_SYSTEMD": "1"}
    run = lambda: subprocess.run(["bash", str(SSO / "wildcard-cert.sh")], capture_output=True, text=True, env=env)
    r = run()
    assert r.returncode == 0, r.stderr
    assert "import /etc/caddy/sso/Caddyfile-sso.snippet" in r.stdout and "Add this line" in r.stdout
    snip = (root / "etc/caddy/sso/Caddyfile-sso.snippet").read_text()
    assert "tls /etc/caddy/certs/wildcard.crt" in snip  # real path, not the test root
    (root / "etc/caddy/Caddyfile").write_text("import /etc/caddy/sso/Caddyfile-sso.snippet\n")
    assert "Add this line" not in run().stdout


@pytest.mark.skipif(not shutil.which("caddy"), reason="caddy not installed")
def test_snippet_is_valid_caddy(tmp_path):
    _, out = render(tmp_path)
    certs = tmp_path / "certs"
    certs.mkdir()
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=*.webmart.one",
                    "-keyout", certs / "wildcard.key", "-out", certs / "wildcard.crt", "-days", "1"],
                   check=True, capture_output=True)
    snip = (out / "Caddyfile-sso.snippet").read_text().replace("/etc/caddy/certs", str(certs))
    cf = tmp_path / "Caddyfile"
    cf.write_text("{\n\tauto_https off\n}\n" + snip + "\nhttps://music.webmart.one {\n\timport sso_tls\n"
                  "\t@api path /rest/*\n\troute @api {\n\t\timport sso_strip\n\t\treverse_proxy 127.0.0.1:4533\n\t}\n"
                  "\troute {\n\t\timport sso\n\t\treverse_proxy 127.0.0.1:4533\n\t}\n}\n")
    r = subprocess.run(["caddy", "validate", "--adapter", "caddyfile", "--config", str(cf)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_signed_in_without_access_gets_an_explanation(tmp_path):
    _, out = render(tmp_path)
    snip = (out / "Caddyfile-sso.snippet").read_text()
    sso = snip[snip.index("(sso) {"):]
    assert "@denied status 403" in sso and "handle_response @denied" in sso
    assert 'href="https://portal.webmart.one/member"' in sso and "https://auth.webmart.one/logout" in sso
    assert "<<" not in re.sub(r"#.*", "", snip)  # no heredocs: Debian's Caddy 2.6 cannot read them
