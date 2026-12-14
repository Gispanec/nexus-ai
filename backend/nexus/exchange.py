"""Manual Dot/Work exchange on the owner router. No remote calls.

The external party sees only an assignment. An owner-side, attempt-specific
signature authorizes importing a checkpoint or a result, never accepting it.
"""
from base64 import urlsafe_b64decode, urlsafe_b64encode
from contextlib import contextmanager
import hashlib
import hmac
import json
import re
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from fastapi import Body

from .queue import QueueError, _boolean, _check_secret, _integer, _iso, _json, _text

_TAG = b"exchange:v1:"
_SECRET = re.compile(r"nx1\.[a-zA-Z0-9_-]{128}|\bbearer\s+\S{8,}|\bsk-[a-z0-9_-]{16,}"
                     r"|-----BEGIN [A-Z ]*PRIVATE KEY-----", re.I)


def _fields(data, allowed):
    if not isinstance(data, dict) or data.keys() - allowed:
        raise QueueError("invalid_exchange", "Unexpected exchange fields")


def _safe(data):
    raw = _json(data)
    if len(raw.encode()) > 65536:
        raise QueueError("too_large", "Exchange data exceeds 64 KiB", 413)
    if _SECRET.search(raw):
        raise QueueError("credential_in_data", "Remove credentials from exchange data")
    return raw


def _active(db, pid):
    if not db.execute("SELECT 1 FROM nexus_projects WHERE id=? AND json_extract(body,'$.status')='active'",
                      (pid,)).fetchone():
        raise QueueError("inactive_project", "An active project is required", 409)


def _scope(task):
    return _json(["nexus-exchange-v1", "checkpoint", "result", task["project_id"], task["id"],
                  task["request_hash"], task["attempts"], task["worker_id"], task["lease_until"]]).encode()


def _pin(public):
    # A tagged digest cannot match a normal worker's 32-byte lease verifier.
    return _TAG + hashlib.sha256(public).digest()


def _verify(row, capability):
    if isinstance(capability, str) and re.fullmatch(r"nx1\.[a-zA-Z0-9_-]{128}", capability):
        raw = urlsafe_b64decode(capability[4:])
        if hmac.compare_digest(_pin(raw[:32]), row["token_hash"]):
            try:
                Ed25519PublicKey.from_public_bytes(raw[:32]).verify(raw[32:], _scope(row))
                return
            except (InvalidSignature, ValueError):
                pass
    raise QueueError("invalid_capability", "Invalid exchange capability", 403)


def _reply(reply, row, executor, capability):
    _fields(reply, {"type", "task_id", "attempt", "text", "sources", "sequence"})
    if (reply.get("task_id") != row["id"] or type(reply.get("attempt")) is not int
            or reply["attempt"] != row["attempts"]):
        raise QueueError("wrong_attempt", "Reply does not match this task and attempt", 409)
    kind = reply.get("type")
    if kind not in ("checkpoint", "result") or (kind == "result" and "sequence" in reply):
        raise QueueError("invalid_reply", "Expected a checkpoint or result")
    sources = reply.get("sources", [])
    if not isinstance(sources, list) or len(sources) > 16:
        raise QueueError("invalid_sources", "Expected at most 16 source URLs")
    urls = []
    for value in sources:
        url = _text(value, "source", 2048)
        try:
            parts = urlsplit(url)
            if (parts.scheme not in ("https", "http") or not parts.hostname or parts.username is not None
                    or not url.isprintable() or any(c.isspace() for c in url) or "\\" in url):
                raise ValueError
            _ = parts.port
        except ValueError:
            raise QueueError("invalid_source", "Expected a public HTTP(S) link without credentials") from None
        urls.append(url)
    data = {"provider": "manual_exchange", "executor": executor, "attempt": row["attempts"],
            "text": _text(reply.get("text"), "text", 32768), "sources": urls, "usage_status": "unavailable"}
    if kind == "checkpoint":
        data["sequence"] = _integer(reply.get("sequence", 1), "sequence", 1, 100)
    raw = _safe(data)
    _check_secret(capability, raw)
    return kind, raw


@contextmanager
def _preview(q):
    # Queue._transaction also sweeps expired leases. A preview must not do so.
    with q._connection() as db, db:
        db.execute("BEGIN")
        yield db, q._clock()


