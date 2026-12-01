"""Optional RouterOS REST calls. Used only to disconnect a live Hotspot session."""
import httpx
import os
import ssl

from . import config
from .security import norm_mac


class RouterError(Exception):
    pass


def kick(username: str, mac: str = "") -> int:
    """Remove the Hotspot active entries for this user (only the given MAC when one is passed).
    Returns how many were removed."""
    s = config.S
    if not s.router_url or not s.router_pass:
        raise RouterError("router access is not configured (ROUTER_URL and ROUTER_PASS)")
    removed = 0
    tls = ssl.create_default_context()
    if os.path.isfile(s.ca_file):
        tls.load_verify_locations(s.ca_file)
    try:
        with httpx.Client(base_url=s.router_url, auth=(s.router_user, s.router_pass),
                          verify=tls, timeout=5) as c:
            r = c.get("/rest/ip/hotspot/active")
            r.raise_for_status()
            for e in r.json():
                if e.get("user") == username and (not mac or norm_mac(e.get("mac-address", "")) == norm_mac(mac)):
                    c.delete(f"/rest/ip/hotspot/active/{e['.id']}").raise_for_status()
                    removed += 1
    except (httpx.HTTPError, ValueError, KeyError) as e:
        raise RouterError(f"router request failed: {e}") from e
    return removed
