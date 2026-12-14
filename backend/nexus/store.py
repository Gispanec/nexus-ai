"""Owner data, migrations, and verified snapshots. No credentials are persisted."""
from contextlib import contextmanager, closing
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4
import hashlib
import json
import os
import sqlite3

class StoreError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status

def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")

def encode(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, allow_nan=False)

def text(value, name, maxlen=200, required=False):
    if not isinstance(value, str) or len(value)>maxlen or (required and not value.strip()):
        raise StoreError(f"Invalid {name}")
    return value.strip()

SCHEMA = """
CREATE TABLE IF NOT EXISTS nexus_migrations(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS nexus_projects(id TEXT PRIMARY KEY, name TEXT NOT NULL, body TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS nexus_agents(id TEXT PRIMARY KEY, project_id TEXT REFERENCES nexus_projects(id),
    name TEXT NOT NULL, body TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS nexus_items(id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES nexus_projects(id),
    kind TEXT NOT NULL CHECK(kind IN ('teams','knowledge','messages')), title TEXT NOT NULL,
    body TEXT NOT NULL, version INTEGER NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS nexus_items_project ON nexus_items(project_id,kind,updated_at);
CREATE TABLE IF NOT EXISTS nexus_item_versions(item_id TEXT NOT NULL REFERENCES nexus_items(id), version INTEGER NOT NULL,
    body TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY(item_id,version));
CREATE TABLE IF NOT EXISTS nexus_audit(id INTEGER PRIMARY KEY, project_id TEXT, type TEXT NOT NULL, object_id TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS nexus_backups(id TEXT PRIMARY KEY, name TEXT NOT NULL, size INTEGER NOT NULL, sha256 TEXT NOT NULL, created_at TEXT NOT NULL);
"""

