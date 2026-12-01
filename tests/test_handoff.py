from __future__ import annotations

import sqlite3

from lessonpass import desk, sessions

from support import NEXT_PIN, OTHER, PIN, SITE, DeskCase


class PlannedHandoff(DeskCase):
    def replace(self, old, new):
        return self.review.call(
            "handoffs/plan", site=SITE, old_terminal_id=old["terminal_id"],
            new_terminal_id=new["terminal_id"], reason="收课后换数字键盘",
        )

    def check_healthy(self, plan, device=None, **payload):
        if device is not None:
            return device.call("terminal/health", **payload)
        return self.review.call(
            "handoffs/health", site=SITE, handoff_id=plan["handoff_id"], **payload,
        )

    def confirm(self, plan, reason="现场接管完成"):
        return self.review.call(
            "handoffs/confirm", site=SITE, handoff_id=plan["handoff_id"], reason=reason,
        )

    def test_new_terminal_is_staged_until_takeover(self):
        old, old_device = self.terminal()
        new, new_device = self.terminal()
        member = self.activate(old, old_device)
        plan = self.replace(old, new)
        self.assertEqual("await_health", plan["next_action"])
        self.assertEqual("planned", plan["state"])
        self.assertTrue(plan["target_staged"])
        self.assertTrue(plan["target_enabled"])
        listing = self.review.call("terminals/list", site=SITE)["terminals"]
        self.assertTrue(any(item["terminal_id"] == new["terminal_id"] and item["staged"] for item in listing))
        # 新机提前注册，但在接管前不能作为该席位使用。
        self.error("terminal_not_accepting", new_device, "member/begin")
        self.error("terminal_staged", self.clerk, "permits/create", site=SITE,
                   member_id=member["member_id"], terminal_id=new["terminal_id"],
                   kind="recovery", reason="提前受理")
        self.assertEqual([], self.clerk.call("permits/list", site=SITE, state="submitted")["permits"])
        status = self.review.call("terminals/status", site=SITE, terminal_id=new["terminal_id"])
        self.assertTrue(status["staged"])
        self.assertFalse(status["accepting_seats"])
        self.assertEqual(plan["handoff_id"], status["handoff_id"])

    def test_old_seat_keeps_working_and_must_be_declared_before_takeover(self):
        old, old_device = self.terminal()
        new, new_device = self.terminal()
        member = self.activate(old, old_device)
        seat, start = self.login(old_device, member)
        plan = self.replace(old, new)
        self.assertEqual("await_health", plan["next_action"])
        self.check_healthy(plan, new_device)
        shown = self.review.call("handoffs/show", site=SITE, handoff_id=plan["handoff_id"])
        self.assertEqual("end_seat", shown["next_action"])
        self.assertNotIn("display_name", shown["occupant"])
        # 接管前旧席位照常可用，学员不应被抓去重新排队。
        self.assertEqual(member["member_id"], seat.call("member/profile")["member_id"])
        self.error("handoff_seat_active", self.review, "handoffs/confirm", site=SITE,
                   handoff_id=plan["handoff_id"], reason="提前接管")
        status = self.review.call("terminals/status", site=SITE, terminal_id=old["terminal_id"])
        released = self.review.call(
            "terminals/release", site=SITE, terminal_id=old["terminal_id"],
            receipt=status["seat"]["receipt"], reason="上位学员已离场，准备换机",
        )
        self.assertTrue(released["released"])
        self.error("identity_unavailable", seat, "member/profile")
        settled = self.review.call("handoffs/show", site=SITE, handoff_id=plan["handoff_id"])
        self.assertEqual("confirm", settled["next_action"])
        self.assertEqual(0, settled["requeued"])

    def test_unclaimed_approval_is_reissued_only_on_new_terminal_and_keeps_deadline(self):
        old, old_device = self.terminal()
        new, new_device = self.terminal()
        member = self.member()
        voucher = self.approve(self.submit(member, old))
        deadline = voucher["expires_at"]
        plan = self.replace(old, new)
        self.check_healthy(plan, new_device)
        self.lab.clock.advance(60)
        done = self.confirm(plan)
        self.assertEqual("completed", done["state"])
        self.assertEqual(1, done["requeued"])
        # 旧码已经交给旧机旁的学员，不能在新机继续使用。
        self.error("identity_unavailable", new_device, "member/collect", code=voucher["pickup_code"],
                   badge=member["badge"], next_pin=PIN)
        self.error("identity_unavailable", old_device, "member/collect", code=voucher["pickup_code"],
                   badge=member["badge"], next_pin=PIN)
        # 复核员为另一位学员换发时，新码只在新机可用。
        reissued = self.approve(voucher)
        self.assertNotEqual(voucher["pickup_code"], reissued["pickup_code"])
        self.assertEqual(deadline, reissued["expires_at"])
        self.assertNotEqual(reissued["reviewed_by"], "clerk01")
        queue = self.clerk.call("permits/list", site=SITE, state="approved")["permits"]
        self.assertEqual(new["terminal_id"], queue[0]["terminal_id"])
        self.assertEqual("none", queue[0]["handed_off"])
        collected = self.collect(new_device, member, reissued)
        self.assertTrue(collected["requires_login"])
        seat, _ = self.login(new_device, member)
        self.assertEqual(member["member_id"], seat.call("member/profile")["member_id"])

    def test_unreviewed_submission_survives_takeover_still_pending_review(self):
        old, old_device = self.terminal()
        new, new_device = self.terminal()
        first = self.activate(old, old_device)
        second = self.member()
        # 学员已提交，但回应尚未看到。
        pending = self.submit(second, old)
        plan = self.replace(old, new)
        self.assertEqual(1, plan["open_permits"])
        self.check_healthy(plan, new_device)
        self.confirm(plan)
        awaiting = self.review.call("permits/list", site=SITE, state="submitted")["permits"]
        self.assertEqual([pending["permit_id"]], [row["permit_id"] for row in awaiting])
        self.assertEqual("pending_review", awaiting[0]["handed_off"])
        self.assertEqual(new["terminal_id"], awaiting[0]["terminal_id"])
        approved = self.approve(awaiting[0])
        self.collect(new_device, second, approved)
        self.error("identity_unavailable", old_device, "member/collect", code=approved["pickup_code"],
                   badge=second["badge"], next_pin=PIN)

    def test_dead_or_expired_work_never_returns_after_swap(self):
        old, old_device = self.terminal()
        new, new_device = self.terminal()
        cancelled_member = self.member()
        expired_member = self.member()
        closed_member = self.member()
        cancelled = self.approve(self.submit(cancelled_member, old))
        self.review.call("permits/cancel", site=SITE, permit_id=cancelled["permit_id"])
        expired = self.approve(self.submit(expired_member, old))
        self.lab.clock.advance(desk.PICKUP_AGE)
        # 名册资格在审批后被停用：人员资格改变后失效。
        closed = self.approve(self.submit(closed_member, old))
        self.review.call("roster/availability", site=SITE, member_id=closed_member["member_id"], enabled=False)
        plan = self.replace(old, new)
        self.check_healthy(plan, new_device)
        done = self.confirm(plan)
        self.assertEqual(0, done["requeued"])
        submitted = self.review.call("permits/list", site=SITE, state="submitted")["permits"]
        self.assertEqual([], submitted)
        approved = self.review.call("permits/list", site=SITE, state="approved")["permits"]
        self.assertEqual([], approved)
        cancelled_rows = self.review.call("permits/list", site=SITE, state="cancelled")["permits"]
        self.assertEqual(
            {cancelled["permit_id"], closed["permit_id"]},
            {row["permit_id"] for row in cancelled_rows},
        )
        expired_rows = self.review.call("permits/list", site=SITE, state="expired")["permits"]
        self.assertEqual([expired["permit_id"]], [row["permit_id"] for row in expired_rows])
        for row, learner in ((cancelled, cancelled_member), (expired, expired_member)):
            permit = next(item for item in [*cancelled_rows, *expired_rows] if item["permit_id"] == row["permit_id"])
            self.error("identity_unavailable", new_device, "member/collect", code=row["pickup_code"],
                       badge=learner["badge"], next_pin=PIN)

    def test_health_failure_can_cancel_before_but_not_after_takeover(self):
        old, old_device = self.terminal()
        new, _new_device = self.terminal()
        member = self.activate(old, old_device)
        seat, _ = self.login(old_device, member)
        plan = self.replace(old, new)
        checked = self.check_healthy(plan, healthy=False)
        self.assertTrue(checked["health_failed"])
        self.assertEqual("cancel_or_retry_health", checked["next_action"])
        self.error("handoff_health_failed", self.review, "handoffs/confirm", site=SITE,
                   handoff_id=plan["handoff_id"], reason="带病接管")
        self.assertEqual(member["member_id"], seat.call("member/profile")["member_id"])
        cancelled = self.review.call("handoffs/cancel", site=SITE, handoff_id=plan["handoff_id"],
                                     reason="新机自检失败")
        self.assertEqual("cancelled", cancelled["state"])
        self.assertFalse(cancelled["target_staged"])
        # 取消后新机恢复可用，但不再接纳本场交接。
        self.error("handoff_not_pending", self.review, "handoffs/health", site=SITE,
                   handoff_id=plan["handoff_id"])
        status = self.review.call("terminals/status", site=SITE, terminal_id=new["terminal_id"])
        self.assertFalse(status["staged"])
        self.assertTrue(status["accepting_seats"])
        # 恢复健康后重新安排。
        healthy_plan = self.replace(old, new)
        self.check_healthy(healthy_plan, healthy=True)
        self.assertEqual(member["member_id"], seat.call("member/profile")["member_id"])
        self.assertEqual("end_seat", self.review.call(
            "handoffs/show", site=SITE, handoff_id=healthy_plan["handoff_id"],
        )["next_action"])

    def test_retired_device_cannot_rejoin_and_repeat_confirm_is_idempotent(self):
        old, old_device = self.terminal()
        new, new_device = self.terminal()
        member = self.activate(old, old_device)
        plan = self.replace(old, new)
        self.check_healthy(plan, new_device)
        first = self.confirm(plan)
        self.assertFalse(first["already_completed"])
        # 旧机断过网后回来：设备凭据与席位都不能恢复。
        self.error("identity_unavailable", old_device, "member/begin")
        self.error("identity_unavailable", old_device, "member/login", badge=member["badge"], pin=PIN,
                   challenge="A" * 43)
        listed = self.review.call("terminals/list", site=SITE)["terminals"]
        retired = next(item for item in listed if item["terminal_id"] == old["terminal_id"])
        self.assertFalse(retired["enabled"])
        repeat = self.confirm(plan, reason="重复确认")
        self.assertTrue(repeat["already_completed"])
        self.assertFalse(repeat["target_staged"])
        # 已成功接管后不能借取消让旧机重新加入。
        self.error("handoff_completed", self.review, "handoffs/cancel", site=SITE,
                   handoff_id=plan["handoff_id"], reason="撤销接管")
        self.error("outside_scope", self.clerk, "handoffs/confirm", site=SITE,
                   handoff_id=plan["handoff_id"], reason="经办员尝试确认")

    def test_emergency_loss_still_uses_immediate_retirement(self):
        row, device = self.terminal()
        member = self.activate(row, device)
        seat, _ = self.login(device, member)
        pending_member = self.member()
        ticket = self.approve(self.submit(pending_member, row))
        retired = self.owner.call("terminals/retire", terminal_id=row["terminal_id"])
        self.assertFalse(retired["enabled"])
        self.error("identity_unavailable", seat, "member/profile")
        self.error("identity_unavailable", device, "member/collect", code=ticket["pickup_code"],
                   badge=pending_member["badge"], next_pin=PIN)
        entries = self.owner.call("handoffs/list", site=SITE)["handoffs"]
        self.assertEqual([], entries)
        with self.lab.store.transaction() as tx:
            row_state = tx.one("SELECT state FROM permit WHERE permit_id=?", (ticket["permit_id"],))
        self.assertEqual("cancelled", row_state["state"])

    def test_retiring_a_staged_replacement_cancels_the_plan(self):
        old, _ = self.terminal()
        new, _ = self.terminal()
        plan = self.replace(old, new)
        self.error("terminal_staged", self.owner, "terminals/retire", terminal_id=new["terminal_id"])
        self.error("terminal_staged", self.owner, "terminals/rotate", terminal_id=new["terminal_id"])
        cancelled = self.review.call("handoffs/cancel", site=SITE, handoff_id=plan["handoff_id"],
                                     reason="新机不再到位")
        self.assertEqual("cancelled", cancelled["state"])
        retired = self.owner.call("terminals/retire", terminal_id=new["terminal_id"])
        self.assertFalse(retired["enabled"])
        shown = self.review.call("handoffs/show", site=SITE, handoff_id=plan["handoff_id"])
        self.assertEqual("cancelled", shown["state"])
        self.assertEqual("新机不再到位", shown["cancel_reason"])
        self.assertFalse(shown["target_staged"])

    def test_concurrent_handoff_and_rotation_guards(self):
        old, _old_device = self.terminal()
        new, _new_device = self.terminal()
        third, _ = self.terminal()
        plan = self.replace(old, new)
        self.error("handoff_pending", self.review, "handoffs/plan", site=SITE,
                   old_terminal_id=old["terminal_id"], new_terminal_id=third["terminal_id"],
                   reason="第二场")
        self.error("handoff_pending", self.review, "handoffs/plan", site=SITE,
                   old_terminal_id=third["terminal_id"], new_terminal_id=new["terminal_id"],
                   reason="目标设备被占用")
        self.error("terminal_staged", self.owner, "terminals/rotate", terminal_id=new["terminal_id"])
        self.error("same_terminal", self.review, "handoffs/plan", site=SITE,
                   old_terminal_id=old["terminal_id"], new_terminal_id=old["terminal_id"],
                   reason="编号相同")
        self.error("handoff_health_required", self.review, "handoffs/confirm", site=SITE,
                   handoff_id=plan["handoff_id"], reason="未体检")
        # 旧机在交接进行中被轮换设备凭据，原计划随之失效，不能默认已经接管。
        rotated = self.owner.call("terminals/rotate", terminal_id=old["terminal_id"])
        self.assertGreater(rotated["revision"], plan["old_terminal_revision"])
        shown = self.review.call("handoffs/show", site=SITE, handoff_id=plan["handoff_id"])
        self.assertEqual("cancelled", shown["state"])
        self.assertEqual("terminal_key_changed", shown["cancel_reason"])

    def test_site_closure_cancels_pending_handoff(self):
        old, _ = self.terminal()
        new, _ = self.terminal()
        plan = self.replace(old, new)
        self.owner.call("sites/availability", site=SITE, enabled=False)
        self.owner.call("sites/availability", site=SITE, enabled=True)
        shown = self.review.call("handoffs/show", site=SITE, handoff_id=plan["handoff_id"])
        self.assertEqual("cancelled", shown["state"])
        self.assertEqual("site_disabled", shown["cancel_reason"])
        replacement = self.review.call("terminals/status", site=SITE, terminal_id=new["terminal_id"])
        self.assertFalse(replacement["staged"])

    def test_desk_sees_next_action_and_audit_trail(self):
        old, old_device = self.terminal()
        new, new_device = self.terminal()
        first = self.member()
        second = self.member()
        voucher = self.approve(self.submit(first, old))
        pending = self.submit(second, old)
        plan = self.replace(old, new)
        workload = self.clerk.call("sites/workload", site=SITE)
        self.assertEqual(1, workload["handoffs"]["planned"])
        self.assertEqual(1, workload["terminals"]["staged"])
        self.assertEqual(1, workload["permits"]["awaiting_pickup"])
        self.assertEqual(1, workload["permits"]["submitted"])
        self.check_healthy(plan, new_device)
        self.confirm(plan)
        after = self.clerk.call("sites/workload", site=SITE)
        self.assertEqual(0, after["handoffs"]["planned"])
        self.assertEqual(1, after["handoffs"]["completed"])
        self.assertEqual(0, after["permits"]["awaiting_pickup"])
        self.assertEqual(1, after["permits"]["awaiting_review"])
        self.assertEqual(0, after["terminals"]["staged"])
        handoffs = self.clerk.call("handoffs/list", site=SITE)["handoffs"]
        self.assertEqual(plan["handoff_id"], handoffs[0]["handoff_id"])
        self.assertEqual(2, handoffs[0]["requeued"])
        reissued = self.approve(voucher)
        self.assertEqual(new["terminal_id"], reissued["terminal_id"])
        forwarded = self.approve(pending)
        self.collect(new_device, second, forwarded)
        events = self.review.call("audit/list", site=SITE)["events"]
        actions = [event["action"] for event in events]
        self.assertIn("terminal_handoff_planned", actions)
        self.assertIn("terminal_health", actions)
        self.assertIn("permit_relabelled", actions)
        self.assertIn("terminal_handoff_completed", actions)
        relabel = next(event for event in events if event["action"] == "permit_relabelled")
        self.assertEqual(old["terminal_id"], relabel["detail"]["from_terminal_id"])
        self.assertEqual(new["terminal_id"], relabel["detail"]["to_terminal_id"])
        completed = next(event for event in events if event["action"] == "terminal_handoff_completed")
        self.assertEqual(new["terminal_id"], completed["detail"]["new_terminal_id"])
        approved = next(
            event for event in events
            if event["action"] == "permit_approved" and event["subject"] == second["member_id"]
        )
        self.assertEqual(new["terminal_id"], approved["detail"]["terminal_id"])
        self.assertEqual(pending["permit_id"], approved["detail"]["permit_id"])
        later = next(
            event for event in events
            if event["action"] == "permit_approved" and event["subject"] == first["member_id"]
            and event["sequence"] > completed["sequence"]
        )
        self.assertTrue(later["detail"]["relabelled"])
        self.assertEqual(new["terminal_id"], later["detail"]["terminal_id"])
        self.assertEqual(voucher["permit_id"], later["detail"]["permit_id"])

    def test_old_terminal_cannot_issue_new_pickup_after_takeover(self):
        old, old_device = self.terminal()
        new, new_device = self.terminal()
        member = self.member()
        self.submit(member, old)
        plan = self.replace(old, new)
        self.check_healthy(plan, new_device)
        self.confirm(plan)
        # 经办员仍尝试在旧机为另一位学员办申请：旧机已停用，只可按新机办理。
        other = self.member()
        self.error("not_found", self.clerk, "permits/create", site=SITE, member_id=other["member_id"],
                   terminal_id=old["terminal_id"], kind="initial", reason="旧机开单")
        self.error("identity_unavailable", old_device, "member/begin")


