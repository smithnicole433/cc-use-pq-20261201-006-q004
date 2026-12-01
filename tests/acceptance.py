from __future__ import annotations

import json
import selectors
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from lessonpass.client import Client
from lessonpass.protocol import Problem

from support import FIXTURE, NEXT_PIN, OTHER, PASSWORDS, PIN, SITE, Lab


def check(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def denied(client: Client, action: str, **payload) -> None:
    try:
        client.call(action, **payload)
    except Problem as error:
        if error.code == "identity_unavailable":
            return
        raise
    raise RuntimeError("退席或更新凭据后旧身份仍有效")


def sign_in(device: Client, member: dict, pin: str) -> Client:
    token = device.call("member/begin")["challenge"]
    login = device.call("member/login", badge=member["badge"], pin=pin, challenge=token)
    return device.at_terminal(device.credentials.terminal, login["member_session"])


def prepare(api: Client, fixture: dict) -> tuple:
    owner = api.as_staff(Lab.login(api, "owner"))
    for site in fixture["sites"]:
        owner.call("sites/create", **site)
    for worker in fixture["staff"]:
        username = worker["username"]
        owner.call("staff/create", username=username, name=worker["name"], password=PASSWORDS[username])
        for site in (SITE, OTHER):
            owner.call("staff/assign", site=site, username=username, role=worker["role"])
    clerk = api.as_staff(Lab.login(api, "clerk01"))
    reviewer = api.as_staff(Lab.login(api, "review01"))
    return owner, clerk, reviewer


def grant(clerk: Client, reviewer: Client, member: dict, terminal: dict, kind: str) -> dict:
    request = clerk.call(
        "permits/create", site=terminal["site"], member_id=member["member_id"],
        terminal_id=terminal["terminal_id"], kind=kind, reason="接待读书学员",
    )
    return reviewer.call("permits/approve", site=terminal["site"], permit_id=request["permit_id"])


def exercise(api: Client, fixture: dict) -> dict:
    owner, clerk, reviewer = prepare(api, fixture)
    source = owner.call("terminals/provision", site=SITE, label=fixture["terminal_label"])
    target = owner.call("terminals/provision", site=OTHER, label="桥边备用终端")
    first = api.at_terminal(source["terminal_secret"])
    second = api.at_terminal(target["terminal_secret"])
    enrollment = reviewer.call("intake/import", site=SITE, entries=fixture["learners"])
    member, other = [item["member"] for item in enrollment["entries"]]
    check(member["badge"] != other["badge"], "同名学员共用卡号")
    owner.call("roster/link", site=OTHER, member_id=member["member_id"])
    issued = grant(clerk, reviewer, member, source, "initial")
    first.call("member/collect", code=issued["pickup_code"], badge=member["badge"], next_pin=PIN)
    old_seat = sign_in(first, member, PIN)
    check(old_seat.call("member/profile")["site"] == SITE, "当前席位归属错误")
    recovery = grant(clerk, reviewer, member, target, "recovery")
    check(old_seat.call("member/profile")["member_id"] == member["member_id"], "复核过早结束旧席位")
    second.call("member/collect", code=recovery["pickup_code"], badge=member["badge"], next_pin=NEXT_PIN)
    denied(old_seat, "member/profile")
    denied(second, "member/collect", code=recovery["pickup_code"], badge=member["badge"], next_pin=NEXT_PIN)
    new_seat = sign_in(second, member, NEXT_PIN)
    check(new_seat.call("member/profile")["site"] == OTHER, "补发后在目标站无法核验")
    new_seat.call("member/logout")
    denied(new_seat, "member/profile")
    events = reviewer.call("audit/list", subject=member["member_id"], site=SITE)["events"]
    check(events[-1]["detail"].get("reason") == "credential_changed", "源教学点无补发退出记录")
    return {
        "same_name_badges_distinct": True,
        "prior_seat_ended_after_pickup": True,
        "pickup_code_replay_denied": True,
        "new_site_login_and_logout": True,
        "source_audit_events": [event["action"] for event in events],
    }


def main() -> None:
    fixtures = json.loads(FIXTURE.read_text(encoding="utf-8"))
    with TemporaryDirectory() as directory:
        root = Path(directory)
        base = [sys.executable, "-B", "-m", "lessonpass", "--db", str(root / "lesson.sqlite"),
                "--key", str(root / "service.pepper")]
        subprocess.run(
            [*base, "init", "--owner", "owner", "--name", "值班运维", "--password-stdin"],
            input=PASSWORDS["owner"] + "\n", text=True, check=True, capture_output=True, timeout=10,
        )
        worker = subprocess.Popen([*base, "serve", "--port", "0"], stdout=subprocess.PIPE, text=True)
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(worker.stdout, selectors.EVENT_READ)
                if not selector.select(8):
                    raise TimeoutError("服务未能及时启动")
                binding = worker.stdout.readline().strip()
            host, _, port = binding.partition(":")
            check(host == "127.0.0.1" and port.isdecimal(), "服务未在回环地址启动")
            print(json.dumps(exercise(Client(int(port)), fixtures), ensure_ascii=False))
        finally:
            worker.terminate()
            try:
                worker.wait(6)
            except subprocess.TimeoutExpired:
                worker.kill()
                worker.wait()
            worker.stdout.close()


if __name__ == "__main__":
    main()
