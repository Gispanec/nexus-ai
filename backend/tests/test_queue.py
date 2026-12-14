"""Queue contract, including contention between independent SQLite connections."""

import hashlib
import json
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from nexus.queue import Queue, QueueError


class QueueTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "jobs.db"
        self.now = 1_800_000_000
        self.q = self.client()
        self.q.init()

    def client(self):
        return Queue(self.path, clock=lambda: self.now)

    def race(self, operation):
        ready = threading.Barrier(8, timeout=10)

        def run(n):
            client = self.client()
            ready.wait()
            return operation(client, n)

        with ThreadPoolExecutor(max_workers=8) as pool:
            return list(pool.map(run, range(8)))

    def test_concurrent_deduplication_claim_cap_and_single_completion(self):
        def submit(q, _):
            return q.submit("p", "shared", {"a": 1}, idempotency_key="request")

        shared = {job["id"] for job in self.race(submit)}
        self.assertEqual(len(shared), 1)
        self.assertEqual(len(self.q.events()), 1)
        for i in range(5):
            self.q.submit("p", f"work-{i}", {})
        leases = self.race(lambda q, n: q.claim(str(n), max_active=3))
        taken = [job for job in leases if job]
        self.assertEqual(len(taken), 3)
        self.assertEqual(len({job["id"] for job in taken}), 3)
        job = next(t for t in taken if t["id"] in shared)

        def finish(q, n):
            try:
                return q.complete(job["id"], job["token"], {"n": n})["state"]
            except QueueError as exc:
                return exc.code

        outcomes = self.race(finish)
        self.assertEqual(outcomes.count("done"), 1)
        self.assertEqual(outcomes.count("stale_lease"), 7)
        self.now += 1
        self.assertEqual(submit(self.q, 0)["state"], "done")
        with self.assertRaises(QueueError) as conflict:
            self.q.submit("p", "different", {"a": 1}, idempotency_key="request")
        self.assertEqual(conflict.exception.status_code, 409)
        self.assertNotIn(self.q.submit("other", "shared", {}, idempotency_key="request")["id"], shared)

    def test_expired_lease_fenced_across_restart_checkpoint_survives(self):
        tid = self.q.submit("p", "checkpoint", {}, max_attempts=2)["id"]
        token = self.q.claim("worker", ttl=10)["token"]
        self.q.partial(tid, token, {"offset": 34})
        self.now += 9
        self.q.heartbeat(tid, token, ttl=10)
        self.now += 2
        other = self.client()
        other.init()
        self.assertIsNone(other.claim("new"))
        self.now += 8
        with self.assertRaises(QueueError):
            self.q.complete(tid, token, "too late")
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT state,token_hash FROM queue_tasks WHERE id=?", (tid,)).fetchone()
            self.assertEqual(row, ("queued", None))
        lease = other.claim("new", ttl=2)
        self.assertEqual((lease["id"], lease["attempts"], lease["partial"]), (tid, 2, {"offset": 34}))
        self.assertNotEqual(lease["token"], token)
        for method, args in ((self.q.partial, ({},)), (self.q.heartbeat, ()),
                             (self.q.complete, ("late",)), (self.q.fail, ("late",))):
            with self.assertRaises(QueueError) as denied:
                method(tid, token, *args)
            self.assertEqual(denied.exception.status_code, 403)
        self.now += 2
        self.assertIsNone(other.claim("new"))
        self.assertEqual(self.q.get(tid)["state"], "failed")
        self.assertEqual([e["type"] for e in other.events()].count("expired"), 2)
        with self.assertRaises(QueueError):
            self.q.action(tid, "retry")

    def test_gates_recheck_all_executors_and_block_dependents(self):
        tid = self.q.submit("p", "source", {"kind": "agent"}, agent_id="a",
                            requires_review=True, requires_approval=True)["id"]
        for refs in ({"parent_id": tid}, {"depends_on": [tid]}, {"depends_on": ["missing"]}):
            with self.assertRaises(QueueError):
                self.q.submit("other", "invalid", {}, **refs)
        child = self.q.submit("p", "use", {}, depends_on=[tid], parent_id=tid, priority=100)
        self.assertEqual(child["blocked_by"], [tid])
        self.assertIsNone(self.q.claim("first", agent_id="a"))
        with self.assertRaises(QueueError):
            self.q.action(tid, "resume")
        self.q.action(tid, "approve")
        lease = self.q.claim("first", agent_id="a")
        self.assertEqual(self.q.complete(tid, lease["token"], {"draft": 1})["state"], "review")
        self.assertIsNone(self.q.claim("next"))
        self.assertEqual(self.q.review(tid, "owner", False, "fix")["state"], "queued")
        lease = self.q.claim("second", agent_id="a")
        self.assertEqual(lease["review_note"], "fix")
        self.q.complete(tid, lease["token"], {"draft": 2})
        for principal in ("FIRST", "second", "a"):
            with self.assertRaises(QueueError) as denied:
                self.q.review(tid, principal, True)
            self.assertEqual(denied.exception.code, "self_review")
        accepted = self.q.review(tid, "owner", True, "ok")
        self.assertEqual((accepted["state"], accepted["result"]), ("done", {"draft": 2}))
        self.assertEqual(self.q.claim("next")["id"], child["id"])

    def test_routing_time_priority_and_model_opt_in_before_claim(self):
        model = self.q.submit("p", "model", {"kind": "agent"}, agent_id="a", priority=100)
        foreign = self.q.submit("other", "model", {"kind": "agent"}, agent_id="a", priority=100)
        self.q.submit("p", "later", {"kind": "text"}, priority=99, available_at=self.now + 10)
        self.q.submit("p", "low", {"kind": "text"}, priority=1)
        self.q.submit("p", "high", {"kind": "text"}, priority=90)
        self.assertEqual(self.q.claim("w", builtins_only=True, agent_id="a")["title"], "high")
        self.assertEqual(self.q.claim("w", project_id="p", agent_id="b")["title"], "low")
        self.assertIsNone(self.q.claim("w", builtins_only=True))
        self.assertIsNone(self.q.claim("w"))
        self.assertEqual(self.q.claim("w", project_id="p", agent_id="a")["id"], model["id"])
        self.assertIsNone(self.q.claim("w", project_id="p", agent_id="a"))
        self.now += 10
        self.assertEqual(self.q.claim("w", builtins_only=True)["title"], "later")
        self.assertEqual(self.q.get(foreign["id"])["attempts"], 0)

    def test_pause_cancel_retry_and_rejection_never_reset_attempts(self):
        tid = self.q.submit("p", "paused", {}, requires_review=True)["id"]
        token = self.q.claim("w")["token"]
        self.q.action(tid, "pause")
        with self.assertRaises(QueueError):
            self.q.complete(tid, token, "late")
        self.assertIsNone(self.q.claim("w"))
        self.q.action(tid, "resume")
        second = self.q.claim("w")
        self.assertEqual(self.q.fail(tid, second["token"], "bad", retryable=False)["state"], "failed")
        self.q.action(tid, "retry")
        last = self.q.claim("w")
        self.assertEqual(last["attempts"], 3)
        self.q.complete(tid, last["token"], "draft")
        self.assertEqual(self.q.review(tid, "owner", False)["state"], "failed")
        self.assertIsNone(self.q.claim("w"))
        tid = self.q.submit("p", "cancel", {})["id"]
        token = self.q.claim("w")["token"]
        self.q.action(tid, "cancel")
        with self.assertRaises(QueueError):
            self.q.heartbeat(tid, token)
        self.assertEqual(self.q.get(tid)["state"], "cancelled")

    def test_token_hash_only_and_metadata_only_cursor(self):
        tid = self.q.submit("p", "secret-title", {"text": "secret-input"}, idempotency_key="secret-key")["id"]
        token = self.q.claim("secret-worker")["token"]
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT token_hash FROM queue_tasks WHERE id=?", (tid,)).fetchone()
            self.assertEqual(row[0], hashlib.sha256(token.encode()).digest())
            self.assertNotIn(token, "\n".join(db.iterdump()))
        with self.assertRaises(QueueError):
            self.q.complete(tid, token, {"token": token})
        self.q.partial(tid, token, "secret-checkpoint")
        self.q.submit("q", "unrelated", {})
        self.q.complete(tid, token, "secret-result")
        first = self.q.events("p", limit=2)
        rest = self.q.events("p", after=first[-1]["id"])
        self.assertEqual([e["type"] for e in first + rest], ["submitted", "claimed", "partial", "completed"])
        self.assertNotIn("secret-", json.dumps(first + rest))
        self.assertNotIn(token, json.dumps([self.q.list(), self.q.events()]))
        self.assertNotIn("token_hash", self.q.get(tid))
