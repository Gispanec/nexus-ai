"""Opt-in, one-turn Codex app-server client. See docs/CODEX.md for the trust boundary.

Not a command runner. A workspace, a prompt, or read-only mode by itself is
NOT an OS security boundary. Only an operator-approved, isolated text host
may use this adapter. Never consume a host Codex login or infer API access.
"""
import asyncio
import contextlib
import hashlib
import inspect
import json
import os
import re
import signal
import stat
import sys
from collections import deque
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

if sys.platform == "linux":
    import fcntl

_PROVIDER = "openai_chatgpt_plan"
_MODE = "isolated-text-v1"
_IDENT = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.:-]{0,127}")
_MAX_TEXT = 28 * 1024
_MAX_LINE = 1024 * 1024
_POLICY = {
    "model_provider": _PROVIDER, "sandbox_mode": "read-only", "approval_policy": "never",
    "web_search": "disabled", "allow_login_shell": False, "project_doc_max_bytes": 0,
    "shell_environment_policy.inherit": "none",
    "shell_environment_policy.ignore_default_excludes": False,
    "shell_environment_policy.experimental_use_profile": False,
    "features.shell_tool": False, "features.shell_snapshot": False,
    "features.view_image": False, "features.apps": False, "features.hooks": False,
    "features.multi_agent": False, "agents.enabled": False, "features.remote_plugin": False,
    "analytics.enabled": False, "feedback.enabled": False,
}
_PROVIDER_SETTINGS = {
    "name": "ChatGPT plan", "base_url": "https://api.openai.com/v1",
    "env_key": "ACCESS_TOKEN", "wire_api": "responses",
    "requires_openai_auth": False, "supports_websockets": False,
    "request_max_retries": 0, "stream_max_retries": 0,
}


