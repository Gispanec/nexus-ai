"""Integration tests against the real queue in the same SQLite file."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from nexus.queue import Queue
from nexus.workflows import Workflows


def node(ident, kind, **data):
    return dict(id=ident, type=kind, data=data)


def chain(*nodes):
    return {"nodes": list(nodes), "edges": [
        {"source": a["id"], "target": b["id"]} for a, b in zip(nodes, nodes[1:])
    ]}


START = node("s", "start", value="Hello")
END = node("e", "end")


def check_agent(project, agent):
    if project != "p" or agent not in ("worker", "critic"):
        raise ValueError("Unauthorized agent")
    return {"id": agent, "provider": "ollama", "project_id": project}


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "app.sqlite"
        self.queue = Queue(self.path)
        self.queue.init()
        self.w = Workflows(self.path, self.queue, check_agent)
        self.w.init()

    def create(self, graph):
        return self.w.create("p", "Test", graph)["id"]

    def test_validation_and_runtime_errors_fail_closed(self):
        cyclic = chain(START, node("a", "merge"), node("b", "save"), END)
        cyclic["edges"].append(dict(source="b", target="a"))
        invalid = [cyclic] + [
            chain(START, step, END) for step in (
                node("x", "tool", name="exec"),
                node("x", "agent", agent_id="other-project"),
                node("x", "condition", op="eval", value="true"),
                node("x", "condition"),
                node("x", "loop", agent_id="worker", count=21),
                node("x", "wait", seconds=-1),
                node("s", "agent"),
            )
        ]
        for graph in invalid:
            with self.subTest(graph=graph), self.assertRaises(ValueError):
                self.create(graph)
        self.assertFalse(self.w.list("p"))
        uid = self.create(chain(START, node("a", "agent", agent_id="worker"), END))
        no_policy = Workflows(self.path, self.queue)
        run = no_policy.start(uid)
        self.assertEqual("failed", run["state"])
        self.assertEqual("blocked", run["nodes"]["e"]["state"])
        self.assertFalse(self.queue.list())

    def test_branch_merge_version_pinning_and_durable_wait(self):
        graph = {
            "nodes": [START, node("choice", "condition", op="equals", value="Hello"),
                      node("yes", "tool", name="upper"), node("no", "approval"),
                      node("m", "merge"), node("w", "wait", seconds=5),
                      node("persist", "save", key="out"), END],
            "edges": [dict(source="s", target="choice"),
                      dict(source="choice", target="yes", branch=True),
                      dict(source="choice", target="no", branch=False),
                      dict(source="yes", target="m"), dict(source="no", target="m"),
                      dict(source="m", target="w"), dict(source="w", target="persist"),
                      dict(source="persist", target="e")],
        }
        uid = self.create(graph)
        run = self.w.start(uid)
        self.assertEqual("waiting", run["state"])
        self.assertEqual("skipped", run["nodes"]["no"]["state"])
        self.assertFalse(self.queue.list())
        self.w.version(uid, chain(START, END))
        self.assertEqual("Hello", self.w.start(uid)["result"])
        self.assertEqual([2, 1], [v["version"] for v in self.w.versions(uid)])
        restarted = Workflows(self.path, self.queue, check_agent)
        with patch("nexus.workflows._now", return_value=run["nodes"]["w"]["due_at"]):
            restarted.tick()
        old = restarted.get_run(run["id"])
        self.assertEqual(1, old["version"])
        self.assertEqual({"out": {"yes": "HELLO"}}, old["saved"])
        self.assertEqual(old["saved"]["out"], old["result"])

    def test_queue_crash_replay_retry_loop_and_owner_gates(self):
        uid = self.create(chain(START, node("a", "retry", agent_id="worker", max_attempts=2),
                                node("b", "loop", agent_id="worker", count=2),
                                node("r", "review", agent_id="critic"), node("ok", "approval"), END))
        submit = self.queue.submit

        def crash(*args, **kwargs):
            submit(*args, **kwargs)
            raise InterruptedError("after queue commit")

        with patch.object(self.queue, "submit", crash), self.assertRaises(InterruptedError):
            self.w.start(uid)
        self.w.tick()
        self.assertEqual(1, len(self.queue.list()))
        task = self.queue.claim("exec", agent_id="worker")
        self.assertTrue(task["payload"]["retry_on_rate_limit"])
        self.queue.fail(task["id"], task["token"], "transient")
        self.w.tick()

        def complete(agent, result):
            task = self.queue.claim("exec", agent_id=agent)
            self.queue.complete(task["id"], task["token"], result)
            self.w.tick()
            return task

        retry = complete("worker", 0)
        self.assertEqual(2, retry["attempts"])
        first = complete("worker", 1)
        self.w.tick()
        second = complete("worker", 2)
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual({"a": 0, "b": 1}, second["payload"]["inputs"])
        review = complete("critic", "verified")
        self.assertEqual("review", self.queue.get(review["id"])["state"])
        self.assertIsNone(self.queue.claim("exec"))
        self.queue.review(review["id"], "owner", True)
        self.w.tick()
        gate = self.queue.list()[0]
        self.assertEqual("approval", gate["state"])
        self.queue.action(gate["id"], "approve")
        complete(None, "checksum")
        run = self.w.get_run(self.w.list_runs("p")[0]["id"])
        self.assertEqual("verified", run["result"])
        self.assertEqual("done", run["state"])

    def test_builtin_input_is_plain_text_and_never_binds_a_model(self):
        def local(project, agent):
            return dict(id=agent, project_id=project, provider="builtin", model="echo")

        w = Workflows(self.path, self.queue, local)
        wf = w.create("p", "Local", chain(START, node("echo", "agent", agent_id="local"), END))
        w.start(wf["id"])
        job = self.queue.claim("default", builtins_only=True)
        self.assertIsNone(job["agent_id"])
        self.assertEqual("text", job["payload"]["kind"])
        self.assertEqual("Hello", job["payload"]["text"])
        self.assertNotIn("inputs", job["payload"])

    def test_parallel_queue_failure_blocks_join(self):
        uid = self.create({
            "nodes": [START, node("p", "parallel"), node("a", "agent", agent_id="worker"),
                      node("b", "agent", agent_id="worker"), node("join", "merge"), END],
            "edges": [dict(source=a, target=b) for a, b in (
                ("s", "p"), ("p", "a"), ("p", "b"), ("a", "join"), ("b", "join"), ("join", "e"))]
        })
        run = self.w.start(uid)
        tasks = self.queue.list()
        self.assertEqual(2, len(tasks))
        self.queue.action(tasks[0]["id"], "cancel")
        self.w.tick()
        self.assertEqual("pending", self.w.get_run(run["id"])["nodes"]["join"]["state"])
        t = self.queue.claim("exec", agent_id="worker")
        self.queue.complete(t["id"], t["token"], "answer")
        self.w.tick()
        run = self.w.get_run(run["id"])
        self.assertIn("cancelled", run["reason"])
        self.assertEqual("blocked", run["nodes"]["join"]["state"])
        self.assertIsNone(run["result"])

    def test_concurrent_timers_are_fenced_and_edit_disarms_schedule(self):
        uid = self.create(chain(node("s", "schedule"), END))
        with patch("nexus.workflows._now", return_value="2026-01-01T00:00:00.000+00:00"):
            self.w.schedule(uid, 10)
        other = Workflows(self.path, Queue(self.path), check_agent)
        with patch("nexus.workflows._now", return_value="2026-01-01T00:00:33.000+00:00"):
            with ThreadPoolExecutor(2) as pool:
                ticks = list(pool.map(lambda w: w.tick(), [self.w, other]))
        self.assertEqual(1, sum(t["scheduled"] for t in ticks))
        runs = self.w.list_runs("p")
        self.assertEqual(1, len(runs))
        self.assertEqual("2026-01-01T00:00:30.000+00:00", runs[0]["scheduled_at"])
        self.assertEqual("2026-01-01T00:00:40.000+00:00", self.w.list_schedules("p")[0]["next_at"])
        paused = Workflows(self.path, self.queue, check_project=lambda p: {"status": "paused"})
        with patch("nexus.workflows._now", return_value="2026-01-01T00:00:40.000+00:00"):
            self.assertEqual(0, paused.tick()["scheduled"])
        self.assertEqual("2026-01-01T00:00:50.000+00:00", self.w.list_schedules("p")[0]["next_at"])
        self.w.version(uid, chain(START, END))
        self.assertFalse(self.w.list_schedules()[0]["enabled"])
        self.assertFalse(self.w.list_runs("other"))
