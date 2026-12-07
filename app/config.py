"""Settings, read once from environment variables (systemd EnvironmentFile)."""
import ipaddress
import os
import re
from dataclasses import dataclass, field


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except ValueError:
        return default


@dataclass
class Settings:
    db_path: str = "/var/lib/portal/portal.db"
    session_secret: str = ""
    fernet_key: str = ""
    # LLDAP
    ldap_url: str = "ldap://10.20.0.21:3890"
    ldap_base: str = "dc=media,dc=lan"
    ldap_bind_user: str = "portal"
    ldap_bind_password: str = ""
    lldap_http: str = "http://10.20.0.21:17170"
    # FreeRADIUS -> portal
    radius_user: str = "radius"
    radius_pass: str = ""
    radius_ip: str = ""  # required: RADIUS_CLIENT_IP
    # where phones reach the portal
    portal_address: str = ""   # this machine's LAN address (PORTAL_ADDRESS)
    public_url: str = ""       # e.g. https://portal.webmart.one; empty = plain HTTP on the address
    # router and landing pages
    hotspot_login_url: str = "http://10.20.1.1/login"
    handoff_method: str = ""   # "get" (link) or "post" (form); empty = get with public_url, else post
    # member dashboard; empty = PUBLIC_URL when set, else https://portal.media.lan through LXC 101
    member_portal_url: str = ""
    jellyfin_url: str = ""
    immich_url: str = ""
    nextcloud_url: str = ""
    kavita_url: str = ""
    audiobookshelf_url: str = ""
    guest_jellyfin_url: str = ""   # shown to guests on the welcome page (their limited library)
    guest_jellyfin_user: str = "guest"   # the guest account in Jellyfin (apps/apps.env), shown to guests
    guest_jellyfin_password: str = ""    # empty = not shown; it is public by design
    app_domain: str = ""       # e.g. webmart.one: blank app links below become https://<app>.<domain>
    landing_guest: str = ""    # empty = the portal's own /welcome page
    ca_file: str = "/etc/portal/ca.crt"
    # HTTPS certificate for PUBLIC_URL (copied there by the certbot hook); admin pages warn before it expires
    cert_file: str = "/etc/caddy/certs/portal.crt"
    cert_warn_days: int = 21
    protected_emails: list = field(default_factory=list)  # app admins' addresses: flagged at approval
    admin_nets: list = field(default_factory=list)  # required: ADMIN_NETS
    trusted_proxies: list = field(default_factory=list)  # required: TRUSTED_PROXIES
    # admin pages only through Caddy (HTTPS); the session cookie is HTTPS-only
    admin_via_proxy: bool = True
    cookie_secure: bool = True
    router_url: str = ""
    router_user: str = "portal"
    router_pass: str = ""
    # optional Navidrome account sync
    navidrome_url: str = ""
    navidrome_api_url: str = ""
    navidrome_admin: str = ""
    navidrome_pass: str = ""
    apps_admin: str = ""          # the apps' admin account (apps-setup.sh), to sign suspended people out;
    apps_pass: str = ""           # blank = use NAVIDROME_ADMIN / NAVIDROME_PASS
    jellyfin_api_url: str = ""    # blank = the app's own address above
    kavita_api_url: str = ""
    audiobookshelf_api_url: str = ""
    # tier limits (seconds)
    token_ttl: int = 60
    guest_seconds: int = 7200
    guest_idle: int = 900
    guest_per_day: int = 6
    member_seconds: int = 43200
    member_idle: int = 3600
    internet_rate: str = ""  # e.g. "2M/4M" (upload/download); empty = no limit


def _list(name: str) -> list:
    return [p.strip() for p in _env(name).split(",") if p.strip()]


def _public_url(raw: str) -> str:
    raw = raw.rstrip("/")
    if raw and not re.fullmatch(r"https://[a-z0-9.-]+(:[0-9]{1,5})?", raw):
        raise ValueError("PUBLIC_URL must look like https://portal.example.com")
    return raw


def _app_domain(raw: str) -> str:
    raw = raw.strip().lower()
    if raw and not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", raw):
        raise ValueError("APP_DOMAIN must look like webmart.one")
    return raw


# Setting name -> site name under APP_DOMAIN (the same names as the Caddy snippet and the router).
APP_SITES = {"jellyfin_url": "watch", "navidrome_url": "music", "audiobookshelf_url": "audiobooks",
             "kavita_url": "books", "immich_url": "photos", "guest_jellyfin_url": "watch"}


LAN_PORTAL_URL = "https://portal.media.lan"  # through Caddy in LXC 101 (needs the media CA)


def base_url(s: "Settings") -> str:
    """Where phones open the portal: the public HTTPS name if set, else the plain LAN address."""
    return s.public_url or (f"http://{s.portal_address}" if s.portal_address else "")


