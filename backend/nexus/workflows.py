"""Versioned, durable DAG runner. Only workers run models; no dynamic code or I/O nodes.

A run pins its graph. Each tick evaluates a topological pass, then checkpoints by
compare-and-swap. Queue operations are outside write transactions. Their keys
survive a process exit between submission and the run checkpoint. Scheduler
cursor advance and run creation, by contrast, share one SQLite transaction.

Start and schedule are alternative entry nodes. Neither arms an unattended
timer: schedule() does so explicitly, and any new graph version disarms it.
Missed slots coalesce to the latest slot; paused projects and overlapping
scheduled runs skip the slot. A loop repeats just one queued step, not an
arbitrary subgraph. Review queues a separate check and requires an independent
verdict. Approval gates an inert digest task before releasing the prior value.
"""
from collections import deque
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
import sqlite3
from uuid import uuid4


_SCHEMA = """
CREATE TABLE IF NOT EXISTS wf_definitions (
    id TEXT PRIMARY KEY, project_id TEXT NOT NULL, name TEXT NOT NULL,
    version INTEGER NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS wf_project ON wf_definitions(project_id, updated_at);
CREATE TABLE IF NOT EXISTS wf_versions (
    workflow_id TEXT REFERENCES wf_definitions(id), version INTEGER NOT NULL,
    graph TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY(workflow_id, version)
);
CREATE TABLE IF NOT EXISTS wf_runs (
    id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL, version INTEGER NOT NULL,
    state TEXT NOT NULL, nodes TEXT NOT NULL, reason TEXT, scheduled_at TEXT,
    revision INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    FOREIGN KEY(workflow_id,version) REFERENCES wf_versions(workflow_id,version),
    UNIQUE(workflow_id,scheduled_at)
);
CREATE INDEX IF NOT EXISTS wf_active ON wf_runs(state, updated_at);
CREATE TABLE IF NOT EXISTS wf_schedules (
    workflow_id TEXT PRIMARY KEY REFERENCES wf_definitions(id), interval_seconds INTEGER NOT NULL,
    enabled INTEGER NOT NULL, next_at TEXT, last_at TEXT, updated_at TEXT NOT NULL
);
"""
_MODEL = ("agent", "review", "retry", "loop")
_PURE_TOOLS = ("upper", "lower", "length", "sha256")
_FIELDS = {
    "start": {"value"}, "schedule": {"value"}, "end": set(), "parallel": set(),
    "merge": set(), "approval": set(), "wait": {"seconds"}, "tool": {"name"},
    "save": {"key"}, "condition": {"op", "path", "value"},
    **{kind: {"agent_id", "prompt", "priority", "max_attempts"} for kind in _MODEL},
}
_FIELDS["loop"].add("count")
_TERMINAL = {"done", "failed", "skipped", "blocked"}
_ACTIVE = ("running", "waiting")
_VALUE_LIMIT = 65536


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _plus(stamp, seconds):
    return (datetime.fromisoformat(stamp) + timedelta(seconds=seconds)).isoformat(timespec="milliseconds")


def _require(ok, reason):
    if not ok:
        raise ValueError(reason)


def _text(value, name, limit=160):
    _require(isinstance(value, str) and value.strip() and len(value) <= limit, f"Invalid {name}")
    return value.strip()


def _int(value, name, lo, hi):
    _require(type(value) is int and lo <= value <= hi, f"{name} must be an integer in {lo}..{hi}")


def _json(value, limit=None):
    try:
        raw = json.dumps(value, allow_nan=False, ensure_ascii=False, separators=(",", ":"))
        if limit:
            _require(len(raw.encode()) <= limit, f"JSON exceeds {limit} bytes")
        return raw
    except (RecursionError, TypeError, UnicodeError) as exc:
        raise ValueError("Invalid JSON value") from exc


