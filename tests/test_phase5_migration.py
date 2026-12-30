"""Phase 5 tests: read-only legacy hub migration into isolated box userdata/ + privacy verification."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from engine.control_hub.app import create_app
from engine.scripts.migrate_from_hub import migrate_from_hub


class TestPhase5Migration(unittest.TestCase):
    def test_readonly_migration_from_synthetic_hub(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            hub = base / "legacy_hub"
            box = base / "new_box"
            (box / "engine" / "templates").mkdir(parents=True, exist_ok=True)
            (box / "engine" / "manifests").mkdir(parents=True, exist_ok=True)
            for f in (Path(__file__).resolve().parents[1] / "engine" / "templates").glob("*"):
                (box / "engine" / "templates" / f.name).write_bytes(f.read_bytes())
            for f in (Path(__file__).resolve().parents[1] / "engine" / "manifests").glob("*"):
                (box / "engine" / "manifests" / f.name).write_bytes(f.read_bytes())

            # Create synthetic legacy hub (DB + fish_heart + voices + config)
            (hub / "astrbot" / "data" / "config").mkdir(parents=True, exist_ok=True)
            (hub / "astrbot" / "data" / "plugin_data" / "astrbot_plugin_fish_heart").mkdir(parents=True, exist_ok=True)
            (hub / "astrbot" / "data" / "plugin_data" / "astrbot_plugin_livingmemory").mkdir(parents=True, exist_ok=True)
            (hub / "snowluma" / "data" / "999888777").mkdir(parents=True, exist_ok=True)
            (hub / "voices").mkdir(parents=True, exist_ok=True)
            (hub / "voices" / "sample.breeze").write_bytes(b"FAKEVOICE")

            conn = sqlite3.connect(str(hub / "astrbot" / "data" / "data_v4.db"))
            conn.execute("CREATE TABLE personas (id INTEGER PRIMARY KEY, persona_id TEXT, system_prompt TEXT)")
            conn.execute("INSERT INTO personas(persona_id, system_prompt) VALUES('custom_bot', '这是一份迁移测试用的虚拟角色人设内容，足够长以通过检查。')")
            conn.commit()
            conn.close()

            lm = sqlite3.connect(str(hub / "astrbot" / "data" / "plugin_data" / "astrbot_plugin_livingmemory" / "livingmemory.db"))
            lm.execute("CREATE TABLE documents (id INTEGER PRIMARY KEY, created_at TEXT, content TEXT)")
            lm.execute("INSERT INTO documents(created_at, content) VALUES('2026-12-20', '测试记忆片段：周末一起看了电影')")
            lm.commit()
            lm.close()

            (hub / "astrbot" / "data" / "plugin_data" / "astrbot_plugin_fish_heart" / "growth_state.json").write_text(
                json.dumps({"version": 1, "settled": ["note1"]}), encoding="utf-8"
            )
            (hub / "astrbot" / "data" / "config" / "astrbot_plugin_fish_heart_config.json").write_text(
                json.dumps({"enabled": True, "proactive": {"enabled": True, "owner_ids": ["111222333"], "cooldown_hours": 3.5}}),
                encoding="utf-8-sig",
            )

            # Run migrator
            rep = migrate_from_hub(hub, box, dry_run=False)
            self.assertFalse(rep["secrets_migrated"])
            self.assertGreater(rep["persona_chars"], 20)
            self.assertEqual(rep["voices_copied"], 1)
            self.assertIn("growth_state.json", rep["state_files"])
            self.assertTrue((box / "userdata" / "config" / "privacy_local_patterns.txt").is_file())

            # Boot 3091 Hub against migrated box and verify memory probe + desensitized export
            app = create_app(root_override=box)
            client = TestClient(app)
            tok = (box / "userdata" / "secrets" / "debug-token.txt").read_text(encoding="utf-8").strip()
            hdr = {"Authorization": f"Bearer {tok}"}

            rmem = client.post("/api/v1/lab/probe/memory", headers=hdr, json={"payload": {"query": "电影"}})
            self.assertEqual(rmem.status_code, 200)
            self.assertEqual(len(rmem.json()["hits"]), 1)

            exp = client.get("/api/v1/config/export", headers=hdr).json()
            dump = json.dumps(exp, ensure_ascii=False)
            self.assertNotIn("999888777", dump)
            self.assertNotIn("111222333", dump)


if __name__ == "__main__":
    unittest.main()
