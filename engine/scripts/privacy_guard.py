#!/usr/bin/env python3
"""DaFeiYu-Box privacy, secret, path-leak, and encoding gate.

Usage:
  python engine/scripts/privacy_guard.py --mode repo
  python engine/scripts/privacy_guard.py --mode staged
  python engine/scripts/privacy_guard.py --mode release --dir dist/staging

Exit code 0 = clean, 1 = violations found.
Personal redline words/IDs should be placed in `userdata/config/privacy_local_patterns.txt`
(one regex/literal per line, never committed to Git) so they are checked without leaking into source.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

UTF8_BOM = b"\xef\xbb\xbf"

FORBIDDEN_DIR_PREFIXES = (
    "userdata/",
    "runtime/",
    "private/",
    "archive/",
    "backups/",
    "logs/",
)

FORBIDDEN_EXTENSIONS = {
    ".db",
    ".db-wal",
    ".db-shm",
    ".sqlite",
    ".sqlite3",
    ".gguf",
    ".onnx",
    ".pth",
    ".breeze",
    ".key",
    ".pem",
    ".p12",
}

FORBIDDEN_BASENAMES = {
    "secrets.env",
    ".env",
    ".credentials.yaml",
    "debug-token.txt",
    "control-token.txt",
    "auth.json",
    "ecosystem.yaml",
    "persona.md",
}

# Patterns that must never appear in committed / released text files
SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("openai_or_dashscope_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("github_pat", re.compile(r"\b(ghp_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("bearer_real_token", re.compile(r"dfy_dbg_[A-Za-z0-9_-]{20,}")),
    ("onebot_real_token", re.compile(r"dfy_ob_[A-Za-z0-9_-]{20,}")),
    ("hardcoded_user_home", re.compile(r"[A-Za-z]:\\Users\\(?!<user>|USERNAME|example|YourName)[A-Za-z0-9._-]+", re.I)),
    ("hardcoded_legacy_hub", re.compile(r"D:[/\\]{1,2}dafeiyu-hub", re.I)),
    ("hardcoded_anaconda", re.compile(r"D:[/\\]{1,2}Anaconda", re.I)),
]

TEXT_EXTS = {
    ".py", ".js", ".mjs", ".cjs", ".ts", ".json", ".jsonc", ".yaml", ".yml",
    ".md", ".txt", ".html", ".css", ".toml", ".ps1", ".cmd", ".bat", ".sh", ".env",
}

MUST_NO_BOM_EXTS = {".py", ".js", ".mjs", ".md", ".yaml", ".yml", ".html", ".css", ".toml"}
MUST_HAVE_BOM_EXTS = {".ps1"}


def _load_local_redlines(root: Path) -> list[tuple[str, re.Pattern[str]]]:
    p = root / "userdata" / "config" / "privacy_local_patterns.txt"
    out: list[tuple[str, re.Pattern[str]]] = []
    if not p.is_file():
        return out
    for idx, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        out.append((f"local_redline_L{idx}", re.compile(re.escape(s), re.I)))
    return out


def _collect_files(root: Path, mode: str, target_dir: Path | None) -> list[tuple[str, Path]]:
    if mode == "staged":
        res = subprocess.run(
            ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR"],
            cwd=str(root),
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            raise RuntimeError(f"git diff --cached failed: {res.stderr.strip()}")
        items: list[tuple[str, Path]] = []
        for rel in res.stdout.splitlines():
            rel_norm = rel.strip().replace("\\", "/")
            if rel_norm:
                p = root / rel_norm
                if p.is_file():
                    items.append((rel_norm, p))
        return items

    scan_base = target_dir.resolve() if target_dir else root
    items = []
    skip_dirs = {".git", "__pycache__", ".pytest_cache", "node_modules"}
    if mode == "repo":
        skip_dirs.update({"userdata", "runtime", "dist", "build", ".venv", "venv"})
    for p in scan_base.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(scan_base).as_posix()
        parts = set(p.relative_to(scan_base).parts[:-1])
        if parts & skip_dirs:
            continue
        items.append((rel, p))
    return items


def scan(root: Path, mode: str = "repo", target_dir: Path | None = None) -> list[str]:
    violations: list[str] = []
    local_patterns = _load_local_redlines(root)
    all_patterns = SECRET_PATTERNS + local_patterns
    files = _collect_files(root, mode, target_dir)

    for rel, fp in files:
        rel_low = rel.lower()
        name_low = fp.name.lower()
        ext_low = fp.suffix.lower()

        # 1. Forbidden path checks
        for pref in FORBIDDEN_DIR_PREFIXES:
            if rel_low.startswith(pref):
                violations.append(f"[FORBIDDEN_DIR] {rel}")
                break
        if ext_low in FORBIDDEN_EXTENSIONS:
            violations.append(f"[FORBIDDEN_EXT] {rel}")
        if name_low in FORBIDDEN_BASENAMES and not rel_low.startswith("engine/templates/"):
            violations.append(f"[FORBIDDEN_FILE] {rel}")

        # Skip self-test and guard regex definitions from self-matching
        skip_content = rel_low in (
            "engine/scripts/privacy_guard.py",
            "engine/scripts/migrate_from_hub.py",
        ) or rel_low.startswith("tests/")

        try:
            raw = fp.read_bytes()
        except OSError as exc:
            violations.append(f"[READ_ERR] {rel}: {exc}")
            continue

        # 2. Encoding checks
        has_bom = raw.startswith(UTF8_BOM)
        if ext_low in MUST_HAVE_BOM_EXTS and not has_bom:
            violations.append(f"[ENCODING_MISSING_BOM] {rel} (.ps1 must be UTF-8 WITH BOM)")
        if ext_low in MUST_NO_BOM_EXTS and has_bom:
            violations.append(f"[ENCODING_UNEXPECTED_BOM] {rel} (must be UTF-8 without BOM)")

        if skip_content or ext_low not in TEXT_EXTS or len(raw) > 2_000_000:
            continue

        text = raw.decode("utf-8", errors="replace")
        for pname, regex in all_patterns:
            m = regex.search(text)
            if m:
                line_no = text.count("\n", 0, m.start()) + 1
                violations.append(f"[LEAK:{pname}] {rel}:{line_no}")

    return violations


def main() -> int:
    parser = argparse.ArgumentParser(description="DaFeiYu-Box privacy and encoding guard")
    parser.add_argument("--mode", choices=["repo", "staged", "release"], default="repo")
    parser.add_argument("--root", default="", help="Repository root override")
    parser.add_argument("--dir", default="", help="Target staging directory for release mode")
    args = parser.parse_args()

    root = Path(args.root).resolve() if args.root else Path(__file__).resolve().parents[2]
    target_dir = Path(args.dir).resolve() if args.dir else None

    try:
        violations = scan(root, mode=args.mode, target_dir=target_dir)
    except Exception as exc:
        print(f"privacy_guard ERROR: {exc}", file=sys.stderr)
        return 2

    if violations:
        print(f"privacy_guard FAILED ({len(violations)} violation(s)):")
        for v in violations[:50]:
            print(f"  - {v}")
        if len(violations) > 50:
            print(f"  ... and {len(violations) - 50} more")
        return 1

    print(f"privacy_guard PASS (mode={args.mode}, 0 violations)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
