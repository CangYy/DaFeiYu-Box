"""Phase 3 tests: FastAPI 3091 Control & Debug Hub (security, dual auth, wizard, SSOT API, sandbox, 6 probes)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from engine.control_hub.app import create_app


class TestPhase3ControlHub(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "engine" / "templates").mkdir(parents=True, exist_ok=True)
        (self.root / "engine" / "manifests").mkdir(parents=True, exist_ok=True)
        for f in (Path(__file__).resolve().parents[1] / "engine" / "templates").glob("*"):
            (self.root / "engine" / "templates" / f.name).write_bytes(f.read_bytes())
        for f in (Path(__file__).resolve().parents[1] / "engine" / "manifests").glob("*"):
            (self.root / "engine" / "manifests" / f.name).write_bytes(f.read_bytes())

        self.app = create_app(root_override=self.root)
        self.client = TestClient(self.app)
        self.token = (self.root / "userdata" / "secrets" / "debug-token.txt").read_text(encoding="utf-8").strip()
        self.auth_hdr = {"Authorization": f"Bearer {self.token}"}

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_loopback_security_and_dual_auth(self) -> None:
        # 1. Unauthenticated API call MUST be rejected (401)
        r = self.client.get("/api/v1/config")
        self.assertEqual(r.status_code, 401)

        # 2. Proxy forwarding header MUST be rejected (403) even with valid Bearer token
        r_fwd = self.client.get("/api/v1/config", headers={**self.auth_hdr, "X-Forwarded-For": "1.2.3.4"})
        self.assertEqual(r_fwd.status_code, 403)

        # 3. Valid Bearer token works
        r_tok = self.client.get("/api/v1/config", headers=self.auth_hdr)
        self.assertEqual(r_tok.status_code, 200)
        self.assertFalse(r_tok.json()["initialized"])

        # 4. Visiting GET / issues HttpOnly cookie allowing browser API calls
        r_home = self.client.get("/")
        self.assertEqual(r_home.status_code, 200)
        self.assertIn("DaFeiYu-Box", r_home.text)
        r_cookie = self.client.get("/api/v1/status")
        self.assertEqual(r_cookie.status_code, 200)

        # 5. Cross-origin write using cookie MUST be blocked (403)
        r_csrf = self.client.post(
            "/api/v1/doctor",
            headers={"Origin": "https://evil.example.com"},
        )
        self.assertEqual(r_csrf.status_code, 403)

    def test_wizard_config_secrets_rollback_and_high_privilege_gate(self) -> None:
        r_wiz = self.client.post(
            "/api/v1/wizard/complete",
            headers=self.auth_hdr,
            json={
                "bot_qq": "100100100",
                "owner_qqs": ["200200200"],
                "protocol_mode": "external_onebot",
                "preset_id": "single_key_minimal",
                "base_provider": "dashscope",
                "primary_api_key": "sk-wizardtestkey1234567890abcd",
                "display_name": "SandboxBot",
                "persona_text": "这是用于端到端测试的自定义角色人设内容，超过二十个字符。",
            },
        )
        self.assertEqual(r_wiz.status_code, 200)
        body = r_wiz.json()
        self.assertTrue(body["ok"])
        self.assertNotIn("sk-wizardtestkey1234567890abcd", json.dumps(body))

        # High-privilege pc-control-pack MUST block without confirm_high_privilege
        r_hp_block = self.client.post(
            "/api/v1/modules/pc-control-pack/toggle",
            headers=self.auth_hdr,
            json={"enabled": True, "confirm_high_privilege": False},
        )
        self.assertEqual(r_hp_block.status_code, 403)

        # Allowing with explicit confirm_high_privilege succeeds
        r_hp_ok = self.client.post(
            "/api/v1/modules/pc-control-pack/toggle",
            headers=self.auth_hdr,
            json={"enabled": True, "confirm_high_privilege": True},
        )
        self.assertEqual(r_hp_ok.status_code, 200)

        # Rollback snapshot
        snaps = self.client.get("/api/v1/config/snapshots", headers=self.auth_hdr).json()["snapshots"]
        self.assertGreaterEqual(len(snaps), 2)
        rb = self.client.post(f"/api/v1/config/snapshots/{snaps[0]['id']}/rollback", headers=self.auth_hdr)
        self.assertEqual(rb.status_code, 200)

    def test_unpolluted_sandbox_traces_and_probes(self) -> None:
        # Sandbox dry-run turn
        r_sbx = self.client.post(
            "/api/v1/lab/simulate",
            headers=self.auth_hdr,
            json={"message": "我先去上早八了，晚点聊", "dry_run": True, "simulated_hour": 7, "simulated_mood": "tired"},
        )
        self.assertEqual(r_sbx.status_code, 200)
        tr = r_sbx.json()
        self.assertFalse(tr["polluted_live_state"])
        self.assertEqual(tr["stage1"]["quiet"], "set")

        # Turn inspector retrieves exact trace
        r_get = self.client.get(f"/api/v1/lab/traces/{tr['id']}", headers=self.auth_hdr)
        self.assertEqual(r_get.status_code, 200)
        self.assertEqual(r_get.json()["id"], tr["id"])

        # Offline probes: vision, tts, asr, memory, screen_dryrun (blocked by default!)
        for cap, payload in (
            ("vision", {}),
            ("tts", {"text": "[轻笑]（递水）早点休息"}),
            ("asr", {}),
            ("memory", {"query": "测试"}),
        ):
            rp = self.client.post(f"/api/v1/lab/probe/{cap}", headers=self.auth_hdr, json={"payload": payload})
            self.assertEqual(rp.status_code, 200)
            self.assertTrue(rp.json()["ok"], f"probe {cap} failed: {rp.json()}")

        # TTS probe stripped brackets & did NOT wake GPU
        rp_tts = self.client.post(
            "/api/v1/lab/probe/tts",
            headers=self.auth_hdr,
            json={"payload": {"text": "[轻笑]（递水）早点休息"}},
        ).json()
        self.assertEqual(rp_tts["detected_tag"], "[轻笑]")
        self.assertEqual(rp_tts["spoken_text_after_strip"], "早点休息")
        self.assertFalse(rp_tts["gpu_woken"])

        # screen_dryrun MUST be blocked while pc_control is disabled
        rp_scr = self.client.post("/api/v1/lab/probe/screen_dryrun", headers=self.auth_hdr, json={"payload": {}}).json()
        self.assertTrue(rp_scr["blocked_by_safety_gate"])


if __name__ == "__main__":
    unittest.main()