def _data(node):
    kind, data = node["type"], node.get("data", {})
    _require(isinstance(data, dict) and not data.keys() - _FIELDS[kind],
             f"Unsupported {kind} parameters")
    if kind in ("start", "schedule"):
        _json(data.get("value"), _VALUE_LIMIT)
    elif kind in _MODEL:
        _text(data.get("agent_id"), "agent_id", 64)
        if "prompt" in data:
            _text(data["prompt"], "prompt", 16000)
        _int(data.get("priority", 50), "priority", 0, 100)
        _int(data.get("max_attempts", 3 if kind == "retry" else 1),
             "max_attempts", 2 if kind == "retry" else 1, 10)
        if kind == "loop":
            _int(data.get("count", 2), "loop count", 1, 20)
    elif kind == "condition":
        op = data.get("op", "truthy")
        _require(op in ("truthy", "equals", "contains", "gt"), "Unknown condition operator")
        _require(("value" in data) == (op != "truthy"), "Unexpected or missing condition operand")
        if "path" in data:
            path = _text(data["path"], "condition path")
            _require(all(path.split(".")), "Empty condition path segment")
        if op == "gt":
            _require(type(data["value"]) in (int, float), "gt needs a numeric operand")
    elif kind == "wait":
        _int(data.get("seconds", 1), "wait seconds", 0, 86400)
    elif kind == "tool":
        _require(data.get("name", "upper") in _PURE_TOOLS, "Unsupported tool")
    elif kind == "save":
        _text(data.get("key", node["id"]), "save key", 64)
    return data