class CodexError(Exception):
    """Only constant error codes may be sent back to the API."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


class _CallbackFailure(Exception):
    """Keep owner-side queue/policy errors distinct from malformed JSONL."""


async def _callback(callback, *args):
    try:
        result = callback(*args)
        return await result if inspect.isawaitable(result) else result
    except Exception as exc:
        raise _CallbackFailure(exc) from None


def _require(condition, code="codex_protocol"):
    if not condition:
        raise CodexError(code)


def _digest(value):
    return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()


@lru_cache(maxsize=8)
def _sha256(binary, device, inode, size, modified, changed):
    with binary.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _private(directory, create=False):
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
    meta = directory.lstat()
    _require(directory.is_absolute() and directory.resolve(strict=True) == directory and
             stat.S_ISDIR(meta.st_mode) and meta.st_uid == os.geteuid() and
             stat.S_IMODE(meta.st_mode) == 0o700, "codex_boundary_required")
    for name in (".codex", ".agents", ".git", "AGENTS.md", "AGENTS.override.md"):
        _require(not os.path.lexists(directory / name), "codex_boundary_required")
    return directory


def _host_allowed():
    return (sys.platform == "linux" and os.geteuid() != 0 and
            not any(os.path.lexists(p) for p in ("/run/docker.sock", "/var/run/docker.sock",
                                                "/run/podman/podman.sock")))


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate object key")
        result[key] = value
    return result


def _metadata(path):
    meta = path.lstat()
    _require(stat.S_ISREG(meta.st_mode) and meta.st_nlink == 1 and meta.st_uid == os.geteuid()
             and stat.S_IMODE(meta.st_mode) == 0o600 and meta.st_size <= 4096, "codex_boundary_required")
    value = json.loads(path.read_text("utf-8"), object_pairs_hook=_unique)
    _require(isinstance(value, dict), "codex_boundary_required")
    return value


@dataclass(frozen=True)
class CodexConfig:
    enabled: bool = False
    binary: str = ""
    root: str = ""
    timeout: float = 120

    @classmethod
    def from_env(cls, env=os.environ):
        try:
            timeout = int(env.get("NEXUS_CODEX_TIMEOUT") or "120")
        except (TypeError, ValueError):
            timeout = 0
        return cls(env.get("NEXUS_CODEX_ENABLED") == "1", env.get("NEXUS_CODEX_BIN", ""),
                   env.get("NEXUS_CODEX_ROOT", ""), timeout)

    def _check(self, project_id=None):
        _require(self.enabled is True, "codex_disabled")
        binary = Path(self.binary)
        _require(binary.is_absolute() and binary.is_file() and os.access(binary, os.X_OK),
                 "codex_missing")
        _require(_host_allowed() and 1 <= self.timeout <= 600, "codex_boundary_required")
        root = _private(Path(self.root))
        _require(all(p.name == "approval.json" or (
            re.fullmatch(r"[a-f0-9]{64}", p.name) and not p.is_symlink() and p.is_dir()
        ) for p in root.iterdir()), "codex_boundary_required")
        approval = _metadata(root / "approval.json")
        approved_id = approval.get("project_id")
        _require(approval.get("mode") == _MODE and approval.get("root") == str(root)
                 and isinstance(approved_id, str) and _IDENT.fullmatch(approved_id)
                 and (project_id is None or approved_id == project_id), "codex_boundary_required")
        meta = binary.lstat()
        _require(binary.resolve(strict=True) == binary and not binary.is_relative_to(root)
                 and meta.st_uid in (0, os.geteuid()) and not meta.st_mode & 0o6022,
                 "codex_untrusted_binary")
        digest = _sha256(binary, meta.st_dev, meta.st_ino, meta.st_size, meta.st_mtime_ns, meta.st_ctime_ns)
        _require(approval.get("binary_sha256") == digest, "codex_untrusted_binary")
        return root, digest

    def status(self, project_id=None):
        """Local preflight only; does not start Codex or establish model entitlement."""
        try:
            self._check(project_id)
            return "codex_ready"
        except CodexError as exc:
            return exc.code
        except (OSError, ValueError, TypeError, RuntimeError):
            return "codex_boundary_required"

    def ready(self, project_id=None):
        return self.status(project_id) == "codex_ready"


@contextlib.contextmanager
def _workspace(root, project, task, profile, resume):
    # No task, account or model string is interpreted as a path. The lock
    # spans cancellation/cleanup too. No automatic resume from a caller-supplied id.
    directory = _private(root / _digest([project, task]), create=True)
    descriptor = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CodexError("codex_busy") from None
        mapping = directory / "thread.json"
        if os.path.lexists(mapping):
            saved = _metadata(mapping)
            _require(resume and saved == {"profile": profile, "thread_id": resume}, "codex_thread_mismatch")
        else:
            _require(resume is None, "codex_thread_mismatch")
        work = _private(directory / "work", create=True)
        home = _private(directory / "home", create=True)
        state = _private(directory / "state", create=True)
        _require(not any(work.iterdir()), "codex_boundary_required")
        for name in ("config.toml", "auth.json", "hooks.json", "AGENTS.md", "rules", "agents"):
            _require(not os.path.lexists(state / name), "codex_boundary_required")
        yield work, home, state, mapping
    finally:
        os.close(descriptor)


def _save_thread(path, profile, thread_id):
    # Exclusive create; an interrupted write leaves an unusable (not reusable) binding.
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
        json.dump({"profile": profile, "thread_id": thread_id}, stream)
        stream.flush()
        os.fsync(stream.fileno())


def _argv(binary):
    args = [binary, "app-server", "--listen", "stdio://"]
    settings = {**_POLICY, **{f"model_providers.{_PROVIDER}.{k}": v for k, v in _PROVIDER_SETTINGS.items()}}
    for key, value in settings.items():
        args.extend(("-c", f"{key}={json.dumps(value)}"))
    return [*args, "-c", "mcp_servers={}", "-c", "project_root_markers=[]"]


def _verify_policy(config):
    # CLI switches aren't proof of effective policy. Refuse unknown versions
    # that omit relevant fields rather than assuming disabled tools.
    _require(isinstance(config, dict), "codex_policy")
    for key, expected in _POLICY.items():
        value = config
        for part in key.split("."):
            value = value.get(part) if isinstance(value, dict) else None
        _require(type(value) is type(expected) and value == expected, "codex_policy")
    _require(not any(config.get(k) for k in ("mcp_servers", "plugins", "hooks", "notify"))
             and not config["shell_environment_policy"].get("set"), "codex_policy")
    providers = config.get("model_providers") or {}
    provider = providers.get(_PROVIDER) if isinstance(providers, dict) else None
    _require(isinstance(provider, dict) and all(provider.get(k) == v for k, v in _PROVIDER_SETTINGS.items())
             and not any(provider.get(k) for k in ("http_headers", "env_http_headers", "auth",
                                                   "experimental_bearer_token")), "codex_policy")


def _failure(error):
    error = error if isinstance(error, dict) else {}
    info = error.get("codexErrorInfo")
    status = error.get("code")
    if isinstance(info, dict) and len(info) == 1:
        detail = next(iter(info.values()))
        if isinstance(detail, dict):
            status = detail.get("httpStatusCode")
    if info == "unauthorized" or status == 401:
        return "codex_auth"
    if info in ("usageLimitExceeded", "sessionBudgetExceeded", "projectSpendLimitExceeded"):
        return "codex_quota"
    if info == "rateLimitExceeded" or status == 429:
        return "codex_rate_limit"
    if info == "modelNotFound":
        return "codex_model"
    if info in ("sandboxError", "inferenceHookDenied", "tooManyDenials") or status == 403:
        return "codex_policy"
    if info == "serverOverloaded" or status in (-32001, 502, 503, 504):
        return "codex_unavailable"
    return "codex_failed"


class _Session:
    """Exactly one outstanding request; no shell, dynamic RPC or approvals."""

    def __init__(self, proc, secret, callback):
        self.proc, self.secret, self.callback = proc, secret, callback
        self.thread = self.turn = None
        self.sequence, self.remaining = 0, 4 * _MAX_LINE
        self.early = deque()
        self.terminal = False

    async def event(self, phase, **fields):
        if self.callback:
            data = {"phase": phase, "thread_id": self.thread, **fields}
            if self.turn:
                data["turn_id"] = self.turn
            await _callback(self.callback, data)

    async def send(self, message):
        self.proc.stdin.write(json.dumps(message, separators=(",", ":")).encode() + b"\n")
        await self.proc.stdin.drain()

    async def read(self):
        try:
            line = await self.proc.stdout.readline()
        except ValueError:
            raise CodexError("codex_too_large") from None
        _require(line, "codex_unavailable")
        self.remaining -= len(line)
        _require(self.remaining >= 0, "codex_too_large")
        _require(line.endswith(b"\n"))
        msg = json.loads(line.decode("utf-8"), object_pairs_hook=_unique)
        _require(isinstance(msg, dict))
        if "id" in msg and "method" in msg:
            # A request from the subprocess is never delegated to Nexus.
            if msg["method"] in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
                await self.send({"id": msg["id"], "result": {"decision": "cancel"}})
            else:
                await self.send({"id": msg["id"], "error": {"code": -32601, "message": "Not permitted"}})
            raise CodexError("codex_policy")
        return msg

    async def request(self, method, **params):
        self.sequence += 1
        await self.send({"id": self.sequence, "method": method, "params": params})
        while True:
            msg = await self.read()
            if "id" in msg:
                _require(type(msg["id"]) is int and msg["id"] == self.sequence)
                if "error" in msg:
                    raise CodexError(_failure(msg["error"]))
                _require(isinstance(msg.get("result"), dict))
                return msg["result"]
            if method == "turn/start":
                # A fast provider can notify before the request reply.
                _require(len(self.early) < 1024, "codex_too_large")
                self.early.append(msg)

    def identifier(self, value):
        _require(isinstance(value, str) and _IDENT.fullmatch(value))
        _require(self.secret not in value, "codex_output_rejected")
        return value

    async def start(self, work, mapping, profile, resume, model, instructions, prompt, effort, before_turn):
        await self.request("initialize", clientInfo={"name": "nexus_ai", "title": "Nexus AI", "version": "0.2.0"})
        await self.send({"method": "initialized", "params": {}})
        config = await self.request("config/read", cwd=str(work), includeLayers=False)
        _verify_policy(config.get("config"))
        opts = dict(cwd=str(work), model=model, modelProvider=_PROVIDER, sandbox="read-only",
                    approvalPolicy="never", developerInstructions="Return text only. Do not use tools.\n" + instructions)
        reply = (await self.request("thread/resume", threadId=resume, excludeTurns=True, **opts)
                 if resume else await self.request("thread/start", ephemeral=False, **opts))
        sandbox = reply.get("sandbox")
        _require(reply.get("model") == model and reply.get("modelProvider") == _PROVIDER
                 and reply.get("cwd") == str(work) and reply.get("approvalPolicy") == "never"
                 and isinstance(sandbox, dict) and sandbox.get("type") == "readOnly"
                 and sandbox.get("networkAccess", False) is False, "codex_policy")
        self.thread = self.identifier(reply["thread"]["id"])
        if resume:
            _require(self.thread == resume, "codex_thread_mismatch")
        else:
            _save_thread(mapping, profile, self.thread)
        await self.event("thread_started", resumed=bool(resume))
        if before_turn is not None:
            _require(await _callback(before_turn) is not False, "codex_policy")
        response = await self.request("turn/start", threadId=self.thread, model=model, cwd=str(work),
                                      approvalPolicy="never", sandboxPolicy={"type": "readOnly", "networkAccess": False},
                                      input=[{"type": "text", "text": prompt}],
                                      **({"effort": effort} if effort else {}))
        self.turn = self.identifier(response["turn"]["id"])
        await self.event("turn_started")

    async def finish(self, model, resumed):
        final, pending, delta_bytes = None, "", 0
        usage, count, error = {}, 0, None
        parts, nonfinal = {}, set()

        def observe(item, complete=True):
            nonlocal final
            _require(isinstance(item, dict) and item.get("type") in
                     ("userMessage", "agentMessage", "plan", "reasoning", "contextCompaction"), "codex_policy")
            if item["type"] != "agentMessage":
                return
            identifier = self.identifier(item["id"])
            if item.get("phase") not in (None, "final_answer"):
                nonfinal.add(identifier)
            elif complete and identifier not in nonfinal:
                text = item["text"]
                _require(isinstance(text, str))
                _require(self.secret not in text, "codex_output_rejected")
                final = text

        while True:
            msg = self.early.popleft() if self.early else await self.read()
            method, params = msg.get("method"), msg.get("params", {})
            _require("id" not in msg and isinstance(method, str) and isinstance(params, dict))
            if method not in ("turn/completed", "error", "item/started", "item/completed",
                              "item/agentMessage/delta", "thread/tokenUsage/updated"):
                continue
            turn = params["turn"] if method == "turn/completed" else None
            turn_id = turn["id"] if turn is not None else params["turnId"]
            _require(params["threadId"] == self.thread and turn_id == self.turn)
            if method == "error" and not params.get("willRetry"):
                error = _failure(params.get("error"))
            elif method == "thread/tokenUsage/updated":
                last = params["tokenUsage"]["last"]
                for key, name in (("inputTokens", "input_tokens"), ("outputTokens", "output_tokens"),
                                  ("totalTokens", "total_tokens")):
                    if type(last.get(key)) is int and 0 <= last[key] < 10**12:
                        usage[name] = last[key]
            elif method == "item/agentMessage/delta":
                delta = params["delta"]
                _require(isinstance(delta, str))
                count += 1
                delta_bytes += len(delta.encode())
                _require(delta_bytes <= _MAX_TEXT, "codex_too_large")
                parts.setdefault(self.identifier(params["itemId"]), []).append(delta)
                pending += delta
                _require(self.secret not in pending, "codex_output_rejected")
                # Never forward a prefix that could complete an OAuth token on the next frame.
                keep = pending.find(self.secret[0], max(0, len(pending) - len(self.secret) + 1))
                while keep >= 0 and not self.secret.startswith(pending[keep:]):
                    keep = pending.find(self.secret[0], keep + 1)
                safe, pending = (pending, "") if keep < 0 else (pending[:keep], pending[keep:])
                if safe:
                    await self.event("delta", delta=safe)
            elif method in ("item/started", "item/completed"):
                observe(params["item"], complete=method == "item/completed")
            elif method == "turn/completed":
                self.terminal = True
                if turn["status"] == "interrupted":
                    raise CodexError("codex_interrupted")
                if turn["status"] != "completed" or turn.get("error") or error:
                    raise CodexError(error or _failure(turn.get("error")))
                for item in turn.get("items", []):
                    observe(item)
                break
        if pending:
            await self.event("delta", delta=pending)
        text = final if final is not None else next(
            ("".join(parts[key]) for key in reversed(parts) if key not in nonfinal), "")
        _require(text.strip() and self.secret not in text, "codex_output_rejected")
        _require(len(text.encode()) <= _MAX_TEXT, "codex_too_large")
        result = {"provider": "codex", "model": model, "thread_id": self.thread, "turn_id": self.turn,
                  "text": text, "audit": {"status": "completed", "policy": _MODE, "resumed": resumed,
                                        "deltas": count, "output_sha256": hashlib.sha256(text.encode()).hexdigest()}}
        if usage:
            result.update(usage=usage)
            result["audit"]["usage_scope"] = "last_model_request"
        _require(len(json.dumps(result, ensure_ascii=False).encode()) <= 32768, "codex_too_large")
        return result

    async def close(self):
        if self.turn and not self.terminal and self.proc.returncode is None:
            with contextlib.suppress(Exception):
                async with asyncio.timeout(0.7):
                    await self.request("turn/interrupt", threadId=self.thread, turnId=self.turn)
        self.proc.stdin.close()

        # Drain stdout while waiting: a full pipe must not prevent reaping.
        async def drain():
            while await self.proc.stdout.read(65536):
                pass

        reader = asyncio.create_task(drain())
        try:
            for sig in (None, signal.SIGTERM, signal.SIGKILL):
                if sig:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(self.proc.pid, sig)
                try:
                    await asyncio.wait_for(self.proc.wait(), 0.5)
                except TimeoutError:
                    continue
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(self.proc.pid, signal.SIGKILL)
                return
            raise CodexError("codex_unavailable")
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)


async def run_codex(cfg: CodexConfig, *, access_token: str, project_id: str, task_id: str,
                    model: str, prompt: str, instructions: str = "", effort: str | None = None,
                    thread_id: str | None = None, profile_id: str, on_event=None, before_turn=None) -> dict:
    """One authorized text turn. Cancellation interrupts and reaps the entire process group."""
    try:
        _require(all(isinstance(v, str) and _IDENT.fullmatch(v) for v in (project_id, task_id))
                 and isinstance(profile_id, str) and 0 < len(profile_id) <= 1024
                 and (thread_id is None or _IDENT.fullmatch(thread_id)), "codex_thread_mismatch")
        root, digest = await asyncio.to_thread(cfg._check, project_id)
        _require(isinstance(access_token, str) and not access_token.startswith("sk-")
                 and re.fullmatch(r"[A-Za-z0-9._~+/-]{8,65536}={0,2}", access_token), "codex_auth")
        _require(isinstance(model, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}", model)
                 and effort in (None, "", "none", "minimal", "low", "medium", "high", "xhigh"), "codex_model")
        _require(isinstance(prompt, str) and prompt.strip() and isinstance(instructions, str)
                 and len(prompt.encode()) + len(instructions.encode()) <= 65536, "codex_too_large")
        _require(all(access_token not in v for v in (prompt, instructions, model, thread_id or "")), "codex_auth")
        profile = _digest([project_id, task_id, profile_id, model, instructions, effort, digest])
        with _workspace(root, project_id, task_id, profile, thread_id) as (work, home, state, mapping):
            env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "CODEX_HOME": str(state),
                   "LANG": "C.UTF-8", "ACCESS_TOKEN": access_token}
            proc = await asyncio.create_subprocess_exec(
                *_argv(cfg.binary), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, limit=_MAX_LINE, cwd=work, env=env, start_new_session=True)
            session = _Session(proc, access_token, on_event)
            try:
                async with asyncio.timeout(cfg.timeout):
                    await session.start(work, mapping, profile, thread_id, model, instructions, prompt, effort,
                                        before_turn)
                    result = await session.finish(model, bool(thread_id))
            finally:
                cleanup = asyncio.create_task(session.close())
                cancelled = False
                while not cleanup.done():
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError:
                        cancelled = True
                cleanup.result()
                if cancelled:
                    raise asyncio.CancelledError
            _require(not any(work.iterdir()), "codex_boundary_required")
            return result
    except _CallbackFailure as exc:
        raise exc.args[0] from None
    except TimeoutError:
        raise CodexError("codex_timeout") from None
    except (BrokenPipeError, ConnectionError, ChildProcessError):
        raise CodexError("codex_unavailable") from None
    except (OSError, RuntimeError):
        raise CodexError("codex_boundary_required") from None
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise CodexError("codex_protocol") from None
