"""Allowlisted, lease-bound orchestration. No network, process or file tools.

The queue lease, owner policy, exact request receipt, task change and audit
event share one SQLite write transaction. Worker input never selects a
project, provider, account, sandbox, cost policy, approval, or review policy.
"""

import hashlib
import json
import re
from uuid import uuid4

from .queue import QueueError, _check_secret, _iso, _json, _text

_SCHEMA = """
CREATE TABLE IF NOT EXISTS nexus_tool_calls (
    task_id TEXT NOT NULL, attempt INTEGER NOT NULL, call_id TEXT NOT NULL,
    tool TEXT NOT NULL, request_hash TEXT NOT NULL, result TEXT NOT NULL,
    checkpoint TEXT, child_id TEXT UNIQUE REFERENCES queue_tasks(id),
    created_at REAL NOT NULL, PRIMARY KEY(task_id,attempt,call_id),
    FOREIGN KEY(task_id,attempt) REFERENCES queue_attempts(task_id,attempt)
);
CREATE INDEX IF NOT EXISTS nexus_tool_parent ON queue_tasks(parent_id);
"""
_LIMIT = 32                    # successful distinct calls per attempt
_MAX_PENDING = 16             # open delegated proposals/jobs in one project
_MAX_DEPTH = 3
_PROVIDERS = {"ollama", "chatgpt_plan", "codex"}
_ACTIVE = {"approval", "queued", "paused", "running", "review"}
_ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.:-]{0,127}")
_SPECS = {
    "project_status": ("Count tasks by state in the current project.", {}, []),
    "task_status": ("Read the state of this task or its delegated child.", {"task_id": 64}, []),
    "checkpoint": ("Append a progress note to the current task.", {"text": 2048}, ["text"]),
    "delegate": ("Propose a child task to a direct teammate. Owner approval and review required.",
                 {"agent_id": 64, "title": 240, "prompt": 8192, "depends_on": None},
                 ["agent_id", "title", "prompt"]),
}
TOOL_NAMES = frozenset(_SPECS)


def _deny():
    raise QueueError("tool_forbidden", "Tool or target not authorized", 403)


def _schema(name):
    desc, fields, required = _SPECS[name]
    props = {}
    for key, size in fields.items():
        if key == "depends_on":
            props[key] = {"type": "array", "maxItems": 8, "uniqueItems": True,
                          "items": {"type": "string", "minLength": 1, "maxLength": 64}}
        else:
            props[key] = {"type": "string", "minLength": 1, "maxLength": size}
    return {"name": name, "description": desc, "parameters": {
        "type": "object", "properties": props, "required": list(required), "additionalProperties": False}}


def _request(body, token):
    if not isinstance(body, dict) or body.keys() - {"token", "tool", "call_id", "arguments"}:
        raise QueueError("invalid_tool_call", "Unexpected tool request fields")
    if body.get("token", token) != token:
        raise QueueError("invalid_token", "Invalid lease credential", 403)
    call_id, tool, args = body.get("call_id"), body.get("tool"), body.get("arguments")
    if not isinstance(call_id, str) or not _ID.fullmatch(call_id):
        raise QueueError("invalid_tool_call", "Invalid call ID")
    if not isinstance(tool, str) or tool not in _SPECS:
        _deny()
    _, fields, required = _SPECS[tool]
    if not isinstance(args, dict) or args.keys() - fields.keys() or not set(required) <= args.keys():
        raise QueueError("invalid_tool_call", "Unexpected or missing tool arguments")
    clean = {}
    for key, value in args.items():
        if key == "depends_on":
            if not isinstance(value, list) or len(value) > 8:
                raise QueueError("invalid_dependencies", "Expected up to eight sibling tasks")
            deps = [_text(d, "dependency", 64) for d in value]
            if len(set(deps)) != len(deps):
                raise QueueError("invalid_dependencies", "Duplicate dependency")
            clean[key] = deps
        else:
            clean[key] = _text(value, key, fields[key])
    raw = _json([tool, args])
    _check_secret(token, call_id)
    _check_secret(token, raw)
    return call_id, tool, clean, hashlib.sha256(raw.encode()).hexdigest()


