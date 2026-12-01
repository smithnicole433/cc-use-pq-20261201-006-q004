from __future__ import annotations

from sqlite3 import Row

from . import audit, crypto, desk, handoff, sessions, throttle
from .protocol import conflict, missing
from .sessions import StaffActor
from .storage import Transaction


def bootstrap(tx: Transaction, username: str, name: str, password: str) -> dict:
    if tx.one("SELECT 1 FROM staff"):
        raise conflict("already_initialized", "数据库已设置首位管理员")
    result = add_staff(tx, "bootstrap", username, name, password, owner=True)
    return result


def staff_view(row: Row) -> dict:
    return {
        "username": row["username"],
        "display_name": row["display_name"],
        "enabled": bool(row["enabled"]),
        "owner": bool(row["owner"]),
        "reset_required": bool(row["reset_required"]),
    }


def add_staff(
    tx: Transaction, actor: str, username: str, name: str, password: str, *, owner: bool = False,
) -> dict:
    if tx.one("SELECT 1 FROM staff WHERE username=?", (username,)):
        raise conflict("staff_exists", "该工作人员账号已经存在")
    secret = tx.secrets.protect("staff-password", password)
    tx.execute(
        "INSERT INTO staff(username, display_name, password, owner) VALUES (?, ?, ?, ?)",
        (username, name, secret, int(owner)),
    )
    audit.record(tx, "staff_created", actor=actor, subject=username, detail={"owner": owner})
    return staff_view(get_staff(tx, username))


def get_staff(tx: Transaction, username: str) -> Row:
    row = tx.one("SELECT * FROM staff WHERE username=?", (username,))
    if row is None:
        raise missing("工作人员")
    return row


def change_password(
    tx: Transaction, actor: StaffActor, *, username: str, password: str,
) -> dict:
    actor.require_owner()
    previous = get_staff(tx, username)
    if tx.secrets.match("staff-password", previous["password"], password):
        raise conflict("password_must_change", "请设置与此前不同的口令")
    tx.execute(
        "UPDATE staff SET password=?, reset_required=0, epoch=epoch+1 WHERE username=?",
        (tx.secrets.protect("staff-password", password), username),
    )
    sessions.close_staff(tx, username, "password_changed")
    desk.cancel_scope(tx, "staff_password_changed", actor=actor.username, staff_at_site=username)
    throttle.clear(tx, throttle.STAFF_ACCOUNT, tx.secrets.index("staff-account", username))
    audit.record(tx, "staff_password_changed", actor=actor.username, subject=username)
    return staff_view(get_staff(tx, username))


def set_staff_enabled(tx: Transaction, actor: StaffActor, *, username: str, enabled: bool) -> dict:
    actor.require_owner()
    user = get_staff(tx, username)
    if user["owner"] and not enabled:
        raise conflict("owner_required", "首位管理员必须保持启用")
    if enabled and user["reset_required"]:
        raise conflict("password_reset_required", "启用该账号前需要重设工作人员口令")
    if bool(user["enabled"]) != enabled:
        tx.execute("UPDATE staff SET enabled=?, epoch=epoch+1 WHERE username=?", (enabled, username))
        if not enabled:
            sessions.close_staff(tx, username, "staff_disabled")
            desk.cancel_scope(tx, "staff_disabled", actor=actor.username, staff_at_site=username)
        audit.record(
            tx, "staff_availability_changed", actor=actor.username, subject=username,
            detail={"enabled": enabled},
        )
    return staff_view(get_staff(tx, username))


def get_site(tx: Transaction, code: str) -> Row:
    row = tx.one("SELECT code, name, enabled FROM site WHERE code=?", (code,))
    if row is None:
        raise missing("教学点")
    return row


def site_view(row: Row) -> dict:
    return {"site": row["code"], "name": row["name"], "enabled": bool(row["enabled"])}


def add_site(tx: Transaction, actor: StaffActor, *, site: str, name: str) -> dict:
    actor.require_owner()
    if tx.one("SELECT 1 FROM site WHERE code=?", (site,)):
        raise conflict("site_exists", "教学点编号已存在")
    tx.execute("INSERT INTO site(code, name) VALUES (?, ?)", (site, name))
    audit.record(tx, "site_created", actor=actor.username, subject=site, site=site)
    return site_view(get_site(tx, site))


def set_site_enabled(tx: Transaction, actor: StaffActor, *, site: str, enabled: bool) -> dict:
    actor.require_owner()
    row = get_site(tx, site)
    if bool(row["enabled"]) != enabled:
        tx.execute("UPDATE site SET enabled=? WHERE code=?", (enabled, site))
        if not enabled:
            sessions.close_seats(tx, "site_disabled", site=site)
            sessions.close_challenges(tx, site=site)
            desk.cancel_scope(tx, "site_disabled", actor=actor.username, site=site)
            handoff.cancel_pending(tx, actor=actor.username, cause="site_disabled", site=site)
        audit.record(
            tx, "site_availability_changed", actor=actor.username, subject=site, site=site,
            detail={"enabled": enabled},
        )
    return site_view(get_site(tx, site))