class Store:
    def __init__(self, path, backup_dir=None):
        self.path = Path(path).resolve()
        self.backup_dir = Path(backup_dir or self.path.parent/"backups").resolve()

    @contextmanager
    def connection(self, write=False):
        with closing(sqlite3.connect(self.path,timeout=10,isolation_level=None)) as db:
            db.row_factory=sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            if write: db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                if write: db.commit()
            except BaseException:
                if write: db.rollback()
                raise

    def init(self):
        self.path.parent.mkdir(parents=True,exist_ok=True)
        self.path.touch(mode=0o600,exist_ok=True)
        with self.connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("BEGIN IMMEDIATE;" + SCHEMA + "COMMIT;")
            db.execute("INSERT OR IGNORE INTO nexus_migrations VALUES(1,?)",(now(),))

    def record(self,db,event,project=None,obj=None):
        db.execute("INSERT INTO nexus_audit(project_id,type,object_id,created_at) VALUES(?,?,?,?)",(project,event,obj,now()))

    def event(self,event,project=None,obj=None):
        with self.connection(True) as db: self.record(db,event,project,obj)

    def audit(self,project=None,after=0,limit=100):
        with self.connection() as db:
            return [dict(r) for r in db.execute("SELECT * FROM nexus_audit WHERE (? IS NULL OR project_id=?) AND id>? ORDER BY id LIMIT ?",(project,project,after,limit))]

    @staticmethod
    def unpack(row):
        data=json.loads(row["body"])
        data.update({k:row[k] for k in row.keys() if k!="body"})
        return data

    def projects(self):
        with self.connection() as db:
            return [self.unpack(r) for r in db.execute("SELECT * FROM nexus_projects ORDER BY updated_at DESC LIMIT 1000")]

    def project(self,id):
        with self.connection() as db:
            row=db.execute("SELECT * FROM nexus_projects WHERE id=?",(id,)).fetchone()
            if row is None: raise StoreError("Project not found",404)
            return self.unpack(row)

    def save_project(self,body,id=None):
        old=self.project(id) if id else {}
        doc={k:body.get(k,old.get(k,d)) for k,d in dict(name="",description="",goal="",requirements="",stage="",priority="normal",due_at="",budget=None,autonomy="manual",limits="",status="active").items()}
        doc["name"]=text(doc["name"],"name",160,True)
        for k in ("description","goal","requirements","limits"):doc[k]=text(doc[k],k,16000)
        for k in ("stage","priority","due_at","autonomy"):doc[k]=text(doc[k],k,160)
        if doc["status"] not in ("active","paused","archived"):raise StoreError("Invalid project status")
        if doc["budget"] is not None and (type(doc["budget"]) not in (int,float) or not 0<=doc["budget"]<=1e12):raise StoreError("Invalid budget")
        new=id or uuid4().hex
        with self.connection(True) as db:
            if id: db.execute("UPDATE nexus_projects SET name=?,body=?,updated_at=? WHERE id=?",(doc["name"],encode(doc),now(),new))
            else: db.execute("INSERT INTO nexus_projects VALUES(?,?,?,?)",(new,doc["name"],encode(doc),now()))
            self.record(db,"project_updated" if id else "project_created",new,new)
        return self.project(new)

    def agents(self,project=None):
        with self.connection() as db:
            return [self.unpack(r) for r in db.execute("SELECT * FROM nexus_agents WHERE (? IS NULL OR project_id IS NULL OR project_id=?) ORDER BY updated_at DESC LIMIT 1000",(project,project))]

    def agent(self,id):
        with self.connection() as db:
            row=db.execute("SELECT * FROM nexus_agents WHERE id=?",(id,)).fetchone()
            if row is None:raise StoreError("Agent not found",404)
            return self.unpack(row)

    def save_agent(self,body,id=None):
        old=self.agent(id) if id else {}
        doc={k:body.get(k,old.get(k,d)) for k,d in dict(name="",role="worker",description="",provider="none",model="",reasoning="",instructions="",enabled=True,project_id=None,config={}).items()}
        for k in ("name","role","provider","model","reasoning"):doc[k]=text(doc[k],k,160,k=="name")
        for k in ("description","instructions"):doc[k]=text(doc[k],k,24000)
        if doc["provider"] not in {"none","builtin","openai","ollama","chatgpt_plan","codex"}:raise StoreError("Unsupported model provider")
        if type(doc["enabled"]) is not bool or not isinstance(doc["config"],dict):raise StoreError("Invalid agent configuration")
        if doc["project_id"] is not None:self.project(text(doc["project_id"],"project_id",64,True))
        if id and any(doc[k]!=old.get(k) for k in ("project_id","provider","model")):
            raise StoreError("Agent project, provider, and model cannot be changed; create a new agent and explicitly reassign",409)
        # Operator credentials, endpoints and arbitrary tools are never part of the agent's stored config.
        allowed={"max_output_tokens","max_input_bytes","concurrency","max_attempts","max_delegation_depth","can_delegate","fallback_agent_id","criteria","failure_strategy","budget","tools","max_children"}
        if set(doc["config"])-allowed:raise StoreError("Unknown agent options; secrets and endpoint URLs must be configured on worker")
        for k,v in doc["config"].items():
            if k in {"criteria","failure_strategy","fallback_agent_id"}:text(v,k,500)
            elif k=="can_delegate":
                if type(v) is not bool:raise StoreError("Invalid delegation setting")
            elif k=="max_delegation_depth":
                if type(v) is not int or not 0<=v<=3:raise StoreError("Delegation depth must be 0–3")
            elif k=="max_children":
                if type(v) is not int or not 1<=v<=8:raise StoreError("Invalid max_children")
            elif k=="tools":
                allowed_tools={"project_status","task_status","checkpoint","delegate"}
                if not isinstance(v,list) or len(v)>4 or any(not isinstance(t,str) or t not in allowed_tools for t in v):
                    raise StoreError("Unsupported agent tool")
            elif type(v) not in (int,float) or not 0<=v<=1e8:raise StoreError(f"Invalid {k}")
        new=id or uuid4().hex
        with self.connection(True) as db:
            if id:db.execute("UPDATE nexus_agents SET name=?,body=?,updated_at=? WHERE id=?",(doc["name"],encode(doc),now(),new))
            else:db.execute("INSERT INTO nexus_agents VALUES(?,?,?,?,?)",(new,doc["project_id"],doc["name"],encode(doc),now()))
            self.record(db,"agent_updated" if id else "agent_created",doc["project_id"],new)
        return self.agent(new)

    def items(self,project,kind,limit=1000):
        self.project(project)
        query="SELECT * FROM nexus_items WHERE project_id=? AND kind=? ORDER BY updated_at DESC, id"
        with self.connection() as db:
            if limit is None:
                return [self.unpack(r) for r in db.execute(query,(project,kind))]
            return [self.unpack(r) for r in db.execute(query+" LIMIT ?",(project,kind,limit))]

    def item(self,project,kind,id):
        with self.connection() as db:
            r=db.execute("SELECT * FROM nexus_items WHERE id=? AND project_id=? AND kind=?",(id,project,kind)).fetchone()
            if r is None:raise StoreError("Record not found",404)
            return self.unpack(r)

    def save_item(self,project,kind,body,id=None):
        self.project(project)
        old=self.item(project,kind,id) if id else {}
        result={}; title=""
        if kind=="teams":
            title=text(body.get("name",old.get("name","")),"name",160,True)
            members=body.get("members",old.get("members",[]))
            if not isinstance(members,list) or len(members)>100:raise StoreError("Invalid team")
            table={}
            for m in members:
                if not isinstance(m,dict):raise StoreError("Invalid member")
                aid=text(m.get("agent_id",""),"agent_id",64,True)
                role=text(m.get("role","worker"),"team role",32,True)
                if role not in {"leader","worker","auditor","backup","specialist"} or aid in table:raise StoreError("Invalid or duplicate member")
                ag=self.agent(aid)
                if ag["project_id"] not in (None,project):raise StoreError("Agent belongs to another project")
                table[aid]={"agent_id":aid,"role":role,"parent_id":m.get("parent_id") or None}
            for m in table.values():
                cursor=m["parent_id"];seen={m["agent_id"]}
                while cursor:
                    if not isinstance(cursor,str) or cursor in seen or cursor not in table:raise StoreError("Invalid team hierarchy")
                    seen.add(cursor); cursor=table[cursor]["parent_id"]
            result={"name":title,"description":text(body.get("description",old.get("description","")),"description",12000),"members":list(table.values()),"template":body.get("template",old.get("template",False)) is True}
        elif kind=="knowledge":
            title=text(body.get("title",old.get("title","")),"title",240,True)
            url=text(body.get("url",old.get("url","")),"url",2000)
            if url and not url.startswith(("https://","http://")):raise StoreError("Only HTTP(S) source links allowed")
            tags=body.get("tags",old.get("tags",[]))
            links=body.get("links",old.get("links",[]))
            if not isinstance(tags,list) or len(tags)>30 or not isinstance(links,list) or len(links)>100:raise StoreError("Invalid tags or links")
            for ref in links:self.item(project,kind,text(ref,"linked record",64,True))
            confidence=text(body.get("confidence",old.get("confidence","unverified")),"confidence",40)
            result={"title":title,"body":text(body.get("body",old.get("body","")),"body",96000),"url":url,"tags":[text(v,"tag",60,True) for v in tags],"confidence":confidence,"links":links}
        elif kind=="messages":
            if id:raise StoreError("Message immutable")
            value=text(body.get("text",""),"message",18000,True)
            aid=body.get("agent_id") or None
            if aid:
                ag=self.agent(text(aid,"agent_id",64,True))
                if ag["project_id"] not in (None,project):raise StoreError("Agent belongs to another project")
            dialog=text(body.get("dialog","general"),"dialog",48,True)
            attachment=body.get("attachment")
            if attachment is not None:
                if not isinstance(attachment,dict) or set(attachment)!={"name","text"}:
                    raise StoreError("Invalid attachment")
                name=text(attachment["name"],"attachment name",128,True)
                content=text(attachment["text"],"attachment text",12000,True)
                if "/" in name or "\\" in name or Path(name).suffix.lower() not in {".txt",".md",".csv",".json"}:
                    raise StoreError("Only TXT, Markdown, CSV and JSON documents supported")
                if "\x00" in content or len(content.encode())>12_288:raise StoreError("Attachment is not supported text or exceeds 12 KiB",413)
                attachment={"name":name,"text":content}
            title=value[:80]; result={"text":value,"agent_id":aid,"sender":"owner","dialog":dialog}
            if attachment:result["attachment"]=attachment
        else:raise StoreError("Invalid item kind")
        new=id or uuid4().hex; stamp=now()
        with self.connection(True) as db:
            version=(db.execute("SELECT version FROM nexus_items WHERE id=?",(id,)).fetchone()[0]+1) if id else 1
            if id:db.execute("UPDATE nexus_items SET title=?,body=?,version=?,updated_at=? WHERE id=?",(title,encode(result),version,stamp,new))
            else:db.execute("INSERT INTO nexus_items VALUES(?,?,?,?,?,?,?)",(new,project,kind,title,encode(result),version,stamp))
            db.execute("INSERT INTO nexus_item_versions VALUES(?,?,?,?)",(new,version,encode(result),stamp))
            self.record(db,kind+("_updated" if id else "_created"),project,new)
        return self.item(project,kind,new)

    def versions(self,project,kind,id):
        self.item(project,kind,id)
        with self.connection() as db:
            return [{"version":r[0],"data":json.loads(r[1]),"created_at":r[2]}
                for r in db.execute("SELECT version,body,created_at FROM nexus_item_versions WHERE item_id=? ORDER BY version DESC LIMIT 100",(id,))]

    def search(self,query):
        q=text(query,"query",160,True).casefold()
        out=[]
        for p in self.projects():
            if q in " ".join(p.get(k,"") for k in ("name","description","goal")).casefold():
                out.append({"kind":"project","id":p["id"],"project_id":p["id"],"title":p["name"],"summary":p["description"][:180]})
        for row in self.agents():
            if q in (row["name"]+" "+row["description"]).casefold():
                out.append({"kind":"agent","id":row["id"],"project_id":row["project_id"],"title":row["name"],"summary":row["description"][:180]})
        with self.connection() as db:
            for row in db.execute("SELECT * FROM nexus_items WHERE kind IN ('knowledge','teams') ORDER BY updated_at DESC LIMIT 2000"):
                item=self.unpack(row)
                if q in (item["title"]+" "+encode(json.loads(row["body"]))).casefold():
                    out.append({"kind":item["kind"],"id":item["id"],"project_id":item["project_id"],"title":item["title"],"summary":item.get("body",item.get("description",""))[:180]})
        return out[:100]

    def backups(self):
        with self.connection() as db:return [dict(r) for r in db.execute("SELECT * FROM nexus_backups ORDER BY created_at DESC LIMIT 100")]

    def backup(self):
        self.backup_dir.mkdir(mode=0o700,parents=True,exist_ok=True)
        backup_id=uuid4().hex
        tmp=self.backup_dir/("."+backup_id+".tmp")
        name="nexus-"+now().replace(":","").replace("+","Z")+"-"+backup_id[:8]+".sqlite"
        final=self.backup_dir/name
        fd=os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600);os.close(fd)
        try:
            with self.connection() as src, closing(sqlite3.connect(tmp)) as dst:
                src.backup(dst)
                if dst.execute("PRAGMA integrity_check").fetchall()!=[("ok",)] or dst.execute("PRAGMA foreign_key_check").fetchone():
                    raise StoreError("Snapshot integrity check failed",500)
                dst.execute("PRAGMA journal_mode=DELETE")
            with open(tmp,"rb") as f:digest=hashlib.file_digest(f,"sha256").hexdigest()
            size=tmp.stat().st_size
            os.replace(tmp,final)
            with self.connection(True) as db:
                db.execute("INSERT INTO nexus_backups VALUES(?,?,?,?,?)",(backup_id,name,size,digest,now()))
                self.record(db,"snapshot_verified",None,backup_id)
            return self.backups()[0]
        finally:
            tmp.unlink(missing_ok=True)
