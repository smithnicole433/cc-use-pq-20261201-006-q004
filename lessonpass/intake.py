from __future__ import annotations

from dataclasses import dataclass

from . import audit, directory
from .protocol import NAME, Problem, conflict, fields, invalid, missing, pattern
from .sessions import StaffActor
from .storage import Transaction

REFERENCE = pattern(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,47}", "入册来源编号")
MAX_ENTRIES = 60


@dataclass(frozen=True)
class Entry:
    reference: str
    name: str


def applications(value: object) -> tuple[Entry, ...]:
    if type(value) is not list or not 1 <= len(value) <= MAX_ENTRIES:
        raise invalid(f"每批必须含 1 至 {MAX_ENTRIES} 条入册申请")
    intake = []
    references = set()
    for offset, raw in enumerate(value, start=1):
        try:
            entry = Entry(**fields(raw, {"reference": REFERENCE, "name": NAME}))
        except Problem:
            raise invalid(f"第 {offset} 条入册申请格式有误") from None
        if entry.reference in references:
            raise invalid(f"第 {offset} 条入册申请的来源编号重复")
        references.add(entry.reference)
        intake.append(entry)
    return tuple(intake)


def add_intake(
    tx: Transaction,
    actor: StaffActor,
    *,
    site: str,
    entries: tuple[Entry, ...],
) -> dict:
    actor.role(tx, site, "reviewer")
    prior = []
    for entry in entries:
        stored = tx.one(
            "SELECT member_id, submitted_name FROM intake WHERE site=? AND reference=?",
            (site, entry.reference),
        )
        if stored is not None and stored["submitted_name"] != entry.name:
            raise conflict("intake_name_conflict", f"入册编号 {entry.reference} 已对应其他姓名")
        prior.append(stored)
    accepted = []
    for entry, stored in zip(entries, prior):
        if stored is not None:
            member = directory.member_summary(tx, site, stored["member_id"])
            accepted.append({"reference": entry.reference, "member": member, "created": False})
            continue
        member = directory.create_member(tx, actor, site=site, name=entry.name)
        tx.execute(
            "INSERT INTO intake(site, reference, member_id, submitted_name, created_at) VALUES (?, ?, ?, ?, ?)",
            (site, entry.reference, member["member_id"], entry.name, tx.now),
        )
        accepted.append({"reference": entry.reference, "member": member, "created": True})
    created_count = sum(item["created"] for item in accepted)
    if created_count:
        audit.record(
            tx, "intake_admitted", actor=actor.username, subject=site, site=site,
            detail={"created": created_count, "reused": len(accepted) - created_count},
        )
    return {"entries": accepted, "created_count": created_count}


def find(tx: Transaction, actor: StaffActor, *, site: str, reference: str) -> dict:
    actor.role(tx, site, "reviewer")
    existing = tx.one(
        "SELECT member_id, created_at FROM intake WHERE site=? AND reference=?",
        (site, reference),
    )
    if existing is None:
        raise missing("入册登记")
    return {
        "reference": reference,
        "created_at": existing["created_at"],
        "member": directory.member_summary(tx, site, existing["member_id"]),
    }
