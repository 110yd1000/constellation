"""Approval and rejection of sign-ups. Each step is saved, so a retry resumes where it stopped."""
import logging
import secrets
import threading

from . import config, db, directory, security as sec

log = logging.getLogger("portal.services")
_APPROVAL_LOCK = threading.RLock()


def _stage(sid: str, stage: int) -> int:
    with db.conn() as c:
        c.execute("UPDATE signups SET stage=? WHERE id=?", (stage, sid))
    return stage



def _save_navidrome_password(username: str, password: str, suspended=None) -> None:
    with db.conn() as c:
        current = c.execute("SELECT suspended FROM navidrome_credentials WHERE username=?",
                            (username,)).fetchone()
        flag = int(current["suspended"]) if current and suspended is None else int(bool(suspended))
        c.execute(
            "INSERT INTO navidrome_credentials(username,password_enc,suspended,updated_at) "
            "VALUES(?,?,?,?) ON CONFLICT(username) DO UPDATE SET password_enc=excluded.password_enc, "
            "suspended=excluded.suspended, updated_at=excluded.updated_at",
            (username, sec.encrypt(password), flag, db.now()))


def update_navidrome_password(username: str, password: str) -> None:
    """Synchronise a password reset without re-enabling a suspended native account.

    Members approved before credentials were tracked have no saved row: their Navidrome account
    (if it exists) is simply updated and tracked from now on."""
    if not config.S.navidrome_api_url:
        return
    with db.conn() as c:
        row = c.execute("SELECT suspended FROM navidrome_credentials WHERE username=?",
                        (username,)).fetchone()
    if row and row["suspended"]:
        _save_navidrome_password(username, password)
        return
    if not row and not directory.navidrome_exists(username):
        return  # never had a Navidrome account; Navidrome makes one at the first web sign-in
    directory.navidrome_update_password(username, password)
    _save_navidrome_password(username, password, suspended=False)


def suspend_navidrome(username: str) -> None:
    if not config.S.navidrome_api_url:
        return
    with db.conn() as c:
        row = c.execute("SELECT suspended FROM navidrome_credentials WHERE username=?",
                        (username,)).fetchone()
    if row and row["suspended"]:
        return
    if not row and not directory.navidrome_exists(username):
        return  # nothing to lock
    # Password changes invalidate existing Navidrome tokens.
    directory.navidrome_update_password(username, secrets.token_urlsafe(48))
    if row:
        with db.conn() as c:
            c.execute("UPDATE navidrome_credentials SET suspended=1,updated_at=? WHERE username=?",
                      (db.now(), username))
    else:  # old account: its password was never saved, so an empty one marks "needs a reset"
        _save_navidrome_password(username, "", suspended=True)


def restore_navidrome(username: str) -> str:
    """Return a note for the admin when the member's music-app password needs resetting."""
    if not config.S.navidrome_api_url:
        return ""
    with db.conn() as c:
        row = c.execute("SELECT password_enc,suspended FROM navidrome_credentials WHERE username=?",
                        (username,)).fetchone()
    if not row or not row["suspended"]:
        return ""
    saved = sec.decrypt(row["password_enc"])
    if saved:
        directory.navidrome_update_password(username, saved)
    with db.conn() as c:
        c.execute("UPDATE navidrome_credentials SET suspended=0,updated_at=? WHERE username=?",
                  (db.now(), username))
    return "" if saved else " Their music-app (Navidrome) password was locked: reset their password to set a new one."


def approve(sid: str, admin: str, internet: bool):
    """Return None on success, or an error message (the sign-up stays pending)."""
    with _APPROVAL_LOCK:
        return _approve_locked(sid, admin, internet)


