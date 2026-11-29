"""Admin banner when the HTTPS certificate for PUBLIC_URL is close to expiry."""
import datetime as dt
import os

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from app import config, main
from test_flow import client, fake_dir  # noqa: F401 (client is a fixture)

PUB = "https://portal.webmart.one"


def write_cert(path, days_left, mtime=None):
    now = dt.datetime.now(dt.timezone.utc)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "portal.webmart.one")])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=60))
            .not_valid_after(now + dt.timedelta(days=days_left, hours=1 if days_left >= 0 else 0))
            .sign(key, hashes.SHA256()))
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM) + b"# chain would follow\n")
    if mtime:
        os.utime(path, (mtime, mtime))
    return cert.not_valid_after_utc.strftime("%d %b %Y")


@pytest.fixture
def cert(tmp_path, monkeypatch):
    main._cert_cache.clear()
    path = tmp_path / "portal.crt"
    monkeypatch.setattr(config.S, "public_url", PUB)
    monkeypatch.setattr(config.S, "cert_file", str(path))
    monkeypatch.setattr(config.S, "cert_warn_days", 21)
    return path


def test_no_public_url_no_warning(cert, monkeypatch):
    monkeypatch.setattr(config.S, "public_url", "")
    assert main.cert_warning() == ""  # HTTPS not set up: nothing to check, even with no file


def test_plenty_of_time_no_warning(cert):
    write_cert(cert, 60)
    assert main.cert_warning() == ""


def test_less_than_21_days_warns(cert):
    date = write_cert(cert, 20)
    w = main.cert_warning()
    assert "expires in 20 days" in w and date in w and "portal.webmart.one" in w and "--dry-run" in w


def test_last_day_and_expired(cert):
    write_cert(cert, 0, mtime=1_000_000)
    assert "expires today" in main.cert_warning()
    write_cert(cert, -3, mtime=2_000_000)  # renewed file is re-read (mtime changed)
    w = main.cert_warning()
    assert "expired on" in w and "certbot renew" in w and "security warning" in w


def test_threshold_is_configurable(cert, monkeypatch):
    write_cert(cert, 25)
    assert main.cert_warning() == ""
    monkeypatch.setattr(config.S, "cert_warn_days", 30)
    assert "expires in 25 days" in main.cert_warning()


def test_missing_or_bad_file_warns(cert):
    assert "Cannot read the HTTPS certificate" in main.cert_warning()
    cert.write_text("not a certificate")
    assert "Cannot read the HTTPS certificate" in main.cert_warning()


def test_banner_on_admin_pages_only(client, cert, monkeypatch):
    monkeypatch.setattr(config.S, "public_url", "")  # keep the test client on plain HTTP
    st = fake_dir(monkeypatch, {"root1": "adminpassword1"})
    st["groups"]["root1"] = ["media_admin"]
    client.test_ip = "10.20.1.2"
    client.post("/admin/login", data={"username": "root1", "password": "adminpassword1"})
    write_cert(cert, 5)
    monkeypatch.setattr(config.S, "public_url", PUB)
    monkeypatch.setattr(config.S, "trusted_proxies", ["testclient"])
    https = {"x-forwarded-proto": "https"}
    for page in ("/admin/signups", "/admin/users", "/admin/sessions", "/admin/audit"):
        r = client.get(page, headers=https)
        assert r.status_code == 200 and 'class="card warn"' in r.text and "expires in 5 days" in r.text, page
    client.test_ip = "10.20.1.50"
    assert "expires in" not in client.get("/", headers=https).text  # never shown to Wi-Fi users
    write_cert(cert, 90, mtime=3_000_000)
    client.test_ip = "10.20.1.2"
    assert 'class="card warn"' not in client.get("/admin/users", headers=https).text
