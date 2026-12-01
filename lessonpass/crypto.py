from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from pathlib import Path

KDF_COST = 2 ** 14
KDF_BYTES = 32
PEPPER_BYTES = 32
DUMMY = "00000000000000000000000000000000:" + "00" * KDF_BYTES
PICKUP_ALPHABET = "23456789BCDFGHJKMNPQRSTVWXYZ"


class Secrets:
    def __init__(self, pepper: bytes):
        if len(pepper) != PEPPER_BYTES:
            raise ValueError("密钥必须正好为 32 字节")
        self._pepper = pepper

    @classmethod
    def read(cls, path: Path) -> Secrets:
        with path.open("rb") as source:
            contents = source.read(PEPPER_BYTES + 1)
        return cls(contents)

    @classmethod
    def create(cls, path: Path) -> None:
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as output:
            output.write(secrets.token_bytes(PEPPER_BYTES))
            output.flush()
            os.fsync(output.fileno())

    def index(self, purpose: str, text: str) -> str:
        return hmac.new(
            self._pepper,
            purpose.encode("ascii") + b"\0" + text.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    def digest(self, purpose: str, salt: bytes, text: str) -> bytes:
        password = bytes.fromhex(self.index(purpose, text))
        return hashlib.scrypt(password, salt=salt, n=KDF_COST, r=8, p=1, dklen=KDF_BYTES)

    def protect(self, purpose: str, text: str) -> str:
        salt = secrets.token_bytes(16)
        derived = self.digest(purpose, salt, text)
        return salt.hex() + ":" + derived.hex()

    def match(self, purpose: str, stored: str | None, text: str) -> bool:
        salt, expected = (stored or DUMMY).split(":")
        computed = self.digest(purpose, bytes.fromhex(salt), text)
        equal = hmac.compare_digest(computed, bytes.fromhex(expected))
        return stored is not None and equal


def bearer() -> str:
    return secrets.token_urlsafe(32)


def lookup_code() -> str:
    return "".join(secrets.choice(PICKUP_ALPHABET) for _ in range(10))


def random_id() -> str:
    return secrets.token_hex(16)


def badge() -> str:
    return f"{secrets.randbelow(10 ** 10):010d}"
