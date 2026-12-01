from __future__ import annotations

from sqlite3 import Row

from . import audit, crypto, sessions, throttle
from .protocol import conflict, expired, forbidden, missing, throttled, unauthenticated
from .sessions import StaffActor, TerminalActor
from .storage import Transaction

REQUEST_AGE = 30 * 60
PICKUP_AGE = 10 * 60
MAX_PICKUP_FAILURES = 5

VIEW = (
    "permit_id", "member_id", "site", "terminal_id", "kind", "reason", "requested_by", "reviewed_by",
    "state", "created_at", "expires_at", "updated_at",
)


def fetch(tx: Transaction, site: str, permit_id: str) -> Row:
    row = tx.one("SELECT * FROM permit WHERE site=? AND permit_id=?", (site, permit_id))
    if row is None:
        raise missing("领用申请")
    return row


def read_view(row: Row) -> dict:
    return {key: row[key] for key in VIEW}


def transition(
    tx: Transaction,
    row: Row,
    state: str,
    *,
    actor: str,
    cause: str,
) -> None:
    tx.execute(
        "UPDATE permit SET state=?, pickup_digest=NULL, updated_at=? WHERE permit_id=?",
        (state, tx.now, row["permit_id"]),
    )
    audit.record(
        tx, "permit_" + state, actor=actor, subject=row["member_id"], site=row["site"],
        detail={"cause": cause, "permit_id": row["permit_id"], "kind": row["kind"]},
    )


def mark_expired(tx: Transaction, row: Row) -> bool:
    if row["state"] == "expired":
        return True
    if row["state"] in {"submitted", "approved"} and row["expires_at"] <= tx.now:
        transition(tx, row, "expired", actor="system", cause="deadline")
        return True
    return False


def expire_pending(tx: Transaction, *, batch: int) -> int:
    rows = tx.rows(
        "SELECT * FROM permit WHERE state IN ('submitted','approved') AND expires_at <= ? "
        "ORDER BY expires_at, permit_id LIMIT ?",
        (tx.now, batch),
    )
    for row in rows:
        mark_expired(tx, row)
    return len(rows)


def cancel_scope(
    tx: Transaction,
    reason: str,
    *,
    actor: str,
    site: str | None = None,
    terminal_id: str | None = None,
    member_id: str | None = None,
    staff_at_site: str | None = None,
) -> int:
    conditions = ["state IN ('submitted','approved')"]
    args = []
    for column, value in (("site", site), ("terminal_id", terminal_id), ("member_id", member_id)):
        if value is not None:
            conditions.append(column + "=?")
            args.append(value)
    if staff_at_site is not None:
        conditions.append("(requested_by=? OR reviewed_by=?)")
        args.extend((staff_at_site, staff_at_site))
    if len(conditions) == 1:
        raise ValueError("取消申请需要指定范围")
    rows = tx.rows(
        "SELECT * FROM permit WHERE " + " AND ".join(conditions) + " ORDER BY created_at, permit_id",
        tuple(args),
    )
    cancelled = 0
    for row in rows:
        if not mark_expired(tx, row):
            transition(tx, row, "cancelled", actor=actor, cause=reason)
            cancelled += 1
    return cancelled


def get_registration(tx: Transaction, site: str, member_id: str) -> Row | None:
    return tx.one(
        "SELECT r.*, m.epoch, m.display_name FROM registration AS r "
        "JOIN member AS m USING(member_id) WHERE r.site=? AND r.member_id=?",
        (site, member_id),
    )


def create(
    tx: Transaction,
    actor: StaffActor,
    *,
    site: str,
    member_id: str,
    terminal_id: str,
    kind: str,
    reason: str,
) -> dict:
    actor.role(tx, site, "clerk")
    registration = get_registration(tx, site, member_id)
    if registration is None:
        raise missing("学员")
    if not registration["enabled"]:
        raise conflict("registration_closed", "学员在本站的名册资格已停用")
    terminal = tx.one(
        "SELECT * FROM terminal WHERE terminal_id=? AND site=? AND enabled=1", (terminal_id, site),
    )
    if terminal is None:
        raise missing("可用终端")
    if (kind == "initial") != (registration["epoch"] == 0):
        raise conflict("wrong_issuance_kind", "申请类型与凭据状态不符")
    previous = tx.one(
        "SELECT * FROM permit WHERE member_id=? AND state IN ('submitted','approved')",
        (member_id,),
    )
    if previous and not mark_expired(tx, previous):
        raise conflict("permit_already_open", "学员已有尚未完成的领用申请")
    permit_id = crypto.random_id()
    tx.execute(
        "INSERT INTO permit(permit_id, member_id, site, terminal_id, terminal_revision, "
        "registration_revision, expected_epoch, kind, reason, requested_by, state, "
        "created_at, expires_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'submitted', ?, ?, ?)",
        (permit_id, member_id, site, terminal_id, terminal["revision"], registration["revision"],
         registration["epoch"], kind, reason, actor.username, tx.now, tx.now + REQUEST_AGE, tx.now),
    )
    audit.record(
        tx, "permit_submitted", actor=actor.username, subject=member_id, site=site,
        detail={"kind": kind, "permit_id": permit_id, "terminal_id": terminal_id},
    )
    return read_view(fetch(tx, site, permit_id))


