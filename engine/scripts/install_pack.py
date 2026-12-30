#!/usr/bin/env python3
"""Optional Feature Pack inspector & downloader driven by engine/manifests/modules.json.

Supports domestic mirrors (hf-mirror.com / GitHub proxy), dry-run inspection,
SHA256 verification, and safe extraction into runtime/ without touching userdata/.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

_BOX_ROOT = Path(__file__).resolve().parents[2]
if str(_BOX_ROOT) not in sys.path:
    sys.path.insert(0, str(_BOX_ROOT))


def load_manifest(root: Path) -> dict[str, Any]:
    mp = root / "engine" / "manifests" / "modules.json"
    return json.loads(mp.read_text(encoding="utf-8"))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def rewrite_mirror_url(url: str, use_mirror: bool = True, hf_endpoint: str = "https://hf-mirror.com", gh_proxy: str = "https://ghfast.top/") -> str:
    if not use_mirror or not url:
        return url
    if url.startswith("https://huggingface.co/"):
        return hf_endpoint.rstrip("/") + "/" + url[len("https://huggingface.co/"):]
    if url.startswith("https://github.com/") and ("/releases/download/" in url or url.endswith(".zip")):
        return gh_proxy.rstrip("/") + "/" + url
    return url


def is_direct_download_url(url: str) -> bool:
    low = (url or "").lower().split("?")[0]
    direct_exts = (".zip", ".gguf", ".onnx", ".exe", ".bin", ".tar.gz", ".7z", ".whl")
    return low.endswith(direct_exts) or "/resolve/" in low or "/releases/download/" in low


def list_packs(root: Path) -> list[dict[str, Any]]:
    manifest = load_manifest(root)
    packs: list[dict[str, Any]] = []
    for mod in manifest.get("modules", []):
        assets = mod.get("assets", [])
        installed_cnt = 0
        asset_rows = []
        for a in assets:
            target = root / a["install_path"]
            exists = target.exists()
            if exists:
                installed_cnt += 1
            asset_rows.append({
                "name": a["name"],
                "install_path": a["install_path"],
                "installed": exists,
                "direct_download": is_direct_download_url(a.get("url", "")),
                "url": a.get("url", ""),
            })
        packs.append({
            "id": mod["id"],
            "name": mod["name"],
            "description": mod.get("description", ""),
            "requires_gpu": bool(mod.get("requires_gpu", False)),
            "min_vram_gb": mod.get("min_vram_gb", 0),
            "high_privilege": bool(mod.get("high_privilege", False)),
            "estimated_size_mb": int(mod.get("estimated_size_mb", 0)),
            "assets_total": len(assets),
            "assets_installed": installed_cnt,
            "fully_installed": (len(assets) == 0 or installed_cnt == len(assets)),
            "assets": asset_rows,
        })
    return packs


def _download_file(url: str, dst: Path, timeout: int = 120) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": "DaFeiYu-Box-PackInstaller/0.1"})
    with urllib.request.urlopen(req, timeout=timeout) as resp, dst.open("wb") as out:
        shutil.copyfileobj(resp, out, length=1 << 20)


def install_pack(
    root: Path,
    pack_id: str,
    *,
    use_mirror: bool = True,
    dry_run: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    manifest = load_manifest(root)
    mod = next((m for m in manifest.get("modules", []) if m.get("id") == pack_id), None)
    if not mod:
        known = [m.get("id") for m in manifest.get("modules", [])]
        raise ValueError(f"Unknown pack '{pack_id}'. Available packs: {', '.join(known)}")

    results: list[dict[str, Any]] = []
    for asset in mod.get("assets", []):
        name = asset["name"]
        rel_target = asset["install_path"]
        target = root / rel_target
        raw_url = asset.get("url", "")
        dl_url = rewrite_mirror_url(raw_url, use_mirror=use_mirror)
        expected_sha = (asset.get("sha256") or "").strip().lower()

        if target.exists() and not force:
            results.append({"name": name, "status": "already_installed", "path": rel_target})
            continue

        if not is_direct_download_url(raw_url):
            results.append({
                "name": name,
                "status": "manual_release_page",
                "path": rel_target,
                "url": dl_url,
                "hint": f"请从上游页面下载对应版本并放置到 {rel_target}",
            })
            continue

        if dry_run:
            results.append({
                "name": name,
                "status": "would_download",
                "path": rel_target,
                "url": dl_url,
            })
            continue

        with tempfile.TemporaryDirectory(prefix="dfy_pack_") as td:
            td_path = Path(td)
            tmp_file = td_path / Path(raw_url.split("?")[0]).name
            _download_file(dl_url, tmp_file)

            if expected_sha:
                actual_sha = sha256_file(tmp_file).lower()
                if actual_sha != expected_sha:
                    raise RuntimeError(f"SHA256 mismatch for {name}: expected {expected_sha}, got {actual_sha}")

            if tmp_file.suffix.lower() == ".zip" and not rel_target.lower().endswith(".zip"):
                unpack = td_path / "unpack"
                with zipfile.ZipFile(tmp_file, "r") as zf:
                    zf.extractall(unpack)
                want_name = target.name.lower()
                matched = next((p for p in unpack.rglob("*") if p.is_file() and p.name.lower() == want_name), None)
                if matched:
                    # Copy full parent bin dir for bundles like ffmpeg-essentials
                    if target.parent.name.lower() == "bin" and matched.parent.name.lower() == "bin":
                        target.parent.mkdir(parents=True, exist_ok=True)
                        for f in matched.parent.iterdir():
                            if f.is_file():
                                shutil.copy2(f, target.parent / f.name)
                    else:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(matched, target)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copytree(unpack, target.parent, dirs_exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(tmp_file, target)

        results.append({"name": name, "status": "installed", "path": rel_target, "url": dl_url})

    return {
        "pack_id": pack_id,
        "name": mod.get("name", pack_id),
        "high_privilege": bool(mod.get("high_privilege", False)),
        "dry_run": dry_run,
        "mirror_enabled": use_mirror,
        "assets": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Inspect or install DaFeiYu-Box optional feature packs")
    parser.add_argument("pack_id", nargs="?", default="", help="Pack ID to install (e.g. media-pack, local-retrieval-cpu)")
    parser.add_argument("--list", action="store_true", dest="do_list", help="List all optional feature packs")
    parser.add_argument("--no-mirror", action="store_true", help="Disable domestic mirror rewrite (use direct GitHub/HuggingFace)")
    parser.add_argument("--dry-run", action="store_true", help="Preview download plan without writing files")
    parser.add_argument("--force", action="store_true", help="Re-download even if target already exists")
    parser.add_argument("--root", default="", help="Optional box root override")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print raw JSON output")
    args = parser.parse_args()

    root = Path(args.root).resolve() if args.root else Path(__file__).resolve().parents[2]
    if args.do_list or not args.pack_id:
        packs = list_packs(root)
        if args.as_json:
            print(json.dumps(packs, ensure_ascii=False, indent=2))
        else:
            print("DaFeiYu-Box 可选扩展包清单 (engine/manifests/modules.json):")
            for p in packs:
                gpu_tag = f"需独显>={p['min_vram_gb']}GB" if p["requires_gpu"] else "零显卡可跑"
                hp_tag = " [高权限·默认关闭]" if p["high_privilege"] else ""
                st = "已就绪" if p["fully_installed"] else f"{p['assets_installed']}/{p['assets_total']} 资产已装"
                print(f"  - {p['id']:20s} | {st:10s} | 约 {p['estimated_size_mb']:4d}MB | {gpu_tag}{hp_tag}")
                print(f"    {p['name']}")
        return 0

    try:
        res = install_pack(
            root,
            args.pack_id,
            use_mirror=not args.no_mirror,
            dry_run=args.dry_run,
            force=args.force,
        )
    except Exception as exc:
        print(f"install_pack FAILED: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
