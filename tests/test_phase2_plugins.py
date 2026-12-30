"""Phase 2 tests: plugin decoupling, py_compile all 294 files, box_runtime hot-reload, voice_proxy dynamic config, zero-leak."""

from __future__ import annotations

import importlib
import json
import os
import py_compile
import re
import tempfile
import unittest
from pathlib import Path

from engine.control_hub.ssot.manager import SSOTManager
from engine.scripts.privacy_guard import scan as privacy_scan


class TestPhase2Plugins(unittest.TestCase):
    def test_all_engine_python_files_compile_cleanly(self) -> None:
        engine = Path(__file__).resolve().parents[1] / "engine"
        py_files = sorted(engine.rglob("*.py"))
        self.assertGreater(len(py_files), 250)
        errors = []
        for pf in py_files:
            try:
                py_compile.compile(str(pf), doraise=True)
            except Exception as exc:
                errors.append(f"{pf}: {exc}")
        self.assertEqual(errors, [])

    def test_zero_personal_leaks_and_zero_legacy_paths(self) -> None:
        root = Path(__file__).resolve().parents[1]
        self.assertEqual(privacy_scan(root, mode="repo"), [])
        # Ensure no executable Path(...) still contains placeholder <BOX_ROOT>
        bad = []
        for pf in (root / "engine" / "plugins").rglob("*.py"):
            txt = pf.read_text(encoding="utf-8", errors="ignore")
            if re.search(r'Path\(\s*r?["\']<BOX_ROOT>', txt):
                bad.append(str(pf))
        self.assertEqual(bad, [])

    def test_box_runtime_and_external_onebot_graceful_degrade(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "engine" / "templates").mkdir(parents=True, exist_ok=True)
            for f in (Path(__file__).resolve().parents[1] / "engine" / "templates").glob("*"):
                (root / "engine" / "templates" / f.name).write_bytes(f.read_bytes())

            mgr = SSOTManager(root_override=root)
            mgr.ensure_initialized()
            mgr.apply_patch(
                {
                    "identity": {"bot_qq": "111222333", "owner_qqs": ["444555666"]},
                    "protocol": {"mode": "external_onebot"},
                    "character": {"display_name": "NeutralBot"},
                }
            )
            old_env = os.environ.get("DAFEIYU_BOX_ROOT")
            try:
                os.environ["DAFEIYU_BOX_ROOT"] = str(root)
                import engine.plugins.shared.box_runtime as br

                importlib.reload(br)
                self.assertEqual(br.character_name(), "NeutralBot")
                self.assertEqual(br.bot_qq(), "111222333")
                self.assertEqual(br.owner_qqs(), ["444555666"])
                # external_onebot MUST return None for SnowLuma DB (graceful skip!)
                self.assertIsNone(br.snowluma_messages_db())
            finally:
                if old_env is None:
                    os.environ.pop("DAFEIYU_BOX_ROOT", None)
                else:
                    os.environ["DAFEIYU_BOX_ROOT"] = old_env

    def test_voice_proxy_config_hot_reload(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vp_cfg = root / "runtime" / "voice" / "voice_proxy_config.json"
            vp_cfg.parent.mkdir(parents=True, exist_ok=True)
            vp_cfg.write_text(json.dumps({"breeze_idle_unload_sec": 19.5}), encoding="utf-8")

            old_root = os.environ.get("DAFEIYU_BOX_ROOT")
            old_vc = os.environ.get("DAFEIYU_VOICE_CONFIG")
            try:
                os.environ["DAFEIYU_BOX_ROOT"] = str(root)
                os.environ["DAFEIYU_VOICE_CONFIG"] = str(vp_cfg)
                import engine.voice_proxy.local_voice_server as lvs

                importlib.reload(lvs)
                self.assertAlmostEqual(lvs.current_breeze_idle_seconds(), 19.5, places=1)
                # Mutate config on disk & ensure hot-reload picks it up without restart
                vp_cfg.write_text(json.dumps({"breeze_idle_unload_sec": 27.0}), encoding="utf-8")
                os.utime(vp_cfg, (vp_cfg.stat().st_atime + 2, vp_cfg.stat().st_mtime + 2))
                self.assertAlmostEqual(lvs.current_breeze_idle_seconds(), 27.0, places=1)
            finally:
                if old_root is None:
                    os.environ.pop("DAFEIYU_BOX_ROOT", None)
                else:
                    os.environ["DAFEIYU_BOX_ROOT"] = old_root
                if old_vc is None:
                    os.environ.pop("DAFEIYU_VOICE_CONFIG", None)
                else:
                    os.environ["DAFEIYU_VOICE_CONFIG"] = old_vc


if __name__ == "__main__":
    unittest.main()
