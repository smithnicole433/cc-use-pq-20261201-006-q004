from __future__ import annotations

from sqlite3 import Row

from . import audit, desk, directory, sessions
from .protocol import conflict, missing
from .sessions import StaffActor, TerminalActor
from .storage import Transaction


def hold(tx: Transaction, actor: StaffActor, *, site: str, member_id: str, reason: str) -> dict:
    actor.role(tx, site, "reviewer")
    member = directory.member_summary(tx, site, member_id)
    if not member["registered"]:
        raise conflict("registration_closed", "学员在本站的名册资格已停用")
    if not member["activated"]:
        raise conflict("credential_missing", "学员尚未领取数字口令")
    if not member["credential_held"]:
        tx.execute("UPDATE member SET held=1, epoch=epoch+1 WHERE member_id=?", (member_id,))
        sites = tx.rows(
            "SELECT site FROM registration WHERE member_id=? ORDER BY site",
            (member_id,),
        )
        closed = sessions.close_seats(tx, "credential_held", member_id=member_id)
        cancelled = desk.cancel_scope(tx, "credential_held", actor=actor.username, member_id=member_id)
        audit.record(
            tx, "credential_held", actor=actor.username, subject=member_id, site=site,
            detail={"reason": reason, "ended_sessions": closed, "cancelled_permits": cancelled},
        )
        for other in sites:
            if other["site"] != site:
                audit.record(
                    tx, "credential_hold_received", actor="system",
                    subject=member_id, site=other["site"],
                )
    return directory.member_summary(tx, site, member_id)


def desk_terminal(tx: Transaction, actor: StaffActor, *, site: str, terminal_id: str, roles: tuple) -> TerminalActor:
    actor.role(tx, site, *roles)
    terminal = tx.one(
        "SELECT terminal_id, site, revision, staged FROM terminal "
        "WHERE terminal_id=? AND site=? AND enabled=1",
        (terminal_id, site),
    )
    if terminal is None:
        raise missing("可用终端")
    return TerminalActor(
        terminal["terminal_id"], terminal["site"], terminal["revision"], bool(terminal["staged"]),
    )


def active_receipt(tx: Transaction, terminal: TerminalActor) -> Row | None:
    if not sessions.sweep_seat(tx, terminal):
        return None
    return tx.one(
        "SELECT receipt, started_at, expires_at FROM member_session WHERE terminal_id=? AND ended_at IS NULL",
        (terminal.terminal_id,),
    )


def terminal_status(tx: Transaction, actor: StaffActor, *, site: str, terminal_id: str) -> dict:
    terminal = desk_terminal(tx, actor, site=site, terminal_id=terminal_id, roles=("clerk", "reviewer"))
    seat = active_receipt(tx, terminal)
    cited = tx.one(
        "SELECT handoff_id FROM terminal_handoff WHERE site=? AND state='planned' "
        "AND (old_terminal_id=? OR new_terminal_id=?)",
        (site, terminal.terminal_id, terminal.terminal_id),
    )
    return {
        "terminal_id": terminal.terminal_id,
        "site": terminal.site,
        "staged": bool(terminal.staged),
        "accepting_seats": not terminal.staged,
        "occupied": seat is not None,
        "seat": dict(seat) if seat else None,
        "handoff_id": cited["handoff_id"] if cited else None,
    }


def release_terminal(
    tx: Transaction,
    actor: StaffActor,
    *,
    site: str,
    terminal_id: str,
    receipt: str,
    reason: str,
) -> dict:
    terminal = desk_terminal(tx, actor, site=site, terminal_id=terminal_id, roles=("reviewer",))
    expected = tx.one(
        "SELECT ended_at, end_reason FROM member_session WHERE receipt=? AND terminal_id=?",
        (receipt, terminal.terminal_id),
    )
    if expected is None:
        raise missing("席位交接记录")
    if expected["ended_at"] is not None:
        return {"terminal_id": terminal_id, "released": False, "already_ended": True}
    seat = active_receipt(tx, terminal)
    if seat is None:
        return {"terminal_id": terminal_id, "released": False, "already_ended": True}
    if seat["receipt"] != receipt:
        raise conflict("seat_changed", "终端席位已更换，请重新确认")
    sessions.close_seats(tx, "staff_handoff", terminal_id=terminal_id)
    audit.record(
        tx, "terminal_released", actor=actor.username, subject=terminal_id,
        site=site, detail={"reason": reason},
    )
    return {"terminal_id": terminal_id, "released": True, "already_ended": False}


def workload(tx: Transaction, actor: StaffActor, *, site: str) -> dict:
    actor.role(tx, site, "clerk", "reviewer")
    roster = tx.one(
        "SELECT count(*) FILTER (WHERE r.enabled=1) AS registered, "
        "count(*) FILTER (WHERE r.enabled=1 AND member.epoch=0) AS unclaimed, "
        "count(*) FILTER (WHERE r.enabled=1 AND member.held=1) AS held "
        "FROM registration AS r JOIN member USING(member_id) WHERE r.site=?",
        (site,),
    )
    permits = tx.one(
        "SELECT count(*) FILTER (WHERE state='submitted') AS submitted, "
        "count(*) FILTER (WHERE state='approved') AS awaiting_pickup "
        "FROM permit WHERE site=? AND expires_at>?",
        (site, tx.now),
    )
    terminals = tx.one(
        "SELECT count(*) FILTER (WHERE terminal.enabled=1 AND terminal.staged=0) AS available, "
        "count(*) FILTER (WHERE terminal.enabled=1 AND terminal.staged=1) AS staged, "
        "count(*) FILTER (WHERE s.expires_at>? AND s.last_seen>?) AS occupied "
        "FROM terminal LEFT JOIN member_session AS s ON s.terminal_id=terminal.terminal_id "
        "AND s.ended_at IS NULL WHERE terminal.site=?",
        (tx.now, tx.now - sessions.IDLE_AGE, site),
    )
    handoff = tx.one(
        "SELECT count(*) FILTER (WHERE state='planned') AS planned, "
        "count(*) FILTER (WHERE state='completed') AS completed "
        "FROM terminal_handoff WHERE site=?",
        (site,),
    )
    regard = tx.one(
        "SELECT count(*) FILTER (WHERE handed_off='reviewer_required' AND state='submitted') "
        "AS awaiting_review, "
        "count(*) FILTER (WHERE handed_off='pending_review' AND state='submitted') AS still_submitted, "
        "count(*) FILTER (WHERE handed_off='invalidated') AS invalidated, "
        "count(*) AS relabelled "
        "FROM permit WHERE site=? AND handed_off <> 'none'",
        (site,),
    )
    return {
        "site": site,
        "sampled_at": tx.now,
        "roster": dict(roster),
        "permits": {**dict(permits), **dict(regard)},
        "terminals": dict(terminals),
        "handoffs": dict(handoff),
    }
