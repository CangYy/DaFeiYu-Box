"""Single-entry black-box launcher for DaFeiYu-Box (Mutex + 3091 Hub + Job Object + optional Tray)."""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import os
import signal
import sys
import threading
import time
from pathlib import Path

_BOX_ROOT = Path(__file__).resolve().parents[2]
if str(_BOX_ROOT) not in sys.path:
    sys.path.insert(0, str(_BOX_ROOT))

import uvicorn

from engine.control_hub.app import create_app
from engine.control_hub.balance_refresher import start_balance_auto_refresher
from engine.control_hub.ssot.manager import SSOTManager
from engine.launcher.job_supervisor import JobSupervisor, open_hub_window


def _acquire_single_instance_mutex(root: Path, port: int = 3091):
    if os.name != "nt":
        return None
    key = f"{str(root.resolve()).lower()}:{int(port)}"
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]
    name = f"Local\\DaFeiYuBoxLauncher_{digest}"
    k32 = ctypes.windll.kernel32
    handle = k32.CreateMutexW(None, False, name)
    ERROR_ALREADY_EXISTS = 183
    if k32.GetLastError() == ERROR_ALREADY_EXISTS:
        if handle:
            k32.CloseHandle(handle)
        return False
    return handle


def _start_optional_tray(url: str, port: int, prefer_app: bool, on_quit) -> None:
    try:
        import pystray
        from PIL import Image, ImageDraw
    except Exception:
        return

    img = Image.new("RGB", (64, 64), (22, 32, 52))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([6, 6, 58, 58], radius=14, fill=(79, 156, 255))
    draw.ellipse([20, 20, 44, 44], fill=(240, 248, 255))

    def _open(_icon, _item):
        open_hub_window(url, prefer_app_window=prefer_app)

    def _exit(icon, _item):
        icon.stop()
        on_quit()

    menu = pystray.Menu(
        pystray.MenuItem(f"打开 {port} 控制与调试中心", _open, default=True),
        pystray.MenuItem("退出 DaFeiYu-Box（停止全部子服务）", _exit),
    )
    icon = pystray.Icon("DaFeiYu-Box", img, f"DaFeiYu-Box ({port})", menu)
    threading.Thread(target=icon.run, daemon=True).start()


def main() -> int:
    parser = argparse.ArgumentParser(description="DaFeiYu-Box Single-Entry Launcher")
    parser.add_argument("--no-browser", action="store_true", help="Do not auto-open the Control Hub UI window")
    parser.add_argument("--hub-only", action="store_true", help="Start only the Control Hub without child bots")
    parser.add_argument("--port", type=int, default=0, help="Override Control Hub port")
    args = parser.parse_args()

    mgr = SSOTManager()
    cfg = mgr.load()
    port = int(args.port or os.environ.get("DAFEIYU_HUB_PORT") or cfg.hub.port)
    url = f"http://127.0.0.1:{port}/"

    mutex = _acquire_single_instance_mutex(mgr.paths.root, port)
    if mutex is False:
        print(f"DaFeiYu-Box is already running on port {port}; opening {url}")
        if not args.no_browser:
            open_hub_window(url, prefer_app_window=cfg.hub.prefer_app_window)
        return 0

    if mgr.is_initialized():
        mgr.compiler.compile_all(cfg)

    supervisor = JobSupervisor(mgr)
    app = create_app(root_override=mgr.paths.root, service_restart_hook=supervisor.restart_service, active_port=port)
    balance_stop_evt = start_balance_auto_refresher(mgr.paths, mgr.secrets, interval_sec=300.0)

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="info"))

    def _shutdown(*_a):
        balance_stop_evt.set()
        server.should_exit = True
        supervisor.stop_all()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    if not args.hub_only and mgr.is_initialized():
        started = supervisor.start_all()
        print(f"[DaFeiYu-Box] Started managed services: {started}")

    if not args.no_browser and cfg.hub.auto_open_browser:
        def _delayed_open():
            time.sleep(1.2)
            open_hub_window(url, prefer_app_window=cfg.hub.prefer_app_window)

        threading.Thread(target=_delayed_open, daemon=True).start()

    # When desktop_pet is enabled, the desktop pet helper provides the bottom-right tray icon (opening this 3091 hub)
    if args.hub_only or not cfg.modules.desktop_pet.enabled:
        _start_optional_tray(url, port, cfg.hub.prefer_app_window, on_quit=_shutdown)

    try:
        server.run()
    finally:
        balance_stop_evt.set()
        supervisor.stop_all()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
