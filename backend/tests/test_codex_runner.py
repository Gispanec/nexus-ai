"""The only child used here is the temporary Python JSONL peer below."""
import asyncio
import hashlib
import json
import os
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import httpx

from nexus.api import create_app
from nexus.codex_runner import CodexConfig, CodexError, run_codex
from nexus.siwc import Credentials

_TOKEN = "dummy-for-jsonl-test-only"
_PEER = r'''
import json, os, signal, sys, time
from pathlib import Path
state = Path(os.environ["CODEX_HOME"])
work = Path.cwd()
assert state.parent == work.parent == Path.home().parent
assert state != work and not list(work.iterdir())
assert not ({"NEXUS_OWNER_TOKEN", "OPENAI_API_KEY", "NEXUS_WORKER_TOKEN", "HOME_SECRET"} & os.environ.keys())
assert os.environ["ACCESS_TOKEN"] not in str(sys.argv)
assert sys.argv[1:4] == ["app-server", "--listen", "stdio://"]
settings = {}
for flag, option in zip(sys.argv[4::2], sys.argv[5::2]):
    assert flag == "-c"
    key, raw = option.split("=", 1)
    target = settings
    for part in key.split(".")[:-1]:
        target = target.setdefault(part, {})
    target[key.split(".")[-1]] = json.loads(raw)
provider = "openai_chatgpt_plan"
server = settings['model_providers'][provider]
assert server["env_key"] == "ACCESS_TOKEN" and server["base_url"] == "https://api.openai.com/v1"
assert server["requires_openai_auth"] is False and server["supports_websockets"] is False
assert settings["features"]["shell_tool"] is False and settings["web_search"] == "disabled"
assert settings["shell_environment_policy"]["inherit"] == "none"
def send(msg):
    print(json.dumps(msg), flush=True)
def event(method, **params):
    send(dict(method=method, params=dict(threadId="thr_1", **params)))
def reply(value):
    send({"id": req["id"], "result": value})
def record(line):
    with (state / "trace").open("a") as f:
        f.write(line + "\n")
record(str(os.getpid()))
mode = ""
for line in sys.stdin:
    req = json.loads(line)
    kind, params = req["method"], req["params"]
    assert "jsonrpc" not in req and os.environ["ACCESS_TOKEN"] not in line
    record(kind)
    if kind == "initialize":
        assert params["clientInfo"]["name"] == "nexus_ai"
        reply({"userAgent": "fake"})
    elif kind == "initialized":
        assert "id" not in req
    elif kind == "config/read":
        if SCENARIO == "untrusted":
            settings["features"]["shell_tool"] = True
        reply({"config": settings, "origins": {}})
    elif kind in ("thread/start", "thread/resume"):
        assert params["sandbox"] == "read-only" and params["approvalPolicy"] == "never"
        assert params["cwd"] == str(work)
        if kind == "thread/resume":
            assert params["threadId"] == "thr_1"
        reply(dict(thread={"id":"thr_1"}, model=params["model"], modelProvider=provider,
                   approvalPolicy="never", cwd=str(work),
                   sandbox={"type":"readOnly", "networkAccess": SCENARIO == "bad_network"}))
    elif kind == "turn/start":
        assert params["threadId"] == "thr_1" and params["sandboxPolicy"] == {"type":"readOnly", "networkAccess":False}
        mode = params["input"][0]["text"]
        event("turn/started", turn={"id": "turn_1", "status": "inProgress", "items":[]})
        reply(dict(turn={"id":"turn_1", "status": "inProgress", "items":[]}))
        if mode == "wait":
            continue
        if mode == "stuck":
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            time.sleep(10)
        if mode == "approval":
            send(dict(id=72, method="item/fileChange/requestApproval", params={}))
            response = json.loads(next(sys.stdin))
            assert response == {"id":72,"result":{"decision":"cancel"}}
            record("denied")
            continue
        if mode == "tool":
            event("item/started", turnId="turn_1", item={"type":"commandExecution","id":"bad"})
            continue
        if mode == "broken":
            print("{", flush=True)
            break
        if mode == "write":
            (work / "unexpected").touch()
        if mode == "huge":
            parts = ["x" * 30000]
        elif mode == "split":
            parts = [os.environ["ACCESS_TOKEN"][:8], os.environ["ACCESS_TOKEN"][8:]]
        else:
            parts = ["До", "бро"]
        for part in parts:
            event("item/agentMessage/delta", turnId="turn_1", delta=part, itemId="msg_1")
        if mode == "eof":
            break
        event("thread/tokenUsage/updated",turnId="turn_1",
              tokenUsage={"last":{"inputTokens":6, "outputTokens":2, "totalTokens":8}, "total":{"totalTokens":33}})
        if mode not in ("deltas","split"):
            event("item/completed", turnId="turn_1", item={"id":"msg_1","type":"agentMessage",
                  "phase":"commentary" if mode=="comment" else "final_answer",
                  "text":"Ответ" if mode!="leak" else os.environ["ACCESS_TOKEN"]})
        turn = {"id":"turn_1", "items":[], "status":"completed"}
        if mode == "foreign":
            turn.update(id="turn_2")
        if mode in ("failed","interrupted"):
            turn.update(status=mode)
        if mode in ("unauthorized", "usageLimitExceeded", "rateLimitExceeded"):
            turn.update(status="failed",error={"codexErrorInfo":mode,"message":os.environ["ACCESS_TOKEN"]})
        event("turn/completed", turn=turn)
    elif kind == "turn/interrupt":
        assert params=={"threadId":"thr_1","turnId":"turn_1"}
        reply({})
        event("turn/completed", turn={"id":"turn_1","status":"interrupted","items":[]})
    else:
        raise AssertionError(kind)
'''


