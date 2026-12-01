from __future__ import annotations

from dataclasses import dataclass
from sqlite3 import Row

from . import audit, crypto
from .protocol import conflict, forbidden, unauthenticated
from .storage import Transaction

STAFF_AGE = 8 * 3600
SEAT_AGE = 40 * 60
IDLE_AGE = 4 * 60


@dataclass(frozen=True)
class StaffActor:
    username: str
    session: str
    owner: bool

    def require_owner(self) -> None:
        if not self.owner:
            raise forbidden()

    def role(self, tx: Transaction, site: str, *roles: str) -> str:
        grant = tx.one(
            "SELECT staff_assignment.role FROM staff_assignment "
            "JOIN site ON site.code=staff_assignment.site "
            "WHERE username=? AND site.code=? AND site.enabled=1",
            (self.username, site),
        )
        if grant is None or (roles and grant["role"] not in roles):
            raise forbidden()
        return grant["role"]


@dataclass(frozen=True)
class TerminalActor:
    terminal_id: str
    site: str
    revision: int
    staged: bool = False


def staff_actor(tx: Transaction, bearer: str | None) -> StaffActor:
    if bearer is None:
        raise unauthenticated()
    digest = tx.secrets.index("staff-session", bearer)
    row = tx.one(
        "SELECT s.*, u.enabled, u.epoch AS current_epoch, u.owner "
        "FROM staff_session AS s JOIN staff AS u USING(username) WHERE digest=?",
        (digest,),
    )
    if row is None or row["ended_at"] is not None:
        raise unauthenticated()
    reason = None
    if not row["enabled"] or row["epoch"] != row["current_epoch"]:
        reason = "staff_changed"
    elif row["expires_at"] <= tx.now:
        reason = "expired"
    if reason:
        close_staff(tx, row["username"], reason, digest=digest)
        raise unauthenticated()
    return StaffActor(row["username"], digest, bool(row["owner"]))


def terminal_actor(tx: Transaction, bearer: str | None) -> TerminalActor:
    if bearer is None:
        raise unauthenticated()
    digest = tx.secrets.index("terminal", bearer)
    row = tx.one(
        "SELECT terminal.terminal_id, terminal.site, terminal.revision, terminal.staged "
        "FROM terminal JOIN site ON site.code=terminal.site "
        "WHERE digest=? AND terminal.enabled=1 AND site.enabled=1",
        (digest,),
    )
    if row is None:
        raise unauthenticated()
    return TerminalActor(row["terminal_id"], row["site"], row["revision"], bool(row["staged"]))


def issue_staff(tx: Transaction, user: Row) -> dict:
    bearer = crypto.bearer()
    digest = tx.secrets.index("staff-session", bearer)
    expires = tx.now + STAFF_AGE
    tx.execute(
        "INSERT INTO staff_session(digest, username, epoch, started_at, expires_at) VALUES (?, ?, ?, ?, ?)",
        (digest, user["username"], user["epoch"], tx.now, expires),
    )
    return {
        "staff_session": bearer,
        "username": user["username"],
        "display_name": user["display_name"],
        "owner": bool(user["owner"]),
        "expires_at": expires,
    }


def close_staff(tx: Transaction, username: str, reason: str, *, digest: str | None = None) -> int:
    query = (
        "UPDATE staff_session SET ended_at=?, end_reason=? "
        "WHERE ended_at IS NULL AND username=?"
    )
    values = (tx.now, reason, username)
    if digest is not None:
        query += " AND digest=?"
        values += (digest,)
    result = tx.execute(query, values)
    if result.rowcount:
        audit.record(
            tx, "staff_sessions_ended", actor="system", subject=username,
            detail={"reason": reason, "count": result.rowcount},
        )
    return result.rowcount


def sweep_seat(tx: Transaction, terminal: TerminalActor) -> bool:
    active = tx.one(
        "SELECT last_seen, expires_at FROM member_session WHERE terminal_id=? AND ended_at IS NULL",
        (terminal.terminal_id,),
    )
    if active is None:
        return False
    reason = time_limit(tx, active)
    if reason:
        close_seats(tx, reason, terminal_id=terminal.terminal_id)
        return False
    return True


def require_vacant(tx: Transaction, terminal: TerminalActor) -> None:
    if terminal.staged:
        raise conflict("terminal_not_accepting", "该设备尚未接管，暂不能使用")
    if sweep_seat(tx, terminal):
        raise conflict("terminal_occupied", "请先退出当前席位")


def time_limit(tx: Transaction, row: Row) -> str | None:
    if row["expires_at"] <= tx.now:
        return "expired"
    if row["last_seen"] + IDLE_AGE <= tx.now:
        return "idle_timeout"
    return None


def close_seats(
    tx: Transaction,
    reason: str,
    *,
    member_id: str | None = None,
    site: str | None = None,
    terminal_id: str | None = None,
) -> int:
    clauses = ["ended_at IS NULL"]
    values = [tx.now, reason]
    for field, value in (("member_id", member_id), ("site", site), ("terminal_id", terminal_id)):
        if value is not None:
            clauses.append(field + "=?")
            values.append(value)
    if len(clauses) == 1:
        raise ValueError("结束席位需要指定范围")
    results = tx.rows(
        "UPDATE member_session SET ended_at=?, end_reason=? WHERE " + " AND ".join(clauses)
        + " RETURNING member_id, site, terminal_id",
        tuple(values),
    )
    for closed in sorted(results, key=lambda row: row["terminal_id"]):
        audit.record(
            tx, "member_session_ended", actor="system", subject=closed["member_id"],
            site=closed["site"], detail={"reason": reason, "terminal_id": closed["terminal_id"]},
        )
    return len(results)