def _agent(db, pid, aid):
    row = db.execute("SELECT body FROM nexus_agents WHERE id=? AND (project_id IS NULL OR project_id=?)",
                     (aid, pid)).fetchone()
    if row:
        agent = json.loads(row["body"])
        if agent.get("enabled") is True and agent.get("provider") in _PROVIDERS:
            return agent


def _grant(agent, tool):
    config = agent.get("config", {})
    tools = config.get("tools")
    if not isinstance(tools, list) or tool not in tools:
        return False
    return tool != "delegate" or config.get("can_delegate") is True


def _targets(db, task, source):
    # A downstream leader cannot replenish its ancestor's depth allowance by
    # switching teams or by setting a larger limit on its own profile.
    pid = task["project_id"]
    chain = []
    node = task
    while True:
        if (len(chain) >= _MAX_DEPTH or not node or node["agent_id"] in chain
                or node["state"] not in ("running", "done", "review")):
            return {}
        agent = source if not chain else _agent(db, pid, node["agent_id"])
        if not agent or agent["provider"] != source["provider"] or not _grant(agent, "delegate"):
            return {}
        chain.append(node["agent_id"])
        depth = agent["config"].get("max_delegation_depth", 0)
        if type(depth) is not int or not len(chain) <= depth <= _MAX_DEPTH:
            return {}
        if not node["parent_id"]:
            break
        node = db.execute("SELECT agent_id,parent_id,state FROM queue_tasks WHERE project_id=? AND id=?",
                          (pid, node["parent_id"])).fetchone()

    # Require a real (not template) team covering the complete reporting line.
    candidates = set()
    for row in db.execute("SELECT body FROM nexus_items WHERE project_id=? AND kind='teams'", (pid,)):
        team = json.loads(row["body"])
        if team.get("template"):
            continue
        members = {m["agent_id"]: m for m in team["members"]}
        if any(members.get(aid, {}).get("role") != "leader" for aid in chain):
            continue
        if any(members[a]["parent_id"] != b for a, b in zip(chain, chain[1:])):
            continue
        candidates.update(aid for aid, m in members.items() if aid not in chain
                          and m.get("parent_id") == chain[0] and m["role"] in ("leader", "worker", "specialist"))
    allowed = {}
    for aid in sorted(candidates):
        candidate = _agent(db, pid, aid)
        if candidate and candidate["provider"] == source["provider"]:
            allowed[aid] = candidate
            if len(allowed) == 64:
                break
    return allowed


def _limits(db, task, agent):
    cap = agent["config"].get("max_children", 2)
    if type(cap) is not int or not 1 <= cap <= 8:
        _deny()
    count = db.execute("SELECT COUNT(*) FROM queue_tasks WHERE parent_id=?", (task["id"],)).fetchone()[0]
    if count >= cap:
        raise QueueError("delegation_limit", "Child limit reached for this task", 409)
    pending = db.execute("""SELECT COUNT(*) FROM queue_tasks t JOIN nexus_tool_calls c ON c.child_id=t.id
        WHERE t.project_id=? AND t.state IN ('approval','queued','running','review','paused')""",
                         (task["project_id"],)).fetchone()[0]
    if pending >= _MAX_PENDING:
        raise QueueError("delegation_limit", "Project pending delegation limit reached", 409)


def _binding(task, provider):
    if provider == "ollama":
        return {}
    pin = json.loads(task["payload"]).get("nexus_connection")
    if (not isinstance(pin, dict) or set(pin) != {"account_id", "generation"}
            or not all(isinstance(v, str) and _ID.fullmatch(v) for v in pin.values())):
        _deny()
    return {"nexus_connection": pin}


