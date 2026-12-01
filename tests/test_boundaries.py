import http.client
import json
import os

from lessonpass import archive
from lessonpass.crypto import Secrets
from lessonpass.kiosk import Console, Kiosk
from lessonpass.operations import Credentials, Service
from lessonpass.storage import Store

from support import DeskCase, NEXT_PIN, OTHER, PASSWORDS, PIN, SITE


class WireAndScope(DeskCase):
    wire = True

    def raw(self, path, data, headers, method="POST"):
        peer = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            peer.request(method, path, body=data, headers=headers)
            response = peer.getresponse()
            return response.status, dict(response.getheaders()), json.loads(response.read())
        finally:
            peer.close()

    def test_wire_rejects_bad_json_without_disclosing_it(self):
        uri = "/v1/staff/login"
        kind = {"Content-Type": "application/json"}
        body = b'{"username":"clerk01","username":"review01","password":"do not show this"}'
        status, headers, response = self.raw(uri, body, kind)
        self.assertEqual(status, 400)
        self.assertEqual("no-store", headers["Cache-Control"])
        self.assertEqual("invalid_request", response["error"]["code"])
        self.assertNotIn("do not show this", str(response))
        bad_origin, _, denied = self.raw(uri, b"{}", {**kind, "Origin": "https://invalid.example"})
        self.assertEqual(bad_origin, 403)
        self.assertEqual("invalid_origin", denied["error"]["code"])
        bad_type, _, denied = self.raw(uri, b"{}", {"Content-Type": "text/plain"})
        self.assertEqual(bad_type, 415)
        self.assertEqual("unsupported_media", denied["error"]["code"])

    def test_http_handoff_invoke_login_and_logout_console(self):
        row, device = self.terminal()
        member = self.activate(row, device)
        prompts = iter(["1", member["badge"], "1", "2", "0"])
        hidden = iter([PIN])
        output = []
        Kiosk(device, Console(lambda _prompt: next(prompts), lambda _prompt: next(hidden), output.append)).run()
        self.assertIn("已登录：小禾", output)
        self.assertIn("当前身份：小禾", output)
        self.assertIn("席位已退出", output)
        self.assertNotIn(PIN, "\n".join(output))
        status = self.review.call("terminals/status", site=SITE, terminal_id=row["terminal_id"])
        self.assertFalse(status["occupied"])

    def test_body_size_and_exact_fields_are_checked(self):
        uri = "/v1/staff/login"
        status, _, _ = self.raw(uri, b" " * 16_385, {"Content-Type": "application/json"})
        self.assertEqual(status, 413)
        self.error("invalid_request", self.review, "roster/list", site=SITE, limit=True)
        self.error("invalid_request", self.review, "roster/list", site=SITE, typo="bad")
        bad = br'{"username":"clerk01","password":"long enough \ud800"}'
        status, _, error = self.raw(uri, bad, {"Content-Type": "application/json"})
        self.assertEqual(status, 400)
        self.assertEqual(error["error"]["code"], "invalid_request")
        self.error("identity_unavailable", self.api, "roster/list", site=SITE)
        status, _, _ = self.raw(uri, None, {}, method="GET")
        self.assertEqual(status, 405)

    def test_wrong_site_is_denied_and_audit_pages_are_watermarked(self):
        self.owner.call("staff/unassign", username="review01", site=OTHER)
        self.error("outside_scope", self.review, "audit/list", site=OTHER)
        self.error("outside_scope", self.review, "audit/list")
        first = self.review.call("audit/list", site=SITE, limit=1)
        self.assertIsNotNone(first["next_after"])
        self.member()
        after = first["next_after"]
        all_sequences = [event["sequence"] for event in first["events"]]
        while after is not None:
            page = self.review.call("audit/list", site=SITE, after=after, through=first["through"], limit=2)
            self.assertEqual(page["through"], first["through"])
            self.assertTrue(all(event["site"] == SITE for event in page["events"]))
            all_sequences.extend(event["sequence"] for event in page["events"])
            after = page["next_after"]
        self.assertEqual(all_sequences, sorted(set(all_sequences)))
        tail = self.review.call("audit/list", site=SITE, after=first["through"])
        self.assertEqual(["member_registered"], [event["action"] for event in tail["events"]])

    def test_new_request_and_concurrent_work_reject_unbound_transitions(self):
        row, at_first = self.terminal()
        _, at_second = self.terminal()
        learner = self.member()
        ticket = self.submit(learner, row)
        self.error("outside_scope", self.clerk, "permits/approve", site=SITE, permit_id=ticket["permit_id"])
        self.error("permit_already_open", self.clerk, "permits/create", site=SITE,
                   terminal_id=row["terminal_id"], member_id=learner["member_id"], reason="重试", kind="initial")
        voucher = self.approve(ticket)
        self.error("permit_not_submitted", self.review, "permits/approve", site=SITE, permit_id=ticket["permit_id"])
        self.error("identity_unavailable", at_second, "member/collect", code=voucher["pickup_code"],
                   badge=learner["badge"], next_pin=PIN)
        self.collect(at_first, learner, voucher)
        session, _ = self.login(at_first, learner)
        self.assertEqual(session.call("member/profile")["member_id"], learner["member_id"])

    def test_intake_is_atomic_and_reuses_site_local_references(self):
        one = {"reference": "receipt-1", "name": "新同学"}
        two = {"reference": "receipt-2", "name": "新同学"}
        baseline = self.review.call("intake/import", site=SITE, entries=[one, two])
        self.assertEqual(baseline["created_count"], 2)
        duplicate = self.review.call("intake/import", site=SITE, entries=[two, one])
        self.assertEqual(duplicate["created_count"], 0)
        self.assertEqual(baseline["entries"][1]["member"], duplicate["entries"][0]["member"])
        third = {"reference": "receipt-3", "name": "另一个人"}
        changed = {**one, "name": "不同的名字"}
        self.error("intake_name_conflict", self.review, "intake/import", site=SITE, entries=[third, changed])
        self.error("not_found", self.review, "intake/find", site=SITE, reference=third["reference"])
        self.error("invalid_request", self.review, "intake/import", site=SITE, entries=[one, one])
        external = self.review.call("intake/import", site=OTHER, entries=[one])
        self.assertNotEqual(external["entries"][0]["member"]["member_id"], baseline["entries"][0]["member"]["member_id"])
        self.error("outside_scope", self.clerk, "intake/find", site=SITE, reference=one["reference"])

    def test_registration_suspension_is_local_and_reversible_only_for_new_seats(self):
        one, a = self.terminal()
        _, b = self.terminal(OTHER)
        member = self.activate(one, a)
        self.owner.call("roster/link", site=OTHER, member_id=member["member_id"])
        seat_a, _ = self.login(a, member)
        seat_b, _ = self.login(b, member)
        revoked = self.review.call("roster/availability", site=SITE, member_id=member["member_id"], enabled=False)
        self.assertFalse(revoked["registered"])
        self.error("identity_unavailable", seat_a, "member/profile")
        self.assertEqual(seat_b.call("member/profile")["site"], OTHER)
        self.review.call("roster/availability", site=SITE, member_id=member["member_id"], enabled=True)
        self.error("identity_unavailable", seat_a, "member/profile")
        replacement, _ = self.login(a, member)
        self.assertEqual(replacement.call("member/profile")["site"], SITE)


