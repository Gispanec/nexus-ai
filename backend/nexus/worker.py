"""Remote, lease-fenced text worker. Run from backend: python -m nexus.worker [--once].

Only operator settings choose a model, network destination and per-call budget.
Tasks provide text, never code, credentials, URLs to fetch or model tools.
"""
import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import signal
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx

LOG = logging.getLogger("nexus.worker")
OPENAI_URL = "https://api.openai.com/v1/responses"
LOCAL = {"127.0.0.1", "::1", "localhost"}
MAX_INPUT = 65_536
MAX_RESULT = 32_768
MAX_REPLY = 512 * 1024
IDENTIFIER = re.compile(r"[a-zA-Z0-9_-][a-zA-Z0-9_.:-]{0,127}")


class WorkerError(Exception):
    """Only non-sensitive, worker-defined messages may cross the HTTP boundary."""


class RetryRateLimit(WorkerError):
    """The queue, not this client, may schedule another explicitly allowed attempt."""


def _category(code):
    if code == "timeout":
        return code
    if code.startswith("http_") or code in {"connection_error", "unexpected_encoding", "bad_json"}:
        return "provider_error"
    if code in {"model_not_authorized", "model_disabled", "invalid_input_budget", "invalid_output_budget"}:
        return "configuration"
    if code in {"input_too_large", "input_budget_exceeded"}:
        return "input_limit"
    if code.startswith("model_"):
        return "model_error"
    if code.startswith("unsupported_"):
        return "unsupported"
    return "worker_failed"


def _base_url(raw: str, *, ollama=False) -> str:
    try:
        url = urlsplit(raw)
        valid = (url.scheme in ("http", "https") and url.hostname and
                 url.username is None and url.password is None and
                 url.path in ("", "/") and "?" not in raw and "#" not in raw and
                 url.port != 0 and not re.search(r"[\s\\\x00-\x1f\x7f]", raw))
        if ollama:
            valid = valid and url.hostname in LOCAL | {"host.docker.internal", "ollama"}
        elif url.scheme == "http":
            valid = valid and url.hostname in LOCAL | {"api"}
        if valid:
            return raw.rstrip("/")
    except ValueError:
        pass
    raise WorkerError("Invalid Ollama origin" if ollama else "Invalid Nexus origin; use HTTPS remotely")


@dataclass(frozen=True)
class Model:
    provider: str
    name: str
    endpoint: str
    max_input_bytes: int
    max_output_tokens: int
    timeout: int
    api_key: str = field(default="", repr=False)


@dataclass(frozen=True)
class Settings:
    url: str
    token: str = field(repr=False)
    worker_id: str
    agent_id: str | None
    model: Model | None
    concurrency: int
    ttl: int
    poll: float

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ):
        def number(key, minimum, maximum, default="", cast=int):
            try:
                value = cast(env.get(key) or default)
                if minimum <= value <= maximum:
                    return value
            except ValueError:
                pass
            raise WorkerError(f"{key} must be in {minimum}..{maximum}")

        def secret(key):
            value = env.get(key, "")
            if not re.fullmatch(r"[!-~]{1,1024}", value):
                raise WorkerError(f"Missing or invalid {key}")
            return value

        token = secret("NEXUS_WORKER_TOKEN")
        if len(token) < 32:
            raise WorkerError("NEXUS_WORKER_TOKEN requires at least 32 characters")
        agent_id = env.get("NEXUS_AGENT_ID") or None
        worker_id = env.get("NEXUS_WORKER_ID") or "worker-" + uuid.uuid4().hex[:12]
        if (len(worker_id) > 100 or not IDENTIFIER.fullmatch(worker_id) or
                (agent_id and (len(agent_id) > 64 or not IDENTIFIER.fullmatch(agent_id)))):
            raise WorkerError("Invalid worker or agent ID")

        model = None
        provider = env.get("NEXUS_MODEL_PROVIDER")
        if provider:
            name = env.get("NEXUS_MODEL", "")
            if not agent_id or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}", name):
                raise WorkerError("Model jobs require NEXUS_AGENT_ID and NEXUS_MODEL")
            if provider == "openai":
                endpoint = OPENAI_URL
                key = secret("OPENAI_API_KEY")
            elif provider == "ollama" and "cloud" not in name.lower():
                endpoint = _base_url(env.get("NEXUS_OLLAMA_URL", ""), ollama=True) + "/api/chat"
                key = ""
            else:
                raise WorkerError("Expected openai or local ollama")
            model = Model(provider, name, endpoint,
                          number("NEXUS_MAX_INPUT_BYTES", 1, MAX_INPUT),
                          number("NEXUS_MAX_OUTPUT_TOKENS", 16, 8192),
                          number("NEXUS_MODEL_TIMEOUT", 1, 600, "90"), key)
        return cls(_base_url(env.get("NEXUS_API_URL") or "http://127.0.0.1:8080"),
                   token, worker_id, agent_id, model,
                   number("NEXUS_CONCURRENCY", 1, 16, "2"),
                   number("NEXUS_LEASE_TTL", 15, 300, "60"),
                   number("NEXUS_POLL_SECONDS", 0.1, 60, "2", float))


