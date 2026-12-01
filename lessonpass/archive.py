from __future__ import annotations

import contextlib
import os
import sqlite3
import tempfile
import time
from pathlib import Path

from . import audit, desk, handoff, sessions, throttle
from .crypto import Secrets
from .protocol import conflict
from .storage import SCHEMA_VERSION, Store


def verify_snapshot(db: sqlite3.Connection) -> dict:
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version != SCHEMA_VERSION:
        raise RuntimeError("备份使用不受支持的数据库版本")
    checks = [row[0] for row in db.execute("PRAGMA quick_check")]
    if checks != ["ok"]:
        raise RuntimeError("数据库完整性检查未通过")
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise RuntimeError("数据库存在丢失的引用")
    counts = {}
    for table in ("site", "staff", "member", "registration", "terminal", "permit", "intake", "audit"):
        counts[table] = db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    return counts


@contextlib.contextmanager
def unpublished_file(target: Path):
    if target.exists() or target.is_symlink():
        raise FileExistsError("目标文件已经存在")
    with tempfile.TemporaryDirectory(prefix=".lessonpass-", dir=target.parent) as directory:
        private = Path(directory) / "staged.sqlite"
        fd = os.open(private, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        yield private
        file_fd = os.open(private, os.O_RDONLY)
        try:
            os.fsync(file_fd)
        finally:
            os.close(file_fd)
        os.link(private, target, follow_symlinks=False)


def copy_snapshot(source: sqlite3.Connection, target: Path) -> dict:
    started = time.monotonic()

    def progress(_status: int, _remaining: int, _total: int) -> None:
        if time.monotonic() - started > 45:
            raise RuntimeError("数据库备份超时，请稍后重试")

    with contextlib.closing(sqlite3.connect(target)) as dst:
        source.backup(dst, pages=64, progress=progress, sleep=0.05)
        dst.execute("PRAGMA journal_mode=DELETE")
        return verify_snapshot(dst)


def backup(store: Store, target: Path) -> dict:
    if store.path.resolve() == target.resolve():
        raise ValueError("备份文件需要独立路径")
    with contextlib.closing(store.connection()) as source:
        if source.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            raise RuntimeError("数据库尚未初始化或版本不受支持")
        store._check_key(source)
        with unpublished_file(target) as staged:
            sizes = copy_snapshot(source, staged)
    return {"backup": str(target), "records": sizes}


def inspect(source: Path, secrets: Secrets) -> dict:
    with contextlib.closing(open_archive(source)) as db:
        counts = verify_snapshot(db)
        Store(source, secrets)._check_key(db)
        config = dict(db.execute("SELECT setting, value FROM service_settings"))
        row = db.execute("SELECT max(sequence) FROM audit").fetchone()
        return {
            "schema_version": SCHEMA_VERSION,
            "records": counts,
            "clock_floor": int(config.get("clock_floor", 0)),
            "last_audit_sequence": row[0],
        }


def open_archive(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
    except BaseException:
        db.close()
        raise
    return db


def quarantine(store: Store, owner_password: str) -> dict:
    with store.transaction() as tx:
        owner = tx.one("SELECT username, password FROM staff WHERE owner=1 AND enabled=1")
        if owner is None:
            raise RuntimeError("存档缺少可恢复的首位管理员")
        if tx.secrets.match("staff-password", owner["password"], owner_password):
            raise conflict("password_must_change", "恢复时请为管理员设置新口令")
        reason = "archive_restored"
        staff = tx.rows("SELECT username FROM staff ORDER BY username")
        for worker in staff:
            sessions.close_staff(tx, worker["username"], reason)
        sites = tx.rows("SELECT code FROM site ORDER BY code")
        for site in sites:
            sessions.close_seats(tx, reason, site=site["code"])
            sessions.close_challenges(tx, site=site["code"])
            desk.cancel_scope(tx, reason, actor="system", site=site["code"])
            handoff.cancel_pending(tx, actor="system", cause=reason, site=site["code"])
        tx.execute("UPDATE staff SET enabled=owner, reset_required=1-owner, epoch=epoch+1")
        tx.execute(
            "UPDATE staff SET password=? WHERE owner=1",
            (tx.secrets.protect("staff-password", owner_password),),
        )
        tx.execute("UPDATE member SET held=1, epoch=epoch+1 WHERE epoch>0")
        tx.execute("UPDATE terminal SET enabled=0, staged=0, revision=revision+1 WHERE enabled=1")
        tx.execute("UPDATE site SET enabled=0 WHERE enabled=1")
        throttle.clear(tx, throttle.STAFF_ACCOUNT, tx.secrets.index("staff-account", owner["username"]))
        throttle.clear(tx, throttle.STAFF_TOTAL, "all")
        sequence = audit.record(
            tx, reason, actor="system", subject=owner["username"],
            detail={"sites_closed": len(sites), "staff_accounts": len(staff)},
        )
    return {"owner": owner["username"], "audit_sequence": sequence, "sites_closed": len(sites)}


def restore(
    source: Path,
    target: Path,
    secrets: Secrets,
    new_owner_password: str,
    *,
    clock=time.time,
) -> dict:
    if source.resolve() == target.resolve():
        raise ValueError("恢复需要新的数据库路径")
    with contextlib.closing(open_archive(source)) as db:
        verify_snapshot(db)
        Store(source, secrets)._check_key(db)
        with unpublished_file(target) as staged:
            copy_snapshot(db, staged)
            result = quarantine(Store(staged, secrets, clock), new_owner_password)
            with contextlib.closing(sqlite3.connect(staged)) as verified:
                verify_snapshot(verified)
    return {"restored": str(target), **result}
