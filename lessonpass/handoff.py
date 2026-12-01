from __future__ import annotations

from sqlite3 import Row

from . import audit, desk, sessions
from .protocol import conflict, missing
from .sessions import StaffActor, TerminalActor
from .storage import Transaction

VIEW = (
    "handoff_id", "site", "old_terminal_id", "new_terminal_id",
    "old_terminal_revision", "new_terminal_revision", "state", "reason",
    "requested_by", "confirmed_by", "cancelled_by", "cancel_reason",
    "health_at", "health_by", "created_at", "updated_at", "completed_at", "cancelled_at",
)


def fetch(tx: Transaction, site: str, handoff_id: str) -> Row:
    row = tx.one("SELECT * FROM terminal_handoff WHERE site=? AND handoff_id=?", (site, handoff_id))
    if row is None:
        raise missing("设备交接记录")
    return row


def read_view(row: Row) -> dict:
    return {key: row[key] for key in VIEW}


def planned_for(tx: Transaction, terminal_id: str) -> Row | None:
    return tx.one(
        "SELECT * FROM terminal_handoff WHERE state='planned' "
        "AND (old_terminal_id=? OR new_terminal_id=?)",
        (terminal_id, terminal_id),
    )


def device(tx: Transaction, site: str, terminal_id: str) -> Row | None:
    return tx.one(
        "SELECT * FROM terminal WHERE terminal_id=? AND site=?", (terminal_id, site),
    )


def cancel_pending(
    tx: Transaction,
    *,
    actor: str,
    cause: str,
    terminal_id: str | None = None,
    site: str | None = None,
) -> list[str]:
    """生效前取消交接并释放预置的新设备；已完成的交接保持完成。"""
    conditions = ["state='planned'"]
    args: list = []
    if terminal_id is not None:
        conditions.append("(old_terminal_id=? OR new_terminal_id=?)")
        args.extend((terminal_id, terminal_id))
    if site is not None:
        conditions.append("site=?")
        args.append(site)
    if len(conditions) == 1:
        raise ValueError("取消交接需要指定范围")
    rows = tx.rows(
        "SELECT * FROM terminal_handoff WHERE " + " AND ".join(conditions)
        + " ORDER BY created_at, handoff_id",
        tuple(args),
    )
    for row in rows:
        tx.execute(
            "UPDATE terminal_handoff SET state='cancelled', cancelled_by=?, cancel_reason=?, "
            "cancelled_at=?, updated_at=? WHERE handoff_id=?",
            (actor, cause, tx.now, tx.now, row["handoff_id"]),
        )
        tx.execute("UPDATE terminal SET staged=0 WHERE terminal_id=?", (row["new_terminal_id"],))
        audit.record(
            tx, "terminal_handoff_cancelled", actor=actor, subject=row["handoff_id"], site=row["site"],
            detail={"cause": cause, "old_terminal_id": row["old_terminal_id"],
                    "new_terminal_id": row["new_terminal_id"]},
        )
    return [row["handoff_id"] for row in rows]


def plan(
    tx: Transaction,
    actor: StaffActor,
    *,
    site: str,
    old_terminal_id: str,
    new_terminal_id: str,
    reason: str,
) -> dict:
    actor.role(tx, site, "reviewer")
    if old_terminal_id == new_terminal_id:
        raise conflict("same_terminal", "旧设备与新设备必须是两台设备")
    retired = device(tx, site, old_terminal_id)
    if retired is None:
        raise missing("旧终端")
    replacement = device(tx, site, new_terminal_id)
    if replacement is None:
        raise missing("新终端")
    if not retired["enabled"] or retired["staged"]:
        raise conflict("terminal_unavailable", "旧设备不可用于交接")
    if not replacement["enabled"]:
        raise conflict("terminal_unavailable", "新设备尚未启用，请先部署")
    if planned_for(tx, old_terminal_id) is not None:
        raise conflict("handoff_pending", "旧设备已经有一场待确认的交接")
    if planned_for(tx, new_terminal_id) is not None:
        raise conflict("handoff_pending", "新设备已经连着另一场交接")
    if replacement["staged"]:
        raise conflict("terminal_staged", "新设备已经预留给另一场交接")
    handoff_id = desk.new_id()
    tx.execute(
        "UPDATE terminal SET staged=1 WHERE terminal_id=?", (new_terminal_id,),
    )
    tx.execute(
        "INSERT INTO terminal_handoff(handoff_id, site, old_terminal_id, new_terminal_id, "
        "old_terminal_revision, new_terminal_revision, state, reason, requested_by, "
        "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 'planned', ?, ?, ?, ?)",
        (handoff_id, site, old_terminal_id, new_terminal_id, retired["revision"],
         replacement["revision"], reason, actor.username, tx.now, tx.now),
    )
    open_permit = tx.one(
        "SELECT permit_id, state FROM permit WHERE site=? AND terminal_id=? "
        "AND state IN ('submitted','approved') AND expires_at>? "
        "ORDER BY created_at, permit_id LIMIT 1",
        (site, old_terminal_id, tx.now),
    )
    live = live_receipt(tx, old_terminal_id)
    audit.record(
        tx, "terminal_handoff_planned", actor=actor.username, subject=handoff_id, site=site,
        detail={"old_terminal_id": old_terminal_id, "new_terminal_id": new_terminal_id,
                "old_terminal_revision": retired["revision"],
                "new_terminal_revision": replacement["revision"],
                "occupied": bool(live), "open_permit": open_permit["permit_id"] if open_permit else None},
    )
    return desk_view(tx, fetch(tx, site, handoff_id), actor)