class ArchiveProtection(DeskCase):
    def prepared(self):
        terminal, device = self.terminal()
        member = self.activate(terminal, device)
        seat, _ = self.login(device, member)
        ticket = self.approve(self.submit(member, terminal, "recovery"))
        target = self.root / "backup.sqlite"
        archive.backup(self.lab.store, target)
        return terminal, member, seat, ticket, target

    def test_restore_never_reactivates_backup_secrets(self):
        terminal, member, seat, ticket, saved = self.prepared()
        recovered = self.root / "restored.sqlite"
        report = archive.restore(saved, recovered, self.lab.secrets, "new recovery phrase", clock=self.lab.clock)
        self.assertEqual(report["owner"], "owner")
        self.assertEqual(report["sites_closed"], 2)
        service = Service(Store(recovered, self.lab.secrets, self.lab.clock))
        from support import LocalClient
        api = LocalClient(service)
        self.error("identity_unavailable", api.as_staff(self.owner.credentials.staff), "staff/profile")
        self.error("identity_unavailable", api.at_terminal(terminal["terminal_secret"], seat.credentials.member),
                   "member/profile")
        self.error("identity_unavailable", api, "staff/login", username="owner", password=PASSWORDS["owner"])
        auth = api.call("staff/login", username="owner", password="new recovery phrase")
        owner = api.as_staff(auth["staff_session"])
        self.assertTrue(all(not site["enabled"] for site in owner.call("sites/list")["sites"]))
        self.error("password_reset_required", owner, "staff/availability", username="review01", enabled=True)
        owner.call("staff/password", username="review01", password="rotated reviewer phrase")
        owner.call("staff/availability", username="review01", enabled=True)
        owner.call("sites/availability", site=SITE, enabled=True)
        reviewer = api.as_staff(api.call("staff/login", username="review01",
                                        password="rotated reviewer phrase")["staff_session"])
        entries = reviewer.call("roster/list", site=SITE)
        self.assertEqual(entries["members"][0]["member_id"], member["member_id"])
        self.assertTrue(entries["members"][0]["credential_held"])
        permits = reviewer.call("permits/list", site=SITE, state="cancelled")["permits"]
        self.assertEqual([ticket["permit_id"]], [row["permit_id"] for row in permits])
        self.assertEqual(seat.call("member/profile")["site"], SITE)

    def test_backup_conflicts_do_not_touch_files_or_create_partial_restore(self):
        _, _, _, _, saved = self.prepared()
        initial = saved.read_bytes()
        self.assertEqual(0o600, os.stat(saved).st_mode & 0o777)
        summary = archive.inspect(saved, self.lab.secrets)
        self.assertEqual(summary["records"]["terminal"], 1)
        self.assertEqual(summary["records"]["permit"], 2)
        with self.assertRaises(FileExistsError):
            archive.backup(self.lab.store, saved)
        with self.assertRaises(RuntimeError):
            archive.inspect(saved, Secrets(b"x" * 32))
        target = self.root / "recovered.sqlite"
        with self.assertRaisesRegex(Exception, "设置新口令"):
            archive.restore(saved, target, self.lab.secrets, PASSWORDS["owner"])
        self.assertFalse(target.exists())
        self.assertEqual(saved.read_bytes(), initial)
        self.assertFalse(list(self.root.glob(".lessonpass-*")))

    def test_transaction_rolls_back_unexpected_errors(self):
        markers = []
        with self.assertRaisesRegex(RuntimeError, "retry"):
            with self.lab.store.transaction() as tx:
                tx.execute("UPDATE site SET enabled=0 WHERE code=?", (SITE,))
                markers.append(tx.now)
                self.assertEqual(tx.one("SELECT enabled FROM site WHERE code=?", (SITE,))[0], 0)
                raise RuntimeError("retry")
        self.assertEqual(markers, [self.lab.clock.tick])
        self.assertTrue(self.review.call("sites/list")["sites"][1]["enabled"])
        profile = self.lab.service.handle("staff/profile", {}, Credentials(staff=self.owner.credentials.staff))[1]
        self.assertTrue(profile["owner"])
