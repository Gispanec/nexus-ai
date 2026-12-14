"""SQLite task queue and lease gateway.

Only the trusted service opens this file. It resolves authenticated principals,
project membership, agent permissions and limits before calling this class.
Workers get a capability for one attempt, not direct database access. Leases
fence stale writes; external side effects still need their own idempotency keys.
"""

import hashlib
import hmac
import json
import math
import secrets
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


class QueueError(ValueError):
    def __init__(self, code, message, status_code=422):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


_SCHEMA = """
CREATE TABLE IF NOT EXISTS queue_tasks (
    id TEXT PRIMARY KEY, project_id TEXT NOT NULL, title TEXT NOT NULL,
    payload TEXT NOT NULL, parent_id TEXT REFERENCES queue_tasks(id),
    state TEXT NOT NULL CHECK (state IN
        ('queued','running','paused','approval','review','done','failed','cancelled')),
    priority INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL CHECK (attempts BETWEEN 0 AND max_attempts),
    idempotency_key TEXT, request_hash TEXT NOT NULL,
    requires_approval INTEGER NOT NULL, requires_review INTEGER NOT NULL,
    agent_id TEXT, worker_id TEXT, token_hash BLOB, lease_until REAL,
    available_at REAL NOT NULL, due_at REAL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
    partial TEXT, result TEXT, error TEXT, reviewer_id TEXT, review_note TEXT,
    UNIQUE (project_id, idempotency_key),
    CHECK ((state='running' AND token_hash IS NOT NULL AND lease_until IS NOT NULL)
        OR (state!='running' AND token_hash IS NULL AND lease_until IS NULL))
);
CREATE INDEX IF NOT EXISTS queue_ready ON queue_tasks(state, priority DESC, created_at);
CREATE INDEX IF NOT EXISTS queue_leases ON queue_tasks(state, lease_until);
CREATE INDEX IF NOT EXISTS queue_project ON queue_tasks(project_id, created_at);
CREATE TABLE IF NOT EXISTS queue_dependencies (
    task_id TEXT NOT NULL REFERENCES queue_tasks(id),
    prerequisite_id TEXT NOT NULL REFERENCES queue_tasks(id),
    PRIMARY KEY (task_id, prerequisite_id), CHECK (task_id != prerequisite_id)
);
CREATE TABLE IF NOT EXISTS queue_attempts (
    task_id TEXT NOT NULL REFERENCES queue_tasks(id), attempt INTEGER NOT NULL,
    worker_id TEXT NOT NULL, agent_id TEXT, started_at REAL NOT NULL,
    finished_at REAL, outcome TEXT, reviewer_id TEXT, approved INTEGER, review_note TEXT,
    PRIMARY KEY (task_id, attempt)
);
CREATE TABLE IF NOT EXISTS queue_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL,
    task_id TEXT NOT NULL REFERENCES queue_tasks(id), type TEXT NOT NULL,
    state TEXT NOT NULL, attempts INTEGER NOT NULL, created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS queue_event_cursor ON queue_events(project_id, id);
"""


def _text(value, name, limit=128, *, empty=False):
    if not isinstance(value, str) or len(value) > limit or (not empty and not value.strip()):
        raise QueueError("invalid_input", f"Invalid {name} (maximum {limit} characters)")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise QueueError("invalid_input", f"Invalid {name} encoding") from None
    return value.strip()


def _integer(value, name, low, high):
    if type(value) is not int or not low <= value <= high:
        raise QueueError("invalid_input", f"{name} must be an integer in [{low}, {high}]")
    return value


def _boolean(value, name):
    if type(value) is not bool:
        raise QueueError("invalid_input", f"{name} must be a boolean")
    return value


def _ttl(ttl):
    if type(ttl) not in (int, float) or not 0 < ttl <= 86400:
        raise QueueError("invalid_ttl", "Lease duration must be positive and at most 86400 seconds")
    return ttl


