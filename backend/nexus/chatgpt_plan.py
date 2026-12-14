"""One stateless ChatGPT-plan turn. No implicit credentials, retries or tool execution.

https://developers.openai.com/siwc/token-sharing-open-source/models-and-inference
Host attribution happens at OAuth authorization, not through a custom inference
header. A catalog entry is not proof of access: only response.completed is.
"""
import asyncio
import inspect
import json
import re
from contextlib import asynccontextmanager

import httpx

from .siwc import PLAN, Credentials
from .tool_gateway import ToolGateway

MODELS_URL = "https://api.openai.com/v1/models"
RESPONSES_URL = "https://api.openai.com/v1/responses"
MAX_WIRE = 1024 * 1024
MAX_TEXT = 32_768
MAX_INPUT = 65_536
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh")
LIMITS = {"subscription_sharing_usage_limit_exceeded", "insufficient_quota", "rate_limit_exceeded"}
REVOKED = {"token_revoked", "session_revoked", "access_revoked", "oauth_access_revoked", "account_revoked"}
ERROR_CODES = LIMITS | REVOKED | {
    "subscription_sharing_user_not_eligible", "subscription_sharing_usage_unavailable",
    "subscription_sharing_unsupported_capability", "subscription_sharing_route_not_supported",
    "subscription_sharing_invalid_user", "subscription_sharing_user_unavailable",
    "chatpass_v2_scope_not_authorized", "chatpass_v2_invalid_authorization_context",
    "invalid_token", "token_expired", "context_length_exceeded", "model_not_found",
    "server_error", "invalid_request_error", "content_filter",
}


class PlanError(Exception):
    """Bounded diagnostics. Never persist service messages or failed payloads."""

    def __init__(self, code, *, status=None, shape=None, request_id=None, param=None, retry_after=None):
        super().__init__(code)
        self.code, self.status, self.shape = code, status, shape
        self.request_id, self.param, self.retry_after = request_id, param, retry_after
        self.pause = status == 429 or code in LIMITS
        # A generic 401, 403 or transient 503 does NOT prove revocation.
        self.revoked = code in REVOKED

    def public(self):
        return {"code": self.code, "status": self.status, "shape": self.shape,
                "request_id": self.request_id, "param": self.param, "retry_after": self.retry_after,
                "pause": self.pause, "revoked": self.revoked}


def _object(value):
    return value if isinstance(value, dict) else {}


def _matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _failure(response, shape, fallback, error=None):
    code, param = _object(error).get("code"), _object(error).get("param")
    if not isinstance(code, str) or code not in ERROR_CODES:
        code = fallback
    if not _matches(r"(?:input|tools|model|service_tier|instructions|reasoning|tool_choice)"
                    r"(?:\[\d{1,4}\]|\.\d{1,4}|\.(?:type|content|name|tools|effort|parameters)){0,8}", param):
        param = None
    rid = response.headers.get("x-request-id")
    if not _matches(r"(?:req_[A-Za-z0-9_-]{1,96}|[0-9A-Fa-f-]{32,36})", rid):
        rid = None
    delay = response.headers.get("retry-after")
    return PlanError(code, status=response.status_code, shape=shape, request_id=rid, param=param,
                     retry_after=int(delay) if _matches(r"[0-9]{1,6}", delay) else None)


async def _chunks(response, limit=MAX_WIRE):
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        raise PlanError("unexpected_encoding")
    async for chunk in response.aiter_bytes():
        limit -= len(chunk)
        if limit < 0:
            raise PlanError("response_too_large")
        yield chunk


def _decode(data, *, tool=False):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate keys")
        return obj

    try:
        return json.loads(data, object_pairs_hook=unique)
    except (ValueError, RecursionError):
        if tool:
            raise PlanError("invalid_tool_call") from None
        raise PlanError("invalid_json") from None


async def _read_json(response, limit=MAX_WIRE):
    raw = bytearray()
    async for chunk in _chunks(response, limit):
        raw.extend(chunk)
    return _decode(raw.decode("utf-8")) if raw else None


async def _admission_error(response):
    # Keep the HTTP status (especially 429) even for a malformed or large body.
    try:
        body = await _read_json(response, 16_384)
    except (ValueError, RecursionError, PlanError, httpx.HTTPError):
        body = False
    mapping = _object(body)
    shape = ("error" if "error" in mapping else "detail" if "detail" in mapping
             else "empty" if body is None else "other")
    return _failure(response, shape, f"http_{response.status_code}", mapping.get("error"))


