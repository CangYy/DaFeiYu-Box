"""Phase 6 tests: 361+ schema registry, plugin overrides roundtrip, V3 live APIs, and Google Drive one-click backup."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from engine.control_hub.app import create_app


REPO_ROOT = Path(__file__).resolve().parents[1]


class TestPhase6StudioFusion(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        # Symlink/copy templates, manifests, and plugin schemas into temp box
        (self.root / "engine" / "templates").mkdir(parents=True, exist_ok=True)
        (self.root / "engine" / "manifests").mkdir(parents=True, exist_ok=True)
        for f in (REPO_ROOT / "engine" / "templates").glob("*"):
            (self.root / "engine" / "templates" / f.name).write_bytes(f.read_bytes())
        for f in (REPO_ROOT / "engine" / "manifests").glob("*"):
            (self.root / "engine" / "manifests" / f.name).write_bytes(f.read_bytes())
        for sp in (REPO_ROOT / "engine" / "plugins").rglob("_conf_schema.json"):
            rel = sp.relative_to(REPO_ROOT)
            dst = self.root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(sp.read_bytes())

        self.app = create_app(root_override=self.root)
        self.client = TestClient(self.app)
        self.token = (self.root / "userdata" / "secrets" / "debug-token.txt").read_text(encoding="utf-8").strip()
        self.hdr = {"Authorization": f"Bearer {self.token}"}

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_361_knob_schema_registry_and_plugin_override_roundtrip(self) -> None:
        r = self.client.get("/api/v1/plugins/schemas", headers=self.hdr)
        self.assertEqual(r.status_code, 200)
        cat = r.json()
        self.assertEqual(cat["total_plugins"], 12)
        self.assertGreaterEqual(cat["total_knobs"], 380)

        # Mutate deep nested fish_heart knob & verify compiled JSON receives it
        r_save = self.client.post(
            "/api/v1/plugins/fish_heart/config",
            headers=self.hdr,
            json={"values": {"proactive": {"cooldown_hours": 4.25}}, "reason": "test-fh-override"},
        )
        self.assertEqual(r_save.status_code, 200)
        compiled = json.loads(
            (self.root / "runtime" / "astrbot" / "data" / "config" / "astrbot_plugin_fish_heart_config.json").read_text(encoding="utf-8-sig")
        )
        self.assertAlmostEqual(compiled["proactive"]["cooldown_hours"], 4.25, places=2)

        # Verify sensitive fields are never echoed back
        r_web = self.client.post(
            "/api/v1/plugins/dafeiyu_web/config",
            headers=self.hdr,
            json={"values": {"keenable_api_key": "sk-shouldneverbeechoed123456", "max_links": 5}},
        )
        self.assertEqual(r_web.status_code, 200)
        r_cat2 = self.client.get("/api/v1/plugins/schemas", headers=self.hdr).json()
        self.assertNotIn("sk-shouldneverbeechoed123456", json.dumps(r_cat2))

    def test_heart_growth_memory_crud_and_playbooks(self) -> None:
        # Seed fish_heart & livingmemory.db
        fh_dir = self.root / "userdata" / "db" / "fish_heart"
        fh_dir.mkdir(parents=True, exist_ok=True)
        (fh_dir / "state.json").write_text(json.dumps({"mode": "angry", "blame_pressure": 40.0, "drives": {"stress": 80.0, "joy": 30.0}}), encoding="utf-8")
        (fh_dir / "growth_state.json").write_text(json.dumps({"settled": {"our_bond": ["第一条默契", "第二条默契"]}}), encoding="utf-8")

        lm = sqlite3.connect(str(self.root / "userdata" / "db" / "livingmemory.db"))
        lm.execute("CREATE TABLE documents (id INTEGER PRIMARY KEY, doc_id TEXT, text TEXT, metadata TEXT, created_at TEXT, updated_at TEXT)")
        lm.execute(
            "INSERT INTO documents(doc_id, text, metadata, created_at, updated_at) VALUES('d1', '周六一起去吃了拉面', ?, '2026-12-20', '2026-12-20')",
            (json.dumps({"importance": 0.7, "topics": ["拉面"]}, ensure_ascii=False),),
        )
        lm.commit()
        lm.close()

        # Heart calm action
        rh = self.client.post("/api/v1/heart/action", headers=self.hdr, json={"action": "calm"})
        self.assertEqual(rh.status_code, 200)
        self.assertEqual(rh.json()["heart"]["mode"], "daily")
        self.assertLessEqual(rh.json()["heart"]["drives"]["stress"], 25.0)

        # Growth delete + rollback
        rg_del = self.client.post("/api/v1/growth/action", headers=self.hdr, json={"action": "delete_item", "payload": {"bucket": "our_bond", "index": 0}})
        self.assertEqual(rg_del.status_code, 200)
        self.assertEqual(len(rg_del.json()["growth"]["settled"]["our_bond"]), 1)
        rg_rb = self.client.post("/api/v1/growth/action", headers=self.hdr, json={"action": "rollback", "payload": {"index": 0}})
        self.assertEqual(rg_rb.status_code, 200)
        self.assertEqual(len(rg_rb.json()["growth"]["settled"]["our_bond"]), 2)

        # Memory list, edit, delete
        rm = self.client.get("/api/v1/memory/items?q=拉面", headers=self.hdr)
        self.assertEqual(rm.status_code, 200)
        self.assertEqual(rm.json()["total"], 1)
        rm_ed = self.client.put("/api/v1/memory/items/d1", headers=self.hdr, json={"text": "周六一起吃了豚骨拉面", "importance": 0.85})
        self.assertEqual(rm_ed.status_code, 200)
        rm_del = self.client.delete("/api/v1/memory/items/d1", headers=self.hdr)
        self.assertEqual(rm_del.status_code, 200)

        # Playbooks CRUD
        rpb = self.client.put("/api/v1/playbooks", headers=self.hdr, json={"playbooks": {"demo_app": ["step 1"]}})
        self.assertEqual(rpb.status_code, 200)
        self.assertEqual(self.client.get("/api/v1/playbooks", headers=self.hdr).json()["playbooks"]["demo_app"], ["step 1"])

    def test_memory_and_archive_pagination(self) -> None:
        db_dir = self.root / "userdata" / "db"
        db_dir.mkdir(parents=True, exist_ok=True)
        lm = sqlite3.connect(str(db_dir / "livingmemory.db"))
        lm.execute("CREATE TABLE documents (id INTEGER PRIMARY KEY, doc_id TEXT, text TEXT, metadata TEXT, created_at TEXT, updated_at TEXT)")
        for i in range(1, 26):
            lm.execute(
                "INSERT INTO documents(doc_id, text, metadata, created_at, updated_at) VALUES(?, ?, ?, ?, ?)",
                (f"doc-{i:02d}", f"第 {i} 条测试记忆", json.dumps({"importance": 0.5}), f"2026-12-{i:02d}", f"2026-12-{i:02d}"),
            )
        lm.commit()
        lm.close()

        ca = sqlite3.connect(str(db_dir / "chat_archive.db"))
        ca.execute("CREATE TABLE chat_messages (id INTEGER PRIMARY KEY, ts TEXT, role TEXT, text TEXT)")
        for i in range(1, 16):
            ca.execute("INSERT INTO chat_messages(ts, role, text) VALUES(?, ?, ?)", (f"2026-12-01 10:{i:02d}:00", "user", f"归档消息 #{i}"))
        ca.commit()
        ca.close()

        # Memory pagination: page 1 (limit=10, offset=0) vs page 2 (limit=10, offset=10) vs page 3 (offset=20)
        p1 = self.client.get("/api/v1/memory/items?limit=10&offset=0", headers=self.hdr).json()
        p2 = self.client.get("/api/v1/memory/items?limit=10&offset=10", headers=self.hdr).json()
        p3 = self.client.get("/api/v1/memory/items?limit=10&offset=20", headers=self.hdr).json()
        self.assertEqual(p1["total"], 25)
        self.assertEqual(len(p1["items"]), 10)
        self.assertEqual(len(p2["items"]), 10)
        self.assertEqual(len(p3["items"]), 5)
        self.assertEqual(p1["items"][0]["id"], "doc-25")
        self.assertEqual(p2["items"][0]["id"], "doc-15")
        self.assertEqual(p3["items"][-1]["id"], "doc-01")
        self.assertTrue(set(x["id"] for x in p1["items"]).isdisjoint(x["id"] for x in p2["items"]))

        # Archive pagination: limit=6, offset=6
        a1 = self.client.get("/api/v1/archive/messages?limit=6&offset=0", headers=self.hdr).json()
        a2 = self.client.get("/api/v1/archive/messages?limit=6&offset=6", headers=self.hdr).json()
        self.assertEqual(a1["total"], 15)
        self.assertEqual(len(a1["items"]), 6)
        self.assertEqual(len(a2["items"]), 6)
        self.assertEqual(a1["items"][0]["text"], "归档消息 #15")
        self.assertEqual(a2["items"][0]["text"], "归档消息 #9")

    def test_one_click_gdrive_backup_excludes_secrets_and_backs_up_dbs(self) -> None:
        # Prepare secret + DB + persona
        self.client.post("/api/v1/secrets", headers=self.hdr, json={"updates": {"DFY_PRIMARY_API_KEY": "sk-neveruploadtogdrive123456"}})
        self.client.put("/api/v1/prompts/persona", headers=self.hdr, json={"content": "备份测试人设"})
        db_p = self.root / "userdata" / "db" / "livingmemory.db"
        db_p.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_p))
        conn.execute("CREATE TABLE documents (id INTEGER PRIMARY KEY, text TEXT)")
        conn.execute("INSERT INTO documents(text) VALUES('gdrive backup test')")
        conn.commit()
        conn.close()

        # Simulate mounted Google Drive folder
        fake_gdrive = self.root / "fake_gdrive"
        fake_gdrive.mkdir(parents=True, exist_ok=True)
        r = self.client.post(
            "/api/v1/backup/gdrive/run",
            headers=self.hdr,
            json={"target_dir": str(fake_gdrive), "subfolder": "TestBoxBackup"},
        )
        self.assertEqual(r.status_code, 200)
        res = r.json()
        self.assertTrue(res["ok"])
        self.assertTrue(res["secrets_excluded"])
        self.assertEqual(res["db_ok"], 1)

        latest = fake_gdrive / "TestBoxBackup" / "latest"
        self.assertTrue((latest / "db" / "livingmemory.db").is_file())
        self.assertTrue((latest / "prompts" / "persona.md").is_file())
        # Secrets MUST NEVER be uploaded to Google Drive!
        self.assertFalse((latest / "secrets").exists())
        for p in latest.rglob("*"):
            if p.is_file() and p.suffix.lower() in (".json", ".yaml", ".md", ".env", ".txt"):
                self.assertNotIn("sk-neveruploadtogdrive123456", p.read_text(encoding="utf-8", errors="ignore"))


if __name__ == "__main__":
    unittest.main()
