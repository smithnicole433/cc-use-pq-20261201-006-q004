from __future__ import annotations

from . import audit, crypto, sessions, throttle
from .protocol import throttled, unauthenticated
from .sessions import TerminalActor
from .storage import Transaction

CHALLENGE_AGE = 75


def staff_login(tx: Transaction, *, username: str, password: str) -> dict:
    subject = tx.secrets.index("staff-account", username)
    if not throttle.allowed(tx, throttle.STAFF_TOTAL, "all"):
        raise throttled()
    if not throttle.allowed(tx, throttle.STAFF_ACCOUNT, subject):
        raise throttled()
    user = tx.one("SELECT * FROM staff WHERE username=?", (username,))
    credential = user["password"] if user is not None and user["enabled"] and not user["reset_required"] else None
    if not tx.secrets.match("staff-password", credential, password):
        throttle.fail(tx, throttle.STAFF_TOTAL, "all")
        throttle.fail(tx, throttle.STAFF_ACCOUNT, subject)
        audit.record(tx, "staff_login_rejected", actor="anonymous", subject="staff-login", outcome="denied")
        raise unauthenticated()
    throttle.clear(tx, throttle.STAFF_ACCOUNT, subject)
    audit.record(tx, "staff_login", actor=username, subject=username)
    return sessions.issue_staff(tx, user)


def begin(tx: Transaction, terminal: TerminalActor) -> dict:
    sessions.require_vacant(tx, terminal)
    if not throttle.allowed(tx, throttle.MEMBER_TERMINAL, terminal.terminal_id):
        raise throttled()
    token = crypto.bearer()
    digest = tx.secrets.index("challenge", token)
    expiry = tx.now + CHALLENGE_AGE
    sessions.close_challenges(tx, terminal_id=terminal.terminal_id)
    tx.execute(
        "INSERT INTO challenge(digest, terminal_id, terminal_revision, expires_at) VALUES (?, ?, ?, ?)",
        (digest, terminal.terminal_id, terminal.revision, expiry),
    )
    return {"challenge": token, "expires_at": expiry}


def consume(tx: Transaction, terminal: TerminalActor, token: str) -> None:
    digest = tx.secrets.index("challenge", token)
    row = tx.one(
        "SELECT expires_at FROM challenge WHERE digest=? AND terminal_id=? "
        "AND terminal_revision=? AND ended_at IS NULL",
        (digest, terminal.terminal_id, terminal.revision),
    )
    if row is None:
        raise unauthenticated()
    tx.execute("UPDATE challenge SET ended_at=? WHERE digest=?", (tx.now, digest))
    if row["expires_at"] <= tx.now:
        raise unauthenticated()


def member_login(tx: Transaction, terminal: TerminalActor, *, challenge: str, badge: str, pin: str) -> dict:
    sessions.require_vacant(tx, terminal)
    consume(tx, terminal, challenge)
    subject = tx.secrets.index("member-account", badge)
    if not throttle.allowed(tx, throttle.MEMBER_TERMINAL, terminal.terminal_id):
        raise throttled()
    if not throttle.allowed(tx, throttle.MEMBER_ACCOUNT, subject):
        raise throttled()
    member = tx.one("SELECT * FROM member WHERE badge=?", (badge,))
    registration = None
    if member:
        registration = tx.one(
            "SELECT * FROM registration WHERE site=? AND member_id=? AND enabled=1",
            (terminal.site, member["member_id"]),
        )
    stored = member["pin"] if registration is not None and not member["held"] else None
    if not tx.secrets.match("pin", stored, pin):
        throttle.fail(tx, throttle.MEMBER_TERMINAL, terminal.terminal_id)
        throttle.fail(tx, throttle.MEMBER_ACCOUNT, subject)
        audit.record(
            tx, "member_login_rejected", actor=terminal.terminal_id, subject=terminal.terminal_id,
            site=terminal.site, outcome="denied",
        )
        raise unauthenticated()
    throttle.clear(tx, throttle.MEMBER_ACCOUNT, subject)
    return sessions.issue_member(tx, terminal, member, registration)


def staff_logout(tx: Transaction, actor: sessions.StaffActor) -> dict:
    sessions.close_staff(tx, actor.username, "signed_out", digest=actor.session)
    return {"signed_out": True}