@asynccontextmanager
async def _request(client, credentials: Credentials, timeout, body=None):
    if not isinstance(credentials.scope, str) or not PLAN.issubset(credentials.scope.split()):
        raise PlanError("plan_scope_missing")
    token = credentials.access_token
    if (not credentials.ext_agent_host_id or not credentials.account_id
            or not _matches(r"[A-Za-z0-9._~+/-]{1,32768}={0,2}", token) or token.startswith("sk-")):
        raise PlanError("invalid_plan_credentials")
    stream = body is not None
    # Construct explicitly: no inherited API keys, cookies, organization, base URL or params.
    request = httpx.Request("POST" if stream else "GET", RESPONSES_URL if stream else MODELS_URL,
                            headers={"Authorization": "Bearer " + token, "Accept-Encoding": "identity",
                                     "Accept": "text/event-stream" if stream else "application/json"},
                            json=body, extensions={"timeout": httpx.Timeout(timeout).as_dict()})
    response = None
    try:
        async with asyncio.timeout(timeout):
            response = await client.send(request, stream=True, auth=None, follow_redirects=False)
            if response.status_code != 200:
                raise await _admission_error(response)
            yield response
    except PlanError as exc:
        if response is None or exc.status is not None:
            raise
        code = exc.code
        if code == "invalid_json":
            code = "invalid_stream" if stream else "invalid_catalog"
        raise _failure(response, "stream" if stream else "other", code) from None
    except (TimeoutError, httpx.TimeoutException):
        if response is not None:
            code = "timeout" if response.status_code == 200 else f"http_{response.status_code}"
            raise _failure(response, "interrupted", code) from None
        raise PlanError("timeout") from None
    except httpx.HTTPError:
        if response is not None and stream:
            raise _failure(response, "stream", "stream_interrupted") from None
        raise PlanError("connection_error") from None
    except UnicodeError:
        if response is not None:
            raise _failure(response, "stream" if stream else "other",
                           "invalid_stream" if stream else "invalid_catalog") from None
        raise PlanError("invalid_response") from None
    finally:
        if response is not None:
            await response.aclose()


async def list_models(client: httpx.AsyncClient, credentials: Credentials, *, timeout=15) -> list[dict]:
    """Read this account's ordered, displayable models. Never invent capabilities."""
    async with _request(client, credentials, timeout) as response:
        models = _object(await _read_json(response)).get("models")
    if not isinstance(models, list) or len(models) > 2048:
        raise PlanError("invalid_catalog")
    catalog = {}
    for row in models:
        if _object(row).get("visibility") != "list":
            continue
        slug, title = row.get("slug"), row.get("display_name")
        if (not _matches(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}", slug)
                or not isinstance(title, str) or not title.isprintable() or not title.strip()
                or len(title) > 160 or slug in catalog):
            continue
        levels = row.get("supported_reasoning_levels", row.get("supported_reasoning_efforts"))
        efforts = []
        if isinstance(levels, list):
            for level in levels:
                value = level.get("effort") if isinstance(level, dict) else level
                if value in EFFORTS and value not in efforts:
                    efforts.append(value)
        window = row.get("context_window")
        catalog[slug] = {"slug": slug, "display_name": title, "reasoning_efforts": efforts or None,
                         "context_window": window if type(window) is int and 0 < window < 10**10 else None}
    return list(catalog.values())


async def _events(response):
    """Bound bytes before buffering lines. Only blank-line-terminated frames count."""
    if response.headers.get("content-type", "").partition(";")[0].strip().lower() != "text/event-stream":
        raise _failure(response, "other", "invalid_stream")
    pending, data, kind = bytearray(), [], None
    async for chunk in _chunks(response):
        lines = chunk.split(b"\n")
        pending.extend(lines[0])
        if len(lines) == 1:
            continue
        lines[0] = bytes(pending)
        pending = bytearray(lines.pop())
        for raw in lines:
            line = raw.removesuffix(b"\r")
            if line:
                field, _, value = line.partition(b":")
                if field == b"data":
                    data.append(value.removeprefix(b" "))
                elif field == b"event":
                    kind = value.strip().decode("utf-8")
                continue
            if data:
                raw_event = b"\n".join(data)
                if raw_event.strip() == b"[DONE]":
                    return
                event = _decode(raw_event.decode("utf-8"))
                name = _object(event).get("type")
                if not isinstance(name, str) or kind not in (None, "", "message", name):
                    raise _failure(response, "stream", "invalid_stream")
                yield event
            data, kind = [], None


