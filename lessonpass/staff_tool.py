from __future__ import annotations

import argparse
import getpass
import json
import sys
from typing import TextIO

from .client import Client, TransportError
from .operations import AUTH_STAFF, OPERATIONS
from .protocol import MAX_BODY, Problem, invalid, password

ADMIN_ACTIONS = tuple(sorted(action for action, config in OPERATIONS.items() if config.auth == AUTH_STAFF))


def read_payload(source: TextIO) -> dict:
    raw = source.read(MAX_BODY + 1)
    if len(raw.encode("utf-8")) > MAX_BODY:
        raise invalid("请求正文过长")
    if not raw.strip():
        return {}
    try:
        result = json.loads(raw)
    except (ValueError, RecursionError):
        raise invalid("需要 JSON 对象") from None
    if type(result) is not dict:
        raise invalid("需要 JSON 对象")
    return result


def ask_for_action() -> tuple[str, dict] | None:
    operation = input("操作（输入 help 查看；quit 结束）：").strip()
    if operation == "quit":
        return None
    if operation == "help":
        for action in ADMIN_ACTIONS:
            fields = ", ".join(OPERATIONS[action].schema) or "无参数"
            print(f"{action:24} {fields}")
        return "", {}
    if operation not in ADMIN_ACTIONS or operation == "staff/logout":
        raise invalid("找不到工作人员操作")
    from io import StringIO
    raw = input("请求 JSON（回车使用空对象）：")
    payload = read_payload(StringIO(raw))
    if operation in {"staff/create", "staff/password"}:
        if "password" in payload:
            raise invalid("请在隐藏提示输入口令")
        next_password = password(getpass.getpass("工作人员新口令："))
        if next_password != getpass.getpass("再输一次口令："):
            raise invalid("两次口令不一致")
        payload["password"] = next_password
    return operation, payload


def safe_output(reply: dict) -> None:
    print(json.dumps(reply, ensure_ascii=False, indent=2))


def run(port: int, username: str, action: str | None) -> int:
    api = Client(port)
    auth = api.call("staff/login", username=username, password=getpass.getpass("工作人员口令："))
    desk = api.as_staff(auth["staff_session"])
    try:
        if action is not None:
            if action in {"staff/create", "staff/password", "staff/logout"}:
                raise invalid("此操作请在交互模式办理")
            safe_output(desk.call(action, **read_payload(sys.stdin)))
            return 0
        while True:
            try:
                request = ask_for_action()
                if request is None:
                    return 0
                operation, payload = request
                if operation:
                    safe_output(desk.call(operation, **payload))
            except Problem as error:
                if error.status == 401:
                    raise
                print(error.message, file=sys.stderr)
            except TransportError as error:
                print(str(error), file=sys.stderr)
            except EOFError:
                return 0
    finally:
        try:
            desk.call("staff/logout")
        except (Problem, TransportError):
            print("未确认工作人员会话已退出", file=sys.stderr)


def main() -> int:
    command = argparse.ArgumentParser(description="阅读终端值班员控制台")
    command.add_argument("--port", default=8080, type=int)
    command.add_argument("--username", required=True)
    command.add_argument("--action", choices=ADMIN_ACTIONS, help="读入一个 JSON 对象并执行一次")
    args = command.parse_args()
    try:
        return run(args.port, args.username, args.action)
    except (Problem, TransportError, EOFError) as error:
        print(str(error), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
