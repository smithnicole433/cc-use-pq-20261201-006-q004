from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from threading import Thread

from lessonpass import directory
from lessonpass.client import Client
from lessonpass.crypto import Secrets
from lessonpass.http_api import Server
from lessonpass.operations import Credentials, Service
from lessonpass.protocol import Problem
from lessonpass.storage import Store

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "reading-room.json"
PASSWORDS = {
    "owner": "sample owner phrase 1",
    "clerk01": "sample clerk phrase 2",
    "review01": "sample reviewer phrase 3",
}
PIN = "162534"
NEXT_PIN = "271946"
SITE = "orchard"
OTHER = "bridge"


@dataclass
class Clock:
    tick: int = 1_790_000_000

    def __call__(self) -> int:
        return self.tick

    def advance(self, seconds: int) -> None:
        self.tick += seconds


class Lab:
    def __init__(self, path: Path):
        self.clock = Clock()
        self.secrets = Secrets(bytes(range(32)))
        self.store = Store(path, self.secrets, self.clock)
        self.store.initialize()
        with self.store.transaction() as tx:
            directory.bootstrap(tx, "owner", "合成管理员", PASSWORDS["owner"])
        self.service = Service(self.store)
        self.fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))

    def populate(self, api):
        owner = api.as_staff(self.login(api, "owner"))
        for site in self.fixture["sites"]:
            owner.call("sites/create", **site)
        for row in self.fixture["staff"]:
            owner.call(
                "staff/create", username=row["username"], name=row["name"],
                password=PASSWORDS[row["username"]],
            )
            for site in self.fixture["sites"]:
                owner.call("staff/assign", username=row["username"], site=site["site"], role=row["role"])
        clerk = api.as_staff(self.login(api, "clerk01"))
        reviewer = api.as_staff(self.login(api, "review01"))
        return owner, clerk, reviewer

    @staticmethod
    def login(api, username):
        return api.call("staff/login", username=username, password=PASSWORDS[username])["staff_session"]


@dataclass(frozen=True)
class LocalClient:
    service: Service
    credentials: Credentials = Credentials()

    def call(self, action, **payload):
        return self.service.handle(action, payload, self.credentials)[1]

    def as_staff(self, secret):
        return LocalClient(self.service, Credentials(staff=secret))

    def at_terminal(self, secret, seat=None):
        return LocalClient(self.service, Credentials(terminal=secret, member=seat))


class DeskCase(unittest.TestCase):
    wire = False

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.lab = Lab(self.root / "lessons.sqlite")
        if self.wire:
            self.server = Server("127.0.0.1", 0, self.lab.service)
            thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            thread.start()
            self.addCleanup(thread.join, 2)
            self.addCleanup(self.server.server_close)
            self.addCleanup(self.server.shutdown)
            self.api = Client(self.server.server_port)
        else:
            self.api = LocalClient(self.lab.service)
        self.owner, self.clerk, self.review = self.lab.populate(self.api)

    def terminal(self, site=SITE):
        row = self.owner.call("terminals/provision", site=site, label=self.lab.fixture["terminal_label"])
        return row, self.api.at_terminal(row["terminal_secret"])

    def member(self, site=SITE):
        return self.review.call("roster/create", site=site, name="小禾")

    def submit(self, member, terminal, kind="initial"):
        return self.clerk.call(
            "permits/create", site=terminal["site"], terminal_id=terminal["terminal_id"],
            member_id=member["member_id"], kind=kind, reason="学员本人到场",
        )

    def approve(self, request):
        return self.review.call("permits/approve", site=request["site"], permit_id=request["permit_id"])

    def collect(self, device, member, voucher, pin=PIN):
        return device.call("member/collect", code=voucher["pickup_code"], badge=member["badge"], next_pin=pin)

    def activate(self, terminal, device, member=None):
        member = member or self.member(terminal["site"])
        voucher = self.approve(self.submit(member, terminal))
        result = self.collect(device, member, voucher)
        self.assertTrue(result["requires_login"])
        return member

    def login(self, device, member, pin=PIN):
        challenge = device.call("member/begin")["challenge"]
        result = device.call("member/login", challenge=challenge, badge=member["badge"], pin=pin)
        return self.api.at_terminal(device.credentials.terminal, result["member_session"]), result

    def error(self, code, client, action, /, *, status=None, **payload):
        with self.assertRaises(Problem) as caught:
            client.call(action, **payload)
        self.assertEqual(code, caught.exception.code)
        if status is not None:
            self.assertEqual(status, caught.exception.status)
        return caught.exception
