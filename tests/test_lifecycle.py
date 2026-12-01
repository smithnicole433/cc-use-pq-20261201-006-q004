from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from lessonpass import desk, sessions, signin, throttle
from lessonpass.protocol import Problem

from support import DeskCase, NEXT_PIN, OTHER, PASSWORDS, PIN, SITE


class Lifecycle(DeskCase):
    def test_intake_approval_profile_and_scoped_audit(self):
        applicants = self.lab.fixture["learners"]
        intake = self.review.call("intake/import", site=SITE, entries=applicants)
        self.assertEqual(intake["created_count"], 2)
        member, namesake = [item["member"] for item in intake["entries"]]
        self.assertNotEqual(member["badge"], namesake["badge"])
        self.assertEqual(member["display_name"], namesake["display_name"])
        terminal, device = self.terminal()
        voucher = self.approve(self.submit(member, terminal))
        self.assertEqual("approved", voucher["state"])
        queue = self.clerk.call("permits/list", site=SITE, state="approved")
        self.assertEqual(voucher["permit_id"], queue["permits"][0]["permit_id"])
        self.assertNotIn("pickup_code", queue["permits"][0])
        self.collect(device, member, voucher)
        seat, receipt = self.login(device, member)
        self.assertEqual(member["member_id"], receipt["member_id"])
        account = seat.call("member/profile")
        self.assertEqual(account["site"], SITE)
        self.assertEqual(account["display_name"], member["display_name"])
        log = self.review.call("audit/list", site=SITE, subject=member["member_id"])
        self.assertEqual(
            ["member_registered", "permit_submitted", "permit_approved", "permit_collected", "member_session_started"],
            [event["action"] for event in log["events"]],
        )
        self.assertTrue(seat.call("member/logout")["signed_out"])
        self.error("identity_unavailable", seat, "member/profile", status=401)
        self.assertTrue(seat.call("member/logout")["signed_out"])

    def test_recovery_changes_all_seats_only_when_claimed(self):
        first, old_device = self.terminal()
        second, new_device = self.terminal(OTHER)
        member = self.activate(first, old_device)
        self.owner.call("roster/link", site=OTHER, member_id=member["member_id"])
        old_seat, _ = self.login(old_device, member)
        ticket = self.submit(member, second, "recovery")
        voucher = self.approve(ticket)
        self.assertEqual(old_seat.call("member/profile")["site"], SITE)
        self.error("pin_must_change", new_device, "member/collect", code=voucher["pickup_code"],
                   badge=member["badge"], next_pin=PIN)
        self.assertEqual(old_seat.call("member/profile")["member_id"], member["member_id"])
        self.collect(new_device, member, voucher, NEXT_PIN)
        self.error("identity_unavailable", old_seat, "member/profile")
        self.error("identity_unavailable", new_device, "member/collect", code=voucher["pickup_code"],
                   badge=member["badge"], next_pin=NEXT_PIN)
        expired_challenge = old_device.call("member/begin")["challenge"]
        self.error("identity_unavailable", old_device, "member/login", badge=member["badge"],
                   pin=PIN, challenge=expired_challenge)
        new_seat, _ = self.login(new_device, member, NEXT_PIN)
        self.assertEqual(new_seat.call("member/profile")["site"], OTHER)
        audit = self.review.call("audit/list", site=SITE, subject=member["member_id"])
        self.assertEqual("credential_changed", audit["events"][-1]["detail"]["reason"])

    def test_hold_rejects_old_pin_everywhere_and_needs_new_authorization(self):
        row, device = self.terminal()
        other, other_device = self.terminal(OTHER)
        member = self.activate(row, device)
        self.owner.call("roster/link", site=OTHER, member_id=member["member_id"])
        seat, _ = self.login(device, member)
        previous = self.approve(self.submit(member, other, "recovery"))
        held = self.review.call("roster/hold", site=SITE, member_id=member["member_id"], reason="报告遗失")
        self.assertTrue(held["credential_held"])
        self.error("identity_unavailable", seat, "member/profile")
        self.error("identity_unavailable", other_device, "member/collect", badge=member["badge"],
                   code=previous["pickup_code"], next_pin=NEXT_PIN)
        challenge = other_device.call("member/begin")["challenge"]
        self.error("identity_unavailable", other_device, "member/login", badge=member["badge"],
                   pin=PIN, challenge=challenge)
        status = self.review.call("sites/workload", site=OTHER)
        self.assertEqual(status["roster"]["held"], 1)
        self.assertEqual(status["permits"]["awaiting_pickup"], 0)
        voucher = self.approve(self.submit(member, other, "recovery"))
        self.collect(other_device, member, voucher, NEXT_PIN)
        login, _ = self.login(device, member, NEXT_PIN)
        self.assertEqual(login.call("member/profile")["member_id"], member["member_id"])

    def test_site_closure_ends_only_scoped_seats_and_no_resurrection(self):
        one, a = self.terminal()
        two, b = self.terminal(OTHER)
        member = self.activate(one, a)
        self.owner.call("roster/link", site=OTHER, member_id=member["member_id"])
        seat_a, _ = self.login(a, member)
        seat_b, _ = self.login(b, member)
        self.owner.call("sites/availability", site=SITE, enabled=False)
        self.error("identity_unavailable", seat_a, "member/profile")
        self.assertEqual(seat_b.call("member/profile")["site"], OTHER)
        self.error("outside_scope", self.review, "roster/list", site=SITE)
        self.owner.call("sites/availability", site=SITE, enabled=True)
        self.error("identity_unavailable", seat_a, "member/profile")
        later, _ = self.login(a, member)
        self.assertEqual(later.call("member/profile")["member_id"], member["member_id"])
        changes = self.owner.call("audit/list", site=SITE)
        self.assertIn("site_availability_changed", [event["action"] for event in changes["events"]])
        self.assertEqual(two["site"], OTHER)

    def test_role_removal_cancels_open_work_but_preserves_other_site_scope(self):
        row, device = self.terminal()
        member = self.member()
        ticket = self.approve(self.submit(member, row))
        self.owner.call("staff/unassign", site=SITE, username="review01")
        self.error("outside_scope", self.review, "permits/list", site=SITE, status=403)
        self.assertEqual([], self.review.call("permits/list", site=OTHER)["permits"])
        self.error("identity_unavailable", device, "member/collect", code=ticket["pickup_code"],
                   badge=member["badge"], next_pin=PIN)
        result = self.clerk.call("permits/list", site=SITE, state="cancelled")
        self.assertEqual(result["permits"][0]["permit_id"], ticket["permit_id"])

    def test_terminal_rotation_ends_bound_flows_but_new_secret_can_sign_in(self):
        row, device = self.terminal()
        member = self.activate(row, device)
        seat, _ = self.login(device, member)
        pending_member = self.member()
        ticket = self.approve(self.submit(pending_member, row))
        new = self.owner.call("terminals/rotate", terminal_id=row["terminal_id"])
        self.assertEqual(new["revision"], row["revision"] + 1)
        self.error("identity_unavailable", seat, "member/profile")
        self.error("identity_unavailable", device, "member/begin")
        rotated = self.api.at_terminal(new["terminal_secret"])
        self.error("identity_unavailable", rotated, "member/collect", badge=pending_member["badge"],
                   code=ticket["pickup_code"], next_pin=PIN)
        fresh, _ = self.login(rotated, member)
        self.assertEqual(fresh.call("member/profile")["site"], SITE)

    def test_handoff_receipt_cannot_release_next_learner(self):
        spec, device = self.terminal()
        first = self.activate(spec, device)
        second = self.activate(spec, device)
        seat_a, _ = self.login(device, first)
        where = {"site": SITE, "terminal_id": spec["terminal_id"]}
        before = self.clerk.call("terminals/status", **where)
        self.assertTrue(before["occupied"])
        self.assertNotIn("display_name", before["seat"])
        receipt = before["seat"]["receipt"]
        self.error("outside_scope", self.clerk, "terminals/release", **where,
                   receipt=receipt, reason="已确认有人离开")
        released = self.review.call("terminals/release", **where, receipt=receipt, reason="上位学员离开")
        self.assertTrue(released["released"])
        self.error("identity_unavailable", seat_a, "member/profile")
        seat_b, _ = self.login(device, second)
        repeat = self.review.call("terminals/release", **where, receipt=receipt, reason="重试同一次交接")
        self.assertTrue(repeat["already_ended"])
        self.assertEqual(seat_b.call("member/profile")["member_id"], second["member_id"])

    def test_concurrent_pickup_at_most_one_issuance(self):
        row, device = self.terminal()
        member = self.member()
        voucher = self.approve(self.submit(member, row))
        start = Barrier(2)

        def claim():
            start.wait(timeout=3)
            try:
                return self.collect(device, member, voucher)
            except Problem as error:
                return error.code

        with ThreadPoolExecutor(2) as pool:
            a = pool.submit(claim)
            b = pool.submit(claim)
            outcomes = [a.result(timeout=6), b.result(timeout=6)]
        self.assertEqual(1, outcomes.count("identity_unavailable"))
        self.assertEqual(1, sum(isinstance(outcome, dict) for outcome in outcomes))
        with self.lab.store.transaction() as tx:
            row = tx.one("SELECT epoch FROM member WHERE member_id=?", (member["member_id"],))
        self.assertEqual(row["epoch"], 1)
        audit = self.review.call("audit/list", site=SITE, subject=member["member_id"])
        self.assertEqual(1, [event["action"] for event in audit["events"]].count("permit_collected"))

    def test_expiry_boundary_and_retry_after_clock_rollback(self):
        row, device = self.terminal()
        member = self.activate(row, device)
        seat, start = self.login(device, member)
        self.lab.clock.advance(sessions.IDLE_AGE - 1)
        pulse = seat.call("member/profile")
        self.assertGreater(pulse["idle_until"], start["idle_until"])
        self.lab.clock.advance(sessions.IDLE_AGE)
        self.error("identity_unavailable", seat, "member/profile")
        self.lab.clock.advance(-500)
        self.error("identity_unavailable", seat, "member/profile")
        later, _ = self.login(device, member)
        self.assertEqual(later.call("member/profile")["member_id"], member["member_id"])

    def test_throttle_persists_denial_after_transaction_commits(self):
        spec, device = self.terminal()
        member = self.activate(spec, device)
        for _ in range(throttle.MEMBER_ACCOUNT.failures):
            token = device.call("member/begin")["challenge"]
            self.error("identity_unavailable", device, "member/login", challenge=token,
                       badge=member["badge"], pin=NEXT_PIN)
        token = device.call("member/begin")["challenge"]
        self.error("try_later", device, "member/login", challenge=token, badge=member["badge"], pin=PIN)
        self.lab.clock.advance(throttle.MEMBER_ACCOUNT.cooldown)
        self.error("identity_unavailable", device, "member/login", challenge=token, badge=member["badge"], pin=PIN)
        seat, _ = self.login(device, member)
        self.assertEqual(seat.call("member/profile")["site"], SITE)

    def test_sweep_materializes_expiry_and_releases_issuance_slot(self):
        terminal, device = self.terminal()
        member = self.member()
        request = self.submit(member, terminal)
        challenge = device.call("member/begin")
        self.lab.clock.advance(desk.REQUEST_AGE)
        swept = self.owner.call("maintenance/sweep", batch=1)
        self.assertEqual(swept["permits"], 1)
        self.assertEqual(swept["challenges"], 1)
        self.error("permit_expired", self.review, "permits/approve", site=SITE,
                   permit_id=request["permit_id"], status=410)
        self.error("identity_unavailable", device, "member/login", badge=member["badge"], pin=PIN,
                   challenge=challenge["challenge"])
        new_request = self.submit(member, terminal)
        self.assertNotEqual(request["permit_id"], new_request["permit_id"])
        self.assertEqual(new_request["expires_at"], self.lab.clock.tick + desk.REQUEST_AGE)

    def test_staff_password_rotation_revokes_session_and_cancels_reserved_permit(self):
        row, device = self.terminal()
        member = self.member()
        voucher = self.approve(self.submit(member, row))
        self.owner.call("staff/password", username="clerk01", password="new sample clerk phrase")
        self.error("identity_unavailable", self.clerk, "staff/profile")
        self.error("identity_unavailable", self.api, "staff/login", username="clerk01", password=PASSWORDS["clerk01"])
        auth = self.api.call("staff/login", username="clerk01", password="new sample clerk phrase")
        self.assertEqual("clerk01", auth["username"])
        self.error("identity_unavailable", device, "member/collect", badge=member["badge"],
                   code=voucher["pickup_code"], next_pin=PIN)
        self.assertEqual("cancelled", self.review.call("permits/list", site=SITE)["permits"][0]["state"])

    def test_challenge_scopes_and_consumption(self):
        one, a = self.terminal()
        two, b = self.terminal()
        member = self.activate(one, a)
        challenge = a.call("member/begin")["challenge"]
        self.error("identity_unavailable", b, "member/login", challenge=challenge, badge=member["badge"], pin=PIN)
        self.lab.clock.advance(signin.CHALLENGE_AGE)
        self.error("identity_unavailable", a, "member/login", challenge=challenge, badge=member["badge"], pin=PIN)
        seat, _ = self.login(a, member)
        substituted = self.api.at_terminal(two["terminal_secret"], seat.credentials.member)
        self.error("identity_unavailable", substituted, "member/profile")
        self.assertEqual(seat.call("member/profile")["member_id"], member["member_id"])
