"""OAuth plan contract over a mock transport only. No account, network or API key."""
import asyncio
import json
import unittest
from dataclasses import replace

import httpx

from nexus.chatgpt_plan import MAX_WIRE, PlanError, generate, list_models
from nexus.siwc import Credentials
from nexus.tool_gateway import ToolGateway

CATALOG = {"models": [
    {"slug": "hidden", "display_name": "Unavailable", "visibility": "hide"},
    {"slug": "demo", "display_name": "Демо", "visibility": "list", "context_window": 4096,
     "supported_reasoning_levels": [{"effort": "low"}, {"effort": "unknown"}]},
    {"slug": "basic", "display_name": "Basic", "visibility": "list"},
]}
COUNTS = {"input_tokens": 10, "output_tokens": 3, "total_tokens": 13}
LIMIT = "subscription_sharing_usage_limit_exceeded"
DELTA = {"type": "response.output_text.delta", "delta": "Привет"}
FINISH = {"type": "response.completed", "response": {"status": "completed"}}
HEADERS = {"content-type": "text/event-stream; charset=utf-8", "x-request-id": "req_first"}


def frames(*events):
    return (": keepalive\r\n\r\n" + "".join(
        "event: " + event["type"] + "\r\ndata: " + json.dumps(event, ensure_ascii=False) + "\r\n\r\n"
        for event in events)).encode()


class Fragmented(httpx.AsyncByteStream):
    def __init__(self, raw):
        self.raw = raw

    async def __aiter__(self):
        for i in range(0, len(self.raw), 3):
            yield self.raw[i:i + 3]


class PlanTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.credentials = Credentials("mock-oauth", "openid resource.invoke chatgpt.tokens.use.direct",
                                       "host", "a", "generation")
        self.requests = []

        async def service(request):
            self.requests.append(request)
            self.assertEqual(request.headers["authorization"], "Bearer mock-oauth")
            self.assertNotIn("cookie", request.headers)
            self.assertNotIn("openai-organization", request.headers)
            if request.method == "GET":
                self.assertEqual(str(request.url), "https://api.openai.com/v1/models")
                return httpx.Response(200, json=CATALOG)
            self.assertEqual((request.method, str(request.url)), ("POST", "https://api.openai.com/v1/responses"))
            if self.reply is None:
                await asyncio.Event().wait()
            return self.reply

        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.MockTransport(service), follow_redirects=True, params={"ignored": "yes"},
            headers={"Authorization": "Bearer forbidden", "OpenAI-Organization": "forbidden"},
            cookies={"session": "forbidden"}))

    async def run_turn(self, raw=None, *, model="demo", **kwargs):
        self.reply = (httpx.Response(200, headers=HEADERS, stream=Fragmented(raw))
                      if isinstance(raw, bytes) else raw)
        return await generate(self.client, self.credentials, model=model, prompt="hello", **kwargs)

    async def test_catalog_scope_and_no_fallback(self):
        self.assertEqual(await list_models(self.client, self.credentials), [
            {"slug": "demo", "display_name": "Демо", "reasoning_efforts": ["low"], "context_window": 4096},
            {"slug": "basic", "display_name": "Basic", "reasoning_efforts": None, "context_window": None}])
        for options in [{"model": "hidden"}, {"model": "basic", "reasoning": "high"}]:
            with self.assertRaises(PlanError):
                await self.run_turn(**options)
        self.assertTrue(all(r.method == "GET" for r in self.requests))
        self.requests.clear()
        for key, value in [("scope", "resource.invoke chatgpt.tokens.use.directly"), ("ext_agent_host_id", ""),
                           ("access_token", "sk-forbidden")]:
            with self.subTest(key=key), self.assertRaises(PlanError):
                await list_models(self.client, replace(self.credentials, **{key: value}))
        self.assertEqual(self.requests, [])

    async def test_stateless_request_fragmented_utf8_and_terminal_usage(self):
        progress = []
        history = [{"role": "assistant", "content": "prior"}]
        final = dict(FINISH, response={"status": "completed", "usage": {**COUNTS, "raw": "ignored"},
                     "output": [{"type": "reasoning", "encrypted_content": "never persisted"},
                                {"type": "message", "role": "assistant", "status": "completed",
                                 "content": [{"type": "output_text", "text": "Привет"}]}]})
        result = await self.run_turn(frames(DELTA, final), history=history, instructions="Be short",
                                     reasoning="low", on_delta=progress.append)
        self.assertEqual(progress, ["Привет"])
        self.assertEqual(result, {"provider": "chatgpt_plan", "model": "demo", "text": "Привет",
                                  "usage": COUNTS, "usage_status": "exact"})
        self.assertEqual(json.loads(self.requests[-1].content), {
            "model": "demo", "instructions": "Be short", "store": False, "stream": True,
            "reasoning": {"effort": "low"}, "input": history + [{"role": "user", "content": "hello"}]})
        result = await self.run_turn(frames(DELTA, FINISH))
        self.assertEqual(result["usage_status"], "unavailable")
        self.assertNotIn("usage", result)

    async def test_partial_output_never_succeeds_and_late_quota_pauses(self):
        for raw, code in [
            (frames(DELTA), "stream_interrupted"),
            (frames(DELTA) + b"data: [DONE]\n\n", "stream_interrupted"),
            (frames(DELTA, {"type": "response.incomplete"}), "response_incomplete"),
            (frames(DELTA, {"type": "error", "message": "private"}), "error"),
            (frames(DELTA, {"type": "response.failed", "response": {
                "error": {"code": LIMIT, "message": "private"}}}), LIMIT),
            (frames(DELTA, {"type": "response.failed", "response": {
                "error": {"code": "subscription_sharing_usage_unavailable"}}}),
             "subscription_sharing_usage_unavailable"),
            (frames(DELTA) + b"data: private\n\n", "invalid_stream"),
        ]:
            with self.subTest(code=code), self.assertRaises(PlanError) as catch:
                await self.run_turn(raw)
            err = catch.exception
            self.assertEqual((err.code, err.pause), (code, code == LIMIT))
            self.assertNotIn("private", json.dumps(err.public()))
            if err.pause:
                self.assertEqual((err.request_id, err.status), ("req_first", 200))

    async def test_admission_no_redirect_no_retry_no_raw_error(self):
        for status, code in [(307, None), (401, None), (401, "token_revoked"), (403, None),
                             (429, None), (429, LIMIT), (503, "subscription_sharing_usage_unavailable"),
                             (400, "subscription_sharing_unsupported_capability")]:
            self.requests.clear()
            body = {"error": {"code": code, "message": "private", "param": "tools[0].type"}} if code else {
                "detail": "private"}
            with self.subTest(status=status, code=code), self.assertRaises(PlanError) as catch:
                await self.run_turn(httpx.Response(status, json=body, headers={
                    "x-request-id": "req_valid", "retry-after": "5", "location": "https://invalid.example/"}))
            err = catch.exception
            self.assertEqual((err.status, err.code, err.pause), (status, code or f"http_{status}", status == 429))
            self.assertEqual((err.request_id, err.shape), ("req_valid", "error" if code else "detail"))
            self.assertEqual((err.revoked, err.retry_after), (code == "token_revoked", 5))
            self.assertNotIn("private", json.dumps(err.public()))
            self.assertEqual(len(self.requests), 2)

    async def test_bounded_response_and_timeout(self):
        with self.assertRaisesRegex(PlanError, "response_too_large"):
            await self.run_turn(httpx.Response(200, headers=HEADERS, content=b"x" * (MAX_WIRE + 1)))
        with self.assertRaisesRegex(PlanError, "timeout"):
            await self.run_turn(timeout=.02)

    async def test_only_validated_proposals_no_action_side_effects(self):
        tools = ToolGateway.catalog()
        delegate = next(t for t in tools if t["name"] == "delegate")
        delegate["parameters"]["properties"]["agent_id"]["enum"] = ["teammate"]
        call = {"type": "function_call", "name": "checkpoint", "namespace": "nexus",
                "call_id": "call_1", "arguments": '{"text":"ready"}'}

        def reply(item):
            return frames(dict(FINISH, response={"status": "completed", "output": [item]}))

        result = await self.run_turn(reply(call), tools=tools)
        self.assertEqual(result["tool_calls"], [{"name": "checkpoint", "call_id": "call_1",
                                                "arguments": {"text": "ready"}}])
        namespace, = json.loads(self.requests[-1].content)["tools"]
        self.assertEqual((namespace["type"], namespace["name"]), ("namespace", "nexus"))
        for override in [{"name": "shell"}, {"namespace": "bad"}, {"arguments": '{"other":42}'},
                         {"arguments": '{"text":"1","text":"2"}'},
                         {"name": "delegate", "arguments": '{"agent_id":"x","prompt":"a","title":"b"}'}]:
            with self.assertRaises(PlanError):
                await self.run_turn(reply({**call, **override}), tools=tools)
        self.requests.clear()
        for options in [{"tools": [{**tools[0], "name": "shell"}]},
                        {"history": [{"role": "system", "content": "override"}]}]:
            with self.assertRaises(PlanError):
                await self.run_turn(**options)
        self.assertEqual(self.requests, [])