def approve(tx: Transaction, actor: StaffActor, *, site: str, permit_id: str) -> dict:
    actor.role(tx, site, "reviewer")
    permit = fetch(tx, site, permit_id)
    if mark_expired(tx, permit):
        raise expired("permit_expired", "领用申请已经过期")
    if permit["state"] != "submitted":
        raise conflict("permit_not_submitted", "申请已处理，无法再次签发领用码")
    if permit["requested_by"] == actor.username:
        raise conflict("separate_reviewer_required", "经办与复核必须由不同人员完成")
    code = crypto.lookup_code()
    digest = tx.secrets.index("pickup", code)
    tx.execute(
        "UPDATE permit SET state='approved', reviewed_by=?, pickup_digest=?, expires_at=?, updated_at=? "
        "WHERE permit_id=?",
        (actor.username, digest, tx.now + PICKUP_AGE, tx.now, permit_id),
    )
    audit.record(
        tx, "permit_approved", actor=actor.username, subject=permit["member_id"], site=site,
        detail={"permit_id": permit_id},
    )
    return {**read_view(fetch(tx, site, permit_id)), "pickup_code": code}


def cancel(tx: Transaction, actor: StaffActor, *, site: str, permit_id: str) -> dict:
    role = actor.role(tx, site, "clerk", "reviewer")
    permit = fetch(tx, site, permit_id)
    if role == "clerk" and permit["requested_by"] != actor.username:
        raise forbidden()
    if mark_expired(tx, permit):
        return read_view(fetch(tx, site, permit_id))
    if permit["state"] == "collected":
        raise conflict("already_collected", "凭据已领用，请按补发流程办理")
    if permit["state"] != "cancelled":
        transition(tx, permit, "cancelled", actor=actor.username, cause="desk_cancelled")
    return read_view(fetch(tx, site, permit_id))


def queue(tx: Transaction, actor: StaffActor, *, site: str, after: str, limit: int, state: str | None) -> dict:
    actor.role(tx, site, "clerk", "reviewer")
    query = "SELECT * FROM permit WHERE site=? AND permit_id>?"
    params = [site, after]
    if state is not None:
        visibility = {
            "submitted": "state='submitted' AND expires_at>?",
            "approved": "state='approved' AND expires_at>?",
            "expired": "(state='expired' OR (state IN ('submitted','approved') AND expires_at<=?))",
            "cancelled": "state=?",
            "collected": "state=?",
        }
        query += " AND " + visibility[state]
        params.append(tx.now if state in {"submitted", "approved", "expired"} else state)
    params.append(limit + 1)
    rows = tx.rows(query + " ORDER BY permit_id LIMIT ?", tuple(params))
    items = []
    for row in rows[:limit]:
        if mark_expired(tx, row) and row["state"] != "expired":
            row = fetch(tx, site, row["permit_id"])
        items.append(read_view(row))
    return {"permits": items, "next_after": items[-1]["permit_id"] if len(rows) > limit else None}


def find_pickup(tx: Transaction, terminal: TerminalActor, code: str) -> Row | None:
    digest = tx.secrets.index("pickup", code)
    return tx.one(
        "SELECT * FROM permit WHERE pickup_digest=? AND terminal_id=? AND site=? AND state='approved'",
        (digest, terminal.terminal_id, terminal.site),
    )


def fail_pickup(tx: Transaction, terminal: TerminalActor, permit: Row | None) -> None:
    throttle.fail(tx, throttle.PICKUP_TERMINAL, terminal.terminal_id)
    if permit is not None:
        failures = permit["failed_pickups"] + 1
        tx.execute("UPDATE permit SET failed_pickups=? WHERE permit_id=?", (failures, permit["permit_id"]))
        if failures >= MAX_PICKUP_FAILURES:
            transition(tx, permit, "cancelled", actor=terminal.terminal_id, cause="pickup_attempts")
    audit.record(
        tx, "pickup_rejected", actor=terminal.terminal_id, subject=terminal.terminal_id,
        site=terminal.site, outcome="denied",
    )
    raise unauthenticated()


def collect(tx: Transaction, terminal: TerminalActor, *, code: str, badge: str, next_pin: str) -> dict:
    if not throttle.allowed(tx, throttle.PICKUP_TERMINAL, terminal.terminal_id):
        raise throttled()
    sessions.require_vacant(tx, terminal)
    permit = find_pickup(tx, terminal, code)
    if permit is None or mark_expired(tx, permit):
        fail_pickup(tx, terminal, None)
    member = tx.one("SELECT * FROM member WHERE badge=?", (badge,))
    if member is None or member["member_id"] != permit["member_id"]:
        fail_pickup(tx, terminal, permit)
    registration = get_registration(tx, terminal.site, member["member_id"])
    if (
        not registration or not registration["enabled"] or registration["revision"] != permit["registration_revision"]
        or permit["terminal_revision"] != terminal.revision or permit["expected_epoch"] != member["epoch"]
    ):
        transition(tx, permit, "cancelled", actor=terminal.terminal_id, cause="eligibility_changed")
        raise unauthenticated()
    if member["pin"] is not None and tx.secrets.match("pin", member["pin"], next_pin):
        raise conflict("pin_must_change", "补领时请设置与原口令不同的数字口令")
    next_epoch = member["epoch"] + 1
    secret = tx.secrets.protect("pin", next_pin)
    tx.execute("UPDATE member SET pin=?, epoch=?, held=0 WHERE member_id=?", (secret, next_epoch, member["member_id"]))
    sessions.close_seats(tx, "credential_changed", member_id=member["member_id"])
    throttle.clear(tx, throttle.MEMBER_ACCOUNT, tx.secrets.index("member-account", badge))
    transition(tx, permit, "collected", actor=terminal.terminal_id, cause="credential_issued")
    return {"member_id": member["member_id"], "kind": permit["kind"], "requires_login": True}