def mount_exchange(ui, q):
    """Mount only on the owner-authenticated API router."""
    @ui.post("/projects/{pid}/exchange", status_code=201)
    def submit_exchange(pid: str, body: object = Body(...)):
        _fields(body, {"title", "prompt", "criteria", "executor", "idempotency_key", "depends_on"})
        with q._connection() as db:
            _active(db, pid)
        if body.get("executor") not in ("dot", "work"):
            raise QueueError("invalid_executor", "Choose dot or work")
        title = _text(body.get("title"), "title", 240)
        key = _text(body.get("idempotency_key"), "idempotency_key", 128)
        deps = body.get("depends_on", [])
        if not isinstance(deps, list) or len(deps) > 64:
            raise QueueError("invalid_dependencies", "Expected up to 64 dependencies")
        payload = {"kind": "external", "executor": body["executor"],
                   "prompt": _text(body.get("prompt"), "prompt", 32768),
                   "criteria": _text(body.get("criteria", ""), "criteria", 4096, empty=True)}
        _safe([title, key, payload])
        return q.submit(pid, title, payload, requires_review=True, max_attempts=1,
                        idempotency_key=key, depends_on=deps)

    @ui.post("/tasks/{tid}/exchange/issue")
    def issue_exchange(tid: str, body: object = Body(...)):
        _fields(body, {"ttl", "retry", "expected_attempt"})
        ttl = _integer(body.get("ttl", 3600), "ttl", 60, 86400)
        retry = _boolean(body.get("retry", False), "retry")
        expected = _integer(body.get("expected_attempt"), "expected_attempt", 1, 9) if retry else 0
        if not retry and "expected_attempt" in body:
            raise QueueError("invalid_retry", "Use expected_attempt only when retrying")
        with q._transaction() as (db, now):
            row = q._row(db, tid)
            _active(db, row["project_id"])
            task = q._public(db, row)
            data = task["payload"]
            if (data.get("kind") != "external" or data.get("executor") not in ("dot", "work")
                    or not row["requires_review"] or row["agent_id"] is not None):
                raise QueueError("wrong_route", "Not an exchange task", 409)
            if (task["blocked_by"] or row["available_at"] > now or row["result"] is not None
                    or row["attempts"] != expected or row["state"] != ("failed" if retry else "queued")):
                raise QueueError("exchange_not_ready", "Task is not available for this issue", 409)
            if retry and not db.execute(
                    "SELECT 1 FROM queue_attempts WHERE task_id=? AND attempt=? AND outcome='expired'",
                    (row["id"], expected)).fetchone():
                raise QueueError("invalid_retry", "Only an expired attempt can be reassigned", 409)
            if db.execute("SELECT count(*) FROM queue_tasks WHERE state='running'").fetchone()[0] >= 8:
                raise QueueError("parallel_limit", "No free slot", 409)

            worker, attempt = "exchange:" + data["executor"], expected + 1
            key = Ed25519PrivateKey.generate()
            public = key.public_key().public_bytes_raw()
            db.execute("INSERT INTO queue_attempts(task_id,attempt,worker_id,started_at) VALUES(?,?,?,?)",
                       (row["id"], attempt, worker, now))
            # Every new lease is the last allowed attempt until the owner explicitly reissues.
            q._change(db, row["id"], now, "exchange_reissued" if retry else "exchange_issued",
                      state="running", attempts=attempt, max_attempts=attempt, worker_id=worker,
                      lease_until=now + ttl, token_hash=_pin(public), error=None)
            issued = q._row(db, row["id"])
            signature = key.sign(_scope(issued))
            template = {"task_id": row["id"], "attempt": attempt, "type": "result", "text": "", "sources": []}
            assignment = {"task_id": row["id"], "attempt": attempt, "executor": data["executor"],
                          "title": row["title"], "prompt": data["prompt"], "criteria": data["criteria"],
                          "expires_at": _iso(issued["lease_until"]), "reply_template": template}
            return {"assignment": assignment, "capability": "nx1." + urlsafe_b64encode(public + signature).decode()}

    @ui.post("/tasks/{tid}/exchange/import")
    def import_exchange(tid: str, body: object = Body(...)):
        _fields(body, {"capability", "reply", "dry_run"})
        dry = _boolean(body.get("dry_run", True), "dry_run")
        with (_preview(q) if dry else q._transaction()) as (db, now):
            row = q._row(db, tid)
            _active(db, row["project_id"])
            data = json.loads(row["payload"])
            if (row["state"] != "running" or row["lease_until"] <= now or data.get("kind") != "external"
                    or not row["requires_review"] or row["attempts"] != row["max_attempts"]):
                raise QueueError("stale_lease", "No active exchange lease", 409)
            cap = body.get("capability")
            _verify(row, cap)
            kind, raw = _reply(body.get("reply"), row, data["executor"], cap)
            if kind == "checkpoint":
                previous = json.loads(row["partial"]) if row["partial"] else {}
                last = previous.get("sequence", 0) if previous.get("attempt") == row["attempts"] else 0
                if row["partial"] != raw:
                    if json.loads(raw)["sequence"] != last + 1:
                        raise QueueError("checkpoint_order", "Expected next checkpoint sequence", 409)
                    if not dry:
                        q._change(db, row["id"], now, "partial", partial=raw)
            elif not dry:
                q._change(db, row["id"], now, "completed", state="review", result=raw,
                          lease_until=None, token_hash=None)
            return {"dry_run": dry, "state": "review" if kind == "result" and not dry else "running",
                    "task_id": row["id"], "attempt": row["attempts"], "type": kind}