def _origin(db, task):
    """Retain the pinned workflow run, never a supplied version or the latest edit."""
    # A descendant may reuse only a gateway-generated origin, not owner input.
    meta = json.loads(task["payload"])
    if db.execute("SELECT 1 FROM nexus_tool_calls WHERE child_id=?", (task["id"],)).fetchone():
        return {"nexus_origin": meta["nexus_origin"]} if "nexus_origin" in meta else {}
    if (not isinstance(meta.get("run_id"), str) or not isinstance(meta.get("workflow_id"), str)
            or not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wf_runs'").fetchone()):
        return {}
    row = db.execute("""SELECT r.id AS run_id, r.workflow_id, r.version FROM wf_runs r
        JOIN wf_definitions d ON d.id=r.workflow_id
        WHERE r.id=? AND r.workflow_id=? AND d.project_id=? AND EXISTS (
            SELECT 1 FROM json_each(r.nodes) n JOIN json_each(n.value,'$.task_ids') t WHERE t.value=?
        )""", (meta["run_id"], meta["workflow_id"], task["project_id"], task["id"])).fetchone()
    return {"nexus_origin": dict(row)} if row else {}


class ToolGateway:
    def __init__(self, queue):
        self.q = queue

    def init(self):
        with self.q._connection() as db:
            db.executescript("BEGIN IMMEDIATE;" + _SCHEMA + "COMMIT;")
        self.q.cancel_children = self.cancel_children

    @staticmethod
    def catalog():
        """Owner catalogue. A catalogue entry is not a grant."""
        return [_schema(name) for name in _SPECS]

    def _caller(self, db, tid, token):
        task = self.q._lease(db, tid, token)
        active = db.execute("""SELECT 1 FROM nexus_projects p JOIN queue_attempts a
            ON a.task_id=? AND a.attempt=? AND a.agent_id=? AND a.worker_id=? AND a.finished_at IS NULL
            WHERE p.id=? AND json_extract(p.body,'$.status')='active'""",
            (task["id"], task["attempts"], task["agent_id"], task["worker_id"], task["project_id"])).fetchone()
        if not active or json.loads(task["payload"]).get("kind") != "agent":
            return task, None
        agent = _agent(db, task["project_id"], task["agent_id"])
        if agent and agent["provider"] != "ollama":
            if task["worker_id"] != "online:broker":
                return task, None
            try:
                pin = _binding(task, agent["provider"])["nexus_connection"]
            except QueueError:
                return task, None
            # Recheck even in-flight proposals after a policy/connection change.
            if (not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='nexus_plan_policy'").fetchone()
                    or not db.execute("SELECT 1 FROM nexus_plan_policy WHERE singleton=1 AND armed=1 "
                                      "AND blocked IS NULL AND generation=?", (pin["generation"],)).fetchone()):
                return task, None
        return task, agent

    @staticmethod
    def _room(db, task):
        return db.execute("SELECT COUNT(*) FROM nexus_tool_calls WHERE task_id=? AND attempt=?",
                          (task["id"], task["attempts"])).fetchone()[0] < _LIMIT

    def allowed_schemas(self, tid, token):
        with self.q._transaction() as (db, _):
            task, agent = self._caller(db, tid, token)
            if not agent or not self._room(db, task):
                return []
            out = []
            for name in _SPECS:
                if not _grant(agent, name):
                    continue
                schema = _schema(name)
                if name == "delegate":
                    try:
                        _limits(db, task, agent)
                    except QueueError:
                        continue
                    targets = _targets(db, task, agent)
                    if not targets:
                        continue
                    schema["parameters"]["properties"]["agent_id"]["enum"] = list(targets)
                out.append(schema)
            return out

    def call(self, tid, token, body):
        with self.q._transaction() as (db, now):
            task, agent = self._caller(db, tid, token)
            call_id, tool, args, digest = _request(body, token)
            if not agent or not _grant(agent, tool):
                _deny()
            key = (task["id"], task["attempts"], call_id)
            old = db.execute("SELECT request_hash,result FROM nexus_tool_calls "
                             "WHERE task_id=? AND attempt=? AND call_id=?", key).fetchone()
            if old:
                if old["request_hash"] != digest:
                    raise QueueError("idempotency_conflict", "Call ID used for a different request", 409)
                return dict(call_id=call_id, tool=tool, result=json.loads(old["result"]), replayed=True)
            if not self._room(db, task):
                raise QueueError("tool_limit", "Tool-call limit reached for this attempt", 409)

            child = note = None
            changes = {}
            if tool == "project_status":
                rows = db.execute("SELECT state,COUNT(*) FROM queue_tasks WHERE project_id=? GROUP BY state",
                                  (task["project_id"],))
                result = {"status": "active", "task_states": dict(rows)}
            elif tool == "task_status":
                target = args.get("task_id", task["id"])
                row = db.execute("""SELECT id,state,attempts FROM queue_tasks WHERE project_id=? AND id=?
                    AND (id=? OR id IN (SELECT child_id FROM nexus_tool_calls WHERE task_id=?))""",
                    (task["project_id"], target, task["id"], task["id"])).fetchone()
                if not row:
                    _deny()
                result = dict(row)
            elif tool == "checkpoint":
                note = args["text"]
                changes["partial"] = _json({"text": note})
                result = {"saved": True}
            elif tool == "delegate":
                result = self._delegate(db, now, task, agent, args, digest)
                child = result["id"]
            else:
                _deny()
            db.execute("""INSERT INTO nexus_tool_calls(task_id,attempt,call_id,tool,request_hash,result,
                checkpoint,child_id,created_at) VALUES(?,?,?,?,?,?,?,?,?)""",
                (*key, tool, digest, _json(result), note, child, now))
            self.q._change(db, task["id"], now, "tool_" + tool, **changes)
            return dict(call_id=call_id, tool=tool, result=result, replayed=False)

    def _delegate(self, db, now, task, agent, args, digest):
        _limits(db, task, agent)
        destination = _targets(db, task, agent).get(args["agent_id"])
        if not destination:
            _deny()
        payload = {"kind": "agent", "prompt": args["prompt"],
                   **_binding(task, agent["provider"]), **_origin(db, task)}
        budget = destination["config"].get("max_input_bytes", 65536)
        size = len((destination["instructions"] + args["prompt"]).encode())
        if type(budget) is not int or size > min(budget, 65536):
            raise QueueError("input_limit", "Delegated prompt exceeds destination budget")
        deps = args.get("depends_on", [])
        for dep in deps:
            if not db.execute("SELECT 1 FROM nexus_tool_calls WHERE task_id=? AND child_id=?",
                              (task["id"], dep)).fetchone():
                _deny()

        # Do not call Queue.submit: opening a second transaction would break
        # lease fencing and could create a child without an associated receipt.
        child = uuid4().hex
        db.execute("""INSERT INTO queue_tasks(id,project_id,title,payload,parent_id,state,priority,max_attempts,
            request_hash,requires_approval,requires_review,agent_id,available_at,due_at,created_at,updated_at)
            VALUES(?,?,?,?,?,'approval',?,1,?,1,1,?,?,?,?,?)""",
            (child, task["project_id"], args["title"], _json(payload), task["id"], task["priority"],
             digest, args["agent_id"], now, task["due_at"], now, now))
        db.executemany("INSERT INTO queue_dependencies(task_id,prerequisite_id) VALUES(?,?)",
                       [(child, dep) for dep in deps])
        self.q._event(db, child, "submitted")
        return {"id": child, "state": "approval"}

    def cancel_children(self, db, task_id, now):
        """Queue.action hook; never cascade through owner-created parent links."""
        descendants = db.execute("""WITH RECURSIVE children(id) AS (
            SELECT child_id FROM nexus_tool_calls WHERE task_id=? AND child_id IS NOT NULL
            UNION SELECT c.child_id FROM nexus_tool_calls c JOIN children d ON c.task_id=d.id
            WHERE c.child_id IS NOT NULL)
            SELECT id,state FROM queue_tasks WHERE id IN (SELECT id FROM children)""",
            (task_id,)).fetchall()
        for child in descendants:
            if child["state"] in _ACTIVE:
                self.q._change(db, child["id"], now, "parent_cancelled",
                               state="cancelled", token_hash=None, lease_until=None)

    def history(self, tid):
        """Owner-only receipts, with progress notes but not raw tool prompts."""
        with self.q._connection() as db:
            task = self.q._row(db, tid)
            rows = db.execute("""SELECT attempt,call_id,tool,result,checkpoint,created_at
                FROM nexus_tool_calls WHERE task_id=? ORDER BY rowid""", (task["id"],))
            return [dict(r, result=json.loads(r["result"]), created_at=_iso(r["created_at"])) for r in rows]
