"""Captive portal: login, guest, sign-up, RADIUS decisions, admin pages."""
import asyncio
import base64
import ipaddress
import logging
import os
import secrets
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlencode

from fastapi import Body, Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from . import appsessions, config, db, directory, routeros, services
from . import security as sec

log = logging.getLogger("portal")
BASE = Path(__file__).parent
templates = Jinja2Templates(directory=str(BASE / "templates"))


def _fmt_time(ts):
    import time
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else ""


def _fmt_bytes(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


templates.env.filters["ftime"] = _fmt_time
templates.env.filters["fbytes"] = _fmt_bytes
templates.env.filters["fmac"] = lambda m: ":".join(m[i:i + 2] for i in range(0, 12, 2)).upper() \
    if m and len(m) == 12 else (m or "Unknown")


async def _housekeeping():
    while True:
        await asyncio.sleep(3600)
        try:
            await asyncio.to_thread(services.purge)
        except Exception:
            log.exception("housekeeping failed")


@asynccontextmanager
async def lifespan(app):
    if not os.environ.get("PORTAL_TESTING"):
        config.require_secrets()
    db.init()
    await asyncio.to_thread(services.purge)
    task = asyncio.create_task(_housekeeping())
    yield
    task.cancel()


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
app.add_middleware(SessionMiddleware, secret_key=config.S.session_secret or "unset",
                   same_site="lax", https_only=config.S.cookie_secure, max_age=3600, session_cookie="portal_session")


HTTPS_GET = ("/", "/signup", "/welcome", "/ca")
HTTPS_POST = {"/login": "/", "/guest": "/", "/signup": "/signup"}


@app.middleware("http")
async def https_only_pages(request: Request, call_next):
    """With PUBLIC_URL set, the pages that carry passwords are only served over HTTPS.
    /internal (FreeRADIUS), /healthz and /ca.crt keep working on plain HTTP."""
    pub = config.S.public_url
    if pub and not is_https(request):
        path, method = request.url.path, request.method
        if method in ("GET", "HEAD") and (path in HTTPS_GET or path.startswith(("/signup/", "/admin", "/member"))):
            query = ("?" + request.url.query) if request.url.query else ""
            return RedirectResponse(pub + path + query, status_code=302)
        if method == "POST" and (path in HTTPS_POST or path.startswith(("/admin", "/member"))):
            back = HTTPS_POST.get(path, "/member" if path.startswith("/member") else "/admin/login")
            return RedirectResponse(pub + back, status_code=303)
    return await call_next(request)


# ---- helpers ---------------------------------------------------------------------------

def trusted_proxies() -> set:
    """The local Caddy (127.0.0.1) plus TRUSTED_PROXIES (Caddy in LXC 101)."""
    return {"127.0.0.1", *config.S.trusted_proxies}


def ip_of(request: Request) -> str:
    """The client's address. Behind trusted proxies (the local Caddy, and Caddy in LXC 101 in front
    of it) walk X-Forwarded-For from the right and take the first address that is not one of them.
    Entries further left were written by the client and are ignored, so they cannot be spoofed."""
    peer = request.client.host if request.client else ""
    trusted = trusted_proxies()
    if peer not in trusted:
        return peer
    hops = [h.strip() for h in request.headers.get("x-forwarded-for", "").split(",") if h.strip()]
    for hop in reversed(hops):
        if hop not in trusted:
            return hop
    return hops[0] if hops else peer


def is_https(request: Request) -> bool:
    """True when the browser's connection was HTTPS: a trusted proxy says so."""
    peer = request.client.host if request.client else ""
    proto = request.headers.get("x-forwarded-proto", "").split(",")[-1].strip().lower()
    return peer in trusted_proxies() and proto == "https"


WAITING = "Your sign-up is still waiting for an administrator to approve it."


def signup_waiting(username: str) -> bool:
    with db.conn() as c:
        return c.execute("SELECT 1 FROM signups WHERE username=? AND status='pending'",
                         (username,)).fetchone() is not None


def pending_hint(username: str, password: str) -> str:
    """Tell a user whose sign-up is still waiting that this is why login fails.
    Only shown when the password matches the one in the request, so names cannot be probed."""
    with db.conn() as c:
        r = c.execute("SELECT password_enc FROM signups WHERE username=? AND status='pending'",
                      (username,)).fetchone()
    if r and r["password_enc"]:
        try:
            if sec.eq(sec.decrypt(r["password_enc"]), password):
                return WAITING
        except Exception:
            return ""
    return ""


_cert_cache: dict = {}


def cert_warning() -> str:
    """Admin banner text when the HTTPS certificate for PUBLIC_URL is close to expiry, expired or
    unreadable; empty otherwise. Renewal needs internet access, so a long LTE outage can let it lapse."""
    s = config.S
    if not s.public_url:
        return ""
    host = s.public_url.split("://", 1)[1]
    try:
        key = (s.cert_file, os.stat(s.cert_file).st_mtime_ns)
        if _cert_cache.get("key") != key:
            from cryptography import x509
            with open(s.cert_file, "rb") as f:
                cert = x509.load_pem_x509_certificate(f.read())  # first certificate = the site's own
            _cert_cache.update(key=key, not_after=cert.not_valid_after_utc)
        not_after = _cert_cache["not_after"]
    except (OSError, ValueError):
        return (f"Cannot read the HTTPS certificate for {host} ({s.cert_file}), so its expiry date is unknown. "
                "Check that deploy/https-setup.sh has run.")
    left = not_after - datetime.now(timezone.utc)
    date = not_after.strftime("%d %b %Y")
    if left.total_seconds() <= 0:
        return (f"The HTTPS certificate for {host} expired on {date}. Phones now show a security warning "
                "on the login page. Give the portal machine internet access and run: certbot renew")
    if left.days < s.cert_warn_days:
        when = "today" if left.days == 0 else f"in {left.days} day{'s' if left.days != 1 else ''}"
        return (f"The HTTPS certificate for {host} expires {when} ({date}). Renewal is automatic but needs "
                "internet access on the portal machine; check it with: certbot renew --dry-run")
    return ""


templates.env.globals["cert_warning"] = cert_warning


def render(request: Request, name: str, status: int = 200, **ctx):
    return templates.TemplateResponse(request, name, ctx, status_code=status)


def notice(request: Request, title: str, text: str, status: int = 200, back: str = "/"):
    return render(request, "notice.html", status, title=title, text=text, back=back)


def member_notice(request: Request, title: str, text: str, status: int = 200):
    return notice(request, title, text, status, back="/member/login")


def admin_notice(request: Request, title: str, text: str, status: int = 200):
    return notice(request, title, text, status, back="/admin/login")


def issue_token(username: str, tier: str, mac: str) -> str:
    token = sec.new_token()
    t = db.now()
    with db.conn() as c:
        c.execute("INSERT INTO login_tokens(token_hash, username, tier, mac, created_at, expires_at) "
                  "VALUES(?,?,?,?,?,?)", (sec.hash_token(token), username, tier, mac, t, t + config.S.token_ttl))
    return token


def handoff(request: Request, username: str, token: str, tier: str):
    """Pass the one-time token to the router. From an HTTPS page this is a plain link (GET):
    browsers warn before submitting a form from HTTPS to the router's HTTP address, but not
    before following a link. The token is single-use, bound to the MAC and valid for 60 seconds.
    Members then land on their dashboard with a separate one-use ticket; guests on /welcome."""
    s = config.S
    landing = s.landing_guest
    if tier != "guest":
        ticket = sec.new_token()
        now = db.now()
        with db.conn() as c:
            c.execute("INSERT INTO member_tickets(token_hash, username, created_at, expires_at) VALUES(?,?,?,?)",
                      (sec.hash_token(ticket), username, now, now + 90))
        landing = s.member_portal_url.rstrip("/") + "/member/claim?ticket=" + quote(ticket)
    url = ""
    if s.handoff_method == "get":
        url = s.hotspot_login_url + "?" + urlencode({"username": username, "password": token, "dst": landing})
    return render(request, "handoff.html", action=s.hotspot_login_url, url=url,
                  username=username, token=token, landing=landing)


def locked(u: str, ip: str) -> bool:
    """Lockout is per user AND address, so a stranger cannot lock someone else out. A much higher
    per-user ceiling still stops a guessing run spread over many addresses."""
    return sec.LIMITER.count(f"fail:{u}:{ip}", 300) >= 5 or sec.LIMITER.count(f"failany:{u}", 300) >= 30


def record_fail(u: str, ip: str) -> None:
    sec.LIMITER.add(f"fail:{u}:{ip}")
    sec.LIMITER.add(f"failany:{u}")


def clear_fail(u: str, ip: str) -> None:
    sec.LIMITER.reset(f"fail:{u}:{ip}")


def tier_attrs(tier: str) -> dict:
    s = config.S
    if tier == "guest":
        secs, idle = s.guest_seconds, s.guest_idle
    elif tier == "admin":
        secs, idle = 0, 0
    else:
        secs, idle = s.member_seconds, s.member_idle
    reply = {"control:Auth-Type": "Accept", "reply:Mikrotik-Group": tier}
    if secs:
        reply["reply:Session-Timeout"] = secs
    if idle:
        reply["reply:Idle-Timeout"] = idle
    if tier == "internet" and s.internet_rate:
        reply["reply:Mikrotik-Rate-Limit"] = s.internet_rate
    return reply


# ---- public pages ----------------------------------------------------------------------

@app.get("/healthz")
def healthz():
    with db.conn() as c:
        c.execute("SELECT 1").fetchone()
    return {"status": "ok"}


@app.get("/", response_class=HTMLResponse)
def index(request: Request, mac: str = "", err: str = ""):
    return render(request, "index.html", mac=sec.norm_mac(mac), router_error=bool(err), error="")


@app.post("/login")
def login(request: Request, username: str = Form(""), password: str = Form(""), mac: str = Form("")):
    ip, m, u = ip_of(request), sec.norm_mac(mac), username.strip().lower()[:64]
    if not m:
        return notice(request, "Open a website first",
                      "Disconnect and reconnect to the Wi-Fi, then open any http:// website "
                      "(for example neverssl.com) so the router can send you here.", 400)
    if not (sec.LIMITER.allow(f"login:ip:{ip}", 20, 60) and sec.LIMITER.allow(f"login:mac:{m}", 20, 60)):
        return notice(request, "Too many attempts", "Wait a minute, then try again.", 429)
    if locked(u, ip):
        return notice(request, "Account locked for a few minutes",
                      "Too many wrong passwords. Try again in 5 minutes.", 429)
    try:
        groups = directory.authenticate(u, password)
    except directory.DirectoryError:
        log.exception("directory error during login")
        return notice(request, "Login service unavailable", "Tell the administrator.", 503)
    if groups is None:
        hint = pending_hint(u, password)
        if hint:
            return render(request, "index.html", 403, mac=m, router_error=False, error=hint)
        record_fail(u, ip)
        with db.conn() as c:
            db.audit(c, ip, "login-failed", u)
        return render(request, "index.html", 401, mac=m, router_error=False,
                      error="Wrong username or password.")
    tier = directory.tier_for(groups)
    if is_suspended(u):  # whatever groups the account holds right now
        return render(request, "index.html", 403, mac=m, router_error=False,
                      error="This account is suspended. Ask the administrator.")
    if tier is None:  # a half-finished approval has the password but not the groups yet
        return render(request, "index.html", 403, mac=m, router_error=False,
                      error=WAITING if signup_waiting(u) else "This account is not active yet.")
    clear_fail(u, ip)
    token = issue_token(u, tier, m)
    with db.conn() as c:
        db.audit(c, ip, "login", u, tier)
    return handoff(request, u, token, tier)


@app.post("/guest")
def guest(request: Request, mac: str = Form("")):
    ip, m = ip_of(request), sec.norm_mac(mac)
    if not m:
        return notice(request, "Open a website first",
                      "Open any http:// website so the router can send you here.", 400)
    if not sec.LIMITER.allow(f"guest:ip:{ip}", 10, 60):
        return notice(request, "Too many attempts", "Wait a minute, then try again.", 429)
    t = db.now()
    username = "guest-" + secrets.token_hex(3)
    with db.conn() as c:
        c.execute("BEGIN IMMEDIATE")
        n = c.execute("SELECT COUNT(*) FROM guest_vouchers WHERE mac=? AND created_at>?",
                      (m, t - 86400)).fetchone()[0]
        if n >= config.S.guest_per_day:
            return notice(request, "Guest limit reached",
                          "This device has used its guest sessions for today. Sign up for an account.", 429)
        c.execute("INSERT INTO guest_vouchers(username, mac, created_at, expires_at) VALUES(?,?,?,?)",
                  (username, m, t, t + config.S.guest_seconds))
        db.audit(c, ip, "guest", username, m)
    return handoff(request, username, issue_token(username, "guest", m), "guest")


@app.get("/signup", response_class=HTMLResponse)
def signup_form(request: Request):
    return render(request, "signup.html", errors=[], v={})


@app.post("/signup")
def signup_post(request: Request, username: str = Form(""), email: str = Form(""), phone: str = Form(""),
                password: str = Form(""), password2: str = Form("")):
    ip = ip_of(request)
    u, email, phone = username.strip().lower(), email.strip(), phone.strip()
    if not sec.LIMITER.allow(f"signup:ip:{ip}", 5, 3600):
        return notice(request, "Too many requests", "Try again later.", 429)
    errors = []
    if not sec.valid_signup_username(u):
        errors.append("Username: 3-24 characters, starting with a letter; use letters, digits, . _ - only.")
    if not sec.valid_email(email):
        errors.append("Enter a valid email address.")
    if not sec.valid_phone(phone):
        errors.append("Enter a valid phone number (7-15 digits).")
    if not (10 <= len(password) <= 128):
        errors.append("Password: at least 10 characters.")
    elif password.lower() == u:
        errors.append("The password cannot be your username.")
    if password != password2:
        errors.append("The two passwords do not match.")
    if not errors:
        try:
            taken = directory.user_exists(u)
        except directory.DirectoryError:
            return notice(request, "Sign-up unavailable", "Tell the administrator.", 503)
        sid = secrets.token_urlsafe(12)
        if not taken:
            try:
                with db.conn() as c:
                    c.execute("INSERT INTO signups(id, username, email, phone, password_enc, created_at) "
                              "VALUES(?,?,?,?,?,?)", (sid, u, email, phone, sec.encrypt(password), db.now()))
                    db.audit(c, ip, "signup", u)
            except sqlite3.IntegrityError:
                taken = True
        if taken:
            errors.append("That username is not available.")
        else:
            return RedirectResponse(f"/signup/{sid}", status_code=303)
    return render(request, "signup.html", 400, errors=errors, v={"username": u, "email": email, "phone": phone})


@app.get("/signup/{sid}", response_class=HTMLResponse)
def signup_status(request: Request, sid: str):
    with db.conn() as c:
        r = c.execute("SELECT username, status, reason FROM signups WHERE id=?", (sid[:40],)).fetchone()
    if not r:
        return notice(request, "Request not found", "It may have been removed.", 404)
    return render(request, "signup_status.html", r=r)


@app.get("/ca", response_class=HTMLResponse)
def ca_page(request: Request):
    return render(request, "ca.html", ca_url=config.base_url(config.S) + "/ca")


@app.get("/welcome", response_class=HTMLResponse)
def welcome(request: Request):
    """Where the router sends people after login. Served by the portal itself, so it opens
    without a certificate warning even before the network's CA certificate is installed."""
    with db.conn() as c:
        row = c.execute("SELECT username, tier FROM sessions WHERE ip=? AND stop_at IS NULL AND updated_at>? "
                        "ORDER BY updated_at DESC LIMIT 1", (ip_of(request), db.now() - 3600)).fetchone()
    s = config.S
    return render(request, "welcome.html", who=row["username"] if row else "", tier=row["tier"] if row else "",
                  dashboard_url=s.member_portal_url + "/member", guest_jellyfin_url=s.guest_jellyfin_url, guest_user=s.guest_jellyfin_user, guest_password=s.guest_jellyfin_password, ca_url=config.base_url(s) + "/ca",
                  welcome_url=config.base_url(s) + "/welcome", guest_hours=f"{s.guest_seconds / 3600:g}")


@app.get("/ca.crt")
def ca_file():
    if not Path(config.S.ca_file).is_file():
        raise HTTPException(404, "CA certificate is not installed on the portal")
    return FileResponse(config.S.ca_file, media_type="application/x-x509-ca-cert", filename="media-lan-ca.crt")


# ---- FreeRADIUS callbacks (source address + password) ------------------------------------

def radius_guard(request: Request) -> None:
    s = config.S
    ok_ip = ip_of(request) == s.radius_ip
    ok_pw = False
    auth = request.headers.get("authorization", "")
    if auth.startswith("Basic "):
        try:
            user, _, pw = base64.b64decode(auth[6:]).decode().partition(":")
            ok_pw = sec.eq(user, s.radius_user) and sec.eq(pw, s.radius_pass) and bool(s.radius_pass)
        except Exception:
            ok_pw = False
    if not (ok_ip and ok_pw):
        raise HTTPException(403, "forbidden")


def attr(body: dict, name: str, default=""):
    """FreeRADIUS sends {"Name": {"type": "...", "value": ["x"]}}; accept plain values too."""
    v = body.get(name)
    if isinstance(v, dict):
        v = v.get("value")
    if isinstance(v, list):
        v = v[0] if v else None
    return default if v is None else v


@app.post("/internal/radius/authorize")
def radius_authorize(body: dict = Body(...), _: None = Depends(radius_guard)):
    user = str(attr(body, "User-Name")).strip().lower()
    secret = str(attr(body, "User-Password"))
    mac = sec.norm_mac(str(attr(body, "Calling-Station-Id")))
    t = db.now()
    with db.conn() as c:
        row = c.execute("SELECT * FROM login_tokens WHERE token_hash=? AND username=?",
                        (sec.hash_token(secret), user)).fetchone()
        good = bool(row and not row["used_at"] and row["expires_at"] >= t and mac and row["mac"] == mac)
        if good:  # single use: only one request can flip used_at
            good = c.execute("UPDATE login_tokens SET used_at=? WHERE token_hash=? AND used_at IS NULL",
                             (t, row["token_hash"])).rowcount == 1
        db.audit(c, "radius", "accept" if good else "reject", user, mac)
    if not good:
        return JSONResponse({}, status_code=401)
    reply = tier_attrs(row["tier"])
    # RADIUS Class is echoed by the NAS in accounting, binding the session to this exact ticket.
    reply["reply:Class"] = row["token_hash"]
    return reply


STATUS = {1: "Start", 2: "Stop", 3: "Interim-Update"}


def _octets(body: dict, low: str, high: str) -> int:
    try:
        return int(attr(body, low, 0)) + (int(attr(body, high, 0)) << 32)
    except (TypeError, ValueError):
        return 0


@app.post("/internal/radius/accounting")
def radius_accounting(body: dict = Body(...), _: None = Depends(radius_guard)):
    status = attr(body, "Acct-Status-Type")
    status = STATUS.get(int(status), status) if str(status).isdigit() else status
    sid = str(attr(body, "Acct-Session-Id"))
    if status not in ("Start", "Stop", "Interim-Update") or not sid:
        return {}
    user = str(attr(body, "User-Name")).lower()
    mac = sec.norm_mac(str(attr(body, "Calling-Station-Id")))
    ip = str(attr(body, "Framed-IP-Address"))
    # RADIUS counts from the router port: Input = sent by the device (upload), Output = to it (download)
    bin_, bout = _octets(body, "Acct-Input-Octets", "Acct-Input-Gigawords"), \
        _octets(body, "Acct-Output-Octets", "Acct-Output-Gigawords")
    t = db.now()
    try:
        delay = max(0, min(int(attr(body, "Acct-Delay-Time", 0)), 86400))
    except (TypeError, ValueError):
        delay = 0
    event_time = t - delay
    with db.conn() as c:
        existing = c.execute("SELECT * FROM sessions WHERE acct_session_id=?", (sid,)).fetchone()
        if (existing and status == "Start" and existing["stop_at"] is not None
                and event_time > existing["stop_at"]):
            # The router numbers sessions again from a low value after a reboot.
            c.execute("DELETE FROM sessions WHERE acct_session_id=?", (sid,))
            existing = None
        if existing:
            # A Stop is terminal, even if its Acct-Delay-Time makes it older than the last Interim.
            if existing["stop_at"] is not None:
                return {}
            if event_time < existing["updated_at"] and status != "Stop":
                return {}
            tier_value = existing["tier"] or ""
            started = existing["start_at"]
        else:
            class_id = str(attr(body, "Class")).strip()
            token = None
            if class_id and len(class_id) == 64 and all(ch in "0123456789abcdef" for ch in class_id.lower()):
                token = c.execute(
                    "SELECT tier FROM login_tokens WHERE token_hash=? AND username=? AND mac=? "
                    "AND used_at IS NOT NULL", (class_id, user, mac)).fetchone()
            if token is None:
                token = c.execute(
                    "SELECT tier FROM login_tokens WHERE username=? AND mac=? AND used_at IS NOT NULL "
                    "AND used_at<=? ORDER BY used_at DESC LIMIT 1", (user, mac, event_time)).fetchone()
            tier_value = token["tier"] if token else ""
            started = event_time
        stop_time = event_time if status == "Stop" else None
        if existing:
            if status == "Stop" and event_time < existing["updated_at"]:
                # Delayed Stop still closes the session; do not roll counters or update time backwards.
                c.execute(
                    "UPDATE sessions SET stop_at=?, bytes_in=MAX(bytes_in,?), bytes_out=MAX(bytes_out,?) "
                    "WHERE acct_session_id=? AND stop_at IS NULL",
                    (event_time, bin_, bout, sid))
            else:
                c.execute(
                    "UPDATE sessions SET bytes_in=?, bytes_out=?, updated_at=?, ip=COALESCE(NULLIF(?, ''), ip), "
                    "stop_at=CASE WHEN ?='Stop' THEN ? ELSE stop_at END "
                    "WHERE acct_session_id=? AND stop_at IS NULL AND updated_at<=?",
                    (bin_, bout, event_time, ip, status, stop_time, sid, event_time))
        else:
            c.execute(
                "INSERT INTO sessions(acct_session_id, username, mac, ip, tier, start_at, stop_at, "
                "bytes_in, bytes_out, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (sid, user, mac, ip, tier_value, started, stop_time, bin_, bout, event_time))
    return {}



# ---- member dashboard ------------------------------------------------------------------

def catalogue() -> list:
    """(name, what it is for, URL) for every app the dashboard can list; blank URLs are hidden."""
    s = config.S
    return [
        ("Jellyfin", "Films and TV", s.jellyfin_url),
        ("Navidrome", "Music", s.navidrome_url),
        ("Audiobookshelf", "Audiobooks and podcasts", s.audiobookshelf_url),
        ("Kavita", "Books and comics", s.kavita_url),
        ("Immich", "Photo backup", s.immich_url),
        ("Nextcloud", "Files", s.nextcloud_url),
    ]

# The member page and the admin pages share one session cookie (same host), so each side only
# ever adds or removes its own keys: signing in or out of one must not end the other.
MEMBER_KEYS = ("member", "member_csrf", "member_flash")
ADMIN_KEYS = ("admin", "csrf", "admin_flash")


def flash(request: Request, side: str, text: str) -> None:
    """One-time message for the next page. Kept in the signed session cookie rather than the URL,
    so a link cannot put its own words on a portal page."""
    request.session[f"{side}_flash"] = str(text)[:500]


def take_flash(request: Request, side: str) -> str:
    return request.session.pop(f"{side}_flash", "")


def end_session(request: Request, keys: tuple) -> None:
    for k in keys:
        request.session.pop(k, None)


def _member_user(request: Request, csrf=None):
    """Validate the HTTPS portal session and re-check current LLDAP membership."""
    if config.S.admin_via_proxy and not is_https(request):
        return None, None, member_notice(request, "HTTPS required", "Open the member portal through its HTTPS address.", 403)
    username = request.session.get("member")
    if not username:
        return None, None, RedirectResponse("/member/login", status_code=303)
    if csrf is not None and not sec.eq(csrf, request.session.get("member_csrf", "")):
        return None, None, member_notice(request, "Page expired", "Reload the page and try again.", 403)
    try:
        groups = directory.groups_of(username)
    except directory.DirectoryError:
        return None, None, member_notice(request, "Account service unavailable", "Please try again shortly.", 503)
    if not ({"media_members", "media_admin"} & groups):
        end_session(request, MEMBER_KEYS)
        return None, None, member_notice(request, "Access withdrawn", "This account no longer has member access.", 403)
    return username, groups, None


@app.get("/member/claim")
def member_claim(request: Request, ticket: str = ""):
    if config.S.admin_via_proxy and not is_https(request):
        return member_notice(request, "HTTPS required", "Open the member portal through its HTTPS address.", 403)
    if not ticket or len(ticket) > 128:
        return member_notice(request, "Invalid sign-in", "Sign in on the member page instead.", 400)
    hashed = sec.hash_token(ticket)
    with db.conn() as c:
        row = c.execute("SELECT username FROM member_tickets WHERE token_hash=? AND expires_at>=?",
                        (hashed, db.now())).fetchone()
    if not row:
        return member_notice(request, "Sign-in expired", "Sign in on the member page instead.", 401)
    try:
        groups = directory.groups_of(row["username"])
    except directory.DirectoryError:
        return member_notice(request, "Account service unavailable", "Please try again shortly.", 503)
    if not ({"media_members", "media_admin"} & groups):
        return member_notice(request, "Access withdrawn", "This account no longer has member access.", 403)
    with db.conn() as c:
        claimed = c.execute("DELETE FROM member_tickets WHERE token_hash=? AND expires_at>=? RETURNING username",
                            (hashed, db.now())).fetchone()
    if not claimed:
        return member_notice(request, "Sign-in already used", "Sign in on the member page instead.", 401)
    end_session(request, MEMBER_KEYS)
    request.session.update({"member": claimed["username"], "member_csrf": secrets.token_urlsafe(24)})
    return RedirectResponse("/member", status_code=303)


@app.get("/member", response_class=HTMLResponse)
def member_dashboard(request: Request):
    username, groups, resp = _member_user(request)
    if resp:
        return resp
    with db.conn() as c:
        sessions = c.execute(
            "SELECT mac, ip, tier, start_at, updated_at, bytes_in, bytes_out FROM sessions "
            "WHERE username=? AND stop_at IS NULL AND updated_at>? ORDER BY updated_at DESC",
            (username, db.now() - 7200)).fetchall()
    available = [{"name": n, "what": w, "url": u} for n, w, u in catalogue() if u]
    here = ip_of(request)
    return render(request, "member_dashboard.html", username=username, groups=groups,
                  csrf=request.session["member_csrf"], sessions=sessions, services=available, here=here,
                  msg=take_flash(request, "member"))


@app.post("/member/sessions/disconnect")
def member_disconnect(request: Request, csrf: str = Form(""), mac: str = Form(""), confirm: str = Form("")):
    username, groups, resp = _member_user(request, csrf)
    if resp:
        return resp
    mac = sec.norm_mac(mac)
    if not mac:
        return member_notice(request, "Invalid device", "The device address is invalid.", 400)
    with db.conn() as c:
        own = c.execute("SELECT ip FROM sessions WHERE username=? AND mac=? AND stop_at IS NULL "
                        "AND updated_at>?", (username, mac, db.now() - 7200)).fetchall()
    if not own:
        return member_notice(request, "Device not found", "That device has no current session on your account.", 404)
    if confirm != "1" and any(r["ip"] == ip_of(request) for r in own):
        # the phone in your hand: disconnecting it ends its Wi-Fi access, so ask first
        return render(request, "member_confirm.html", csrf=request.session["member_csrf"], mac=mac)
    try:
        removed = routeros.kick(username, mac)
        msg = f"Disconnected {removed} device session(s)." if removed else "The router no longer shows that device as connected."
    except routeros.RouterError as e:
        msg = f"Could not disconnect the device: {e}"
    flash(request, "member", msg)
    return RedirectResponse("/member", status_code=303)


@app.post("/member/logout")
def member_logout(request: Request, csrf: str = Form("")):
    if not sec.eq(csrf, request.session.get("member_csrf", "")):
        return member_notice(request, "Page expired", "Reload the page and try again.", 403)
    end_session(request, MEMBER_KEYS)
    return RedirectResponse("/member/login?out=1", status_code=303)


@app.get("/member/login", response_class=HTMLResponse)
def member_login_form(request: Request, out: str = ""):
    """Sign-in for members who are already online: the Wi-Fi login page (and its one-use ticket)
    only appears when the router intercepts a device, so this is the way back to the member page."""
    if config.S.admin_via_proxy and not is_https(request):
        return member_notice(request, "HTTPS required", "Open the member portal through its HTTPS address.", 403)
    if request.session.get("member"):
        return RedirectResponse("/member", status_code=303)
    return render(request, "member_login.html", error="", signed_out=out == "1")


@app.post("/member/login")
def member_login(request: Request, username: str = Form(""), password: str = Form("")):
    if config.S.admin_via_proxy and not is_https(request):
        return member_notice(request, "HTTPS required", "Open the member portal through its HTTPS address.", 403)
    ip, u = ip_of(request), username.strip().lower()[:64]
    if not sec.LIMITER.allow(f"memberlogin:{ip}", 20, 60):
        return member_notice(request, "Too many attempts", "Wait a minute, then try again.", 429)
    if locked(u, ip):
        return member_notice(request, "Account locked for a few minutes",
                             "Too many wrong passwords. Try again in 5 minutes.", 429)
    try:
        groups = directory.authenticate(u, password)
    except directory.DirectoryError:
        log.exception("directory error during member login")
        return member_notice(request, "Account service unavailable", "Please try again shortly.", 503)
    if groups is None:
        record_fail(u, ip)
        with db.conn() as c:
            db.audit(c, ip, "member-login-failed", u)
        return render(request, "member_login.html", 401, error="Wrong username or password.", signed_out=False)
    if is_suspended(u) or not ({"media_members", "media_admin"} & groups):
        error = ("This account is suspended. Ask the administrator." if is_suspended(u)
                 else WAITING if signup_waiting(u)
                 else "This account does not have member access yet.")
        return render(request, "member_login.html", 403, error=error, signed_out=False)
    clear_fail(u, ip)
    end_session(request, MEMBER_KEYS)
    request.session.update({"member": u, "member_csrf": secrets.token_urlsafe(24)})
    with db.conn() as c:
        db.audit(c, ip, "member-login", u)
    return RedirectResponse("/member", status_code=303)


# ---- admin pages -----------------------------------------------------------------------

def admin_ip_ok(request: Request) -> bool:
    if config.S.admin_via_proxy and not is_https(request):
        return False  # plain HTTP: admin pages only over HTTPS through Caddy
    try:
        addr = ipaddress.ip_address(ip_of(request))
    except ValueError:
        return False
    if any(addr in n for n in config.S.admin_nets):
        return True
    with db.conn() as c:
        return bool(c.execute("SELECT 1 FROM sessions WHERE ip=? AND tier='admin' AND stop_at IS NULL "
                              "AND updated_at>?", (str(addr), db.now() - 1800)).fetchone())


def admin_guard(request: Request, csrf=None):
    """Return (admin username, None) or (None, response to send instead)."""
    if not admin_ip_ok(request):
        return None, notice(request, "Not allowed", "Admin pages open only from an administrator device.", 403)
    user = request.session.get("admin")
    if not user:
        return None, RedirectResponse("/admin/login", status_code=303)
    if csrf is not None and not sec.eq(csrf, request.session.get("csrf", "")):
        return None, admin_notice(request, "Page expired", "Go back, reload the page and try again.", 403)
    # the session cookie lasts an hour; LLDAP decides on every request, so removing someone from
    # media_admin (or suspending them) takes effect at once
    try:
        groups = directory.groups_of(user)
    except directory.DirectoryError:
        log.exception("directory error checking admin %s", user)
        return None, admin_notice(request, "Directory unavailable", "LLDAP did not answer. Try again shortly.", 503)
    if "media_admin" not in groups:
        end_session(request, ADMIN_KEYS)
        with db.conn() as c:
            db.audit(c, user, "admin-access-withdrawn", "", ip_of(request))
        return None, admin_notice(request, "Admin access withdrawn", "This account is no longer an administrator.", 403)
    return user, None


@app.get("/admin/login", response_class=HTMLResponse)
def admin_login_form(request: Request):
    if not admin_ip_ok(request):
        return notice(request, "Not allowed", "Admin pages open only from an administrator device.", 403)
    return render(request, "admin_login.html", error="")


@app.post("/admin/login")
def admin_login(request: Request, username: str = Form(""), password: str = Form("")):
    if not admin_ip_ok(request):
        return notice(request, "Not allowed", "Admin pages open only from an administrator device.", 403)
    u = username.strip().lower()[:64]
    if not sec.LIMITER.allow(f"adminlogin:{ip_of(request)}", 10, 300) or locked(u, ip_of(request)):
        return admin_notice(request, "Too many attempts", "Wait 5 minutes.", 429)
    try:
        groups = directory.authenticate(u, password)
    except directory.DirectoryError:
        return admin_notice(request, "Directory unavailable", "LLDAP did not answer.", 503)
    if groups is None or "media_admin" not in groups:
        record_fail(u, ip_of(request))
        with db.conn() as c:
            db.audit(c, ip_of(request), "admin-login-failed", u)
        return render(request, "admin_login.html", 401, error="Wrong username or password, or not an admin.")
    end_session(request, ADMIN_KEYS)
    request.session.update({"admin": u, "csrf": secrets.token_urlsafe(16)})
    with db.conn() as c:
        db.audit(c, u, "admin-login", "", ip_of(request))
    return RedirectResponse("/admin/signups", status_code=303)


@app.post("/admin/logout")
def admin_logout(request: Request, csrf: str = Form("")):
    if not sec.eq(csrf, request.session.get("csrf", "")):
        return admin_notice(request, "Page expired", "Reload the page and try again.", 403)
    end_session(request, ADMIN_KEYS)
    return RedirectResponse("/admin/login", status_code=303)


@app.get("/admin/signups", response_class=HTMLResponse)
def admin_signups(request: Request):
    user, resp = admin_guard(request)
    if resp:
        return resp
    with db.conn() as c:
        pending = c.execute("SELECT * FROM signups WHERE status='pending' ORDER BY created_at").fetchall()
        done = c.execute("SELECT * FROM signups WHERE status!='pending' ORDER BY decided_at DESC LIMIT 20").fetchall()
    flagged = {r["id"] for r in pending if r["email"].strip().lower() in config.S.protected_emails}
    return render(request, "admin_signups.html", admin=user, csrf=request.session["csrf"],
                  pending=pending, done=done, flagged=flagged, msg=take_flash(request, "admin"))


@app.post("/admin/signups/{sid}/approve")
def admin_approve(request: Request, sid: str, csrf: str = Form(""), internet: str = Form("")):
    user, resp = admin_guard(request, csrf)
    if resp:
        return resp
    err = services.approve(sid[:40], user, bool(internet))
    if err:
        flash(request, "admin", err)
    return RedirectResponse("/admin/signups", status_code=303)


@app.post("/admin/signups/{sid}/reject")
def admin_reject(request: Request, sid: str, csrf: str = Form(""), reason: str = Form("")):
    user, resp = admin_guard(request, csrf)
    if resp:
        return resp
    err = services.reject(sid[:40], user, reason.strip() or "rejected")
    if err:
        flash(request, "admin", err)
    return RedirectResponse("/admin/signups", status_code=303)


@app.get("/admin/users", response_class=HTMLResponse)
def admin_users(request: Request):
    user, resp = admin_guard(request)
    if resp:
        return resp
    try:
        users, error = directory.list_users(), ""
    except directory.DirectoryError as e:
        users, error = [], str(e)
    with db.conn() as c:
        contacts = {r["username"]: r for r in c.execute("SELECT username, email, phone FROM signups "
                                                         "WHERE status='approved'")}
        held = {r["username"]: r for r in c.execute("SELECT * FROM suspensions")}
    service = {u["id"] for u in users if is_service_account(u["id"], u["groups"])}
    return render(request, "admin_users.html", admin=user, csrf=request.session["csrf"], users=users,
                  contacts=contacts, held=held, service=service, error=error, msg=take_flash(request, "admin"))


def _disconnect(admin: str, name: str) -> str:
    """End the user's live Wi-Fi sessions so an access change applies now, not at next login."""
    try:
        n = routeros.kick(name)
    except routeros.RouterError as e:
        return f" Live sessions were not disconnected ({e}); the change applies at their next login."
    if n:
        with db.conn() as c:
            db.audit(c, admin, "kick", name, "all devices")
        return f" Disconnected {n} live session(s)."
    return ""


def is_suspended(username: str) -> bool:
    with db.conn() as c:
        return c.execute("SELECT 1 FROM suspensions WHERE username=?", (username,)).fetchone() is not None


def is_service_account(name: str, groups) -> bool:
    """LLDAP's own accounts and the read-only accounts Authelia and Jellyfin sign in with.
    They are managed in LLDAP, never here: deleting or resetting one would break single sign-on."""
    return name == "admin" or name == config.S.ldap_bind_user or any(g.startswith("lldap_") for g in groups)


def _user_action(request: Request, name: str, csrf: str, fn):
    user, resp = admin_guard(request, csrf)
    if resp:
        return resp
    if not sec.valid_login_username(name) or name == user or name in ("admin", config.S.ldap_bind_user):
        return notice(request, "Not allowed", "That account cannot be changed here.", 403)
    try:
        if is_service_account(name, directory.groups_of(name)):
            return notice(request, "Not allowed", "That is a service account. Change it in LLDAP.", 403)
        msg = fn(user, name) or "Done."
    except directory.DirectoryError as e:
        msg = f"Failed: {e}"
    flash(request, "admin", msg)
    return RedirectResponse("/admin/users", status_code=303)


@app.post("/admin/users/{name}/internet")
def admin_internet(request: Request, name: str, csrf: str = Form(""), on: str = Form("0")):
    def run(admin, n):
        if is_suspended(n):  # the saved groups are what Restore access gives back; do not bypass them
            return "This account is suspended. Restore access first, then change its internet access."
        (directory.add_to_group if on == "1" else directory.remove_from_group)(n, "media_internet")
        with db.conn() as c:
            db.audit(c, admin, "internet-on" if on == "1" else "internet-off", n)
        return ("Internet allowed." if on == "1" else "Internet removed.") + _disconnect(admin, n)
    return _user_action(request, name, csrf, run)


@app.post("/admin/users/{name}/password")
def admin_password(request: Request, name: str, csrf: str = Form(""), new_password: str = Form("")):
    def run(admin, n):
        if not 10 <= len(new_password) <= 128:
            return "Password must be 10-128 characters."
        directory.set_password(n, new_password)
        problem = ""
        try:
            services.update_navidrome_password(n, new_password)
        except directory.DirectoryError as e:
            problem = str(e)
        with db.conn() as c:
            db.audit(c, admin, "password-reset", n, f"Navidrome not updated: {problem}" if problem else "")
        if problem:
            return ("The sign-in password was changed, but the Navidrome (music app) password was not: "
                    f"{problem}. Reset it again once Navidrome is reachable.")
    return _user_action(request, name, csrf, run)


MEDIA_GROUPS = ("media_members", "media_internet", "media_admin")


@app.post("/admin/users/{name}/suspend")
def admin_suspend(request: Request, name: str, csrf: str = Form(""), reason: str = Form("")):
    def run(admin, n):
        with db.conn() as c:
            held = c.execute("SELECT prev_groups FROM suspensions WHERE username=?", (n,)).fetchone()
        if held:
            have = [g for g in held["prev_groups"].split(",") if g in MEDIA_GROUPS]
        else:
            have = [g for g in MEDIA_GROUPS if g in directory.groups_of(n)]
            if "media_admin" in have:
                return "Admin accounts cannot be suspended here. Remove the admin group in LLDAP first."
            if not have:
                return "That user has no media access to suspend."
            # Rotate the native password first; if that fails, leave LLDAP access unchanged.
            services.suspend_navidrome(n)
            with db.conn() as c:
                c.execute("INSERT INTO suspensions(username, prev_groups, by_admin, reason, created_at) "
                          "VALUES(?,?,?,?,?)", (n, ",".join(have), admin, reason.strip()[:200], db.now()))
                db.audit(c, admin, "suspend", n, ",".join(have))
        current = directory.groups_of(n)
        for g in have:
            if g in current:
                directory.remove_from_group(n, g)
        done, problems = appsessions.end_sessions(n)  # open app sessions end now, not when they expire
        if done or problems:
            with db.conn() as c:
                db.audit(c, admin, "app-signout", n, ("ok: " + ", ".join(done) if done else "")
                         + ("; failed: " + "; ".join(problems) if problems else ""))
        apps = (f" Signed out of {', '.join(done)}." if done else "") + (
            f" NOT signed out of {'; '.join(problems)}: press Suspend again once it is reachable."
            if problems else "")
        if config.S.immich_url:
            apps += " Immich cannot be signed out from here."
        try:
            k = routeros.kick(n)
            return f"Suspended. Disconnected {k} Wi-Fi session(s)." + apps
        except routeros.RouterError as e:
            return f"Suspended, but live Wi-Fi sessions were not cut: {e}." + apps
    return _user_action(request, name, csrf, run)


@app.post("/admin/users/{name}/unsuspend")
def admin_unsuspend(request: Request, name: str, csrf: str = Form("")):
    def run(admin, n):
        with db.conn() as c:
            row = c.execute("SELECT prev_groups FROM suspensions WHERE username=?", (n,)).fetchone()
        if not row:
            return "That user is not suspended."
        _, problems = appsessions.allow_again(n)
        if problems:  # nothing else is restored, so they stay fully suspended and Restore can be pressed again
            return (f"{'; '.join(problems)} could not be re-enabled, so nothing was restored yet. "
                    "Press Restore access again once it is reachable.")
        current = directory.groups_of(n)
        for g in row["prev_groups"].split(","):
            if g in MEDIA_GROUPS and g != "media_admin" and g not in current:
                directory.add_to_group(n, g)
        # Restore the user's saved credential only after LLDAP groups are restored.
        note = services.restore_navidrome(n)
        with db.conn() as c:
            c.execute("DELETE FROM suspensions WHERE username=?", (n,))
            db.audit(c, admin, "unsuspend", n, row["prev_groups"])
        return "Access restored." + note
    return _user_action(request, name, csrf, run)


@app.get("/admin/audit", response_class=HTMLResponse)
def admin_audit(request: Request, who: str = "", action: str = ""):
    user, resp = admin_guard(request)
    if resp:
        return resp
    q, args = "SELECT * FROM audit_log WHERE 1=1", []
    if who.strip():
        q += " AND (target=? OR actor=?)"
        args += [who.strip().lower()] * 2
    if action.strip():
        q += " AND action=?"
        args.append(action.strip())
    with db.conn() as c:
        rows = c.execute(q + " ORDER BY id DESC LIMIT 200", args).fetchall()
        actions = [r[0] for r in c.execute("SELECT DISTINCT action FROM audit_log ORDER BY 1")]
    return render(request, "admin_audit.html", admin=user, csrf=request.session["csrf"], rows=rows,
                  actions=actions, who=who, action=action, msg="")


@app.post("/admin/users/{name}/delete")
def admin_delete(request: Request, name: str, csrf: str = Form("")):
    def run(admin, n):
        done, problems = appsessions.end_sessions(n)
        directory.navidrome_delete(n)
        directory.delete_user(n)
        with db.conn() as c:
            c.execute("DELETE FROM navidrome_credentials WHERE username=?", (n,))
            c.execute("DELETE FROM signups WHERE username=?", (n,))
            c.execute("DELETE FROM suspensions WHERE username=?", (n,))
            db.audit(c, admin, "user-deleted", n)
        apps = (f" Signed out of {', '.join(done)}." if done else "") + (
            f" NOT signed out of {'; '.join(problems)}: their open sessions there last until they expire."
            if problems else "")
        return "User deleted from LLDAP and Navidrome." + apps + _disconnect(admin, n)
    return _user_action(request, name, csrf, run)


@app.get("/admin/sessions", response_class=HTMLResponse)
def admin_sessions(request: Request):
    user, resp = admin_guard(request)
    if resp:
        return resp
    with db.conn() as c:
        rows = c.execute("SELECT * FROM sessions WHERE stop_at IS NULL AND updated_at>? "
                         "ORDER BY start_at DESC", (db.now() - 1800,)).fetchall()
    return render(request, "admin_sessions.html", admin=user, csrf=request.session["csrf"], rows=rows,
                  msg=take_flash(request, "admin"))


@app.post("/admin/sessions/kick")
def admin_kick(request: Request, csrf: str = Form(""), username: str = Form(""), mac: str = Form("")):
    user, resp = admin_guard(request, csrf)
    if resp:
        return resp
    try:
        n = routeros.kick(username, mac)
        msg = f"Disconnected {n} session(s)."
        with db.conn() as c:
            db.audit(c, user, "kick", username, mac)
    except routeros.RouterError as e:
        msg = f"Failed: {e}"
    flash(request, "admin", msg)
    return RedirectResponse("/admin/sessions", status_code=303)
