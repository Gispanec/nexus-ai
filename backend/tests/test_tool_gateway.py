"""Real SQLite/lease and HTTP tests. No network service or model account needed."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from nexus.api import create_app
from nexus.queue import Queue, QueueError
from nexus.store import Store
from nexus.tool_gateway import ToolGateway, TOOL_NAMES


def grants(**changes):
    return dict({"tools": sorted(TOOL_NAMES), "can_delegate": True,
                 "max_delegation_depth": 2, "max_children": 2}, **changes)


def call(tool, key="call_1", **args):
    return {"tool": tool, "call_id": key, "arguments": args}


def proposal(aid, key="child_1", **extra):
    return call("delegate", key, agent_id=aid, title="Проверить текст", prompt="Test input", **extra)


class GatewayTests(TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "nexus.sqlite"
        self.store = Store(self.path)
        self.now = 1_800_000_000
        self.q = Queue(self.path, clock=lambda: self.now)
        self.g = ToolGateway(self.q)
        self.store.init()
        self.q.init()
        self.g.init()
        self.pid = self.store.save_project({"name": "Alpha"})["id"]
        self.lead = self.agent("Leader", grants())
        self.mid = self.agent("Deputy", grants())
        self.leaf = self.agent("Specialist", {"tools": ["checkpoint"]})
        self.team = self.store.save_item(self.pid, "teams", {
            "name": "Test", "members": [{"agent_id": self.lead, "role": "leader"},
                {"agent_id": self.mid, "role": "leader", "parent_id": self.lead},
                {"agent_id": self.leaf, "role": "specialist", "parent_id": self.mid}]})
        self.t = self.start(self.lead)

    def agent(self, name, config, provider="ollama", pid=None):
        return self.store.save_agent({"name": name, "provider": provider, "project_id": pid or self.pid,
                                      "model": "test-model", "config": config})["id"]

    def start(self, aid):
        job = self.q.submit(self.pid, "Parent", {"kind": "agent", "prompt": "Owner brief"},
                            agent_id=aid, priority=30, max_attempts=2)
        task = self.q.claim("worker:local", agent_id=aid, ttl=60)
        self.assertEqual(job["id"], task["id"])
        return task

    def run_call(self, body, task=None):
        t = task or self.t
        return self.g.call(t["id"], t["token"], body)

    def denied(self, code, body, task=None):
        with self.assertRaises(QueueError) as denial:
            self.run_call(body, task)
        self.assertEqual(denial.exception.code, code)

    def schemas(self, task=None):
        t = task or self.t
        return {schema["name"]: schema["parameters"] for schema in self.g.allowed_schemas(t["id"], t["token"])}

    def test_concurrent_replay_one_child_even_after_restart(self):
        barrier = Barrier(6)
        body = proposal(self.mid)

        def run(_):
            gateway = ToolGateway(Queue(self.path, clock=lambda: self.now))
            barrier.wait(timeout=10)
            return gateway.call(self.t["id"], self.t["token"], body)

        with ThreadPoolExecutor(max_workers=6) as pool:
            replies = list(pool.map(run, range(6)))
        self.assertEqual(sum(r["replayed"] for r in replies), 5)
        self.assertEqual(len({r["result"]["id"] for r in replies}), 1)
        self.assertEqual(len(self.q.list()), 2)
        self.g.init()
        self.assertTrue(self.run_call(body)["replayed"])
        changed = proposal(self.mid)
        changed["arguments"]["prompt"] = "Different"
        self.denied("idempotency_conflict", changed)
        self.assertEqual(len(self.g.history(self.t["id"])), 1)
        self.assertEqual([e["type"] for e in self.q.events()].count("tool_delegate"), 1)
        with self.store.connection() as db:
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
            self.assertNotIn(self.t["token"], "\n".join(db.iterdump()))

    def test_receipt_failure_rolls_back_the_child_and_event(self):
        with self.store.connection(True) as db:
            db.execute("""CREATE TRIGGER simulate_failure BEFORE INSERT ON nexus_tool_calls
                BEGIN SELECT RAISE(ABORT, 'artificial failure'); END""")
        before = self.q.events()
        with self.assertRaises(sqlite3.IntegrityError):
            self.run_call(proposal(self.mid))
        self.assertEqual(self.q.events(), before)
        self.assertEqual(len(self.q.list()), 1)
        self.assertEqual(self.g.history(self.t["id"]), [])

    def test_only_live_leased_agent_current_grant_and_real_hierarchy(self):
        enums = self.schemas()["delegate"]["properties"]["agent_id"]["enum"]
        self.assertEqual(enums, [self.mid])
        other = self.store.save_project({"name": "Other"})["id"]
        for target in (self.lead, self.leaf, self.agent("Foreign", {}, pid=other), self.agent("Outside team", {})):
            self.denied("tool_forbidden", proposal(target))
        self.store.save_agent({"enabled": False}, self.mid)
        self.denied("tool_forbidden", proposal(self.mid))
        self.store.save_agent({"enabled": True}, self.mid)
        self.store.save_item(self.pid, "teams", {"template": True}, self.team["id"])
        self.assertNotIn("delegate", self.schemas())
        self.denied("tool_forbidden", proposal(self.mid))
        self.store.save_item(self.pid, "teams", {"template": False}, self.team["id"])
        self.store.save_project({"status": "paused"}, self.pid)
        self.denied("tool_forbidden", call("project_status"))
        self.store.save_project({"status": "active"}, self.pid)
        self.store.save_agent({"config": {"tools": ["project_status"]}}, self.lead)
        self.denied("tool_forbidden", proposal(self.mid))
        self.store.save_agent({"enabled": False}, self.lead)
        self.denied("tool_forbidden", call("project_status"))
        self.assertEqual(self.schemas(), {})
        self.assertEqual(self.g.history(self.t["id"]), [])

    def test_checkpoint_append_only_expiry_reclaim_replay_and_cancel(self):
        first = call("checkpoint", "one", text="Section 1")
        second = call("checkpoint", "two", text="Section 2")
        self.run_call(first)
        self.run_call(second)
        self.assertTrue(self.run_call(first)["replayed"])
        self.assertEqual(self.q.get(self.t["id"])["partial"], {"text": "Section 2"})
        self.denied("invalid_token", first, dict(self.t, token="invalid"))
        self.now += 60
        self.denied("stale_lease", first)
        newer = self.q.claim("worker:other", agent_id=self.lead)
        self.denied("invalid_token", first)
        self.assertFalse(self.run_call(first, newer)["replayed"])
        self.q.action(newer["id"], "cancel")
        self.denied("stale_lease", first, newer)
        notes = self.g.history(newer["id"])
        self.assertEqual([(r["attempt"], r["checkpoint"]) for r in notes],
                         [(1, "Section 1"), (1, "Section 2"), (2, "Section 1")])
        self.assertNotIn("Section", json.dumps(self.q.events()))

    def test_no_raw_payload_reads_no_arbitrary_tools_or_options(self):
        unrelated = self.q.submit(self.pid, "Sensitive", {"text": "Unrelated"})
        self.denied("tool_forbidden", call("task_status", task_id=unrelated["id"]))
        self.denied("tool_forbidden", call("read_url", url="https://example.invalid"))
        self.denied("invalid_tool_call", proposal(self.mid, requires_approval=False))
        self.denied("invalid_tool_call", proposal(self.mid, nexus_connection={"account_id": "other"}))
        self.denied("invalid_tool_call", dict(call("project_status"), project_id="other"))
        self.denied("invalid_tool_call", call("project_status", "bad\nkey"))
        self.denied("invalid_input", call("checkpoint", text="a" * 2049))
        self.denied("credential_in_data", call("checkpoint", text=self.t["token"]))
        self.denied("credential_in_data", call("checkpoint", self.t["token"], text="hello"))
        self.assertEqual(self.run_call(call("project_status"))["result"]["task_states"], {"queued": 1, "running": 1})
        self.assertEqual(set(self.run_call(call("task_status", "s"))["result"]), {"id", "state", "attempts"})
        self.assertNotIn("Unrelated", json.dumps(self.g.history(self.t["id"])))

    def test_sibling_edges_fanout_approval_and_independent_review(self):
        child = self.run_call(proposal(self.mid))["result"]["id"]
        submitted = self.q.get(child)
        self.assertEqual((submitted["parent_id"], submitted["agent_id"], submitted["priority"]),
                         (self.t["id"], self.mid, 30))
        self.assertEqual((submitted["state"], submitted["max_attempts"], submitted["requires_review"]),
                         ("approval", 1, True))
        self.assertIsNone(self.q.claim("worker:review", agent_id=self.mid))
        self.denied("tool_forbidden", proposal(self.mid, "bad", depends_on=[self.t["id"]]))
        follower = self.run_call(proposal(self.mid, "second", depends_on=[child]))["result"]["id"]
        self.assertEqual(self.q.get(follower)["blocked_by"], [child])
        self.q.action(follower, "approve")
        self.assertIsNone(self.q.claim("worker:review", agent_id=self.mid))
        self.denied("delegation_limit", proposal(self.mid, "third"))
        self.assertNotIn("delegate", self.schemas())
        self.q.action(child, "approve")
        leased = self.q.claim("worker:review", agent_id=self.mid)
        self.q.complete(child, leased["token"], {"text": "private"})
        self.assertIsNone(self.q.claim("worker:review", agent_id=self.mid))
        self.q.review(child, "owner", True)
        self.assertEqual(self.q.claim("worker:review", agent_id=self.mid)["id"], follower)
        status = self.run_call(call("task_status", "s", task_id=child))["result"]
        self.assertEqual(status, {"id": child, "state": "done", "attempts": 1})

    def test_ancestor_depth_and_cancellation_only_of_gateway_tree(self):
        manual = self.q.submit(self.pid, "Manually linked", {"kind": "text"}, parent_id=self.t["id"], priority=1)
        first = self.run_call(proposal(self.mid))["result"]["id"]
        self.q.action(first, "approve")
        second = self.q.claim("worker:second", agent_id=self.mid)
        self.assertEqual(second["id"], first)
        self.store.save_agent({"config": grants(max_delegation_depth=1)}, self.lead)
        self.denied("tool_forbidden", proposal(self.leaf), second)
        self.store.save_agent({"config": grants()}, self.lead)
        grandchild = self.run_call(proposal(self.leaf), second)["result"]["id"]
        self.q.action(self.t["id"], "cancel")
        self.assertEqual(self.q.get(first)["state"], "cancelled")
        self.assertEqual(self.q.get(grandchild)["state"], "cancelled")
        self.assertEqual(self.q.get(manual["id"])["state"], "queued")
        self.denied("stale_lease", proposal(self.leaf), second)

    def test_delegation_retains_verified_workflow_version_not_graph_inputs(self):
        from nexus.workflows import Workflows
        wf = Workflows(self.path, self.q, check_agent=lambda _pid, aid: self.store.agent(aid))
        wf.init()
        graph = {"nodes": [{"id": "start", "type": "start", "data": {"value": "private"}},
                           {"id": "lead", "type": "agent", "data": {"agent_id": self.lead}},
                           {"id": "end", "type": "end"}],
                 "edges": [{"source": "start", "target": "lead"}, {"source": "lead", "target": "end"}]}
        wid = wf.create(self.pid, "Flow", graph)["id"]
        run = wf.start(wid)
        wf.version(wid, graph)
        t = self.q.claim("worker:launch", agent_id=self.lead)
        child = self.run_call(proposal(self.mid), t)["result"]["id"]
        payload = self.q.get(child)["payload"]
        self.assertEqual(payload["nexus_origin"], {"workflow_id": wid, "run_id": run["id"], "version": 1})
        self.assertNotIn("inputs", payload)
        self.q.submit(self.pid, "Not a workflow task", t["payload"], agent_id=self.lead)
        copy = self.q.claim("worker:copy", agent_id=self.lead)
        copied = self.run_call(proposal(self.mid), copy)["result"]["id"]
        self.assertNotIn("nexus_origin", self.q.get(copied)["payload"])

    def test_per_attempt_and_project_bounds(self):
        for i in range(32):
            self.run_call(call("task_status", str(i)))
        self.assertTrue(self.run_call(call("task_status", "0"))["replayed"])
        self.denied("tool_limit", call("project_status", "extra"))
        self.assertFalse(self.schemas())
        self.store.save_agent({"config": grants(max_children=8)}, self.lead)
        for _ in range(2):
            t = self.start(self.lead)
            for i in range(8):
                self.run_call(proposal(self.mid, str(i)), t)
        self.denied("delegation_limit", proposal(self.mid), self.start(self.lead))

    def online_task(self):
        from nexus.plan_service import PlanService
        service = PlanService(self.path, self.store, self.q, self.g)
        service.init()
        leader = self.agent("Online lead", grants(), "chatgpt_plan")
        child = self.agent("Online expert", {}, "chatgpt_plan")
        self.store.save_item(self.pid, "teams", {"name": "Online", "members": [
            {"agent_id": leader, "role": "leader"},
            {"agent_id": child, "role": "worker", "parent_id": leader},
            {"agent_id": self.mid, "role": "worker", "parent_id": leader}]})
        pin = {"account_id": "test-account", "generation": "test-generation"}
        with self.store.connection(True) as db:
            db.execute("UPDATE nexus_plan_policy SET generation=?, armed=1", (pin["generation"],))
        self.q.submit(self.pid, "Online", {"kind": "agent", "prompt": "brief", "nexus_connection": pin},
                      agent_id=leader, max_attempts=1)
        t = self.q.claim_online(pin, ["chatgpt_plan"], 2, 8)
        self.assertIsNotNone(t)
        return service, t, child, pin

    def test_same_online_provider_connection_pin_and_policy_pause(self):
        service, t, child, pin = self.online_task()
        self.assertEqual(self.schemas(t)["delegate"]["properties"]["agent_id"]["enum"], [child])
        self.denied("tool_forbidden", proposal(self.mid), t)
        result = self.run_call(proposal(child), t)["result"]
        self.assertEqual(self.q.get(result["id"])["payload"],
                         {"kind": "agent", "prompt": "Test input", "nexus_connection": pin})
        service.disarm()
        self.assertFalse(self.schemas(t))
        self.denied("tool_forbidden", proposal(child, "after-disarm"), t)


    def test_online_service_to_tool_to_child_via_mock_transport(self):
        from nexus.siwc import Credentials
        service, task, child, pin = self.online_task()
        credentials = Credentials("fake-oauth-only", "openid resource.invoke chatgpt.tokens.use.direct",
                                  "test-host", pin["account_id"], pin["generation"])
        requests = []

        def receive(request):
            requests.append(request)
            if request.method == "GET":
                return httpx.Response(200, json={"models": [
                    {"slug": "test-model", "display_name": "Local test", "visibility": "list"}]})
            args = proposal(child)["arguments"]
            event = {"type": "response.completed", "response": {"status": "completed", "output": [{
                "type": "function_call", "status": "completed", "name": "delegate",
                "namespace": "nexus", "call_id": "local_call", "arguments": json.dumps(args)}]}}
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content=("data: " + json.dumps(event) + "\n\n").encode())

        client = httpx.AsyncClient(transport=httpx.MockTransport(receive), trust_env=False)
        with (patch.object(service.oauth, "credentials", return_value=credentials),
              patch("nexus.plan_service.httpx.AsyncClient", return_value=client)):
            asyncio.run(service._attempt(task))
        self.assertEqual([r.method for r in requests], ["GET", "POST"])
        self.assertNotIn(task["token"], requests[-1].content.decode())
        tools = json.loads(requests[-1].content)["tools"][0]["tools"]
        schema = next(t for t in tools if t["name"] == "delegate")
        self.assertEqual(schema["parameters"]["properties"]["agent_id"]["enum"], [child])
        parent = self.q.get(task["id"])
        self.assertEqual(parent["state"], "done")
        receipt, = parent["result"]["tool_receipts"]
        created = self.q.get(receipt["result"]["id"])
        self.assertEqual((created["agent_id"], created["state"], created["requires_review"]),
                         (child, "approval", True))
        with self.store.connection() as db:
            self.assertNotIn(credentials.access_token, "\n".join(db.iterdump()))


class GatewayAPITests(TestCase):
    def test_http_owner_worker_and_lease_separation(self):
        wd = Path(self.enterContext(TemporaryDirectory()))
        owner, worker = "owner-test-" * 4, "worker-test-" * 4
        self.enterContext(patch.dict(os.environ, {"NEXUS_OWNER_TOKEN": owner, "NEXUS_WORKER_TOKEN": worker,
            "NEXUS_SIWC_DIR": str(wd / "private")}))
        app = create_app(wd / "test.db", scheduler=False)
        c = self.enterContext(TestClient(app))
        oh, wh = ({"Authorization": "Bearer " + token} for token in (owner, worker))
        self.assertEqual(c.get("/api/tools", headers=wh).status_code, 401)
        catalog = c.get("/api/tools", headers=oh).json()["tools"]
        self.assertEqual({item["name"] for item in catalog}, TOOL_NAMES)
        pid = c.post("/api/projects", headers=oh, json={"name": "Pilot"}).json()["id"]
        agent = {"name": "Note taker", "provider": "ollama", "model": "local", "project_id": pid,
                 "config": {"tools": ["checkpoint"]}}
        aid = c.post("/api/agents", headers=oh, json=agent).json()["id"]
        t = c.post(f"/api/projects/{pid}/tasks", headers=oh, json={"title": "Sample", "agent_id": aid,
            "payload": {"kind": "agent", "prompt": "Test"}}).json()
        lease = c.post("/api/worker/claim", headers=wh, json={"worker_id": "w", "model_enabled": True,
            "agent_id": aid}).json()
        self.assertEqual(lease["id"], t["id"])
        url = f"/api/worker/tasks/{t['id']}/tool"
        body = dict(call("checkpoint", text="entered"), token=lease["token"])
        self.assertEqual(c.post(url, headers=oh, json=body).status_code, 401)
        self.assertEqual(c.post(url, headers=wh, json=body).json()["result"], {"saved": True})
        history = f"/api/tasks/{t['id']}/tools"
        self.assertEqual(c.get(history, headers=wh).status_code, 401)
        self.assertEqual(c.get(history, headers=oh).json()["calls"][0]["checkpoint"], "entered")
