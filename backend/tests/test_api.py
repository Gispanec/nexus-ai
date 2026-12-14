import os
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient
from nexus.api import create_app

OWNER="t"+"owner-test-"*5
WORKER="t"+"worker-test-"*5

def auth(value):
    return {"Authorization":"Bearer "+value}

class APITest(TestCase):
    def setUp(self):
        d=self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ,{"NEXUS_OWNER_TOKEN":OWNER,"NEXUS_WORKER_TOKEN":WORKER,
            "NEXUS_BACKUP_DIR":d+"/backups"}))
        self.app=create_app(Path(d)/"test.sqlite",scheduler=False)
        self.c=self.enterContext(TestClient(self.app))
        self.o=auth(OWNER);self.w=auth(WORKER);self.db=Path(d)/"test.sqlite"

    def create_project(self,name):
        response=self.c.post("/api/projects",headers=self.o,json={"name":name})
        self.assertEqual(response.status_code,201,response.text)
        return response.json()["id"]

    def test_denied_cross_token_archive_and_active_review(self):
        self.assertEqual(self.c.get("/api/projects").status_code,401)
        self.assertEqual(self.c.get("/api/projects",headers=self.w).status_code,401)
        self.assertEqual(self.c.post("/api/worker/claim",headers=self.o,json={"worker_id":"w"}).status_code,401)
        p=self.create_project("Лаборатория")
        t=self.c.post(f"/api/projects/{p}/tasks",headers=self.o,
            json={"title":"Digest","payload":{"kind":"text","operation":"digest","text":"Nexus"},"requires_review":True}).json()
        self.c.patch(f"/api/projects/{p}",headers=self.o,json={"status":"paused"}).raise_for_status()
        self.assertIsNone(self.c.post("/api/worker/claim",headers=self.w,json={"worker_id":"w"}).json())
        self.c.patch(f"/api/projects/{p}",headers=self.o,json={"status":"active"}).raise_for_status()
        claim=self.c.post("/api/worker/claim",headers=self.w,json={"worker_id":"w"}).json()
        self.assertEqual(t["id"],claim["id"])
        endpoint=f"/api/worker/tasks/{t['id']}/complete"
        invalid=self.c.post(endpoint,headers=self.w,json={"token":"wrong","result":{"text":"Not allowed"}})
        self.assertGreaterEqual(invalid.status_code,400)
        v=self.c.post(endpoint,headers=self.w,json={"token":claim["token"],"result":{"provider":"builtin","text":"digest output"}})
        self.assertEqual(v.json()["state"],"review",v.text)
        self.c.post(f"/api/tasks/{t['id']}/review",headers=self.o,json={"approved":True,"note":"Checked"}).raise_for_status()
        self.assertEqual(self.c.get(f"/api/tasks/{t['id']}",headers=self.o).json()["state"],"done")

    def test_project_scoped_agents_knowledge_and_backup(self):
        a=self.create_project("Alpha");b=self.create_project("Beta")
        ag=self.c.post("/api/agents",headers=self.o,json={"name":"Local","project_id":a,"provider":"ollama","model":"test"})
        aid=ag.json()["id"]
        response=self.c.post(f"/api/projects/{b}/tasks",headers=self.o,json={"title":"Invalid scope","agent_id":aid,
            "payload":{"kind":"agent","prompt":"test"}})
        self.assertEqual(response.status_code,409)
        response=self.c.post(f"/api/projects/{a}/tasks",headers=self.o,json={"title":"Model","agent_id":aid,
            "payload":{"kind":"agent","prompt":"Summarize local document"}})
        self.assertEqual(response.status_code,201,response.text)
        self.assertEqual(response.json()["max_attempts"],1)
        self.assertIsNone(self.c.post("/api/worker/claim",headers=self.w,json={"worker_id":"w"}).json())
        k=self.c.post(f"/api/projects/{a}/knowledge",headers=self.o,json={"title":"Справка","body":"Первая редакция","tags":["архив"]}).json()
        r=self.c.patch(f"/api/projects/{a}/knowledge/{k['id']}",headers=self.o,json={"body":"Вторая редакция"}).json()
        self.assertEqual(r["version"],2)
        levels=self.c.get(f"/api/projects/{a}/knowledge/{k['id']}/versions",headers=self.o).json()
        self.assertEqual(levels[1]["data"]["body"],"Первая редакция")
        snapshot=self.c.post("/api/backups",headers=self.o).json()
        self.assertEqual(len(snapshot["sha256"]),64)
        other=self.db.parent/"backups"/snapshot["name"]
        with sqlite3.connect(other) as restored:
            self.assertEqual(restored.execute("PRAGMA integrity_check").fetchone()[0],"ok")
            self.assertFalse(restored.execute("PRAGMA foreign_key_check").fetchall())

    def test_timer_requires_current_version_and_agent_destination_is_fixed(self):
        p=self.create_project("Versioned")
        a=self.c.post("/api/agents",headers=self.o,json={"name":"Local","project_id":p,"provider":"ollama","model":"configured"}).json()
        self.assertEqual(self.c.patch(f"/api/agents/{a['id']}",headers=self.o,json={"provider":"openai"}).status_code,409)
        g={"nodes":[{"id":"start","type":"start"},{"id":"end","type":"end"}],"edges":[{"source":"start","target":"end"}]}
        w=self.c.post(f"/api/projects/{p}/workflows",headers=self.o,json={"name":"Check","graph":g})
        self.assertEqual(w.status_code,201,w.text)
        wid=w.json()["id"]
        self.c.post(f"/api/workflows/{wid}/versions",headers=self.o,json={"graph":g}).raise_for_status()
        stale=self.c.post(f"/api/workflows/{wid}/schedules",headers=self.o,json={"interval_seconds":60,"version":1,"enabled":True})
        self.assertGreaterEqual(stale.status_code,400)
        good=self.c.post(f"/api/workflows/{wid}/schedules",headers=self.o,json={"interval_seconds":60,"version":2,"enabled":True})
        self.assertTrue(good.json()["enabled"],good.text)
