from __future__ import annotations

import json
import selectors
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from lessonpass.client import Client
from lessonpass.protocol import Problem

from support import FIXTURE, NEXT_PIN, PASSWORDS, PIN, SITE, Lab


def check(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def denied(client: Client, action: str, **payload) -> None:
    try:
        client.call(action, **payload)
    except Problem as error:
        if error.code in {"identity_unavailable", "terminal_not_accepting", "not_found"}:
            return
        raise
    raise RuntimeError("旧设备或旧席位在换机后仍可使用")


def prepare(api: Client, fixture: dict) -> tuple:
    owner = api.as_staff(Lab.login(api, "owner"))
    for site in fixture["sites"]:
        owner.call("sites/create", **site)
    for worker in fixture["staff"]:
        username = worker["username"]
        owner.call("staff/create", username=username, name=worker["name"], password=PASSWORDS[username])
        owner.call("staff/assign", site=SITE, username=username, role=worker["role"])
    clerk = api.as_staff(Lab.login(api, "clerk01"))
    reviewer = api.as_staff(Lab.login(api, "review01"))
    return owner, clerk, reviewer


def sign_in(device: Client, member: dict, pin: str) -> Client:
    token = device.call("member/begin")["challenge"]
    login = device.call("member/login", badge=member["badge"], pin=pin, challenge=token)
    return device.at_terminal(device.credentials.terminal, login["member_session"])


def request(clerk: Client, member: dict, terminal: dict, kind: str = "initial") -> dict:
    return clerk.call(
        "permits/create", site=terminal["site"], member_id=member["member_id"],
        terminal_id=terminal["terminal_id"], kind=kind, reason="接待读书学员",
    )


def approve(reviewer: Client, permit: dict) -> dict:
    return reviewer.call("permits/approve", site=permit["site"], permit_id=permit["permit_id"])


def exercise(api: Client, fixture: dict) -> dict:
    owner, clerk, reviewer = prepare(api, fixture)
    # 旧机在前台，新机已经布置在旁边但要等交接生效。
    old = owner.call("terminals/provision", site=SITE, label="旧数字键盘")
    new = owner.call("terminals/provision", site=SITE, label="新数字键盘")
    old_device = api.at_terminal(old["terminal_secret"])
    new_device = api.at_terminal(new["terminal_secret"])
    enrollment = reviewer.call("intake/import", site=SITE, entries=fixture["learners"])
    seated_member, next_member = [item["member"] for item in enrollment["entries"]]
    check(seated_member["badge"] != next_member["badge"], "同名学员共用卡号")

    # 正在使用的旧席位。
    enrolled = approve(reviewer, request(clerk, seated_member, old))
    old_device.call("member/collect", code=enrolled["pickup_code"], badge=seated_member["badge"], next_pin=PIN)
    old_seat = sign_in(old_device, seated_member, PIN)
    check(old_seat.call("member/profile")["member_id"] == seated_member["member_id"], "旧席位未能登录")

    # 尚未领取的许可，以及学员已经提交但回应还没看到的申请。
    claimable = approve(reviewer, request(clerk, seated_member, old, "recovery"))
    unseen = request(clerk, next_member, old)
    plan = reviewer.call(
        "handoffs/plan", site=SITE, old_terminal_id=old["terminal_id"],
        new_terminal_id=new["terminal_id"], reason="周五收课后更换数字键盘",
    )
    check(plan["state"] == "planned" and plan["target_staged"], "新机没有进入待交接状态")
    check(plan["open_permits"] == 2, "待交接申请数量不正确")
    denied(new_device, "member/begin")  # 新机在交接生效前不能作为席位使用。
    status = reviewer.call("terminals/status", site=SITE, terminal_id=new["terminal_id"])
    check(status["staged"] and not status["accepting_seats"], "新机被当成了可用席位")

    # 新机自检；旧的在用席位要由值班员用席位编号明确结束，不能被赶去重新排队。
    checked = new_device.call("terminal/health")
    check(checked["handoff_id"] == plan["handoff_id"], "健康检查没有归到本场交接")
    current = reviewer.call("handoffs/show", site=SITE, handoff_id=plan["handoff_id"])
    check(current["next_action"] == "end_seat", "值班员看不到要先结束旧席位")
    check("display_name" not in (current["occupant"] or {}), "交接记录泄露了学员身份")
    before = reviewer.call("terminals/status", site=SITE, terminal_id=old["terminal_id"])
    released = reviewer.call(
        "terminals/release", site=SITE, terminal_id=old["terminal_id"],
        receipt=before["seat"]["receipt"], reason="上位学员已离场，准备换机",
    )
    check(released["released"], "旧席位未明确结束")
    denied(old_seat, "member/profile")

    taken = reviewer.call(
        "handoffs/confirm", site=SITE, handoff_id=plan["handoff_id"], reason="现场接管完成",
    )
    check(taken["state"] == "completed" and not taken["target_staged"], "交接未生效或新机仍被预置")
    denied(old_device, "member/begin")  # 旧机断网后回来也不能再承认原席位。
    denied(old_device, "member/collect", code=claimable["pickup_code"],
           badge=seated_member["badge"], next_pin=NEXT_PIN)

    # 接管前未领取的许可保留原审批，但只能由复核员在新机重新给码。
    reissued = approve(reviewer, claimable)
    check(reissued["permit_id"] == claimable["permit_id"], "换机重新给码改写了原申请")
    check(reissued["expires_at"] == claimable["expires_at"], "换机重新给码延长了原审批时限")
    check(reissued["terminal_id"] == new["terminal_id"], "重新给码没有绑定新机")
    denied(old_device, "member/collect", code=reissued["pickup_code"],
           badge=seated_member["badge"], next_pin=NEXT_PIN)
    new_device.call("member/collect", code=reissued["pickup_code"],
                    badge=seated_member["badge"], next_pin=NEXT_PIN)
    new_seat = sign_in(new_device, seated_member, NEXT_PIN)
    check(new_seat.call("member/profile")["member_id"] == seated_member["member_id"], "新机无法核验学员")

    # 已经提交但回应没看到的申请：接管后仍待复核，复核后在新机领用。
    awaiting = [row for row in clerk.call("permits/list", site=SITE, state="submitted")["permits"]]
    check([row["permit_id"] for row in awaiting] == [unseen["permit_id"]], "未复核申请在换机后丢失")
    check(awaiting[0]["terminal_id"] == new["terminal_id"], "未复核申请没有改绑到新机")
    new_seat.call("member/logout")
    forwarded = approve(reviewer, unseen)
    new_device.call("member/collect", code=forwarded["pickup_code"], badge=next_member["badge"], next_pin=PIN)
    later = sign_in(new_device, next_member, PIN)
    check(later.call("member/profile")["member_id"] == next_member["member_id"], "另一位学员在新机无法登录")

    # 重复确认不会让旧机重新加入。
    repeat = reviewer.call(
        "handoffs/confirm", site=SITE, handoff_id=plan["handoff_id"], reason="重复确认",
    )
    check(repeat["already_completed"], "重复确认没有保持已完成状态")
    denied(old_device, "member/begin")

    events = reviewer.call("audit/list", site=SITE)["events"]
    sequences = {}
    for event in events:
        sequences.setdefault(event["action"], []).append(event["sequence"])
    relabel_events = [event for event in events if event["action"] == "permit_relabelled"]
    check(len(relabel_events) == 2, "换机改绑的审计记录数量不正确")
    for event in relabel_events:
        check(event["detail"]["from_terminal_id"] == old["terminal_id"], "审计未标明旧设备")
        check(event["detail"]["to_terminal_id"] == new["terminal_id"], "审计未标明新设备")
    reissued_event = next(
        event for event in events
        if event["action"] == "permit_approved"
        and event["sequence"] > sequences["terminal_handoff_completed"][0]
        and event["detail"].get("relabelled")
    )
    check(reissued_event["detail"]["terminal_id"] == new["terminal_id"], "复核员换发没有归到新机")
    return {
        "staged_new_terminal_refused_seat": True,
        "old_seat_explicitly_released": True,
        "old_device_cannot_return": True,
        "unclaimed_permit_kept_deadline": True,
        "unseen_submission_survived": True,
        "repeat_confirm_idempotent": True,
        "audit_distinguishes_devices": True,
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