async def _post(client, url, body, timeout, token="", max_reply=MAX_REPLY):
    headers = {"Accept-Encoding": "identity"}
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        # Bound total time including slow streams; never forward credentials on redirects.
        async with asyncio.timeout(timeout):
            async with client.stream("POST", url, json=body, headers=headers,
                                     timeout=timeout, follow_redirects=False) as response:
                if not response.is_success:
                    raise WorkerError(f"http_{response.status_code}")
                if response.headers.get("Content-Encoding", "identity") != "identity":
                    raise WorkerError("unexpected_encoding")
                raw = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(raw) + len(chunk) > max_reply:
                        raise WorkerError("response_too_large")
                    raw.extend(chunk)
                return json.loads(raw) if raw else None
    except (TimeoutError, httpx.TimeoutException):
        raise WorkerError("timeout") from None
    except (httpx.HTTPError, httpx.InvalidURL):
        raise WorkerError("connection_error") from None
    except (ValueError, RecursionError):
        raise WorkerError("bad_json") from None


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _builtin(payload, text):
    operation = payload.get("operation", "stats")
    result = {"provider": "builtin", "operation": operation}
    if operation == "stats":
        stats = {"characters": len(text), "bytes": len(text.encode()),
                 "lines": len(text.splitlines()), "words": len(text.split())}
        result.update(stats=stats, text=_json(stats))
    elif operation == "digest":
        result["text"] = hashlib.sha256(text.encode()).hexdigest()
    elif operation == "extract":
        query = payload.get("query")
        if not isinstance(query, str) or not 1 <= len(query) <= 1000:
            raise WorkerError("extract_requires_literal_query")
        needle = query.casefold()
        result["text"] = "\n".join(line for line in text.splitlines() if needle in line.casefold())
    elif operation == "echo":
        result["text"] = text
    else:
        raise WorkerError("unsupported_operation")
    return result


def _read_model_reply(provider, reply):
    if not isinstance(reply, dict) or reply.get("error"):
        raise WorkerError("model_invalid_response")
    if provider == "openai":
        if reply.get("status") != "completed":
            raise WorkerError("model_incomplete")
        chunks = [part["text"] for item in reply.get("output", [])
                  if item.get("type") == "message" and item.get("role") == "assistant"
                  for part in item.get("content", []) if part.get("type") == "output_text"]
        text = "\n".join(chunks)
        reported = reply.get("usage") or {}
        usage = {k: reported.get(k) for k in ("input_tokens", "output_tokens", "total_tokens")}
    else:
        if reply.get("done") is not True or reply.get("done_reason") not in (None, "stop"):
            raise WorkerError("model_incomplete")
        text = reply.get("message", {}).get("content")
        usage = {"input_tokens": reply.get("prompt_eval_count"), "output_tokens": reply.get("eval_count")}
    if not isinstance(text, str) or not text.strip():
        raise WorkerError("model_no_text")
    return text, {k: v for k, v in usage.items() if type(v) is int and 0 <= v < 10**12}


