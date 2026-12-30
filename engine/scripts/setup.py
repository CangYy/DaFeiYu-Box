#!/usr/bin/env python3
"""Modular setup & plugin sync script driven by engine/manifests/modules.json."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from pathlib import Path
from typing import Any

_BOX_ROOT = Path(__file__).resolve().parents[2]
if str(_BOX_ROOT) not in sys.path:
    sys.path.insert(0, str(_BOX_ROOT))

from engine.control_hub.ssot.manager import SSOTManager


PLUGIN_DEPLOY_MAP: dict[str, str] = {
    "dafeiyu_clean": "astrbot_plugin_dafeiyu_clean",
    "dafeiyu_web": "astrbot_plugin_dafeiyu_web",
    "dafeiyu_chat_archive": "astrbot_plugin_chat_archive",
    "dafeiyu_signature": "astrbot_plugin_dafeiyu_signature",
    "dafeiyu_bili": "astrbot_plugin_dafeiyu_bili",
    "dafeiyu_stickers": "astrbot_plugin_dafeiyu_stickers",
    "dafeiyu_dsh": "astrbot_plugin_dafeiyu_dsh",
    "dafeiyu_pet": "astrbot_plugin_dafeiyu_pet",
    "dafeiyu_petlink": "astrbot_plugin_dafeiyu_petlink",
    "vendor/fish_heart": "astrbot_plugin_fish_heart",
    "vendor/livingmemory": "astrbot_plugin_livingmemory",
    "vendor/vision": "astrbot_plugin_vision",
}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sync_plugins_to_runtime(root: Path, dry_run: bool = False) -> list[str]:
    mgr = SSOTManager(root_override=root)
    src_base = mgr.paths.engine_plugins
    dst_base = mgr.paths.astrbot_plugins_dir
    synced: list[str] = []

    if not dry_run:
        dst_base.mkdir(parents=True, exist_ok=True)
        # Also copy shared/ beside plugins so _dfy_box_runtime resolves inside runtime/
        shared_src = src_base / "shared"
        shared_dst = dst_base / "shared"
        if shared_src.is_dir():
            if shared_dst.exists():
                shutil.rmtree(shared_dst)
            shutil.copytree(shared_src, shared_dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))

    for rel_src, astr_name in PLUGIN_DEPLOY_MAP.items():
        sp = src_base / rel_src
        dp = dst_base / astr_name
        if not sp.is_dir():
            continue
        synced.append(astr_name)
        if not dry_run:
            if dp.exists():
                shutil.rmtree(dp)
            shutil.copytree(sp, dp, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".git"))
    return synced


def inspect_manifest_assets(root: Path) -> dict[str, Any]:
    mgr = SSOTManager(root_override=root)
    mp = mgr.paths.manifests / "modules.json"
    manifest = json.loads(mp.read_text(encoding="utf-8"))
    report: dict[str, Any] = {"core": [], "modules": {}}
    for comp in manifest.get("core", {}).get("components", []):
        p = root / comp["install_dir"]
        report["core"].append({"id": comp["id"], "installed": p.exists(), "path": comp["install_dir"]})
    for mod in manifest.get("modules", []):
        rows = []
        for a in mod.get("assets", []):
            ap = root / a["install_path"]
            ok_hash = True
            if ap.is_file() and a.get("sha256"):
                ok_hash = sha256_file(ap).lower() == a["sha256"].lower()
            rows.append({
                "name": a["name"],
                "installed": ap.exists(),
                "sha256_ok": ok_hash,
                "url": a.get("url", ""),
                "install_path": a["install_path"],
            })
        report["modules"][mod["id"]] = rows
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="DaFeiYu-Box modular setup & plugin sync")
    parser.add_argument("--root", default="", help="Box root directory override")
    parser.add_argument("--dry-run", action="store_true", help="Inspect without writing files")
    parser.add_argument("--init-userdata", action="store_true", help="Initialize blank userdata/ templates")
    args = parser.parse_args()

    root = Path(args.root).resolve() if args.root else Path(__file__).resolve().parents[2]
    synced = sync_plugins_to_runtime(root, dry_run=args.dry_run)
    assets = inspect_manifest_assets(root)
    if args.init_userdata and not args.dry_run:
        mgr = SSOTManager(root_override=root)
        mgr.ensure_initialized()
        mgr.compiler.compile_all(mgr.load())

    print(json.dumps({"root": str(root), "dry_run": args.dry_run, "plugins_synced": synced, "assets": assets}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