def _approve_locked(sid: str, admin: str, internet: bool):
    with db.conn() as c:
        r = c.execute("SELECT * FROM signups WHERE id=?", (sid,)).fetchone()
    if not r or r["status"] != "pending" or not r["password_enc"]:
        return "That request is not pending."
    u = r["username"]
    if not sec.valid_email(r["email"]):  # requests made before reserved addresses were refused
        return "That email address cannot be used (it is reserved). Reject this request."
    try:
        password = sec.decrypt(r["password_enc"])
        stage = r["stage"]
        if stage < 1:
            if directory.user_exists(u):
                raise directory.DirectoryError(f"{u} already exists in LLDAP")
            directory.create_user(u, r["email"], u)
            stage = _stage(sid, 1)
        if stage < 2:
            directory.set_password(u, password)
            stage = _stage(sid, 2)
        # Navidrome before the groups: the groups are what let a person into every app, so they come
        # last and a half-finished approval never leaves someone with access. (Stage 3 was "groups
        # added" before this order; old rows still finish correctly because adding is idempotent.)
        if stage < 4:
            directory.navidrome_create(u, password, r["email"])
            if config.S.navidrome_api_url:
                _save_navidrome_password(u, password, suspended=False)
            stage = _stage(sid, 4)
        if stage < 5:
            have = directory.groups_of(u)
            for g in ("media_members", "media_internet") if internet else ("media_members",):
                if g not in have:
                    directory.add_to_group(u, g)
            stage = _stage(sid, 5)
    except Exception as e:  # keep the request pending and show the reason to the admin
        log.exception("approval of %s failed", u)
        with db.conn() as c:
            c.execute("UPDATE signups SET error=? WHERE id=?", (str(e)[:300], sid))
            db.audit(c, admin, "approve-failed", u, str(e))
        return str(e)
    with db.conn() as c:
        c.execute(
            "UPDATE signups SET status='approved', password_enc=NULL, internet=?, error=NULL, "
            "decided_by=?, decided_at=? WHERE id=?", (1 if internet else 0, admin, db.now(), sid))
        db.audit(c, admin, "approve", u, "internet" if internet else "member")
    return None


def reject(sid: str, admin: str, reason: str):
    with _APPROVAL_LOCK:
        return _reject_locked(sid, admin, reason)


def _reject_locked(sid: str, admin: str, reason: str):
    with db.conn() as c:
        r = c.execute("SELECT * FROM signups WHERE id=?", (sid,)).fetchone()
    if not r or r["status"] != "pending":
        return "That request is not pending."
    if r["stage"] >= 4:
        try:
            directory.navidrome_delete(r["username"])
            with db.conn() as c:
                c.execute("DELETE FROM navidrome_credentials WHERE username=?", (r["username"],))
        except directory.DirectoryError as e:
            return f"Could not remove the partly created Navidrome user: {e}"
    if r["stage"] >= 1:  # a half-finished approval left an LLDAP user behind
        try:
            directory.delete_user(r["username"])
        except directory.DirectoryError as e:
            return f"Could not remove the partly created LLDAP user: {e}"
    with db.conn() as c:
        c.execute(
            "UPDATE signups SET status='rejected', password_enc=NULL, reason=?, error=NULL, "
            "decided_by=?, decided_at=? WHERE id=?", (reason[:200], admin, db.now(), sid))
        db.audit(c, admin, "reject", r["username"], reason)
    return None


def expire_signups(now: int) -> None:
    """Requests pending for 30 days are rejected like an admin would: this also removes the LLDAP
    (and Navidrome) account that a stalled approval left behind. If that cannot be done now, the
    request stays pending and is tried again at the next run."""
    with db.conn() as c:
        old = [r["id"] for r in c.execute("SELECT id FROM signups WHERE status='pending' AND stage < 5 AND created_at < ?",
                                          (now - 30 * 86400,))]
    for sid in old:
        problem = reject(sid, "system", "expired")
        if problem and problem != "That request is not pending.":
            log.warning("expired sign-up %s kept for the next run: %s", sid, problem)


def purge() -> None:
    """Hourly housekeeping: expired tokens, old records, stale sessions, memory counters."""
    t = db.now()
    with db.conn() as c:
        c.execute("DELETE FROM login_tokens WHERE created_at < ?", (t - 86400,))
        c.execute("DELETE FROM member_tickets WHERE expires_at < ?", (t,))
        c.execute("DELETE FROM guest_vouchers WHERE created_at < ?", (t - 2 * 86400,))
        c.execute("DELETE FROM signups WHERE status='rejected' AND COALESCE(decided_at, created_at) < ?",
                  (t - 7 * 86400,))
        c.execute("UPDATE sessions SET stop_at=updated_at WHERE stop_at IS NULL AND updated_at < ?",
                  (t - 3600,))
        c.execute("DELETE FROM sessions WHERE stop_at IS NOT NULL AND stop_at < ?", (t - 90 * 86400,))
        c.execute("DELETE FROM audit_log WHERE ts < ?", (t - 180 * 86400,))
    expire_signups(t)
    sec.LIMITER.purge()
