#!/usr/bin/env python3
"""One-click GitHub Releases portable black-box packager with mandatory privacy_guard gate."""

from __future__ import annotations

import argparse
import hashlib
import shutil
import sys
import zipfile
from pathlib import Path

_BOX_ROOT = Path(__file__).resolve().parents[2]
if str(_BOX_ROOT) not in sys.path:
    sys.path.insert(0, str(_BOX_ROOT))

from engine import __version__
from engine.scripts.privacy_guard import scan as privacy_scan


ROOT_INCLUDE_FILES = (
    "LICENSE",
    "THIRD_PARTY_NOTICES.md",
    "README.md",
    "CHANGELOG.md",
    "CONTRIBUTING.md",
    "SECURITY.md",
    "pyproject.toml",
    ".gitignore",
    "start.cmd",
    "start-hidden.vbs",
    "install.cmd",
    "install.ps1",
    "upgrade.cmd",
    "upgrade.ps1",
)

SKIP_DIR_NAMES = {"__pycache__", ".pytest_cache", ".git", "node_modules", ".mypy_cache", ".ruff_cache"}


def _copy_engine_clean(src: Path, dst: Path) -> int:
    count = 0
    for p in src.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(src)
        if any(part in SKIP_DIR_NAMES for part in rel.parts):
            continue
        if p.suffix.lower() in {".pyc", ".pyo"}:
            continue
        out = dst / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, out)
        count += 1
    return count


def build_release(root: Path, out_dir: Path | None = None, version: str = __version__) -> dict[str, str | int]:
    dist_dir = (out_dir or (root / "dist")).resolve()
    dist_dir.mkdir(parents=True, exist_ok=True)

    pkg_name = f"DaFeiYu-Box-v{version}-win64"
    staging = dist_dir / pkg_name
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True, exist_ok=True)

    files_copied = _copy_engine_clean(root / "engine", staging / "engine")
    if (root / "docs").is_dir():
        files_copied += _copy_engine_clean(root / "docs", staging / "docs")
    for fname in ROOT_INCLUDE_FILES:
        fp = root / fname
        if fp.is_file():
            shutil.copy2(fp, staging / fname)
            files_copied += 1

    # Create clean empty placeholder directories with README markers (never personal userdata!)
    (staging / "userdata").mkdir(exist_ok=True)
    (staging / "runtime").mkdir(exist_ok=True)

    # MANDATORY privacy & encoding gate on staged release directory
    violations = privacy_scan(root, mode="release", target_dir=staging)
    if violations:
        shutil.rmtree(staging, ignore_errors=True)
        raise RuntimeError(f"Release aborted by privacy_guard ({len(violations)} violation(s)): {violations[:5]}")

    zip_path = dist_dir / f"{pkg_name}.zip"
    if zip_path.exists():
        zip_path.unlink()
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for p in sorted(staging.rglob("*")):
            if p.is_file():
                zf.write(p, arcname=f"{pkg_name}/{p.relative_to(staging).as_posix()}")

    h = hashlib.sha256()
    with zip_path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    sha256 = h.hexdigest()
    (dist_dir / "SHA256SUMS.txt").write_text(f"{sha256}  {zip_path.name}\n", encoding="utf-8")

    # Clean up staging folder so dist/ only holds clean release artifacts
    shutil.rmtree(staging, ignore_errors=True)
    return {
        "zip_path": str(zip_path),
        "sha256": sha256,
        "files": files_copied,
        "size_bytes": zip_path.stat().st_size,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Build a privacy-verified DaFeiYu-Box portable release zip")
    parser.add_argument("--root", default="", help="Repo root override")
    parser.add_argument("--out", default="", help="Output dist directory override")
    parser.add_argument("--version", default=__version__)
    args = parser.parse_args()

    root = Path(args.root).resolve() if args.root else Path(__file__).resolve().parents[2]
    out = Path(args.out).resolve() if args.out else None
    try:
        res = build_release(root, out_dir=out, version=args.version)
        print(f"Release built OK: {res['zip_path']} ({res['files']} files, {res['size_bytes']} bytes)")
        print(f"SHA256: {res['sha256']}")
        return 0
    except Exception as exc:
        print(f"Release build FAILED: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
