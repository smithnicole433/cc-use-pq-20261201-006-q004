from __future__ import annotations

from dataclasses import dataclass

from .storage import Transaction


@dataclass(frozen=True)
class Limit:
    bucket: str
    failures: int
    window: int
    cooldown: int


STAFF_ACCOUNT = Limit("staff-account", 7, 900, 300)
STAFF_TOTAL = Limit("staff-total", 80, 60, 60)
MEMBER_ACCOUNT = Limit("member-account", 6, 600, 300)
MEMBER_TERMINAL = Limit("member-terminal", 14, 300, 180)
PICKUP_TERMINAL = Limit("pickup-terminal", 12, 300, 180)


def allowed(tx: Transaction, limit: Limit, subject: str) -> bool:
    current = tx.one(
        "SELECT blocked_until FROM throttle WHERE bucket=? AND subject=?",
        (limit.bucket, subject),
    )
    return current is None or current["blocked_until"] <= tx.now


def fail(tx: Transaction, limit: Limit, subject: str) -> None:
    current = tx.one(
        "SELECT window_start, failures, blocked_until FROM throttle WHERE bucket=? AND subject=?",
        (limit.bucket, subject),
    )
    if current is None or current["window_start"] + limit.window <= tx.now:
        window_start = tx.now
        failures = 1
    elif 0 < current["blocked_until"] <= tx.now:
        window_start = tx.now
        failures = 1
    else:
        window_start = current["window_start"]
        failures = current["failures"] + 1
    blocked_until = tx.now + limit.cooldown if failures >= limit.failures else 0
    tx.execute(
        "INSERT INTO throttle(bucket, subject, window_start, failures, blocked_until) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(bucket, subject) DO UPDATE SET window_start=excluded.window_start, "
        "failures=excluded.failures, blocked_until=excluded.blocked_until",
        (limit.bucket, subject, window_start, failures, blocked_until),
    )


def clear(tx: Transaction, limit: Limit, subject: str) -> None:
    tx.execute("DELETE FROM throttle WHERE bucket=? AND subject=?", (limit.bucket, subject))


def prune(tx: Transaction, *, batch: int) -> int:
    older_than = tx.now - 900
    if older_than <= 0:
        return 0
    result = tx.execute(
        "DELETE FROM throttle WHERE rowid IN (SELECT rowid FROM throttle "
        "WHERE window_start <= ? AND blocked_until <= ? ORDER BY window_start LIMIT ?)",
        (older_than, tx.now, batch),
    )
    return result.rowcount
