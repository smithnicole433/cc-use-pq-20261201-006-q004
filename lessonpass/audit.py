from __future__ import annotations

import json

from .storage import Transaction


def record(
    tx: Transaction,
    action: str,
    *,
    actor: str,
    subject: str,
    site: str | None = None,
    outcome: str = "ok",
    detail: dict | None = None,
) -> int:
    result = tx.execute(
        "INSERT INTO audit(occurred_at, site, action, actor, subject, outcome, detail) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (tx.now, site, action, actor, subject, outcome, json.dumps(detail or {}, sort_keys=True)),
    )
    return result.lastrowid


def page(
    tx: Transaction,
    *,
    site: str | None,
    after: int,
    through: int | None,
    limit: int,
    subject: str | None,
) -> dict:
    conditions = ["sequence > ?"]
    parameters: list = [after]
    if site is not None:
        conditions.append("site = ?")
        parameters.append(site)
    if subject is not None:
        conditions.append("subject = ?")
        parameters.append(subject)
    if through is None:
        high = tx.one("SELECT coalesce(max(sequence), 0) AS high FROM audit")
        through = max(high["high"], after)
    conditions.append("sequence <= ?")
    parameters.append(through)
    parameters.append(limit + 1)
    results = tx.rows(
        "SELECT sequence, occurred_at, site, action, actor, subject, outcome, detail FROM audit WHERE "
        + " AND ".join(conditions)
        + " ORDER BY sequence LIMIT ?",
        tuple(parameters),
    )
    events = []
    for result in results[:limit]:
        event = dict(result)
        event["detail"] = json.loads(event["detail"])
        events.append(event)
    more = len(results) > limit
    return {
        "events": events,
        "through": through,
        "next_after": events[-1]["sequence"] if more else None,
    }