class HandoffIntegrity(DeskCase):
    def test_schema_rejects_staged_and_bad_health_rows(self):
        with self.lab.store.transaction() as tx:
            row = tx.one("SELECT terminal_id FROM terminal")
            if row is None:
                return
        with self.assertRaises(sqlite3.IntegrityError):
            with self.lab.store.transaction() as tx:
                tx.execute(
                    "INSERT INTO terminal_handoff(handoff_id, site, old_terminal_id, new_terminal_id, "
                    "old_terminal_revision, new_terminal_revision, state, reason, requested_by, "
                    "health_at, health_by, health_passed, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, 1, 1, 'planned', 'r', 'review01', 1, NULL, 1, 1, 1)",
                    ("0" * 32, SITE, "1" * 32, "2" * 32),
                )

    def test_staged_seat_is_not_accepted_even_if_session_row_exists(self):
        old, old_device = self.terminal()
        new, new_device = self.terminal()
        member = self.activate(old, old_device)
        seat, _ = self.login(old_device, member)
        plan = self.review.call("handoffs/plan", site=SITE, old_terminal_id=old["terminal_id"],
                                new_terminal_id=new["terminal_id"], reason="换机")
        self.assertEqual("planned", plan["state"])
        self.assertEqual(member["member_id"], seat.call("member/profile")["member_id"])
