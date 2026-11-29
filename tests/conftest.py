"""Settings for the test run. pytest loads this before any test module imports the app."""
import os
import tempfile

os.environ.update({
    "PORTAL_TESTING": "1",
    "PORTAL_DB": os.path.join(tempfile.mkdtemp(), "portal.db"),
    "SESSION_SECRET": "x" * 32,
    "FERNET_KEY": "Rk1jd1pQZ0R2c0VtS0xSM2dJQnBvVmxkNmJFV3hZQ0E=",
    "LDAP_BIND_PASSWORD": "pw",
    "RADIUS_PASS": "radiuspw",
    "ADMIN_NETS": "10.20.1.2/32",
    "RADIUS_CLIENT_IP": "10.20.0.21",
    "PORTAL_ADDRESS": "10.20.0.31",
    "TRUSTED_PROXIES": "10.20.0.11",
    "CA_FILE": "/nonexistent",
    "ADMIN_VIA_PROXY": "0",  # TestClient talks to the app directly, not through Caddy
    "COOKIE_SECURE": "0",    # and over plain http://testserver
})
