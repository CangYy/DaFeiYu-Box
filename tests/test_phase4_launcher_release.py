"""Phase 4 tests: Windows Job Object, setup plugin deploy, CLI doctor, and privacy-gated release zip builder."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from engine.launcher.job_supervisor import _WindowsJobObject
from engine.scripts.build_release import build_release
from engine.scripts.install_pack import install_pack, list_packs, rewrite_mirror_url
from engine.scripts.setup import sync_plugins_to_runtime


class TestPhase4LauncherAndRelease(unittest.TestCase):
    def test_windows_job_object_terminates_child_on_close(self) -> None:
        job = _WindowsJobObject()
        self.assertTrue(job.active)
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        try:
            self.assertTrue(job.assign(proc.pid))
            job.close()
            rc = proc.wait(timeout=5)
            self.assertIsNotNone(rc)
        finally:
            if proc.poll() is None:
                proc.kill()

    def test_setup_syncs_all_10_plugins_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Reuse engine/ via real repo path? Copy minimal engine/plugins tree is slow; test dry_run on real root
            synced = sync_plugins_to_runtime(Path(__file__).resolve().parents[1], dry_run=True)
            self.assertEqual(len(synced), 12)
            self.assertIn("astrbot_plugin_dafeiyu_clean", synced)
            self.assertIn("astrbot_plugin_fish_heart", synced)
            self.assertIn("astrbot_plugin_livingmemory", synced)

    def test_build_release_produces_privacy_clean_zip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dist_out = Path(td)
            res = build_release(Path(__file__).resolve().parents[1], out_dir=dist_out, version="0.1.0-test")
            zpath = Path(res["zip_path"])
            self.assertTrue(zpath.is_file())
            self.assertTrue((dist_out / "SHA256SUMS.txt").is_file())
            self.assertGreater(res["files"], 300)
            with zipfile.ZipFile(zpath, "r") as zf:
                names = zf.namelist()
                self.assertTrue(any(n.endswith("/LICENSE") for n in names))
                self.assertTrue(any(n.endswith("/start.cmd") for n in names))
                self.assertTrue(any(n.endswith("/start-hidden.vbs") for n in names))
                self.assertTrue(any(n.endswith("/install.cmd") for n in names))
                self.assertTrue(any(n.endswith("/install.ps1") for n in names))
                self.assertTrue(any(n.endswith("/upgrade.cmd") for n in names))
                self.assertTrue(any(n.endswith("/upgrade.ps1") for n in names))
                self.assertTrue(any(n.endswith("/CHANGELOG.md") for n in names))
                self.assertTrue(any(n.endswith("/SECURITY.md") for n in names))
                self.assertTrue(any(n.endswith("/docs/QUICKSTART.md") for n in names))
                self.assertTrue(any(n.endswith("/docs/images/01-overview.png") for n in names))
                self.assertTrue(any("engine/control_hub/app.py" in n for n in names))
                # Ensure ZERO userdata or db files ever slip into release zip
                self.assertFalse(any("/userdata/" in n and not n.endswith("/") for n in names))
                self.assertFalse(any(n.endswith(".db") for n in names))

    def test_install_pack_list_and_dry_run(self) -> None:
        root = Path(__file__).resolve().parents[1]
        packs = list_packs(root)
        ids = {p["id"] for p in packs}
        self.assertIn("media-pack", ids)
        self.assertIn("local-retrieval-cpu", ids)
        self.assertIn("voice-pack", ids)
        self.assertEqual(
            rewrite_mirror_url("https://huggingface.co/Qwen/test.gguf", use_mirror=True),
            "https://hf-mirror.com/Qwen/test.gguf",
        )
        res = install_pack(root, "media-pack", use_mirror=True, dry_run=True, force=True)
        self.assertEqual(res["pack_id"], "media-pack")
        self.assertTrue(res["dry_run"])
        self.assertGreaterEqual(len(res["assets"]), 1)


if __name__ == "__main__":
    unittest.main()