def _definitions(tools):
    """Narrow the canonical gateway schemas to the grants on this lease."""
    catalog = {t["name"]: t for t in ToolGateway.catalog()}
    if not isinstance(tools, (list, tuple)) or len(tools) > len(catalog):
        raise PlanError("unsupported_tools")
    allowed = {}
    for tool in tools:
        name = _object(tool).get("name")
        if not isinstance(name, str) or name not in catalog or name in allowed:
            raise PlanError("unsupported_tools")
        expected = catalog[name]
        schema = expected["parameters"]
        if name == "delegate":
            properties = _object(_object(tool.get("parameters")).get("properties"))
            targets = _object(properties.get("agent_id")).get("enum")
            if (not isinstance(targets, list) or not 1 <= len(targets) <= 64
                    or not all(_matches(r"[A-Za-z0-9_.:-]{1,64}", aid) for aid in targets)):
                raise PlanError("unsupported_tools")
            schema["properties"]["agent_id"]["enum"] = list(targets)
        if tool != expected:
            raise PlanError("unsupported_tools")
        if name == "delegate":
            # Not part of the Responses schema subset. Enforce it locally.
            schema["properties"]["depends_on"].pop("uniqueItems", None)
        # Strict Responses schemas require every property. The gateway has
        # optional task_id and depends_on; validate these locally as well.
        strict = len(schema["required"]) == len(schema["properties"])
        allowed[name] = {**expected, "type": "function", "strict": strict}
    return allowed


def _valid_arg(value, field):
    if field["type"] == "array":
        return (isinstance(value, list) and len(value) <= field["maxItems"]
                and all(_valid_arg(item, field["items"]) for item in value)
                and len(value) == len(set(value)))
    return (field["type"] == "string" and isinstance(value, str) and value.strip()
            and len(value) <= field["maxLength"] and ("enum" not in field or value in field["enum"]))


def _proposal(item, allowed, seen):
    name, call_id, raw = item.get("name"), item.get("call_id"), item.get("arguments")
    if (item.get("namespace") != "nexus" or not isinstance(name, str) or name not in allowed
            or not _matches(r"[A-Za-z0-9_-]{1,64}", call_id) or call_id in seen or len(seen) >= 5
            or not isinstance(raw, str) or len(raw.encode()) > MAX_TEXT):
        raise PlanError("invalid_tool_call")
    args = _decode(raw, tool=True)
    schema = allowed[name]["parameters"]
    props = schema["properties"]
    if (not isinstance(args, dict) or not set(schema["required"]) <= args.keys() <= props.keys()
            or any(not _valid_arg(value, props[key]) for key, value in args.items())):
        raise PlanError("invalid_tool_call")
    seen.add(call_id)
    return {"name": name, "call_id": call_id, "arguments": args}


def _result(model, response, deltas, allowed):
    output = response.get("output", [])
    if response.get("status") != "completed" or response.get("error") or not isinstance(output, list):
        raise PlanError("invalid_completion")
    chunks, calls, seen = [], [], set()
    for item in output:
        kind = _object(item).get("type")
        if kind == "reasoning":
            continue
        if not kind or item.get("status", "completed") != "completed":
            raise PlanError("invalid_completion")
        if kind == "function_call":
            calls.append(_proposal(item, allowed, seen))
        elif kind == "message" and item.get("role") == "assistant" and isinstance(item.get("content"), list):
            for part in item["content"]:
                if _object(part).get("type") != "output_text" or not isinstance(part.get("text"), str):
                    raise PlanError("invalid_model_output")
                chunks.append(part["text"])
        else:
            raise PlanError("unsupported_model_output")
    text = "\n".join(chunks) if chunks else "".join(deltas)
    if not calls and not text.strip():
        raise PlanError("model_no_text")
    result = {"provider": "chatgpt_plan", "model": model, "text": text, "usage_status": "unavailable"}
    if calls:
        result["tool_calls"] = calls
    usage = _object(response.get("usage"))
    counts = {key: usage.get(key) for key in ("input_tokens", "output_tokens", "total_tokens")}
    if (all(type(n) is int and 0 <= n < 10**12 for n in counts.values())
            and counts["input_tokens"] + counts["output_tokens"] == counts["total_tokens"]):
        result.update(usage=counts, usage_status="exact")
    if len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode()) > MAX_TEXT:
        raise PlanError("result_too_large")
    return result


