#!/usr/bin/env python3
"""Unified CLI for DaFeiYu-Box: doctor | compile | status | setup | install-pack | install-hooks | hub | launch | privacy | build-release."""

from __future__ import annotations

import argparse
import json
import stat
import sys
from pathlib import Path

_BOX_ROOT = Path(__file__).resolve().parents[2]
if str(_BOX_ROOT) not in sys.path:
    sys.path.insert(0, str(_BOX_ROOT))

from engine.control_hub.health import get_ports_health, run_doctor
from engine.control_hub.ssot.manager import SSOTManager
from engine.scripts.build_release import build_release
from engine.scripts.install_pack import install_pack, list_packs
from engine.scripts.privacy_guard import scan as privacy_scan
from engine.scripts.setup import sync_plugins_to_runtime


def _install_git_precommit_hook(root: Path) -> Path:
    hooks_dir = root / ".git" / "hooks"
    if not (root / ".git").is_dir():
        raise RuntimeError(f"Not a git repository: {root}")
    hooks_dir.mkdir(parents=True, exist_ok=True)
    hook_path = hooks_dir / "pre-commit"
    hook_body = (
        "#!/usr/bin/env sh\n"
        "# DaFeiYu-Box mandatory privacy & encoding pre-commit gate\n"
        "set -e\n"
        "PY=\"runtime/python/Scripts/python.exe\"\n"
        "if [ ! -x \"$PY\" ]; then\n"
        "  PY=\"python\"\n"
        "fi\n"
        "echo \"[DaFeiYu-Box] Running privacy_guard on staged files...\"\n"
        "\"$PY\" engine/scripts/privacy_guard.py --mode staged\n"
    )
    hook_path.write_text(hook_body, encoding="utf-8", newline="\n")
    try:
        hook_path.chmod(hook_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    except OSError:
        pass
    return hook_path


def main() -> int:
    parser = argparse.ArgumentParser(prog="dfy-box", description="DaFeiYu-Box Unified CLI")
    parser.add_argument(
        "command",
        choices=["status", "doctor", "compile", "setup", "install-pack", "install-hooks", "privacy", "build-release", "hub", "launch"],
    )
    parser.add_argument("target", nargs="?", default="", help="Optional sub-target (e.g. pack id for install-pack)")
    parser.add_argument("--root", default="", help="Optional box root directory")
    parser.add_argument("--port", type=int, default=0, help="Optional Hub port override (for hub/launch)")
    parser.add_argument("--hub-only", action="store_true", help="Launch only the Control Hub without child bots")
    parser.add_argument("--no-browser", action="store_true", help="Do not auto-open browser window")
    parser.add_argument("--list", action="store_true", dest="do_list", help="List optional packs (for install-pack)")
    parser.add_argument("--dry-run", action="store_true", help="Preview action without writing files")
    parser.add_argument("--no-mirror", action="store_true", help="Disable domestic mirror rewrite (for install-pack)")
    parser.add_argument("--force", action="store_true", help="Force re-download (for install-pack)")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print JSON output")
    args = parser.parse_args()

    root = Path(args.root).resolve() if args.root else Path(__file__).resolve().parents[2]
    mgr = SSOTManager(root_override=root)

    if args.command == "status":
        res = get_ports_health(mgr.load())
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "doctor":
        res = run_doctor(mgr.paths, mgr.load(), mgr.secrets)
        if args.as_json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            s = res["summary"]
            print(f"DaFeiYu-Box Doctor: {s['pass']}/{s['total']} PASS, {s['warn']} WARN, {s['fail']} FAIL")
            for c in res["checks"]:
                print(f"  [{c['status']:4s}] {c['name']} - {c['detail']}")
        return 0 if res["summary"]["fail"] == 0 else 1

    if args.command == "compile":
        mgr.ensure_initialized()
        res = mgr.compiler.compile_all(mgr.load())
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "setup":
        synced = sync_plugins_to_runtime(root, dry_run=False)
        mgr.ensure_initialized()
        comp = mgr.compiler.compile_all(mgr.load())
        print(json.dumps({"plugins_synced": synced, "compile": comp}, ensure_ascii=False, indent=2))
        return 0

    if args.command == "install-pack":
        if args.do_list or not args.target:
            packs = list_packs(root)
            if args.as_json:
                print(json.dumps(packs, ensure_ascii=False, indent=2))
            else:
                print("DaFeiYu-Box 可选扩展包清单:")
                for p in packs:
                    gpu_tag = f"需独显>={p['min_vram_gb']}GB" if p["requires_gpu"] else "零显卡可跑"
                    hp_tag = " [高权限·默认关闭]" if p["high_privilege"] else ""
                    st = "已就绪" if p["fully_installed"] else f"{p['assets_installed']}/{p['assets_total']} 资产已装"
                    print(f"  - {p['id']:20s} | {st:10s} | 约 {p['estimated_size_mb']:4d}MB | {gpu_tag}{hp_tag}")
                    print(f"    {p['name']}")
            return 0
        res = install_pack(
            root,
            args.target,
            use_mirror=not args.no_mirror,
            dry_run=args.dry_run,
            force=args.force,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "install-hooks":
        hp = _install_git_precommit_hook(root)
        print(f"Installed Git pre-commit privacy hook: {hp}")
        return 0

    if args.command == "privacy":
        vs = privacy_scan(root, mode="repo")
        if vs:
            print("PRIVACY FAIL:", "\n  ".join(vs))
            return 1
        print("PRIVACY PASS (0 violations)")
        return 0

    if args.command == "build-release":
        res = build_release(root)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "hub":
        import os
        from engine.control_hub.app import main as hub_main

        if args.port:
            os.environ["DAFEIYU_HUB_PORT"] = str(args.port)
        hub_main()
        return 0

    if args.command == "launch":
        from engine.launcher.app_launcher import main as launch_main

        argv = [sys.argv[0]]
        if args.port:
            argv.extend(["--port", str(args.port)])
        if args.hub_only:
            argv.append("--hub-only")
        if args.no_browser:
            argv.append("--no-browser")
        sys.argv = argv
        return launch_main()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
