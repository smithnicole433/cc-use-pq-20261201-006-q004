from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Callable

from .crypto import PICKUP_ALPHABET

MAX_BODY = 16_384


class Problem(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message

    def response(self) -> dict:
        return {"error": {"code": self.code, "message": self.message}}


class Denied(Problem):
    """保存拒绝结果及其业务状态。"""


def invalid(message: str) -> Problem:
    return Problem(400, "invalid_request", message)


def unauthenticated() -> Denied:
    return Denied(401, "identity_unavailable", "身份无法确认，请重新开始")


def forbidden() -> Problem:
    return Problem(403, "outside_scope", "当前身份无权办理此操作")


def missing(resource: str) -> Problem:
    return Problem(404, "not_found", f"找不到{resource}")


def conflict(code: str, message: str) -> Problem:
    return Problem(409, code, message)


def expired(code: str, message: str) -> Denied:
    return Denied(410, code, message)


def throttled() -> Denied:
    return Denied(429, "try_later", "尝试次数过多，请稍后重试")


def too_large() -> Problem:
    return Problem(413, "body_too_large", "请求正文过长")


def string(value: object) -> str:
    if type(value) is not str:
        raise invalid("必须提供字符串")
    return value


def text(maximum: int) -> Callable[[object], str]:
    def parse(value: object) -> str:
        result = unicodedata.normalize("NFC", string(value).strip())
        if not 1 <= len(result) <= maximum:
            raise invalid(f"请输入 1 至 {maximum} 个字符")
        if any(unicodedata.category(char).startswith("C") for char in result):
            raise invalid("字符串包含控制字符")
        return result
    return parse


def pattern(expression: str, label: str) -> Callable[[object], str]:
    regex = re.compile(expression, re.ASCII)

    def parse(value: object) -> str:
        result = string(value)
        if regex.fullmatch(result) is None:
            raise invalid(f"{label}格式无效")
        return result
    return parse


def option(*accepted: str) -> Callable[[object], str]:
    def parse(value: object) -> str:
        result = string(value)
        if result not in accepted:
            raise invalid("值超出允许范围")
        return result
    return parse


def number(low: int, high: int) -> Callable[[object], int]:
    def parse(value: object) -> int:
        if type(value) is not int or not low <= value <= high:
            raise invalid(f"需要 {low} 至 {high} 之间的整数")
        return value
    return parse


def truth(value: object) -> bool:
    if type(value) is not bool:
        raise invalid("需要布尔值")
    return value


def password(value: object) -> str:
    result = string(value)
    if not 12 <= len(result) <= 256 or any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in result):
        raise invalid("口令需要 12 至 256 个可打印字符")
    if any(0xD800 <= ord(char) <= 0xDFFF for char in result):
        raise invalid("口令包含无效字符")
    return result


def pin(value: object) -> str:
    return PIN(string(value))


def new_pin(value: object) -> str:
    result = pin(value)
    if len(set(result)) == 1 or result in {"123456", "654321", "012345", "987654"}:
        raise invalid("请选择较难猜到的六位数字口令")
    return result


@dataclass(frozen=True)
class OptionalField:
    parser: Callable
    default: object


def fields(body: object, schema: dict) -> dict:
    if type(body) is not dict:
        raise invalid("需要 JSON 对象")
    if set(body) - set(schema):
        raise invalid("请求包含未定义的字段")
    result = {}
    for key, parser in schema.items():
        if key not in body:
            if not isinstance(parser, OptionalField):
                raise invalid(f"缺少字段 {key}")
            result[key] = parser.default
            continue
        parse = parser.parser if isinstance(parser, OptionalField) else parser
        try:
            result[key] = parse(body[key])
        except Problem as error:
            raise invalid(f"{key}：{error.message}") from None
    return result


SITE = pattern(r"[a-z][a-z0-9-]{1,31}", "教学点编号")
USERNAME = pattern(r"[a-z][a-z0-9_.-]{2,47}", "工作人员账号")
ID = pattern(r"[a-f0-9]{32}", "记录编号")
BADGE = pattern(r"[0-9]{10}", "学员卡号")
PIN = pattern(r"[0-9]{6}", "数字口令")
PICKUP = pattern("[" + PICKUP_ALPHABET + "]{10}", "领用码")
BEARER = pattern(r"[A-Za-z0-9_-]{43}", "凭据")
ROLE = option("clerk", "reviewer")
PERMIT_KIND = option("initial", "recovery")
NAME = text(80)
REASON = text(160)