async def _consume(response, model, allowed, on_delta, secret):
    deltas, size, hold = [], 0, ""
    async def emit(s):
        if s and on_delta:
            progress=on_delta(s)
            if inspect.isawaitable(progress):await progress
    async for event in _events(response):
        kind, payload = event["type"], _object(event.get("response"))
        if kind in ("error", "response.failed", "response.incomplete", "response.cancelled"):
            error = payload.get("error") or event.get("error") or event
            raise _failure(response, "stream", kind.replace(".", "_"), error)
        if kind == "response.completed":
            if payload.get("error"):
                raise _failure(response, "stream", "response_failed", payload["error"])
            result=_result(model, payload, deltas, allowed)
            if secret in json.dumps(result,ensure_ascii=False):
                raise PlanError("provider_output_rejected")
            await emit(hold)
            return result
        if kind == "response.output_text.delta":
            delta = event.get("delta")
            if not isinstance(delta, str):
                raise PlanError("invalid_stream")
            size += len(delta.encode())
            if size > MAX_TEXT:
                raise PlanError("result_too_large")
            deltas.append(delta)
            if on_delta:
                pending=hold+delta
                if secret in pending:raise PlanError("provider_output_rejected")
                keep=next((n for n in range(min(len(secret)-1,len(pending)),0,-1)
                           if pending.endswith(secret[:n])),0)
                await emit(pending[:-keep] if keep else pending)
                hold=pending[-keep:] if keep else ""
    raise _failure(response, "stream", "stream_interrupted")


async def generate(client: httpx.AsyncClient, credentials: Credentials, *, model, prompt,
                   instructions="", reasoning=None, timeout=90, tools=(), history=(), on_delta=None, before_send=None):
    """Return only completed output. on_delta is transient, not a result or a checkpoint.

    History is plain prior user/assistant text, not a raw replay channel. If the
    gateway approves a proposal it can start a fresh turn with a bounded summary.
    Preview does not accept max_output_tokens: byte caps here are NOT billing caps.
    """
    if (not isinstance(prompt, str) or not prompt.strip() or not isinstance(instructions, str)
            or not isinstance(history, (list, tuple)) or len(history) > 16):
        raise PlanError("invalid_input")
    messages = []
    for message in history:
        if (set(_object(message)) != {"role", "content"} or message["role"] not in ("assistant", "user")
                or not isinstance(message["content"], str)):
            raise PlanError("invalid_input")
        messages.append(dict(message))
    messages.append({"role": "user", "content": prompt})
    try:
        size = sum(len(m["content"].encode()) for m in messages) + len(instructions.encode())
    except UnicodeError:
        raise PlanError("invalid_input") from None
    if size > MAX_INPUT:
        raise PlanError("input_too_large")
    allowed = _definitions(tools)
    models = await list_models(client, credentials, timeout=min(timeout, 15))
    selected = next((row for row in models if row["slug"] == model), None)
    if selected is None:
        raise PlanError("model_not_available")
    body = {"model": model, "input": messages, "store": False, "stream": True}
    if instructions:
        body["instructions"] = instructions
    if reasoning not in (None, "", "auto", "default"):
        if reasoning not in (selected["reasoning_efforts"] or []):
            raise PlanError("unsupported_reasoning")
        body["reasoning"] = {"effort": reasoning}
    if allowed:
        body["tools"] = [{"type": "namespace", "name": "nexus",
                          "description": "Propose actions for the Nexus gateway.",
                          "tools": list(allowed.values())}]
    if before_send:
        admission=before_send()
        if inspect.isawaitable(admission):
            await admission
    async with _request(client, credentials, timeout, body) as response:
        return await _consume(response, model, allowed, on_delta, credentials.access_token)