class PreflightTests(unittest.TestCase):
    def test_off_or_missing_is_not_ready(self):
        self.assertEqual(CodexConfig.from_env({}).status(), "codex_disabled")
        self.assertEqual(CodexConfig.from_env({"NEXUS_CODEX_ENABLED": "1"}).status(), "codex_missing")
        self.assertFalse(CodexConfig.from_env({"NEXUS_CODEX_ENABLED": "yes"}).ready())


@unittest.skipUnless(sys.platform == "linux", "Linux process group and file lock")
class CodexRunnerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        directory = Path(temp.name).resolve()
        self.root = directory / "isolated"
        self.root.mkdir(mode=0o700)
        self.binary = directory / "peer"
        self.approval = self.root / "approval.json"
        self.setup_peer()
        # The peer test never starts a real Codex executable. Simulate a clean,
        # unprivileged host even on CI runners that have a Docker socket.
        simulated_host = patch("nexus.codex_runner._host_allowed", return_value=True)
        simulated_host.start()
        self.addCleanup(simulated_host.stop)
        self.cfg = CodexConfig.from_env({"NEXUS_CODEX_ENABLED":"1", "NEXUS_CODEX_BIN":str(self.binary),
                                         "NEXUS_CODEX_ROOT":str(self.root), "NEXUS_CODEX_TIMEOUT":"3"})
        self.events = []
        self.started = asyncio.Event()
        self.env = patch.dict(os.environ, {"NEXUS_OWNER_TOKEN":"dummy", "OPENAI_API_KEY":"dummy",
                                           "NEXUS_WORKER_TOKEN":"dummy", "HOME_SECRET":"dummy"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def setup_peer(self, scenario="ordinary"):
        self.binary.write_text(f"#!{sys.executable} -I\nSCENARIO={scenario!r}\n" + _PEER)
        self.binary.chmod(0o700)
        self.approval.write_text(json.dumps({"mode":"isolated-text-v1", "root":str(self.root),
            "project_id":"proj", "binary_sha256":hashlib.sha256(self.binary.read_bytes()).hexdigest()}))
        self.approval.chmod(0o600)

    async def notify(self, event):
        self.events.append(event)
        if event["phase"] == "turn_started":
            self.started.set()

    def call(self, prompt="ok", **kwargs):
        params = dict(access_token=_TOKEN, project_id="proj", task_id="t1", model="test-m", effort="low",
                      profile_id="local-test", on_event=self.notify)
        return run_codex(self.cfg, prompt=prompt, **{**params, **kwargs})

    def trace(self):
        return next(self.root.glob("*/state/trace")).read_text().splitlines()

    async def test_success_and_explicit_resume_with_rotated_token(self):
        self.assertTrue(self.cfg.ready("proj"))
        self.assertFalse(self.cfg.ready("other"))
        result = await self.call()
        self.assertEqual(result["text"], "Ответ")
        self.assertEqual(result["usage"], {"input_tokens":6,"output_tokens":2,"total_tokens":8})
        self.assertEqual(result["audit"]["output_sha256"], hashlib.sha256("Ответ".encode()).hexdigest())
        self.assertFalse(result["audit"]["resumed"])
        self.assertEqual(self.trace()[1:], ["initialize","initialized","config/read","thread/start","turn/start"])
        self.assertEqual([e["phase"] for e in self.events], ["thread_started","turn_started","delta","delta"])
        self.assertNotIn(_TOKEN, str(self.events) + str(result))
        resumed = await self.call("deltas", thread_id=result["thread_id"], access_token="another-fake")
        self.assertTrue(resumed["audit"]["resumed"])
        self.assertEqual(resumed["text"], "Добро")
        self.assertEqual(self.trace()[-2:], ["thread/resume","turn/start"])
        self.assertNotIn(_TOKEN, next(self.root.glob("*/thread.json")).read_text())

    async def test_local_api_to_fake_process_and_back_through_review_gate(self):
        # Owner HTTP API, database, reservation, broker and worker fencing are real.
        # Only the OAuth grant and executable are fixtures.
        owner, worker = "owner-local-" * 4, "worker-local-" * 4
        os.environ.update(NEXUS_OWNER_TOKEN=owner, NEXUS_WORKER_TOKEN=worker, NEXUS_CODEX_ENABLED="1",
                          NEXUS_CODEX_BIN=str(self.binary), NEXUS_CODEX_ROOT=str(self.root))
        app = create_app(self.root.parent / "test.sqlite", scheduler=False)
        await self.enterAsyncContext(app.router.lifespan_context(app))
        plan = app.state.plan
        plan.oauth.status = lambda: dict(active_id="acct", generation="reg", plan_enabled=True, connected=True)
        plan.oauth.credentials = lambda **kw: Credentials(_TOKEN, "resource.invoke chatgpt.tokens.use.direct",
                                                         "test-host", kw["account_id"], kw["generation"])
        api = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8080",
            headers={"Authorization": "Bearer " + owner}))
        project = (await api.post("/api/projects", json={"name": "Isolated"})).raise_for_status().json()["id"]
        approval = json.loads(self.approval.read_text())
        self.approval.write_text(json.dumps({**approval, "project_id": project}))
        agent = (await api.post("/api/agents", json={"name": "Text", "provider": "codex",
                                                      "model": "test-m", "project_id": project})).raise_for_status()
        endpoint = "/api/projects/" + project + "/tasks"
        body = {"title": "Test", "agent_id": agent.json()["id"], "requires_review": True,
                "payload": {"kind": "agent", "prompt": "ok"}}
        self.assertEqual((await api.post(endpoint, json=body)).status_code, 409)
        self.assertEqual(plan.status()["requests_today"], 0)
        current = (await api.get("/api/connections/chatgpt")).raise_for_status().json()
        (await api.post("/api/connections/chatgpt/arm", json={
            "confirmed": True, "generation": current["generation"], "policy_revision": current["policy_revision"]
        })).raise_for_status()
        task = (await api.post(endpoint, json=body)).raise_for_status().json()
        self.assertEqual(task["state"], "approval")
        await plan.tick()
        self.assertEqual(plan.status()["requests_today"], 0)
        action = "/api/tasks/" + task["id"] + "/actions"
        self.assertEqual((await api.post(action, json={"action": "approve"})).status_code, 409)
        (await api.post(action, json={"action": "approve",
                                      "connection": task["payload"]["nexus_connection"]})).raise_for_status()
        remote = await api.post("/api/worker/claim", headers={"Authorization": "Bearer " + worker},
                                json={"worker_id": "remote", "agent_id": agent.json()["id"], "model_enabled": True})
        self.assertEqual(remote.status_code, 409)
        await plan.tick()
        await asyncio.gather(*tuple(plan.live))
        observed = (await api.get("/api/tasks/" + task["id"])).raise_for_status().json()
        self.assertEqual(observed["state"], "review", observed.get("error"))
        self.assertEqual(observed["result"]["text"], "Ответ")
        self.assertEqual(observed["partial"]["thread_id"], observed["result"]["thread_id"])
        self.assertNotIn(_TOKEN, json.dumps(observed))
        self.assertEqual(plan.status()["requests_today"], 1)
        self.assertEqual(self.trace().count("turn/start"), 1)

    async def test_before_turn_fencing_and_no_silent_replay(self):
        class Denied(ValueError):
            pass

        async def deny():
            self.assertEqual(self.events[-1]["phase"], "thread_started")
            self.assertEqual(self.trace()[-1], "thread/start")
            raise Denied("expired lease")

        with self.assertRaises(Denied):
            await self.call(before_turn=deny)
        self.assertNotIn("turn/start", self.trace())
        with self.assertRaisesRegex(CodexError, "codex_thread_mismatch"):
            await self.call()
        with self.assertRaisesRegex(CodexError, "codex_policy"):
            await self.call(thread_id="thr_1", before_turn=lambda: False)
        self.assertNotIn("turn/start", self.trace())
        approvals = []
        await self.call(thread_id="thr_1", before_turn=lambda: approvals.append(self.trace()[-1]))
        self.assertEqual(approvals, ["thread/resume"])
        self.assertEqual(self.trace().count("turn/start"), 1)

    async def test_binding_and_independent_task_directories(self):
        await self.call()
        for change in ({}, {"thread_id":"thread_other"}, {"thread_id":"thr_1","task_id":"new"},
                       {"thread_id":"thr_1","model":"other"}, {"thread_id":"thr_1","profile_id":"other"},
                       {"thread_id":"thr_1","instructions":"changed"}, {"task_id":"../t1"}):
            with self.subTest(change=change), self.assertRaisesRegex(CodexError, "codex_thread_mismatch"):
                await self.call(**change)
        await self.call(task_id="new")
        self.assertEqual(len(list(self.root.glob("*/state/trace"))),2)
        work = next(self.root.glob("*/work"))
        work.rmdir()
        work.symlink_to(self.root)
        self.assertTrue(any(p.is_symlink() for p in self.root.glob("*/work")))
        with self.assertRaisesRegex(CodexError, "codex_boundary_required"):
            for task in ("t1", "new"):
                await self.call(thread_id="thr_1", task_id=task)

    async def test_refuse_before_model(self):
        with patch("nexus.codex_runner._host_allowed", return_value=False):
            self.assertEqual(self.cfg.status(), "codex_boundary_required")
        with self.assertRaisesRegex(CodexError, "codex_boundary_required"):
            await self.call(project_id="other")
        with self.assertRaisesRegex(CodexError, "codex_auth"):
            await self.call(access_token="sk-not-allowed")
        self.approval.chmod(0o644)
        self.assertEqual(self.cfg.status(),"codex_boundary_required")
        self.approval.chmod(0o600)
        self.binary.write_text("no longer approved")
        self.assertEqual(self.cfg.status(),"codex_untrusted_binary")
        self.assertEqual(list(self.root.glob("*/state/trace")),[])
        for scenario in ("untrusted", "bad_network"):
            self.setup_peer(scenario)
            with self.assertRaisesRegex(CodexError,"codex_policy"):
                await self.call(task_id=scenario)
        for log in self.root.glob("*/state/trace"):
            self.assertNotIn("turn/start",log.read_text())

    async def test_interruption_and_same_task_exclusion(self):
        job = asyncio.create_task(self.call("wait"))
        await asyncio.wait_for(self.started.wait(), 2)
        with self.assertRaisesRegex(CodexError,"codex_busy"):
            await self.call(thread_id="thr_1")
        job.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await job
        self.assertEqual(self.trace()[-1], "turn/interrupt")
        with self.assertRaises(ProcessLookupError):
            os.kill(int(self.trace()[0]), 0)

    async def test_deadline_and_forced_exit(self):
        self.cfg = replace(self.cfg, timeout=1)
        with self.assertRaisesRegex(CodexError, "codex_timeout"):
            await asyncio.wait_for(self.call("stuck"),5)
        with self.assertRaises(ProcessLookupError):
            os.kill(int(self.trace()[0]), 0)

    async def test_deny_and_suppress_raw_responses(self):
        for scenario, code in {"approval":"policy","tool":"policy","broken":"protocol","foreign":"protocol",
                               "write":"boundary_required","unauthorized":"auth","usageLimitExceeded":"quota",
                               "rateLimitExceeded":"rate_limit","eof":"unavailable","failed":"failed",
                               "interrupted":"interrupted","leak":"output_rejected","split":"output_rejected",
                               "huge":"too_large","comment":"output_rejected"}.items():
            self.events.clear()
            with self.subTest(scenario=scenario), self.assertRaises(CodexError) as error:
                await self.call(scenario, task_id=scenario)
            self.assertEqual(str(error.exception), "codex_"+code)
            self.assertNotIn(_TOKEN, str(self.events))
            if scenario == "split":
                self.assertFalse(any(e["phase"]=="delta" for e in self.events))
            if scenario == "approval":
                self.assertIn("denied", self.trace())