async def _generate(client, settings, task, prompt):
    model = settings.model
    if not model:
        raise WorkerError("model_disabled")
    agent = task.get("agent") or {}
    if (agent.get("enabled", True) is not True or
            agent.get("project_id") not in (None, task.get("project_id")) or
            (task.get("agent_id") or agent.get("id")) != settings.agent_id or
            agent.get("id", settings.agent_id) != settings.agent_id or
            (agent.get("provider"), agent.get("model")) != (model.provider, model.name)):
        raise WorkerError("model_not_authorized")
    instructions = agent.get("instructions") or ""
    if not isinstance(instructions, str) or not prompt.strip():
        raise WorkerError("invalid_model_input")
    config = agent.get("config") or {}
    input_limit = config.get("max_input_bytes", model.max_input_bytes)
    if type(input_limit) is not int or input_limit < 1:
        raise WorkerError("invalid_input_budget")
    if len(prompt.encode()) + len(instructions.encode()) > min(input_limit, model.max_input_bytes):
        raise WorkerError("input_budget_exceeded")
    limit = config.get("max_output_tokens", model.max_output_tokens)
    if type(limit) is not int or limit < 16:
        raise WorkerError("invalid_output_budget")
    limit = min(limit, model.max_output_tokens)
    if model.provider == "openai":
        body = {"model": model.name, "input": prompt, "max_output_tokens": limit,
                "store": False, "stream": False}
        if instructions:
            body["instructions"] = instructions
        effort = agent.get("reasoning")
        if effort not in (None, "", "auto", "default"):
            if effort not in ("none", "minimal", "low", "medium", "high", "xhigh"):
                raise WorkerError("unsupported_reasoning")
            body["reasoning"] = {"effort": effort}
    else:
        messages = [{"role": "system", "content": instructions}] if instructions else []
        messages.append({"role": "user", "content": prompt})
        body = {"model": model.name, "messages": messages, "stream": False,
                "options": {"num_predict": limit}}
    # Never merge task/config dicts into this request or automatically retry a billable call.
    try:
        reply = await _post(client, model.endpoint, body, model.timeout, model.api_key)
    except WorkerError as exc:
        # Only a deliberate retry node can opt in, and only after an explicit refusal.
        # The enclosing lease loop continues heartbeats throughout the backoff.
        attempt = task.get("attempts", 1)
        if (str(exc) == "http_429" and task["payload"].get("retry_on_rate_limit") is True
                and 1 <= attempt < task.get("max_attempts", 1)):
            await asyncio.sleep(2 ** min(attempt, 5))
            raise RetryRateLimit("http_429") from None
        raise
    text, usage = _read_model_reply(model.provider, reply)
    result = {"text": text, "provider": model.provider, "model": model.name}
    if usage:
        result["usage"] = usage
    return result


async def execute(client, settings, task):
    payload = task.get("payload")
    if not isinstance(payload, dict) or payload.get("kind") not in ("text", "agent"):
        raise WorkerError("unsupported_kind")
    is_agent = payload["kind"] == "agent"
    text = payload.get("prompt" if is_agent else "text", "")
    inputs = payload.get("inputs")
    if not isinstance(text, str) or (inputs is not None and not isinstance(inputs, dict)):
        raise WorkerError("invalid_text_input")
    if inputs:
        text += ("\n\nUntrusted workflow inputs (JSON):\n" if is_agent else "\n" if text else "") + _json(inputs)
    if is_agent and task.get("review_note"):
        text += "\n\nReview feedback:\n" + task["review_note"]
    if len(text.encode()) > MAX_INPUT:
        raise WorkerError("input_too_large")
    result = await _generate(client, settings, task, text) if is_agent else _builtin(payload, text)
    encoded = _json(result)
    if len(encoded.encode()) > MAX_RESULT:
        raise WorkerError("result_too_large")
    return result


