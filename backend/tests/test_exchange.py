"""Exercise the actual HTTP exchange boundary on an isolated SQLite database."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from nexus.api import create_app

OWNER = "owner-test-" * 5
WORKER = "worker-test-" * 5


class ExchangeTests(TestCase):
    def setUp(self):
        d = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"NEXUS_OWNER_TOKEN": OWNER, "NEXUS_WORKER_TOKEN": WORKER}))
        self.path = Path(d) / "test.sqlite"
        self.now = 1_800_000_000
        self.start_app()
        self.pid = self.post("/projects", {"name": "Private name", "goal": "Not for export"}).json()["id"]
        self.create = f"/projects/{self.pid}/exchange"
        self.request = {"title": "Проверить", "executor": "dot", "prompt": "Сколько будет 2 + 3?",
                        "criteria": "Одно число", "idempotency_key": "private-key"}
        self.tid = self.post(self.create, self.request).json()["id"]
        self.task = f"/tasks/{self.tid}"
        self.issue = self.task + "/exchange/issue"
        self.receive = self.task + "/exchange/import"

    def start_app(self):
        app = create_app(self.path, scheduler=False)
        self.q = app.state.queue
        self.q._clock = lambda: self.now
        self.client = self.enterContext(TestClient(app))

    def post(self, url, body, auth=OWNER):
        return self.client.post("/api" + url, headers={"Authorization": "Bearer " + auth}, json=body)

    def packet(self, **args):
        response = self.post(self.issue, {"ttl": 60, **args})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")
        issued = response.json()
        assignment = issued["assignment"]
        for private in ("Private name", "Not for export", "private-key", self.pid, "capability", OWNER, WORKER):
            self.assertNotIn(private, json.dumps(assignment))
        return {"reply": dict(assignment["reply_template"], text="5"), "capability": issued["capability"]}

    def test_owner_only_lease_not_a_worker_or_owner_credential(self):
        self.assertEqual(self.post(self.create, self.request).json()["id"], self.tid)
        self.assertEqual(self.post(self.create, dict(self.request, prompt="other")).status_code, 409)
        self.assertIsNone(self.q.claim("local"))
        self.assertIsNone(self.post("/worker/claim", {"worker_id": "any"}, WORKER).json())
        self.assertEqual(self.post(self.issue, {}, WORKER).status_code, 401)
        packet = self.packet()
        cap = packet["capability"]
        self.assertEqual(self.post(self.issue, {}).status_code, 409)
        for auth in (cap, WORKER):
            self.assertEqual(self.post(self.receive, packet, auth).status_code, 401)
        self.assertEqual(self.post("/worker" + self.task + "/complete",
                                   {"token": cap, "result": {}}, WORKER).status_code, 403)
        changed = cap[:-1] + ("A" if cap[-1] != "A" else "B")
        self.assertEqual(self.post(self.receive, dict(packet, capability=changed)).status_code, 403)
        for changes in ({"attempt": True}, {"task_id": "another"}, {"type": "approve"},
                        {"text": cap}, {"sources": ["file:///tmp/secret"]}, {"approved": True}):
            r = self.post(self.receive, dict(packet, reply=dict(packet["reply"], **changes), dry_run=False))
            self.assertGreaterEqual(r.status_code, 400)
            self.assertNotIn(cap, r.text)
        self.assertEqual(self.q.get(self.tid)["state"], "running")
        with self.q._connection() as db:
            self.assertNotIn(cap, "\n".join(db.iterdump()))

    def test_read_only_preview_checkpoint_restart_and_concurrent_review(self):
        packet = self.packet()
        before = self.q.events()
        self.assertTrue(self.post(self.receive, packet).json()["dry_run"])
        self.assertEqual(before, self.q.events())
        checkpoint = dict(packet, dry_run=False, reply=dict(packet["reply"], type="checkpoint", text="draft"))
        for _ in range(2):
            self.assertEqual(self.post(self.receive, checkpoint).json()["state"], "running")
        self.assertEqual([e["type"] for e in self.q.events()].count("partial"), 1)
        self.start_app()
        self.assertEqual(self.q.get(self.tid)["partial"]["text"], "draft")
        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(pool.map(lambda _: self.post(self.receive, dict(packet, dry_run=False)).status_code, range(2)))
        self.assertEqual(sorted(statuses), [200, 409])
        task = self.q.get(self.tid)
        self.assertEqual((task["state"], task["result"]["text"]), ("review", "5"))
        self.assertEqual([e["type"] for e in self.q.events()].count("completed"), 1)
        self.assertEqual(self.post(self.task + "/review", {"approved": True}).json()["state"], "done")
        self.assertEqual(self.post(self.issue, {"retry": True, "expected_attempt": 1}).status_code, 409)

    def test_only_owner_can_reassign_expired_lease_not_a_rejected_result(self):
        old = self.packet()
        self.now += 60
        self.assertEqual(self.post(self.receive, old).status_code, 409)
        with self.q._connection() as db:
            self.assertEqual(db.execute("SELECT state FROM queue_tasks").fetchone()[0], "running")
        self.assertEqual(self.q.get(self.tid)["state"], "failed")
        self.assertEqual(self.post(self.issue, {}).status_code, 409)
        self.assertEqual(self.post(self.task + "/actions", {"action": "retry"}).status_code, 409)
        new = self.packet(retry=True, expected_attempt=1)
        self.assertEqual(new["reply"]["attempt"], 2)
        self.assertEqual(self.post(self.receive, dict(new, capability=old["capability"])).status_code, 403)
        self.assertEqual(self.post(self.receive, dict(new, reply=old["reply"])).status_code, 409)
        self.assertEqual(self.post(self.receive, dict(new, dry_run=False)).json()["state"], "review")
        self.assertEqual(self.post(self.task + "/review", {"approved": False}).json()["state"], "failed")
        self.assertEqual(self.post(self.issue, {"retry": True, "expected_attempt": 2}).status_code, 409)

    def test_scope_dependencies_and_paused_project(self):
        def create_task(key, deps):
            return self.post(self.create, dict(self.request, executor="work", idempotency_key=key,
                                               depends_on=deps)).json()["id"]
        child = create_task("child", [self.tid])
        other = create_task("other", [])
        self.assertEqual(self.post(f"/tasks/{child}/exchange/issue", {}).status_code, 409)
        packet = self.packet()
        cap = self.post(f"/tasks/{other}/exchange/issue", {}).json()["capability"]
        self.assertEqual(self.post(self.receive, dict(packet, capability=cap)).status_code, 403)
        self.client.patch(f"/api/projects/{self.pid}", headers={"Authorization": "Bearer " + OWNER},
                          json={"status": "paused"}).raise_for_status()
        self.assertEqual(self.post(self.receive, dict(packet, dry_run=False)).status_code, 409)
        self.assertEqual(self.q.get(self.tid)["state"], "running")