def list_sites(tx: Transaction, actor: StaffActor, *, after: str, limit: int) -> dict:
    if actor.owner:
        sites = tx.rows(
            "SELECT code, name, enabled FROM site WHERE code>? ORDER BY code LIMIT ?",
            (after, limit + 1),
        )
        items = [site_view(site) for site in sites[:limit]]
    else:
        sites = tx.rows(
            "SELECT code, name, enabled, role FROM site JOIN staff_assignment ON code=site "
            "WHERE username=? AND code>? AND enabled=1 ORDER BY code LIMIT ?",
            (actor.username, after, limit + 1),
        )
        items = [{**site_view(site), "role": site["role"]} for site in sites[:limit]]
    return {"sites": items, "next_after": items[-1]["site"] if len(sites) > limit else None}


def assign(
    tx: Transaction, actor: StaffActor, *, username: str, site: str, role: str | None,
) -> dict:
    actor.require_owner()
    user = get_staff(tx, username)
    get_site(tx, site)
    existing = tx.one("SELECT role FROM staff_assignment WHERE username=? AND site=?", (username, site))
    previous = existing["role"] if existing else None
    if role is not None and not user["enabled"]:
        raise conflict("staff_disabled", "工作人员账号已停用")
    if role != previous:
        if role is None:
            tx.execute("DELETE FROM staff_assignment WHERE username=? AND site=?", (username, site))
        else:
            tx.execute(
                "INSERT INTO staff_assignment(username, site, role) VALUES (?, ?, ?) "
                "ON CONFLICT(username, site) DO UPDATE SET role=excluded.role",
                (username, site, role),
            )
        if previous is not None:
            desk.cancel_scope(
                tx, "staff_role_changed", actor=actor.username, staff_at_site=username, site=site,
            )
        audit.record(
            tx, "staff_assignment_changed", actor=actor.username, subject=username, site=site,
            detail={"from": previous, "to": role},
        )
    return {"username": username, "site": site, "role": role}


def allocate_badge(tx: Transaction) -> str:
    for _ in range(20):
        badge = crypto.badge()
        if not tx.one("SELECT 1 FROM member WHERE badge=?", (badge,)):
            return badge
    raise RuntimeError("无法分配学员卡号")


def create_member(tx: Transaction, actor: StaffActor, *, site: str, name: str) -> dict:
    actor.role(tx, site, "reviewer")
    member = crypto.random_id()
    tx.execute("INSERT INTO member(member_id, display_name, badge) VALUES (?, ?, ?)", (member, name, allocate_badge(tx)))
    tx.execute("INSERT INTO registration(member_id, site) VALUES (?, ?)", (member, site))
    audit.record(tx, "member_registered", actor=actor.username, subject=member, site=site)
    return member_summary(tx, site, member)


def member_view(row: Row) -> dict:
    return {
        "member_id": row["member_id"],
        "display_name": row["display_name"],
        "badge": row["badge"],
        "site": row["site"],
        "registered": bool(row["enabled"]),
        "activated": row["epoch"] > 0,
        "credential_held": bool(row["held"]),
    }


def member_summary(tx: Transaction, site: str, member_id: str) -> dict:
    row = tx.one(
        "SELECT m.member_id, m.display_name, m.badge, m.epoch, m.held, r.site, r.enabled "
        "FROM member AS m JOIN registration AS r USING(member_id) WHERE r.site=? AND m.member_id=?",
        (site, member_id),
    )
    if row is None:
        raise missing("学员")
    return member_view(row)


def link_registration(tx: Transaction, actor: StaffActor, *, site: str, member_id: str) -> dict:
    actor.require_owner()
    target = get_site(tx, site)
    if not target["enabled"]:
        raise conflict("site_disabled", "教学点暂不可用")
    if not tx.one("SELECT 1 FROM member WHERE member_id=?", (member_id,)):
        raise missing("学员")
    inserted = tx.execute(
        "INSERT INTO registration(member_id, site) VALUES (?, ?) ON CONFLICT(member_id, site) DO NOTHING",
        (member_id, site),
    )
    if inserted.rowcount:
        audit.record(tx, "registration_added", actor=actor.username, subject=member_id, site=site)
    return member_summary(tx, site, member_id)


def set_registration(
    tx: Transaction, actor: StaffActor, *, site: str, member_id: str, enabled: bool,
) -> dict:
    actor.role(tx, site, "reviewer")
    existing = member_summary(tx, site, member_id)
    if existing["registered"] != enabled:
        tx.execute(
            "UPDATE registration SET enabled=?, revision=revision+1 WHERE member_id=? AND site=?",
            (enabled, member_id, site),
        )
        if not enabled:
            sessions.close_seats(tx, "registration_disabled", member_id=member_id, site=site)
            desk.cancel_scope(
                tx, "registration_disabled", actor=actor.username, member_id=member_id, site=site,
            )
        audit.record(
            tx, "registration_changed", actor=actor.username, subject=member_id, site=site,
            detail={"enabled": enabled},
        )
    return member_summary(tx, site, member_id)