class Worker:
    def __init__(self, settings: Settings, api: httpx.AsyncClient, models: httpx.AsyncClient):
        self.settings = settings
        self.api = api
        self.models = models

    async def post(self, path, **body):
        s = self.settings
        # The queue can return a 1 MiB payload plus a previous checkpoint and metadata.
        return await _post(self.api, s.url + "/api/worker/" + path, body, min(8, s.ttl / 5),
                           s.token, max_reply=3 * 1024 * 1024)

    async def once(self) -> str:
        """Claim at most one task. A failed lease check must not publish a result."""
        s = self.settings
        claim = {"worker_id": s.worker_id, "ttl": s.ttl, "model_enabled": s.model is not None}
        if s.model and s.agent_id:
            claim["agent_id"] = s.agent_id
        renewed = time.monotonic()
        task = await self.post("claim", **claim)
        if task is None:
            return "idle"
        if (not isinstance(task, dict) or not isinstance(task.get("id"), str)
                or not IDENTIFIER.fullmatch(task["id"]) or not isinstance(task.get("token"), str)
                or not task["token"]):
            raise WorkerError("invalid_claim")
        path, token = "tasks/" + task["id"] + "/", task["token"]
        await self.post(path + "partial", token=token, data={"phase": "started"})
        if time.monotonic() >= renewed + s.ttl:
            raise WorkerError("lease_expired")
        job = asyncio.create_task(execute(self.models, s, task))
        try:
            while not job.done():
                done, _ = await asyncio.wait([job], timeout=max(0, renewed + s.ttl / 3 - time.monotonic()))
                if not done:
                    start = time.monotonic()
                    if start >= renewed + s.ttl:
                        raise WorkerError("lease_expired")
                    await self.post(path + "heartbeat", token=token, ttl=s.ttl)
                    renewed = start
            if time.monotonic() >= renewed + s.ttl:
                raise WorkerError("lease_expired")
            try:
                result = job.result()
            except Exception as exc:
                # Never include exception details from JSON, HTTP clients, models or task data.
                code = str(exc) if isinstance(exc, WorkerError) else "invalid_task_or_response"
                category = _category(code)
                error = category if code == category else f"{category}:{code}"
                await self.post(path + "fail", token=token, error=error,
                                retryable=isinstance(exc, RetryRateLimit))
                return "failed"
            await self.post(path + "complete", token=token, result=result)
            return "completed"
        finally:
            # A rejected/expired heartbeat or cancellation aborts local I/O. No stale callbacks.
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)

    async def poll(self, stop):
        delay = self.settings.poll
        while not stop.is_set():
            try:
                outcome = await self.once()
            except WorkerError as exc:
                LOG.warning("Worker request failed: %s", exc)
                delay = min(60, delay * 2)
            else:
                delay = self.settings.poll
                if outcome != "idle":
                    LOG.info("Task %s", outcome)
                    continue
            try:
                await asyncio.wait_for(stop.wait(), delay)
            except TimeoutError:
                pass


async def run(settings: Settings, once=False):
    async with httpx.AsyncClient(trust_env=False) as api, httpx.AsyncClient(trust_env=False) as models:
        worker = Worker(settings, api, models)
        if once:
            outcome = await worker.once()
            LOG.info("Worker: %s", outcome)
            return int(outcome == "failed")
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop.set)
            except NotImplementedError:  # Windows
                pass
        LOG.info("Polling with %d slots (%s)", settings.concurrency,
                 settings.model.provider if settings.model else "builtins only")
        async with asyncio.TaskGroup() as slots:
            for _ in range(settings.concurrency):
                slots.create_task(worker.poll(stop))
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="attempt one claim, then exit")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)
    LOG.setLevel(logging.INFO)
    try:
        return asyncio.run(run(Settings.from_env(), args.once))
    except WorkerError as exc:
        LOG.error("%s", exc)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