def _compile(graph):
    """Return topologically ordered nodes + incoming (source, optional branch)."""
    _require(isinstance(graph, dict), "Expected graph object")
    nodes, edges = graph.get("nodes"), graph.get("edges")
    _require(isinstance(nodes, list) and 2 <= len(nodes) <= 64, "Expected 2..64 nodes")
    _require(isinstance(edges, list) and 1 <= len(edges) <= 192, "Expected 1..192 edges")
    _json(graph, 131072)
    index, keys, jobs = {}, set(), 0
    for node in nodes:
        _require(isinstance(node, dict), "Invalid node")
        key, kind = node.get("id"), node.get("type")
        _require(isinstance(key, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", key)
                 and key not in index and key not in ("__proto__", "constructor", "prototype"),
                 "Duplicate or invalid node id")
        _require(isinstance(kind, str) and kind in _FIELDS, "Unsupported node type")
        if "label" in node:
            _text(node["label"], "node label")
        data = _data(node)
        if kind == "save":
            dest = data.get("key", key)
            _require(dest not in keys, "Duplicate save key")
            keys.add(dest)
        if kind in _MODEL or kind == "approval":
            jobs += data.get("count", 1)
        index[key] = node
    _require(jobs <= 100, "Workflow exceeds 100 queued steps")
    incoming = {key: [] for key in index}
    outgoing = {key: {} for key in index}
    for edge in edges:
        _require(isinstance(edge, dict), "Invalid edge")
        src, dst = edge.get("source"), edge.get("target")
        _require(isinstance(src, str) and isinstance(dst, str) and src in index and dst in index
                 and src != dst and dst not in outgoing[src], "Invalid or duplicate edge")
        branch = edge.get("branch")
        if index[src]["type"] == "condition":
            _require(type(branch) is bool or branch in ("true", "false"), "Expected true/false branch")
            branch = branch is True or branch == "true"
        else:
            _require(branch is None, "Only conditions have branches")
        incoming[dst].append((src, branch))
        outgoing[src][dst] = branch

    roots = deque(k for k in index if not incoming[k])
    _require(len(roots) == 1, "Workflow needs a single connected entry")
    for key, node in index.items():
        kind = node["type"]
        _require((kind in ("start", "schedule")) == (not incoming[key]), "Invalid entry node")
        _require((kind == "end") == (not outgoing[key]), "Every path must lead to an end")
        if kind == "condition":
            _require(set(outgoing[key].values()) == {True, False}, "Condition needs both branches")
        if kind == "parallel":
            _require(len(outgoing[key]) >= 2, "Parallel needs two or more successors")
    order, degrees = [], {k: len(v) for k, v in incoming.items()}
    while roots:
        src = roots.popleft()
        order.append(index[src])
        for dst in outgoing[src]:
            degrees[dst] -= 1
            if not degrees[dst]:
                roots.append(dst)
    _require(len(order) == len(index), "Graph contains a cycle")
    return order, incoming


def _condition(data, value):
    path = data["path"].split(".") if "path" in data else []
    for key in path:
        _require(isinstance(value, dict) and key in value, "Missing condition path")
        value = value[key]
    op, rhs = data.get("op", "truthy"), data.get("value")
    if op == "truthy":
        return bool(value)
    if op == "equals":
        return type(value) is type(rhs) and value == rhs
    if op == "gt":
        _require(type(value) in (int, float), "gt input is not numeric")
        return value > rhs
    if op == "contains":
        _require(isinstance(value, list) or (isinstance(value, (str, dict)) and isinstance(rhs, str)),
                 "Incompatible contains operands")
        return rhs in value
    raise ValueError("Unknown condition operator")


def _tool(name, value):
    if name == "length":
        _require(isinstance(value, (str, list, dict)), "Expected text, list or object")
        return len(value)
    if isinstance(value, dict):
        value = value.get("text")
    _require(isinstance(value, str), "Expected text or an agent text result")
    if name == "upper":
        return value.upper()
    if name == "lower":
        return value.lower()
    if name == "sha256":
        return hashlib.sha256(value.encode()).hexdigest()
    raise ValueError("Unsupported tool")


class Workflows:
    def __init__(self, path, queue, check_agent=None, *, check_project=None, record=None):
        self.path, self.queue, self.check_agent = path, queue, check_agent
        self.check_project = check_project
        self._record = record or (lambda db, event, project, obj: None)

    def _active(self, project_id):
        if self.check_project is None:
            return True
        try:
            project = self.check_project(project_id)
            return isinstance(project, dict) and project.get("status") == "active"
        except (ValueError, KeyError):
            return False

    @contextmanager
    def _db(self, write=False):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    def init(self):
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("BEGIN IMMEDIATE;" + _SCHEMA + "COMMIT;")

    @staticmethod
    def validate(graph):
        _compile(graph)
        return graph

    def _check(self, project_id, graph):
        order, _ = _compile(graph)
        if self.check_agent:
            for node in order:
                if node["type"] in _MODEL:
                    self._agent(project_id, node["data"]["agent_id"])

    def _agent(self, project_id, agent_id):
        _require(self.check_agent is not None, "No agent authorization policy")
        agent = self.check_agent(project_id, agent_id)
        _require(isinstance(agent, dict) and agent.get("id") == agent_id
                 and agent.get("project_id") in (None, project_id)
                 and agent.get("enabled", True) is True
                 and agent.get("provider") in ("builtin", "ollama", "openai", "chatgpt_plan", "codex"),
                 "Agent unavailable or not authorized for this project")
        return agent

    @staticmethod
    def _workflow(db, workflow_id, version=None):
        if version is not None:
            _int(version, "version", 1, 2147483647)
        row = db.execute("""
            SELECT w.id,w.project_id,w.name,w.created_at,v.created_at AS updated_at,v.version,v.graph
            FROM wf_definitions w JOIN wf_versions v ON v.workflow_id=w.id
            WHERE w.id=? AND v.version=COALESCE(?, w.version)
        """, (workflow_id, version)).fetchone()
        if not row:
            raise KeyError("Workflow or version not found")
        return dict(row) | {"graph": json.loads(row["graph"])}

    def get(self, workflow_id, version=None):
        with self._db() as db:
            return self._workflow(db, workflow_id, version)

    def list(self, project_id):
        with self._db() as db:
            rows = db.execute("""
                SELECT w.*,v.graph FROM wf_definitions w JOIN wf_versions v
                ON v.workflow_id=w.id AND v.version=w.version
                WHERE project_id=? ORDER BY updated_at DESC LIMIT 200
            """, (project_id,))
            return [dict(r) | {"graph": json.loads(r["graph"])} for r in rows]

    def versions(self, workflow_id):
        with self._db() as db:
            self._workflow(db, workflow_id)
            rows = db.execute("SELECT * FROM wf_versions WHERE workflow_id=? ORDER BY version DESC LIMIT 100",
                              (workflow_id,))
            return [dict(r) | {"graph": json.loads(r["graph"])} for r in rows]

    def create(self, project_id, name, graph):
        project_id, name = _text(project_id, "project_id"), _text(name, "name")
        self._check(project_id, graph)
        uid, stamp = uuid4().hex, _now()
        with self._db(True) as db:
            db.execute("INSERT INTO wf_definitions VALUES(?,?,?,1,?,?)", (uid, project_id, name, stamp, stamp))
            db.execute("INSERT INTO wf_versions VALUES(?,1,?,?)", (uid, _json(graph), stamp))
            self._record(db, "workflow_created", project_id, uid)
            return self._workflow(db, uid)

    def version(self, workflow_id, graph):
        project_id = self.get(workflow_id)["project_id"]
        self._check(project_id, graph)
        with self._db(True) as db:
            stamp = _now()
            db.execute("UPDATE wf_definitions SET version=version+1,updated_at=? WHERE id=?", (stamp, workflow_id))
            db.execute("INSERT INTO wf_versions SELECT id,version,?,? FROM wf_definitions WHERE id=?",
                       (_json(graph), stamp, workflow_id))
            # Editing must not authorize a different graph to run unattended.
            db.execute("UPDATE wf_schedules SET enabled=0,next_at=NULL,updated_at=? WHERE workflow_id=?",
                       (stamp, workflow_id))
            self._record(db, "workflow_versioned", project_id, workflow_id)
            return self._workflow(db, workflow_id)

    def _insert_run(self, db, workflow, stamp, scheduled_at=None):
        uid = uuid4().hex
        nodes = {n["id"]: {"state": "pending"} for n in workflow["graph"]["nodes"]}
        db.execute("""INSERT INTO wf_runs
            (id,workflow_id,version,state,nodes,scheduled_at,created_at,updated_at)
            VALUES(?,?,?,'running',?,?,?,?)""",
                   (uid, workflow["id"], workflow["version"], _json(nodes), scheduled_at, stamp, stamp))
        self._record(db, "workflow_scheduled" if scheduled_at else "workflow_started", workflow["project_id"], uid)
        return uid

    def start(self, workflow_id, version=None):
        with self._db(True) as db:
            uid = self._insert_run(db, self._workflow(db, workflow_id, version), _now())
        self._advance(uid)
        return self.get_run(uid)

    def get_run(self, run_id):
        with self._db() as db:
            row = db.execute("SELECT * FROM wf_runs WHERE id=?", (run_id,)).fetchone()
            if not row:
                raise KeyError("Workflow run not found")
            run = dict(row)
            wf = self._workflow(db, run["workflow_id"], run["version"])
        run.update(project_id=wf["project_id"], name=wf["name"], graph=wf["graph"],
                   nodes=json.loads(run["nodes"]), saved={}, result=None)
        ends = {}
        for node in wf["graph"]["nodes"]:
            step = run["nodes"][node["id"]]
            if step["state"] != "done":
                continue
            if node["type"] == "save":
                run["saved"][node.get("data", {}).get("key", node["id"])] = step["output"]
            if node["type"] == "end":
                ends[node["id"]] = step["output"]
        if run["state"] == "done":
            run["result"] = next(iter(ends.values())) if len(ends) == 1 else ends
        return run

    def list_runs(self, project_id):
        with self._db() as db:
            rows = db.execute("""SELECT r.*,w.project_id,w.name FROM wf_runs r JOIN wf_definitions w
                ON w.id=r.workflow_id WHERE w.project_id=? ORDER BY r.created_at DESC,r.rowid DESC LIMIT 100""",
                              (project_id,))
            result = []
            for row in rows:
                nodes = json.loads(row["nodes"])
                for step in nodes.values():
                    step.pop("output", None)
                result.append(dict(row) | {"nodes": nodes})
            return result

    def schedule(self, workflow_id, interval_seconds, enabled=True, expected_version=None):
        _int(interval_seconds, "interval_seconds", 1, 31536000)
        _require(type(enabled) is bool, "Expected boolean enabled")
        with self._db(True) as db:
            workflow = self._workflow(db, workflow_id)
            if enabled and expected_version is not None:
                _require(workflow["version"] == expected_version, "Workflow changed; reload the latest version before arming")
            stamp = _now()
            due = _plus(stamp, interval_seconds) if enabled else None
            changed = db.execute("""
                INSERT INTO wf_schedules(workflow_id,interval_seconds,enabled,next_at,updated_at)
                VALUES(?,?,?,?,?) ON CONFLICT(workflow_id) DO UPDATE SET
                interval_seconds=excluded.interval_seconds,enabled=excluded.enabled,
                next_at=excluded.next_at,updated_at=excluded.updated_at
                WHERE interval_seconds<>excluded.interval_seconds OR enabled<>excluded.enabled
            """, (workflow_id, interval_seconds, enabled, due, stamp))
            if changed.rowcount:
                self._record(db, "workflow_timer_changed", workflow["project_id"], workflow_id)
            row = db.execute("SELECT * FROM wf_schedules WHERE workflow_id=?", (workflow_id,)).fetchone()
            return dict(row) | {"enabled": bool(row["enabled"])}

    def list_schedules(self, project_id=None):
        with self._db() as db:
            rows = db.execute("""SELECT s.*,w.name,w.project_id,w.version FROM wf_schedules s
                JOIN wf_definitions w ON w.id=s.workflow_id WHERE ? IS NULL OR w.project_id=?
                ORDER BY s.next_at""", (project_id, project_id))
            return [dict(r) | {"enabled": bool(r["enabled"])} for r in rows]

    def _fire_due(self):
        count = 0
        stamp = _now()
        with self._db() as db:
            candidates = db.execute("""SELECT s.workflow_id,w.project_id FROM wf_schedules s
                JOIN wf_definitions w ON w.id=s.workflow_id WHERE s.enabled=1 AND s.next_at<=?
                ORDER BY s.next_at LIMIT 100""", (stamp,)).fetchall()
        if not candidates:
            return count
        allowed = {p for p in {r["project_id"] for r in candidates} if self._active(p)}
        with self._db(True) as db:
            for candidate in candidates:
                # Re-read under the write lock: a peer may have already claimed this slot.
                row = db.execute("""SELECT * FROM wf_schedules
                    WHERE workflow_id=? AND enabled=1 AND next_at<=?""", (candidate["workflow_id"], stamp)).fetchone()
                if not row:
                    continue
                uid, due, interval = row["workflow_id"], row["next_at"], row["interval_seconds"]
                # Coalesce missed intervals, preserve cadence and avoid overlapping scheduled work.
                missed = datetime.fromisoformat(stamp) - datetime.fromisoformat(due)
                slot = _plus(due, (missed // timedelta(seconds=interval)) * interval)
                active = db.execute("""SELECT 1 FROM wf_runs WHERE workflow_id=? AND scheduled_at IS NOT NULL
                                    AND state IN ('running','waiting') LIMIT 1""", (uid,)).fetchone()
                last = row["last_at"]
                if candidate["project_id"] in allowed and not active and (not last or slot > last):
                    self._insert_run(db, self._workflow(db, uid), stamp, slot)
                    last = slot
                    count += 1
                db.execute("UPDATE wf_schedules SET next_at=?,last_at=?,updated_at=? WHERE workflow_id=?",
                           (_plus(slot, interval), last, stamp, uid))
        return count

    def tick(self):
        scheduled = self._fire_due()
        with self._db() as db:
            ids = [r[0] for r in db.execute("SELECT id FROM wf_runs WHERE state IN ('running','waiting')")]
        return {"scheduled": scheduled, "advanced": sum(self._advance(uid) for uid in ids)}

    def _queued(self, run, node, step, inputs, value):
        """Publish or poll a single iteration. Unchanged keys replay the queue receipt."""
        kind, key, data = node["type"], node["id"], node.get("data", {})
        iteration = step.setdefault("iteration", 1)
        if "task_id" in step:
            task = self.queue.get(step["task_id"])
        else:
            agent_id = data.get("agent_id")
            payload = {"workflow_id": run["workflow_id"], "run_id": run["id"],
                       "node_id": key, "iteration": iteration, "inputs": inputs}
            deps = [run["nodes"][k]["task_id"] for k in inputs if "task_id" in run["nodes"][k]]
            if iteration > 1:
                inputs[key] = step["output"]
                deps.append(step["task_ids"][-1])
            _json(inputs, _VALUE_LIMIT)
            title = node.get("label") or key
            if kind == "approval":
                # After owner approval only an inert checksum task can run here.
                payload.update(kind="text", operation="digest", text="")
            else:
                agent = self._agent(run["project_id"], agent_id)
                default = "Check these inputs independently and report errors." if kind == "review" else title
                if agent["provider"] == "builtin":
                    operation = agent.get("model")
                    if operation not in ("digest", "stats", "echo", "extract"):
                        operation = "digest"
                    if operation == "extract":
                        payload["query"] = _text(data.get("prompt"), "literal query", 256)
                    # Don't count/hash the {"node-id": ...} context envelope for a text input.
                    source = inputs if iteration > 1 else value
                    if isinstance(source, dict) and isinstance(source.get("text"), str):
                        source = source["text"]
                    if source is None:
                        source = "" if operation == "extract" else data.get("prompt", "")
                    text = source if isinstance(source, str) else _json(source)
                    del payload["inputs"]
                    payload.update(kind="text", operation=operation, text=text, builtin_agent_id=agent_id)
                    agent_id = None
                else:
                    payload.update(kind="agent", prompt=data.get("prompt", default))
                    if agent.get("nexus_connection"):
                        payload["nexus_connection"]=agent["nexus_connection"]
                    if kind == "retry":
                        payload["retry_on_rate_limit"] = True
            task = self.queue.submit(
                run["project_id"], f"{run['name']} / {title}", payload, agent_id=agent_id,
                depends_on=deps, priority=data.get("priority", 50),
                max_attempts=1 if payload.get("nexus_connection") else data.get("max_attempts", 3 if kind == "retry" else 1),
                requires_review=kind == "review", requires_approval=kind == "approval" or bool(payload.get("nexus_connection")),
                idempotency_key=f"wf:{run['id']}:{key}:{iteration}",
            )
            step["task_id"] = task["id"]
            step.setdefault("task_ids", []).append(task["id"])
        _require(task["project_id"] == run["project_id"], "Wrong queue project")
        state = task["state"]
        step.update(state=state, attempts=task["attempts"])
        if state in ("failed", "cancelled"):
            raise ValueError(task.get("error") or f"Task {state}")
        if state != "done":
            _require(state in ("queued", "running", "approval", "review", "paused"), "Unknown queue state")
            return
        output = value if kind == "approval" else task["result"]
        _json(output, _VALUE_LIMIT)
        step["output"] = output
        if kind == "loop" and iteration < data.get("count", 2):
            step.update(state="pending", iteration=iteration + 1)
            del step["task_id"]

    def _step(self, run, node, parents, stamp):
        states = run["nodes"]
        kind, key, data = node["type"], node["id"], node.get("data", {})
        step = states[key]
        if step["state"] in _TERMINAL or any(states[k]["state"] not in _TERMINAL for k, _ in parents):
            return
        if any(states[k]["state"] in ("failed", "blocked") for k, _ in parents):
            step.update(state="blocked", reason="Upstream step failed")
            return
        inputs = {k: states[k]["output"] for k, branch in parents
                  if states[k]["state"] == "done" and (branch is None or states[k]["branch"] == branch)}
        if parents and not inputs:
            step.update(state="skipped", reason="Inactive branch")
            return
        step.setdefault("started_at", stamp)
        value = next(iter(inputs.values())) if len(inputs) == 1 and kind != "merge" else inputs
        if kind in _MODEL or kind == "approval":
            self._queued(run, node, step, inputs, value)
            return
        if kind in ("start", "schedule"):
            value = data.get("value")
        elif kind == "condition":
            step["branch"] = _condition(data, value)
        elif kind == "wait":
            due = step.setdefault("due_at", _plus(stamp, data.get("seconds", 1)))
            if stamp < due:
                step["state"] = "waiting"
                return
        elif kind == "tool":
            value = _tool(data.get("name", "upper"), value)
        elif kind not in ("merge", "parallel", "save", "end"):
            raise ValueError("Unimplemented node")
        _json(value, _VALUE_LIMIT)
        step.update(state="done", output=value)

    def _advance(self, uid):
        run = self.get_run(uid)
        if run["state"] not in _ACTIVE or not self._active(run["project_id"]):
            return False
        nodes = run["nodes"]
        before = _json(nodes)
        stamp = _now()
        order, incoming = _compile(run["graph"])
        for node in order:
            step = nodes[node["id"]]
            try:
                self._step(run, node, incoming[node["id"]], stamp)
            except (ValueError, KeyError) as exc:
                step.update(state="failed", reason=str(exc)[:500])
            if step["state"] in _TERMINAL:
                step.setdefault("finished_at", stamp)
        raw = _json(nodes)
        if before == raw:
            return False
        states = {step["state"] for step in nodes.values()}
        reason = None
        if states <= _TERMINAL:
            errors = [f"{k}: {s['reason']}" for k, s in nodes.items() if s["state"] == "failed"]
            state = "failed" if errors else "done"
            reason = "; ".join(errors)[:1000] if errors else "Reached end"
        else:
            state = "waiting" if states & {"waiting", "approval", "review", "paused"} else "running"
        with self._db(True) as db:
            changed = db.execute("""UPDATE wf_runs SET nodes=?,state=?,reason=?,updated_at=?,revision=revision+1
                WHERE id=? AND revision=?""", (raw, state, reason, _now(), uid, run["revision"]))
            if changed.rowcount:
                self._record(db, "workflow_" + state, run["project_id"], uid)
            return bool(changed.rowcount)
