from __future__ import annotations

import getpass
from dataclasses import dataclass
from typing import Callable

from .client import Client, TransportError
from .protocol import Problem

WELCOME = "阅读终端"
FREE_MENU = "1 登录  2 领用或补领数字口令  0 关闭"
OCCUPIED_MENU = "1 查看当前身份  2 退出席位  0 关闭"
OUTCOME_UNCERTAIN = "操作可能已提交。登录请等待席位超时或请值班员确认，领用请先尝试用新口令登录。"


@dataclass(frozen=True)
class Console:
    ask: Callable[[str], str] = input
    hidden: Callable[[str], str] = getpass.getpass
    show: Callable[[str], None] = print


class Kiosk:
    def __init__(self, device: Client, console: Console):
        self.device = device
        self.console = console
        self.seat: Client | None = None

    def run(self) -> None:
        self.console.show(WELCOME)
        try:
            while self.step():
                pass
        except (EOFError, KeyboardInterrupt):
            pass
        finally:
            if self.seat is not None:
                self.leave_on_exit()

    def step(self) -> bool:
        current = self.seat is not None
        self.console.show(OCCUPIED_MENU if current else FREE_MENU)
        action = self.console.ask("请选择：").strip()
        if action == "0":
            return False
        try:
            if action == "1" and current:
                self.identify()
            elif action == "1":
                self.login()
            elif action == "2" and current:
                self.leave()
            elif action == "2":
                self.collect()
            else:
                self.console.show("请按界面上的数字选择")
        except Problem as error:
            if current and error.status == 401:
                self.seat = None
                self.console.show("席位已结束，请重新登录")
            else:
                self.console.show(error.message)
        except TransportError as error:
            self.console.show(str(error))
            if error.ambiguous and not current:
                self.console.show(OUTCOME_UNCERTAIN)
        return True

    def login(self) -> None:
        badge = self.console.ask("学员卡号：").strip()
        pin = self.console.hidden("六位数字口令：")
        challenge = self.device.call("member/begin")["challenge"]
        result = self.device.call("member/login", badge=badge, pin=pin, challenge=challenge)
        self.seat = self.device.at_terminal(self.device.credentials.terminal, result["member_session"])
        self.console.show("已登录：" + result["display_name"])

    def collect(self) -> None:
        badge = self.console.ask("学员卡号：").strip()
        pickup = self.console.hidden("领取码：").strip().upper()
        pin = self.console.hidden("新六位数字口令：")
        if pin != self.console.hidden("再输入新口令："):
            self.console.show("两次口令不一致，请重新选择领用")
            return
        self.device.call("member/collect", code=pickup, badge=badge, next_pin=pin)
        self.console.show("已设置数字口令，请返回登录")

    def identify(self) -> None:
        result = self.seat.call("member/profile")
        self.console.show("当前身份：" + result["display_name"])

    def leave(self) -> None:
        self.seat.call("member/logout")
        self.seat = None
        self.console.show("席位已退出")

    def leave_on_exit(self) -> None:
        try:
            self.leave()
        except Problem as error:
            if error.status != 401:
                self.console.show("未确认席位已退出，请值班员检查")
        except TransportError:
            self.console.show("未确认席位已退出，请值班员检查")
        finally:
            self.seat = None


def main() -> int:
    import argparse
    import sys
    from pathlib import Path

    command = argparse.ArgumentParser(description="阅读终端学员控制台")
    command.add_argument("--port", default=8080, type=int)
    command.add_argument("--terminal-file", type=Path, help="包含一个设备凭据的文件")
    args = command.parse_args()
    try:
        if args.terminal_file is None:
            secret = getpass.getpass("设备凭据：")
        else:
            with args.terminal_file.open(encoding="utf-8") as source:
                secret = source.read(128).strip()
        Kiosk(Client(args.port).at_terminal(secret), Console()).run()
    except (OSError, Problem) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
