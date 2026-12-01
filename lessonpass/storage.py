from __future__ import annotations

import hmac
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .crypto import Secrets
from .protocol import Denied, Problem

SCHEMA_VERSION = 2
MAX_UNIX_TIME = 253402300799

# 版本 1 数据库在原地补列；交接表与索引随后由 schema.sql 以 IF NOT EXISTS 建立。
MIGRATION_1_TO_2 = (
    "ALTER TABLE terminal ADD COLUMN staged INTEGER NOT NULL DEFAULT 0 "
    "CHECK(staged IN (0, 1))",
    "ALTER TABLE permit ADD COLUMN handed_off TEXT NOT NULL DEFAULT 'none' "
    "CHECK(handed_off IN ('none', 'reviewer_required', 'pending_review', 'invalidated'))",
)


@dataclass(frozen=True)
class Transaction:
    connection: sqlite3.Connection
    now: int
    secrets: Secrets

    def execute(self, sql: str, values: tuple = ()) -> sqlite3.Cursor:
        return self.connection.execute(sql, values)

    def one(self, sql: str, values: tuple = ()) -> sqlite3.Row | None:
        return self.execute(sql, values).fetchone()

    def rows(self, sql: str, values: tuple = ()) -> list[sqlite3.Row]:
        return self.execute(sql, values).fetchall()


class Store:
    def __init__(self, path: Path, secrets: Secrets, clock=time.time):
        self.path = Path(path)
        self.secrets = secrets
        self.clock = clock

    def connection(self, *, create: bool = False) -> sqlite3.Connection:
        location = self.path.resolve().as_uri() + ("?mode=rwc" if create else "?mode=rw")
        db = sqlite3.connect(location, uri=True, isolation_level=None, timeout=3)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("PRAGMA synchronous = FULL")
        except BaseException:
            db.close()
            raise
        return db

    def initialize(self) -> None:
        db = self.connection(create=True)
        try:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1, SCHEMA_VERSION):
                raise RuntimeError("数据库结构版本不受支持")
            db.execute("PRAGMA journal_mode = WAL")
            schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
            upgrade = "".join(statement + ";\n" for statement in MIGRATION_1_TO_2) if version == 1 else ""
            db.executescript("BEGIN IMMEDIATE;\n" + upgrade + schema)
            proof = self.secrets.index("database", "lessonpass-v1")
            db.execute("INSERT OR IGNORE INTO service_settings VALUES ('key_check', ?)", (proof,))
            self._check_key(db)
            db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            db.commit()
        finally:
            db.close()

    def _check_key(self, db: sqlite3.Connection) -> None:
        check = db.execute("SELECT value FROM service_settings WHERE setting='key_check'").fetchone()
        expected = self.secrets.index("database", "lessonpass-v1")
        if check is None or not hmac.compare_digest(check[0], expected):
            raise RuntimeError("密钥与现有数据库不匹配")

    def _time(self, db: sqlite3.Connection) -> int:
        current = int(self.clock())
        if not 0 <= current <= MAX_UNIX_TIME:
            raise RuntimeError("系统时钟超出支持范围")
        previous = db.execute("SELECT value FROM service_settings WHERE setting='clock_floor'").fetchone()
        if previous is not None and int(previous["value"]) >= current:
            return int(previous["value"])
        db.execute(
            "INSERT INTO service_settings VALUES ('clock_floor', ?) "
            "ON CONFLICT(setting) DO UPDATE SET value=excluded.value",
            (str(current),),
        )
        return current

    @contextmanager
    def transaction(self):
        db = self.connection()
        try:
            if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                raise RuntimeError("数据库尚未初始化或版本不受支持")
            db.execute("BEGIN IMMEDIATE")
            self._check_key(db)
            now = self._time(db)
            try:
                yield Transaction(db, now, self.secrets)
            except Denied:
                db.commit()
                raise
            db.commit()
        except sqlite3.OperationalError as error:
            if getattr(error, "sqlite_errorcode", 0) & 0xFF in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                raise Problem(503, "store_busy", "服务正在办理其他请求，请重试") from None
            raise
        finally:
            db.close()