def load() -> Settings:
    """Read the environment. Every default lives once, in the Settings class above."""
    d = Settings()
    s = Settings(
        db_path=_env("PORTAL_DB", d.db_path),
        session_secret=_env("SESSION_SECRET"),
        fernet_key=_env("FERNET_KEY"),
        ldap_url=_env("LDAP_URL", d.ldap_url),
        ldap_base=_env("LDAP_BASE", d.ldap_base),
        ldap_bind_user=_env("LDAP_BIND_USER", d.ldap_bind_user),
        ldap_bind_password=_env("LDAP_BIND_PASSWORD"),
        lldap_http=_env("LLDAP_HTTP", d.lldap_http),
        radius_user=_env("RADIUS_USER", d.radius_user),
        radius_pass=_env("RADIUS_PASS"),
        radius_ip=_env("RADIUS_CLIENT_IP"),
        portal_address=_env("PORTAL_ADDRESS"),
        public_url=_public_url(_env("PUBLIC_URL")),
        hotspot_login_url=_env("HOTSPOT_LOGIN_URL", d.hotspot_login_url),
        handoff_method=_env("HANDOFF_METHOD").lower(),
        member_portal_url=_env("MEMBER_PORTAL_URL").rstrip("/"),
        jellyfin_url=_env("JELLYFIN_URL").rstrip("/"),
        immich_url=_env("IMMICH_URL").rstrip("/"),
        nextcloud_url=_env("NEXTCLOUD_URL").rstrip("/"),
        kavita_url=_env("KAVITA_URL").rstrip("/"),
        audiobookshelf_url=_env("AUDIOBOOKSHELF_URL").rstrip("/"),
        guest_jellyfin_url=_env("GUEST_JELLYFIN_URL").rstrip("/"),
        guest_jellyfin_user=_env("GUEST_JELLYFIN_USER", d.guest_jellyfin_user),
        guest_jellyfin_password=_env("GUEST_JELLYFIN_PASSWORD"),
        app_domain=_app_domain(_env("APP_DOMAIN")),
        landing_guest=_env("LANDING_GUEST"),
        ca_file=_env("CA_FILE", d.ca_file),
        cert_file=_env("CERT_FILE", d.cert_file),
        cert_warn_days=int(_env("CERT_WARN_DAYS", str(d.cert_warn_days))),
        protected_emails=[e.lower() for e in _list("PROTECTED_EMAILS")],
        admin_nets=[ipaddress.ip_network(n, strict=False) for n in _list("ADMIN_NETS")],
        trusted_proxies=[str(ipaddress.ip_address(p)) for p in _list("TRUSTED_PROXIES")],
        admin_via_proxy=_env("ADMIN_VIA_PROXY", "1") != "0",
        cookie_secure=_env("COOKIE_SECURE", "1") != "0",
        router_url=_env("ROUTER_URL"),
        router_user=_env("ROUTER_USER", d.router_user),
        router_pass=_env("ROUTER_PASS"),
        navidrome_url=_env("NAVIDROME_URL").rstrip("/"),
        navidrome_api_url=(_env("NAVIDROME_API_URL") or _env("NAVIDROME_URL")).rstrip("/"),
        navidrome_admin=_env("NAVIDROME_ADMIN"),
        navidrome_pass=_env("NAVIDROME_PASS"),
        apps_admin=_env("APPS_ADMIN"),
        apps_pass=_env("APPS_ADMIN_PASS"),
        jellyfin_api_url=_env("JELLYFIN_API_URL").rstrip("/"),
        kavita_api_url=_env("KAVITA_API_URL").rstrip("/"),
        audiobookshelf_api_url=_env("AUDIOBOOKSHELF_API_URL").rstrip("/"),
        token_ttl=_int("TOKEN_TTL", d.token_ttl),
        guest_seconds=_int("GUEST_SECONDS", d.guest_seconds),
        guest_idle=_int("GUEST_IDLE", d.guest_idle),
        guest_per_day=_int("GUEST_PER_DAY", d.guest_per_day),
        member_seconds=_int("MEMBER_SECONDS", d.member_seconds),
        member_idle=_int("MEMBER_IDLE", d.member_idle),
        internet_rate=_env("INTERNET_RATE"),
    )
    if s.handoff_method not in ("get", "post"):
        s.handoff_method = "get" if s.public_url else "post"
    welcome = base_url(s) + "/welcome" if base_url(s) else ""
    s.landing_guest = s.landing_guest or welcome
    if s.app_domain:  # one setting instead of six; a URL set by hand still wins
        for name, site in APP_SITES.items():
            if not getattr(s, name):
                setattr(s, name, f"https://{site}.{s.app_domain}")
    s.member_portal_url = s.member_portal_url or s.public_url or LAN_PORTAL_URL
    return s


S = load()


def require_secrets() -> None:
    """Refuse to start without the secrets and the site-specific security settings.
    The network settings have no defaults on purpose: a default that matched the design
    network could quietly trust the wrong machine on any other network."""
    missing = [n for n, v in {
        "SESSION_SECRET": S.session_secret, "FERNET_KEY": S.fernet_key,
        "LDAP_BIND_PASSWORD": S.ldap_bind_password, "RADIUS_PASS": S.radius_pass,
        "RADIUS_CLIENT_IP": S.radius_ip, "ADMIN_NETS": S.admin_nets, "PORTAL_ADDRESS": S.portal_address,
        "TRUSTED_PROXIES": S.trusted_proxies,
    }.items() if not v]
    if missing:
        raise RuntimeError("missing required settings: " + ", ".join(missing))