def _json(value):
    try:
        data = json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
        size = len(data.encode())
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise QueueError("invalid_json", "Expected a JSON value") from None
    if size > 1048576:
        raise QueueError("too_large", "JSON value exceeds 1 MiB", 413)
    return data


def _timestamp(value):
    if value is None:
        return None
    try:
        if type(value) in (int, float) and math.isfinite(value):
            return datetime.fromtimestamp(value, timezone.utc).timestamp()
        if isinstance(value, str):
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if isinstance(value, datetime) and value.tzinfo is not None:
            return value.astimezone(timezone.utc).timestamp()
    except (ValueError, OSError, OverflowError):
        pass
    raise QueueError("invalid_time", "Expected a timestamp with timezone or Unix seconds")


def _iso(seconds):
    if seconds is not None:
        return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")


def _check_secret(token, data):
    if token in data:
        raise QueueError("credential_in_data", "Do not include lease credentials in task data")


class Queue:
    def __init__(self, path, *, clock=time.time):
        self.path = str(path)
        self._clock = clock
        self._lock = threading.RLock()
        self._memory = None
        if self.path == ":memory:":
            self._memory = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)

    @contextmanager
    def _connection(self):
        # A single connection is kept only for an explicitly in-memory test DB.
        with self._lock:
            db = self._memory or sqlite3.connect(self.path, timeout=15, isolation_level=None)
            try:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys=ON")
                yield db
            finally:
                if db is not self._memory:
                    db.close()

    def init(self):
        if not self._memory:
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            Path(self.path).touch(mode=0o600, exist_ok=True)
        with self._connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA + "\nCOMMIT;")

    @contextmanager
    def _transaction(self):
        # Take the write lock BEFORE reading the clock or checking any precondition.
        with self._connection() as db, db:
            db.execute("BEGIN IMMEDIATE")
            now = self._clock()
            expired = db.execute(
                "SELECT id, attempts, max_attempts FROM queue_tasks "
                "WHERE state='running' AND lease_until<=?", (now,)
            ).fetchall()
            for row in expired:
                self._change(db, row["id"], now, "expired", state=self._retry_state(row),
                             error="Lease expired", lease_until=None, token_hash=None)
            # An expired worker may itself be the first caller after a timeout.
            # Persist the fencing even when its command is rejected.
            if expired:
                db.execute("SAVEPOINT command")
            try:
                yield db, now
            except QueueError:
                if expired:
                    db.execute("ROLLBACK TO command")
                    db.commit()
                raise

    @staticmethod
    def _retry_state(row):
        return "queued" if row["attempts"] < row["max_attempts"] else "failed"

    @staticmethod
    def _row(db, task_id):
        row = db.execute("SELECT * FROM queue_tasks WHERE id=?", (_text(task_id, "task_id"),)).fetchone()
        if row is None:
            raise QueueError("not_found", "Unknown task", 404)
        return row

    @staticmethod
    def _public(db, row):
        task = dict(row)
        del task["token_hash"], task["request_hash"]
        for key in ("payload", "partial", "result"):
            if task[key] is not None:
                task[key] = json.loads(task[key])
        for key in ("available_at", "due_at", "lease_until", "created_at", "updated_at"):
            task[key] = _iso(task[key])
        for key in ("requires_review", "requires_approval"):
            task[key] = bool(task[key])
        deps = db.execute(
            "SELECT p.id, p.state FROM queue_dependencies d JOIN queue_tasks p "
            "ON p.id=d.prerequisite_id WHERE d.task_id=? ORDER BY d.rowid", (task["id"],)
        ).fetchall()
        task["depends_on"] = [d["id"] for d in deps]
        task["blocked_by"] = [d["id"] for d in deps if d["state"] != "done"]
        return task

    @staticmethod
    def _event(db, task_id, event):
        # Deliberately no worker payload, result, exception, title, key or free text.
        db.execute(
            "INSERT INTO queue_events(project_id,task_id,type,state,attempts,created_at) "
            "SELECT project_id,id,?,state,attempts,updated_at FROM queue_tasks WHERE id=?",
            (event, task_id),
        )

    def _change(self, db, task_id, now, event, **changes):
        # Column names are constants from the transitions below, never input keys.
        if "token_hash" in changes and changes["token_hash"] is None:
            db.execute("UPDATE queue_attempts SET finished_at=?,outcome=? "
                       "WHERE task_id=? AND finished_at IS NULL", (now, event, task_id))
        changes["updated_at"] = now
        fields = ",".join(f"{key}=?" for key in changes)
        db.execute(f"UPDATE queue_tasks SET {fields} WHERE id=?", (*changes.values(), task_id))
        self._event(db, task_id, event)

    def submit(self, project_id, title, payload, *, priority=50, depends_on=(), max_attempts=3,
               idempotency_key=None, requires_approval=False, requires_review=False,
               agent_id=None, available_at=None, due_at=None, parent_id=None):
        project_id = _text(project_id, "project_id")
        title = _text(title, "title", 512)
        if not isinstance(payload, dict):
            raise QueueError("invalid_payload", "Payload must be a JSON object")
        payload = _json(payload)
        priority = _integer(priority, "priority", 0, 100)
        max_attempts = _integer(max_attempts, "max_attempts", 1, 100)
        _boolean(requires_approval, "requires_approval")
        _boolean(requires_review, "requires_review")
        if idempotency_key is not None:
            idempotency_key = _text(idempotency_key, "idempotency_key", 256)
        if agent_id is not None:
            agent_id = _text(agent_id, "agent_id")
        if parent_id is not None:
            parent_id = _text(parent_id, "parent_id")
        available_at, due_at = _timestamp(available_at), _timestamp(due_at)
        if not isinstance(depends_on, (list, tuple)) or len(depends_on) > 256:
            raise QueueError("invalid_dependencies", "Expected at most 256 dependencies")
        deps = [_text(dep, "dependency") for dep in depends_on]
        if len(set(deps)) != len(deps):
            raise QueueError("invalid_dependencies", "Duplicate dependency")

        # Defaults must not insert the current time into the idempotency hash.
        params = [title, priority, sorted(deps), max_attempts, requires_approval, requires_review,
                  agent_id, available_at, due_at, parent_id, hashlib.sha256(payload.encode()).hexdigest()]
        digest = hashlib.sha256(_json(params).encode()).hexdigest()
        with self._transaction() as (db, now):
            if idempotency_key is not None:
                old = db.execute("SELECT * FROM queue_tasks WHERE project_id=? AND idempotency_key=?",
                                 (project_id, idempotency_key)).fetchone()
                if old is not None:
                    if old["request_hash"] != digest:
                        raise QueueError("idempotency_conflict", "Key used for a different request", 409)
                    return self._public(db, old)
            # Immutable edges to existing tasks alone make cycles impossible.
            for ref in deps + ([parent_id] if parent_id else []):
                if not db.execute("SELECT 1 FROM queue_tasks WHERE id=? AND project_id=?",
                                  (ref, project_id)).fetchone():
                    raise QueueError("invalid_dependency", "References must exist in the same project")
            task_id = uuid.uuid4().hex
            db.execute(
                "INSERT INTO queue_tasks(id,project_id,title,payload,parent_id,state,priority,max_attempts,"
                "idempotency_key,request_hash,requires_approval,requires_review,agent_id,available_at,"
                "due_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (task_id, project_id, title, payload, parent_id, "approval" if requires_approval else "queued",
                 priority, max_attempts, idempotency_key, digest, requires_approval, requires_review,
                 agent_id, now if available_at is None else available_at, due_at, now, now),
            )
            db.executemany("INSERT INTO queue_dependencies(task_id, prerequisite_id) VALUES(?,?)",
                           [(task_id, dep) for dep in deps])
            self._event(db, task_id, "submitted")
            return self._public(db, self._row(db, task_id))

    def get(self, task_id):
        with self._transaction() as (db, _):
            return self._public(db, self._row(db, task_id))

    def list(self, project_id=None):
        sql, params = "SELECT * FROM queue_tasks", ()
        if project_id is not None:
            sql += " WHERE project_id=?"
            params = (_text(project_id, "project_id"),)
        with self._transaction() as (db, _):
            return [self._public(db, row) for row in db.execute(sql + " ORDER BY created_at DESC,rowid DESC", params)]

    def events(self, project_id=None, after=0, limit=100):
        _integer(after, "after", 0, 2**63 - 1)
        _integer(limit, "limit", 1, 1000)
        sql, args = "SELECT * FROM queue_events WHERE id>?", [after]
        if project_id is not None:
            sql += " AND project_id=?"
            args.append(_text(project_id, "project_id"))
        with self._transaction() as (db, _):
            rows = db.execute(sql + " ORDER BY id LIMIT ?", (*args, limit))
            return [dict(row, created_at=_iso(row["created_at"])) for row in rows]

    def claim(self, worker_id, *, ttl=60, max_active=4, agent_id=None, builtins_only=False,
              project_id=None, active_projects=None, model_daily_cap=24):
        """Apply routing before leasing, never after handing a worker a task.

        The service sets builtins_only unless the worker is explicitly authorized
        for model calls. A model job additionally requires an exact agent match.
        Unassigned, untyped payloads are usable for local queue clients only.
        """
        worker_id = _text(worker_id, "worker_id")
        if agent_id is not None:
            agent_id = _text(agent_id, "agent_id")
        if project_id is not None:
            project_id = _text(project_id, "project_id")
        _ttl(ttl)
        _integer(max_active, "max_active", 0, 10000)
        _boolean(builtins_only, "builtins_only")
        with self._transaction() as (db, now):
            active = db.execute("SELECT COUNT(*) FROM queue_tasks WHERE state='running'").fetchone()[0]
            if active >= max_active:
                return None
            sql = """
                SELECT t.id, t.attempts FROM queue_tasks t
                WHERE t.state='queued' AND t.available_at<=? AND t.attempts<t.max_attempts
                  AND json_extract(t.payload,'$.kind') IS NOT 'external'
                  AND (t.agent_id IS NULL OR t.agent_id=?)
                  AND NOT EXISTS (
                    SELECT 1 FROM queue_dependencies d JOIN queue_tasks p ON p.id=d.prerequisite_id
                    WHERE d.task_id=t.id AND p.state!='done'
                  )
            """
            params = [now, agent_id]
            if project_id is not None:
                sql += " AND t.project_id=?"
                params.append(project_id)
            if active_projects is not None:
                # A defined (even empty) allowlist is a restriction, not a fallback.
                sql += " AND t.project_id IN (SELECT value FROM json_each(?))"
                params.append(json.dumps(active_projects))
                # Recheck persisted project status in the same write transaction as the lease.
                sql += " AND EXISTS (SELECT 1 FROM nexus_projects np WHERE np.id=t.project_id AND json_extract(np.body,'$.status')='active')"
                sql += " AND (SELECT count(*) FROM queue_tasks z WHERE z.project_id=t.project_id AND z.state='running')<4"
                sql += " AND (t.agent_id IS NULL OR NOT EXISTS (SELECT 1 FROM queue_tasks z WHERE z.agent_id=t.agent_id AND z.state='running'))"
            if not builtins_only and agent_id is not None and active_projects is not None:
                _integer(model_daily_cap, "model_daily_cap", 0, 10000)
                sql += """ AND (json_extract(t.payload,'$.kind')!='agent' OR (
                    EXISTS (SELECT 1 FROM nexus_agents na WHERE na.id=t.agent_id
                      AND (na.project_id IS NULL OR na.project_id=t.project_id)
                      AND json_extract(na.body,'$.enabled')=1
                      AND json_extract(na.body,'$.provider')='ollama')
                    AND (SELECT COUNT(*) FROM queue_attempts ma JOIN queue_tasks mt ON mt.id=ma.task_id
                      WHERE mt.project_id=t.project_id AND json_extract(mt.payload,'$.kind')='agent'
                      AND ma.started_at >= CAST(strftime('%s','now','start of day') AS INTEGER)) < ?))"""
                params.append(model_daily_cap)
            if builtins_only:
                sql += " AND json_extract(t.payload,'$.kind')='text'"
            elif agent_id is not None:
                sql += """ AND (json_extract(t.payload,'$.kind')='text'
                            OR (t.agent_id IS NOT NULL AND json_extract(t.payload,'$.kind')='agent'))"""
            else:
                sql += " AND json_extract(t.payload,'$.kind') IS NOT 'agent'"
            row = db.execute(sql + " ORDER BY t.priority DESC,t.created_at,t.rowid LIMIT 1",
                             params).fetchone()
            if row is None:
                return None
            task_id, attempt = row["id"], row["attempts"] + 1
            token = secrets.token_urlsafe(32)
            db.execute("INSERT INTO queue_attempts(task_id,attempt,worker_id,agent_id,started_at) "
                       "VALUES(?,?,?,?,?)", (task_id, attempt, worker_id, agent_id, now))
            self._change(db, task_id, now, "claimed", state="running", worker_id=worker_id,
                         attempts=attempt, lease_until=now + ttl, token_hash=hashlib.sha256(token.encode()).digest(),
                         error=None, result=None)
            return dict(self._public(db, self._row(db, task_id)), token=token)

    def claim_online(self, binding, providers, concurrency, project_daily):
        """Internal owner broker only, atomically fence agent, project and account."""
        if not providers or any(p not in {"chatgpt_plan","codex"} for p in providers):
            return None
        with self._transaction() as (db, instant):
            pol=db.execute("SELECT generation,armed,blocked FROM nexus_plan_policy").fetchone()
            if not pol or pol["generation"]!=binding["generation"] or not pol["armed"] or pol["blocked"]:return None
            total=db.execute("SELECT count(*) FROM queue_tasks WHERE state='running' AND worker_id='online:broker'").fetchone()[0]
            if total>=concurrency or db.execute("SELECT count(*) FROM queue_tasks WHERE state='running'").fetchone()[0]>=8:
                return None
            start=instant-instant%86400
            row=db.execute("""SELECT q.id,q.attempts,q.agent_id FROM queue_tasks q
              JOIN nexus_agents a ON q.agent_id=a.id JOIN nexus_projects p ON q.project_id=p.id
              WHERE q.state='queued' AND q.available_at<=? AND q.attempts<q.max_attempts
               AND json_extract(q.payload,'$.kind')='agent'
               AND json_extract(q.payload,'$.nexus_connection.account_id')=?
               AND json_extract(q.payload,'$.nexus_connection.generation')=?
               AND json_extract(a.body,'$.enabled')=1
               AND json_extract(a.body,'$.provider') IN (SELECT value FROM json_each(?))
               AND (a.project_id IS NULL OR a.project_id=q.project_id)
               AND json_extract(p.body,'$.status')='active'
               AND NOT EXISTS (SELECT 1 FROM queue_tasks other WHERE state='running' AND other.agent_id=q.agent_id)
               AND (SELECT count(*) FROM queue_tasks running WHERE running.state='running'
                  AND running.project_id=q.project_id AND running.worker_id='online:broker')<2
               AND (SELECT count(*) FROM nexus_plan_requests x WHERE x.project_id=q.project_id
                    AND x.requested_at>=?)<?
               AND NOT EXISTS (SELECT 1 FROM queue_dependencies d JOIN queue_tasks prerequisite
                   ON prerequisite.id=d.prerequisite_id WHERE d.task_id=q.id AND prerequisite.state!='done')
              ORDER BY q.priority DESC,q.created_at,q.rowid LIMIT 1""",
              (instant,binding["account_id"],binding["generation"],json.dumps(providers),start,project_daily)).fetchone()
            if row is None:return None
            ident=row["id"]; attempt=row["attempts"]+1; token=secrets.token_urlsafe(32)
            db.execute("INSERT INTO queue_attempts(task_id,attempt,worker_id,agent_id,started_at) VALUES(?,?,?,?,?)",
                       (ident,attempt,"online:broker",row["agent_id"],instant))
            self._change(db,ident,instant,"claimed",state="running",worker_id="online:broker",attempts=attempt,
                         lease_until=instant+60,token_hash=hashlib.sha256(token.encode()).digest(),error=None,result=None)
            return dict(self._public(db,self._row(db,ident)),token=token)

    def complete_online(self, task_id, token, binding, result):
        result=_json(result)
        with self._transaction() as (db, instant):
            row=self._lease(db,task_id,token)
            policy=db.execute("SELECT generation,armed,blocked FROM nexus_plan_policy").fetchone()
            if (row["worker_id"]!="online:broker" or json.loads(row["payload"]).get("nexus_connection")!=binding or
                not policy or policy["generation"]!=binding["generation"] or
                (not policy["armed"] and policy["blocked"] not in {
                    "http_429","rate_limit_exceeded","insufficient_quota","subscription_sharing_usage_limit_exceeded",
                    "codex_rate_limit","codex_quota"}) or
                not db.execute("SELECT 1 FROM nexus_projects WHERE id=? AND json_extract(body,'$.status')='active'",
                               (row["project_id"],)).fetchone()):
                raise QueueError("online_fenced","Online result declined after pause or connection change",409)
            _check_secret(token,result)
            self._change(db,task_id,instant,"completed",state="review" if row["requires_review"] or not policy["armed"] else "done",
                         result=result,lease_until=None,token_hash=None)
            return self._public(db,self._row(db,task_id))

    def defer_online(self, task_id, token, reason):
        """A known no-inference admission failure; only the owner can resume."""
        with self._transaction() as (db, instant):
            row=self._lease(db,task_id,token)
            if row["worker_id"]!="online:broker" or row["attempts"]>=5:
                raise QueueError("attempt_limit","Online restart not available",409)
            self._change(db,task_id,instant,"paused",state="paused",error=reason,
                         max_attempts=max(row["max_attempts"],row["attempts"]+1),token_hash=None,lease_until=None)

    def rebind_online(self, task_id, binding):
        """Explicit owner reconnection only, never after a possibly-inferred request."""
        with self._transaction() as (db, instant):
            row=self._row(db,task_id)
            payload=json.loads(row["payload"])
            policy=db.execute("SELECT generation,armed,blocked FROM nexus_plan_policy").fetchone()
            if not policy or policy["generation"]!=binding["generation"] or not policy["armed"] or policy["blocked"]:
                raise QueueError("connection_changed","Active connection changed",409)
            if (row["state"] not in {"paused","queued","approval"} or "nexus_connection" not in payload or
                row["attempts"] and row["state"]!="paused" or
                row["attempts"] and payload["nexus_connection"]["account_id"]!=binding["account_id"]):
                raise QueueError("not_rebindable","Cannot rebind an active, completed or uncertain attempt",409)
            payload["nexus_connection"]=binding
            self._change(db,task_id,instant,"rebound",payload=_json(payload))
            return self._public(db,self._row(db,task_id))

    def _lease(self, db, task_id, token):
        row = self._row(db, task_id)
        if row["state"] != "running":
            raise QueueError("stale_lease", "No active lease for this task", 409)
        if not isinstance(token, str) or not token.isascii() or len(token) != 43 or not hmac.compare_digest(
            row["token_hash"], hashlib.sha256(token.encode()).digest()
        ):
            raise QueueError("invalid_token", "Invalid lease credential", 403)
        return row

    def heartbeat(self, task_id, token, *, ttl=60):
        _ttl(ttl)
        with self._transaction() as (db, now):
            row = self._lease(db, task_id, token)
            self._change(db, row["id"], now, "heartbeat", lease_until=now + ttl)
            return self._public(db, self._row(db, row["id"]))

    def partial(self, task_id, token, data):
        """The latest checkpoint is carried over on retry, re-claim and restart."""
        data = _json(data)
        with self._transaction() as (db, now):
            row = self._lease(db, task_id, token)
            _check_secret(token, data)
            self._change(db, row["id"], now, "partial", partial=data)
            return self._public(db, self._row(db, row["id"]))

    def complete(self, task_id, token, result):
        result = _json(result)
        with self._transaction() as (db, now):
            row = self._lease(db, task_id, token)
            _check_secret(token, result)
            state = "review" if row["requires_review"] else "done"
            self._change(db, row["id"], now, "completed", state=state, result=result,
                         lease_until=None, token_hash=None)
            return self._public(db, self._row(db, row["id"]))

    def fail(self, task_id, token, error, *, retryable=True):
        error = _text(error, "error", 4096)
        _boolean(retryable, "retryable")
        with self._transaction() as (db, now):
            row = self._lease(db, task_id, token)
            _check_secret(token, error)
            state = self._retry_state(row) if retryable else "failed"
            self._change(db, row["id"], now, "failed", state=state, error=error,
                         lease_until=None, token_hash=None)
            return self._public(db, self._row(db, row["id"]))

    def review(self, task_id, reviewer_id, approved, note=""):
        reviewer_id = _text(reviewer_id, "reviewer_id")
        _boolean(approved, "approved")
        note = _text(note, "note", 4096, empty=True)
        with self._transaction() as (db, now):
            row = self._row(db, task_id)
            task_id = row["id"]
            if row["state"] != "review":
                raise QueueError("invalid_state", "Task is not awaiting review", 409)
            attempts = db.execute("SELECT worker_id,agent_id FROM queue_attempts WHERE task_id=?", (task_id,))
            if any(reviewer_id.casefold() == v.casefold() for attempt in attempts for v in attempt if v):
                raise QueueError("self_review", "A task executor cannot review this task", 403)
            db.execute("UPDATE queue_attempts SET reviewer_id=?,approved=?,review_note=? "
                       "WHERE task_id=? AND attempt=?", (reviewer_id, approved, note, task_id, row["attempts"]))
            self._change(db, task_id, now, "review_approved" if approved else "review_rejected",
                         state="done" if approved else self._retry_state(row),
                         reviewer_id=reviewer_id, review_note=note, error=None if approved else "Review rejected")
            return self._public(db, self._row(db, task_id))

    def action(self, task_id, action, *, expected_connection=None):
        action = _text(action, "action")
        transitions = {
            "approve": ({"approval"}, "queued", "approved"),
            "pause": ({"queued", "running"}, "paused", "paused"),
            "resume": ({"paused"}, "queued", "resumed"),
            "cancel": ({"approval", "queued", "running", "review", "paused"}, "cancelled", "cancelled"),
            "retry": ({"failed"}, "queued", "retried"),
        }
        if action not in transitions:
            raise QueueError("unknown_action", "Unknown task action")
        allowed, state, event = transitions[action]
        with self._transaction() as (db, now):
            row = self._row(db, task_id)
            if row["state"] not in allowed:
                raise QueueError("invalid_state", "Action not allowed in this state", 409)
            if action in {"approve","resume","retry"}:
                binding=json.loads(row["payload"]).get("nexus_connection")
                if binding is not None and expected_connection is not None:
                    policy=db.execute("SELECT generation,armed,blocked FROM nexus_plan_policy").fetchone()
                    if (binding!=expected_connection or not policy or
                        policy["generation"]!=binding["generation"] or not policy["armed"] or policy["blocked"]):
                        raise QueueError("connection_changed","Task or connection changed; verify the account again",409)
            if action in {"pause", "retry"} and row["attempts"] >= row["max_attempts"]:
                raise QueueError("attempt_limit", "No attempts remain for a restart", 409)
            self._change(db, row["id"], now, event, state=state, token_hash=None, lease_until=None)
            if action == "cancel" and getattr(self, "cancel_children", None):self.cancel_children(db,row["id"],now)
            return self._public(db, self._row(db, row["id"]))