def live_receipt(tx: Transaction, terminal_id: str) -> Row | None:
    row = tx.one(
        "SELECT receipt, last_seen, expires_at FROM member_session "
        "WHERE terminal_id=? AND ended_at IS NULL",
        (terminal_id,),
    )
    if row is None:
        return None
    reason = sessions.time_limit(tx, row)
    if reason is not None:
        sessions.close_seats(tx, reason, terminal_id=terminal_id)
        return None
    return row


def health(tx: Transaction, terminal: TerminalActor, *, healthy: bool = True) -> dict:
    """新机以自己的设备凭据报到；待交接的目标设备才会留下健康记录。"""
    target = tx.one(
        "SELECT handoff_id FROM terminal_handoff WHERE state='planned' AND new_terminal_id=?",
        (terminal.terminal_id,),
    )
    if target is not None:
        tx.execute(
            "UPDATE terminal_handoff SET health_at=?, health_by=?, health_passed=?, updated_at=? "
            "WHERE handoff_id=?",
            (tx.now, terminal.terminal_id, int(healthy), tx.now, target["handoff_id"]),
        )
    audit.record(
        tx, "terminal_health", actor=terminal.terminal_id, subject=terminal.terminal_id,
        site=terminal.site,
        detail={"staged": terminal.staged, "healthy": healthy,
                "handoff_id": target["handoff_id"] if target else None},
    )
    return {
        "terminal_id": terminal.terminal_id,
        "site": terminal.site,
        "revision": terminal.revision,
        "staged": terminal.staged,
        "healthy": healthy,
        "handoff_id": target["handoff_id"] if target else None,
    }


def health_staff(
    tx: Transaction, actor: StaffActor, *, site: str, handoff_id: str, healthy: bool = True,
) -> dict:
    """由值班人员转述新机自检结果；失败时交接仍可取消。"""
    actor.role(tx, site, "clerk", "reviewer")
    record = fetch(tx, site, handoff_id)
    if record["state"] != "planned":
        raise conflict("handoff_not_pending", "交接已经结束，无需健康确认")
    tx.execute(
        "UPDATE terminal_handoff SET health_at=?, health_by=?, health_passed=?, updated_at=? "
        "WHERE handoff_id=?",
        (tx.now, f"staff:{actor.username}", int(healthy), tx.now, handoff_id),
    )
    audit.record(
        tx, "terminal_health", actor=actor.username, subject=record["new_terminal_id"], site=site,
        detail={"handoff_id": handoff_id, "healthy": healthy, "relayed": True},
    )
    return desk_view(tx, fetch(tx, site, handoff_id), actor)


def show(tx: Transaction, actor: StaffActor, *, site: str, handoff_id: str) -> dict:
    if not actor.owner:
        actor.role(tx, site, "clerk", "reviewer")
    return desk_view(tx, fetch(tx, site, handoff_id), actor)