def roster(tx: Transaction, actor: StaffActor, *, site: str, after: str, limit: int, badge: str | None) -> dict:
    actor.role(tx, site, "clerk", "reviewer")
    query = (
        "SELECT m.member_id, m.display_name, m.badge, m.epoch, m.held, r.site, r.enabled "
        "FROM registration AS r JOIN member AS m USING(member_id) WHERE r.site=? AND m.member_id>?"
    )
    parameters = [site, after]
    if badge is not None:
        query += " AND m.badge=?"
        parameters.append(badge)
    parameters.append(limit + 1)
    rows = tx.rows(query + " ORDER BY m.member_id LIMIT ?", tuple(parameters))
    items = [member_view(row) for row in rows[:limit]]
    return {"members": items, "next_after": items[-1]["member_id"] if len(rows) > limit else None}


def public_terminal(row: Row) -> dict:
    return {
        "terminal_id": row["terminal_id"], "site": row["site"], "label": row["label"],
        "enabled": bool(row["enabled"]), "staged": bool(row["staged"]), "revision": row["revision"],
    }


def get_terminal(tx: Transaction, terminal_id: str) -> Row:
    row = tx.one("SELECT * FROM terminal WHERE terminal_id=?", (terminal_id,))
    if row is None:
        raise missing("终端")
    return row


def provision_terminal(tx: Transaction, actor: StaffActor, *, site: str, label: str) -> dict:
    actor.require_owner()
    if not get_site(tx, site)["enabled"]:
        raise conflict("site_disabled", "教学点暂不可用")
    terminal_id = crypto.random_id()
    bearer = crypto.bearer()
    tx.execute(
        "INSERT INTO terminal(terminal_id, site, label, digest) VALUES (?, ?, ?, ?)",
        (terminal_id, site, label, tx.secrets.index("terminal", bearer)),
    )
    audit.record(tx, "terminal_provisioned", actor=actor.username, subject=terminal_id, site=site)
    return {**public_terminal(get_terminal(tx, terminal_id)), "terminal_secret": bearer}


def terminal_cleanup(tx: Transaction, actor: StaffActor, terminal: Row, cause: str) -> None:
    terminal_id = terminal["terminal_id"]
    sessions.close_seats(tx, cause, terminal_id=terminal_id)
    sessions.close_challenges(tx, terminal_id=terminal_id)
    desk.cancel_scope(tx, cause, actor=actor.username, terminal_id=terminal_id)
    handoff.cancel_pending(tx, actor=actor.username, cause=cause, terminal_id=terminal_id)


def retire_terminal(tx: Transaction, actor: StaffActor, *, terminal_id: str) -> dict:
    actor.require_owner()
    terminal = get_terminal(tx, terminal_id)
    if terminal["staged"]:
        raise conflict("terminal_staged", "该设备正在准备交接，请先取消交接再停用")
    if terminal["enabled"]:
        tx.execute("UPDATE terminal SET enabled=0, revision=revision+1 WHERE terminal_id=?", (terminal_id,))
        terminal_cleanup(tx, actor, terminal, "terminal_retired")
        audit.record(
            tx, "terminal_retired", actor=actor.username, subject=terminal_id, site=terminal["site"],
        )
    return public_terminal(get_terminal(tx, terminal_id))


def rotate_terminal(tx: Transaction, actor: StaffActor, *, terminal_id: str) -> dict:
    actor.require_owner()
    current = get_terminal(tx, terminal_id)
    if current["staged"]:
        raise conflict("terminal_staged", "该设备正在准备交接，请先取消交接再轮换凭据")
    if not current["enabled"] or not get_site(tx, current["site"])["enabled"]:
        raise conflict("terminal_unavailable", "只能更新可用终端的设备凭据")
    bearer = crypto.bearer()
    tx.execute(
        "UPDATE terminal SET digest=?, revision=revision+1 WHERE terminal_id=?",
        (tx.secrets.index("terminal", bearer), terminal_id),
    )
    terminal_cleanup(tx, actor, current, "terminal_key_changed")
    audit.record(
        tx, "terminal_key_changed", actor=actor.username, subject=terminal_id, site=current["site"],
    )
    return {**public_terminal(get_terminal(tx, terminal_id)), "terminal_secret": bearer}


def list_terminals(tx: Transaction, actor: StaffActor, *, site: str, after: str, limit: int) -> dict:
    if not actor.owner:
        actor.role(tx, site, "clerk", "reviewer")
    rows = tx.rows(
        "SELECT * FROM terminal WHERE site=? AND terminal_id>? ORDER BY terminal_id LIMIT ?",
        (site, after, limit + 1),
    )
    items = [public_terminal(row) for row in rows[:limit]]
    return {"terminals": items, "next_after": items[-1]["terminal_id"] if len(rows) > limit else None}
