"""Phase 1 unit tests: SSOT schema, presets, secrets masking, snapshots, compiler, and privacy guard."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from engine.control_hub.ssot import EcosystemConfig, SSOTCompiler, SecretsStore, SnapshotManager, export_json_schema
from engine.control_hub.ssot.manager import SSOTManager
from engine.scripts.privacy_guard import scan as privacy_scan


class TestPhase1SSOT(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "engine" / "templates").mkdir(parents=True, exist_ok=True)
        # Copy example templates from real repo
        real_tpl = Path(__file__).resolve().parents[1] / "engine" / "templates"
        for f in real_tpl.glob("*"):
            (self.root / "engine" / "templates" / f.name).write_bytes(f.read_bytes())
        self.mgr = SSOTManager(root_override=self.root)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_schema_and_all_presets(self) -> None:
        schema = export_json_schema()
        self.assertIn("properties", schema)
        self.assertIn("x-section-reload-scope", schema)
        for sec in ("identity", "protocol", "character", "models", "pipeline", "memory", "emotion", "voice", "modules", "hub"):
            self.assertIn(sec, schema["properties"])

        self.mgr.ensure_initialized()
        for preset in ("single_key_minimal", "multi_slot_flagship", "budget_saver"):
            res = self.mgr.apply_preset(preset, base_provider="dashscope", use_local_cpu_retrieval=(preset == "multi_slot_flagship"))
            self.assertTrue(res["ok"])
            self.assertEqual(res["config"]["models"]["preset"], preset)

    def test_secrets_never_echo_plaintext_and_export_is_clean(self) -> None:
        self.mgr.ensure_initialized()
        fake_key = "sk-testsecretvalue9876543210abcd"
        summary = self.mgr.secrets.update_secrets({"DFY_PRIMARY_API_KEY": fake_key})
        self.assertTrue(summary["DFY_PRIMARY_API_KEY"]["configured"])
        self.assertNotIn(fake_key, json.dumps(summary))
        self.assertIn("****", summary["DFY_PRIMARY_API_KEY"]["masked"])

        self.mgr.apply_patch({"identity": {"bot_qq": "100001", "owner_qqs": ["200002"]}, "character": {"display_name": "TestChar"}})
        exported = self.mgr.export_share_pack()
        dump = json.dumps(exported, ensure_ascii=False)
        self.assertNotIn(fake_key, dump)
        self.assertNotIn("100001", dump)
        self.assertNotIn("200002", dump)
        self.assertNotIn("TestChar", dump)

    def test_high_privilege_pc_control_gate(self) -> None:
        self.mgr.ensure_initialized()
        with self.assertRaises(PermissionError):
            self.mgr.apply_patch({"modules": {"pc_control": {"enabled": True}}})
        res = self.mgr.apply_patch({"modules": {"pc_control": {"enabled": True}}}, confirm_high_privilege=True)
        self.assertTrue(res["config"]["modules"]["pc_control"]["enabled"])

    def test_compile_downstream_and_snapshot_rollback(self) -> None:
        self.mgr.ensure_initialized()
        self.mgr.secrets.update_secrets({"DFY_PRIMARY_API_KEY": "sk-compiledkey1234567890abcd"})
        r1 = self.mgr.apply_patch(
            {
                "identity": {"bot_qq": "12345678", "owner_qqs": ["87654321"]},
                "character": {"burst_merge_window_sec": 6.5},
                "voice": {"mode": "local_breeze", "breeze_idle_unload_sec": 15.0, "asr_enabled": True},
                "modules": {"media": {"enabled": True}},
            },
            reason="compile-test",
        )
        self.assertTrue(r1["ok"])
        self.assertIn("astrbot/data/cmd_config.json", r1["compile"]["changed_files"])
        self.assertTrue((self.root / "runtime" / "astrbot" / "data" / "cmd_config.json").read_bytes().startswith(b"\xef\xbb\xbf"))
        self.assertTrue((self.root / "runtime" / "llama" / "llama-swap.yaml").is_file())
        self.assertTrue((self.root / "runtime" / "voice" / "voice_proxy_config.json").is_file())
        self.assertTrue((self.root / "runtime" / "snowluma" / "config" / "onebot_12345678.json").is_file())

        # Verify SQLite data_v4.db has persona + inactivated_plugins synced
        conn = sqlite3.connect(str(self.root / "runtime" / "astrbot" / "data" / "data_v4.db"))
        pref_row = conn.execute("SELECT value FROM preferences WHERE key='inactivated_plugins'").fetchone()
        pers_row = conn.execute("SELECT system_prompt FROM personas WHERE persona_id='dfy_primary'").fetchone()
        conn.close()
        self.assertIsNotNone(pref_row)
        disabled = json.loads(pref_row[0])["val"]
        self.assertIn("data.plugins.astrbot_plugin_dafeiyu_dsh.main", disabled)
        self.assertNotIn("data.plugins.astrbot_plugin_dafeiyu_bili.main", disabled)
        self.assertIsNotNone(pers_row)
        self.assertIn("角色名称", pers_row[0])

        # Verify rollback restores burst_merge_window_sec back to 5.0
        snap_id = r1["snapshot"]["id"]
        rb = self.mgr.rollback(snap_id)
        self.assertTrue(rb["ok"])
        self.assertEqual(self.mgr.load().character.burst_merge_window_sec, 5.0)

    def test_privacy_guard_catches_leaks_and_passes_clean_repo(self) -> None:
        # Clean repo must pass
        real_root = Path(__file__).resolve().parents[1]
        self.assertEqual(privacy_scan(real_root, mode="repo"), [])

        # Synthetic leak in temp dir must fail
        leak_dir = self.root / "leak_check"
        leak_dir.mkdir(parents=True, exist_ok=True)
        (leak_dir / "bad.py").write_text('API_KEY = "sk-abcdefghijklmnop1234567890"\n', encoding="utf-8")
        (leak_dir / "bad.ps1").write_text("Write-Host 'no bom'\n", encoding="utf-8")
        vs = privacy_scan(self.root, mode="release", target_dir=leak_dir)
        self.assertTrue(any("LEAK:openai_or_dashscope_key" in v for v in vs))
        self.assertTrue(any("ENCODING_MISSING_BOM" in v for v in vs))


if __name__ == "__main__":
    unittest.main()
