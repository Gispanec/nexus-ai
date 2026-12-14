"""Exercise the worker's two HTTP boundaries without credentials or network calls."""
import asyncio
import hashlib
import json
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock, patch

import httpx

from nexus.worker import MAX_REPLY, OPENAI_URL, Settings, Worker, WorkerError, execute

MOCK_TOKEN = "mock-worker-" + "x" * 32


def configured(**overrides):
    env = dict(NEXUS_WORKER_TOKEN=MOCK_TOKEN, NEXUS_WORKER_ID="worker-1",
               NEXUS_AGENT_ID="agent-1", NEXUS_MODEL_PROVIDER="openai",
               NEXUS_MODEL="example", OPENAI_API_KEY="mock-model",
               NEXUS_MAX_INPUT_BYTES="1024", NEXUS_MAX_OUTPUT_TOKENS="120")
    return Settings.from_env({**env, **overrides})


def model_task(provider="openai"):
    return {"id": "task-1", "token": "lease-1", "agent_id": "agent-1",
            "payload": {"kind": "agent", "prompt": "Read", "inputs": {"step": "example"}},
            "agent": {"provider": provider, "model": "example", "instructions": "Be concise",
                      "reasoning": "low", "config": {"max_output_tokens": 800,
                                                     "url": "https://ignored.invalid", "tools": ["ignored"]}}}


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    async def harness(self, task, settings, model_handler=None, heartbeat=200):
        self.api_calls = []
        self.model_calls = []

        async def service(request):
            self.assertEqual(request.headers["Authorization"], "Bearer " + MOCK_TOKEN)
            self.assertEqual(request.url.host, "127.0.0.1")
            body = json.loads(request.content)
            self.api_calls.append((request.url.path, body))
            if request.url.path == "/api/worker/claim":
                return httpx.Response(200, content=json.dumps(task))
            self.assertEqual(body["token"], "lease-1")
            self.assertNotIn("mock-model", request.content.decode())
            return httpx.Response(heartbeat if request.url.path.endswith("heartbeat") else 200, json={})

        async def provider(request):
            self.model_calls.append(request)
            return await model_handler(request)

        api = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.MockTransport(service)))
        models = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.MockTransport(provider)))
        return Worker(settings, api, models)

    def test_opt_in_and_origin_validation(self):
        self.assertIsNone(Settings.from_env({"NEXUS_WORKER_TOKEN": MOCK_TOKEN, "OPENAI_API_KEY": "b"}).model)
        self.assertNotIn("mock-", repr(configured()))
        for override in [
            {"NEXUS_AGENT_ID": ""}, {"NEXUS_MODEL": ""}, {"NEXUS_MAX_OUTPUT_TOKENS": ""},
            {"NEXUS_MAX_INPUT_BYTES": "0"}, {"NEXUS_WORKER_TOKEN": "bad\nvalue"},
            {"OPENAI_API_KEY": ""}, {"NEXUS_API_URL": "http://remote.invalid:8080"},
            {"NEXUS_API_URL": "https://foo:bar@remote.invalid"},
            {"NEXUS_MODEL_PROVIDER": "ollama", "NEXUS_OLLAMA_URL": "http://external.invalid"},
            {"NEXUS_MODEL_PROVIDER": "ollama", "NEXUS_OLLAMA_URL": "http://localhost:11434",
             "NEXUS_MODEL": "remote:cloud"},
        ]:
            with self.subTest(override=override), self.assertRaises(WorkerError):
                configured(**override)

    async def test_builtin_and_idle_protocol(self):
        settings = Settings.from_env({"NEXUS_WORKER_TOKEN": MOCK_TOKEN, "NEXUS_WORKER_ID": "worker-1"})
        idle = await self.harness(None, settings)
        self.assertEqual(await idle.once(), "idle")
        self.assertEqual(self.api_calls[0][1], {"worker_id": "worker-1", "ttl": 60, "model_enabled": False})
        text = "Раз два\nТри."
        for op, expected in [("echo", text), ("digest", hashlib.sha256(text.encode()).hexdigest()),
                             ("extract", "Три."), ("stats", None)]:
            with self.subTest(op=op):
                task = {"id": "t1", "token": "lease-1",
                        "payload": {"kind": "text", "operation": op, "text": text, "query": "три"}}
                worker = await self.harness(task, settings)
                self.assertEqual(await worker.once(), "completed")
                self.assertEqual([p for p, _ in self.api_calls], ["/api/worker/claim",
                                 "/api/worker/tasks/t1/partial", "/api/worker/tasks/t1/complete"])
                result = self.api_calls[-1][1]["result"]
                self.assertEqual(result["provider"], "builtin")
                if op == "stats":
                    self.assertEqual(result["stats"]["words"], 3)
                else:
                    self.assertEqual(result["text"], expected)
                self.assertEqual(self.model_calls, [])

    async def test_openai_request_and_usage(self):
        async def answer(request):
            return httpx.Response(200, json={"status": "completed", "output": [
                {"type": "reasoning", "summary": "not-for-output"},
                {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Yes"}]}
            ], "usage": {"input_tokens": 5, "output_tokens": 3, "total_tokens": 8, "raw": "ignored"}})

        worker = await self.harness(model_task(), configured(), answer)
        self.assertEqual(await worker.once(), "completed")
        self.assertTrue(self.api_calls[0][1]["model_enabled"])
        self.assertEqual(self.api_calls[0][1]["agent_id"], "agent-1")
        request, = self.model_calls
        body = json.loads(request.content)
        self.assertEqual(str(request.url), OPENAI_URL)
        self.assertEqual(request.headers["Authorization"], "Bearer mock-model")
        self.assertNotIn("mock-worker", request.content.decode())
        self.assertIn('"step":"example"', body.pop("input"))
        self.assertEqual(body, {"model": "example", "instructions": "Be concise", "stream": False,
                                "max_output_tokens": 120, "store": False, "reasoning": {"effort": "low"}})
        self.assertEqual(self.api_calls[-1][1]["result"], {
            "provider": "openai", "model": "example", "text": "Yes",
            "usage": {"input_tokens": 5, "output_tokens": 3, "total_tokens": 8}})

    async def test_no_call_when_disabled_mismatched_or_too_large(self):
        for settings in [configured(NEXUS_MODEL_PROVIDER=""), configured(NEXUS_MODEL="other"),
                         configured(NEXUS_AGENT_ID="other"), configured(NEXUS_MAX_INPUT_BYTES="8")]:
            worker = await self.harness(model_task(), settings)
            self.assertEqual(await worker.once(), "failed")
            self.assertEqual(self.model_calls, [])
            self.assertFalse(self.api_calls[-1][1]["retryable"])
        with self.assertRaisesRegex(WorkerError, "result_too_large"):
            await execute(None, configured(), {"payload": {"kind": "text", "text": "A"*33000,
                                                            "operation": "echo"}})

    async def test_ollama_explicit_endpoint_no_credentials_no_invented_usage(self):
        settings = configured(NEXUS_MODEL_PROVIDER="ollama", NEXUS_OLLAMA_URL="http://ollama:11434")

        async def answer(request):
            return httpx.Response(200, json={"done": True, "message": {"content": "Yes"}})

        worker = await self.harness(model_task("ollama"), settings, answer)
        self.assertEqual(await worker.once(), "completed")
        request, = self.model_calls
        self.assertEqual(str(request.url), "http://ollama:11434/api/chat")
        self.assertNotIn("Authorization", request.headers)
        self.assertEqual(json.loads(request.content)["options"], {"num_predict": 120})
        self.assertNotIn("usage", self.api_calls[-1][1]["result"])

    async def test_provider_failure_no_redirect_retry_or_body_leak(self):
        for response, code in [
            (httpx.Response(307, headers={"Location": "https://ignored.invalid/"}), "provider_error:http_307"),
            (httpx.Response(429, text="mock-model"), "provider_error:http_429"),
            (httpx.Response(200, content=b"x" * (MAX_REPLY + 1)), "worker_failed:response_too_large"),
            (httpx.Response(200, json={"status": "incomplete"}), "model_error:model_incomplete"),
            (httpx.Response(200, content=b"mock-model"), "provider_error:bad_json"),
        ]:
            async def answer(request):
                return response

            worker = await self.harness(model_task(), configured(), answer)
            self.assertEqual(await worker.once(), "failed")
            self.assertEqual(len(self.model_calls), 1)
            self.assertEqual(self.api_calls[-1], ("/api/worker/tasks/task-1/fail",
                             {"token": "lease-1", "error": code, "retryable": False}))

    async def test_explicit_retry_backoff_uses_queue_and_never_replays_locally(self):
        async def limited(request):
            return httpx.Response(429)

        task = dict(model_task(), attempts=1, max_attempts=2)
        task["payload"]["retry_on_rate_limit"] = True
        worker = await self.harness(task, configured(), limited)
        with patch("nexus.worker.asyncio.sleep", new_callable=AsyncMock) as backoff:
            self.assertEqual(await worker.once(), "failed")
            backoff.assert_awaited_once_with(2)
        self.assertEqual(len(self.model_calls), 1)
        self.assertTrue(self.api_calls[-1][1]["retryable"])

    async def test_timeout_and_stale_heartbeat_cancel_model_io(self):
        stopped = asyncio.Event()

        async def slow(request):
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        settings = configured()
        worker = await self.harness(model_task(), replace(settings, model=replace(settings.model, timeout=.03)), slow)
        self.assertEqual(await worker.once(), "failed")
        self.assertEqual(self.api_calls[-1][1]["error"], "timeout")
        self.assertTrue(stopped.is_set())
        stopped.clear()
        worker = await self.harness(model_task(), replace(settings, ttl=.3), slow, heartbeat=409)
        with self.assertRaisesRegex(WorkerError, "http_409"):
            await asyncio.wait_for(worker.once(), 2)
        self.assertTrue(stopped.is_set())
        self.assertEqual(self.api_calls[-1][0], "/api/worker/tasks/task-1/heartbeat")