def close_challenges(tx: Transaction, *, terminal_id: str | None = None, site: str | None = None) -> None:
    if terminal_id is not None:
        tx.execute(
            "UPDATE challenge SET ended_at=? WHERE terminal_id=? AND ended_at IS NULL",
            (tx.now, terminal_id),
        )
    elif site is not None:
        tx.execute(
            "UPDATE challenge SET ended_at=? WHERE ended_at IS NULL "
            "AND terminal_id IN (SELECT terminal_id FROM terminal WHERE site=?)",
            (tx.now, site),
        )
    else:
        raise ValueError("结束挑战需要指定范围")


def issue_member(tx: Transaction, terminal: TerminalActor, member: Row, registration: Row) -> dict:
    require_vacant(tx, terminal)
    bearer = crypto.bearer()
    digest = tx.secrets.index("member-session", bearer)
    expiry = tx.now + SEAT_AGE
    tx.execute(
        "INSERT INTO member_session(digest, receipt, member_id, terminal_id, site, epoch, "
        "registration_revision, terminal_revision, started_at, last_seen, expires_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (digest, crypto.random_id(), member["member_id"], terminal.terminal_id, terminal.site, member["epoch"],
         registration["revision"], terminal.revision, tx.now, tx.now, expiry),
    )
    close_challenges(tx, terminal_id=terminal.terminal_id)
    audit.record(
        tx, "member_session_started", actor=terminal.terminal_id, subject=member["member_id"],
        site=terminal.site,
    )
    return {
        "member_session": bearer,
        "member_id": member["member_id"],
        "display_name": member["display_name"],
        "site": terminal.site,
        "expires_at": expiry,
        "idle_until": tx.now + IDLE_AGE,
    }


def validated_seat(tx: Transaction, terminal: TerminalActor, bearer: str | None) -> Row:
    if bearer is None:
        raise unauthenticated()
    digest = tx.secrets.index("member-session", bearer)
    row = tx.one(
        "SELECT s.*, m.display_name, m.epoch AS current_epoch, m.held, r.enabled AS registered, "
        "r.revision AS current_registration FROM member_session AS s "
        "JOIN member AS m USING(member_id) "
        "JOIN registration AS r ON r.member_id=s.member_id AND r.site=s.site "
        "WHERE digest=? AND terminal_id=? AND s.site=? AND s.ended_at IS NULL",
        (digest, terminal.terminal_id, terminal.site),
    )
    if row is None:
        raise unauthenticated()
    reason = time_limit(tx, row)
    if (
        terminal.staged or row["epoch"] != row["current_epoch"] or row["terminal_revision"] != terminal.revision
        or row["held"] or not row["registered"] or row["registration_revision"] != row["current_registration"]
    ):
        reason = "identity_changed"
    if reason:
        close_seats(tx, reason, terminal_id=terminal.terminal_id)
        raise unauthenticated()
    return row


def member_profile(tx: Transaction, terminal: TerminalActor, bearer: str | None) -> dict:
    row = validated_seat(tx, terminal, bearer)
    tx.execute("UPDATE member_session SET last_seen=? WHERE digest=?", (tx.now, row["digest"]))
    return {
        "member_id": row["member_id"],
        "display_name": row["display_name"],
        "site": row["site"],
        "expires_at": row["expires_at"],
        "idle_until": min(row["expires_at"], tx.now + IDLE_AGE),
    }


def leave(tx: Transaction, terminal: TerminalActor, bearer: str | None) -> dict:
    if bearer is None:
        raise unauthenticated()
    row = tx.one(
        "SELECT ended_at FROM member_session WHERE digest=? AND terminal_id=?",
        (tx.secrets.index("member-session", bearer), terminal.terminal_id),
    )
    if row is None:
        raise unauthenticated()
    closed = row["ended_at"] is None
    if closed:
        close_seats(tx, "signed_out", terminal_id=terminal.terminal_id)
    return {"signed_out": True}


def sweep(tx: Transaction, *, batch: int) -> dict:
    seats = tx.rows(
        "SELECT terminal_id, last_seen, expires_at FROM member_session WHERE ended_at IS NULL "
        "AND (last_seen <= ? OR expires_at <= ?) ORDER BY expires_at, terminal_id LIMIT ?",
        (tx.now - IDLE_AGE, tx.now, batch),
    )
    for seat in seats:
        close_seats(tx, time_limit(tx, seat), terminal_id=seat["terminal_id"])
    staff = tx.rows(
        "SELECT digest, username FROM staff_session WHERE ended_at IS NULL AND expires_at <= ? "
        "ORDER BY expires_at, digest LIMIT ?",
        (tx.now, batch),
    )
    for session in staff:
        close_staff(tx, session["username"], "expired", digest=session["digest"])
    challenges = tx.execute(
        "UPDATE challenge SET ended_at=? WHERE digest IN (SELECT digest FROM challenge "
        "WHERE ended_at IS NULL AND expires_at <= ? ORDER BY expires_at LIMIT ?)",
        (tx.now, tx.now, batch),
    ).rowcount
    return {"seats": len(seats), "staff_sessions": len(staff), "challenges": challenges}