def confirm(
    tx: Transaction,
    actor: StaffActor,
    *,
    site: str,
    handoff_id: str,
    reason: str,
) -> dict:
    actor.role(tx, site, "reviewer")
    record = fetch(tx, site, handoff_id)
    if record["state"] == "completed":
        return {**desk_view(tx, record, actor), "already_completed": True, "requeued": 0}
    if record["state"] == "cancelled":
        raise conflict("handoff_cancelled", "交接已经取消，无法确认接管")
    if record["health_at"] is None:
        raise conflict("handoff_health_required", "请先让新设备完成健康检查")
    if record["health_passed"] != 1:
        raise conflict("handoff_health_failed", "新设备健康检查未通过，交接不能生效，请取消后重试")
    retired = device(tx, site, record["old_terminal_id"])
    replacement = device(tx, site, record["new_terminal_id"])
    if retired is None or not retired["enabled"] or retired["revision"] != record["old_terminal_revision"]:
        raise conflict("terminal_changed", "旧设备已经变化，无法按计划接管，请取消交接")
    if replacement is None or not replacement["enabled"] or replacement["revision"] != record["new_terminal_revision"]:
        raise conflict("terminal_changed", "新设备已经变化，无法按计划接管，请取消交接")
    occupied = live_receipt(tx, record["old_terminal_id"])
    if occupied is not None:
        raise conflict("handoff_seat_active", "旧席位仍在使用，请先用席位编号确认离场")
    sessions.close_seats(tx, "terminal_handoff", terminal_id=record["old_terminal_id"])
    sessions.close_challenges(tx, terminal_id=record["old_terminal_id"])
    requeued = desk.relabel_permits(
        tx, handoff_id=handoff_id, old_terminal=retired, new_terminal=replacement,
        actor=actor.username,
    )
    tx.execute("UPDATE terminal SET staged=0 WHERE terminal_id=?", (record["new_terminal_id"],))
    tx.execute(
        "UPDATE terminal SET enabled=0, revision=revision+1 WHERE terminal_id=?",
        (record["old_terminal_id"],),
    )
    tx.execute(
        "UPDATE terminal_handoff SET state='completed', confirmed_by=?, completed_at=?, updated_at=? "
        "WHERE handoff_id=?",
        (actor.username, tx.now, tx.now, handoff_id),
    )
    audit.record(
        tx, "terminal_handoff_completed", actor=actor.username, subject=handoff_id, site=site,
        detail={"reason": reason, "old_terminal_id": record["old_terminal_id"],
                "old_terminal_revision": record["old_terminal_revision"],
                "new_terminal_id": record["new_terminal_id"],
                "new_terminal_revision": record["new_terminal_revision"], "requeued": requeued},
    )
    return {**desk_view(tx, fetch(tx, site, handoff_id), actor), "already_completed": False, "requeued": requeued}


def cancel(tx: Transaction, actor: StaffActor, *, site: str, handoff_id: str, reason: str) -> dict:
    actor.role(tx, site, "reviewer")
    record = fetch(tx, site, handoff_id)
    if record["state"] == "completed":
        raise conflict("handoff_completed", "交接已经生效，无法取消")
    if record["state"] == "cancelled":
        return {**desk_view(tx, record, actor), "already_cancelled": True}
    tx.execute(
        "UPDATE terminal_handoff SET state='cancelled', cancelled_by=?, cancel_reason=?, "
        "cancelled_at=?, updated_at=? WHERE handoff_id=?",
        (actor.username, reason, tx.now, tx.now, handoff_id),
    )
    tx.execute("UPDATE terminal SET staged=0 WHERE terminal_id=?", (record["new_terminal_id"],))
    audit.record(
        tx, "terminal_handoff_cancelled", actor=actor.username, subject=handoff_id, site=site,
        detail={"cause": "dispatcher_cancelled", "reason": reason,
                "old_terminal_id": record["old_terminal_id"],
                "new_terminal_id": record["new_terminal_id"]},
    )
    return {**desk_view(tx, fetch(tx, site, handoff_id), actor), "already_cancelled": False}


def desk_view(tx: Transaction, record: Row, _actor: StaffActor) -> dict:
    replacement = device(tx, record["site"], record["new_terminal_id"])
    view = {
        **read_view(record),
        "health_confirmed": record["health_at"] is not None,
        "health_failed": record["health_passed"] == 0,
        "target_staged": bool(replacement["staged"]) if replacement else False,
        "target_enabled": bool(replacement["enabled"]) if replacement else False,
        "open_permits": tx.one(
            "SELECT count(*) AS count FROM permit WHERE site=? AND terminal_id=? "
            "AND state IN ('submitted','approved') AND expires_at>?",
            (record["site"], record["old_terminal_id"], tx.now),
        )["count"],
        "requeued": tx.one(
            "SELECT count(*) AS count FROM handoff_requeue WHERE handoff_id=?",
            (record["handoff_id"],),
        )["count"],
        "next_action": None,
        "occupant": None,
    }
    if record["state"] != "planned":
        return view
    seat = live_receipt(tx, record["old_terminal_id"]) if replacement is not None else None
    if record["health_at"] is None:
        view["next_action"] = "await_health"
    elif record["health_passed"] != 1:
        view["next_action"] = "cancel_or_retry_health"
    elif seat is not None:
        view["next_action"] = "end_seat"
        view["occupant"] = {"receipt": seat["receipt"], "expires_at": seat["expires_at"]}
    else:
        view["next_action"] = "confirm"
    return view


def list_page(
    tx: Transaction,
    actor: StaffActor,
    *,
    site: str,
    after: str,
    limit: int,
    state: str | None,
) -> dict:
    if not actor.owner:
        actor.role(tx, site, "clerk", "reviewer")
    query = "SELECT * FROM terminal_handoff WHERE site=? AND handoff_id>?"
    params: list = [site, after]
    if state is not None:
        query += " AND state=?"
        params.append(state)
    params.append(limit + 1)
    rows = tx.rows(query + " ORDER BY handoff_id LIMIT ?", tuple(params))
    items = [desk_view(tx, row, actor) for row in rows[:limit]]
    return {"handoffs": items, "next_after": items[-1]["handoff_id"] if len(rows) > limit else None}
