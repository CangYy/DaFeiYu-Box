"""Windows Job Object process supervisor + Edge/Chrome App-mode window launcher."""

from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from engine.control_hub.ssot.manager import SSOTManager


_SUBPROC_FLAGS = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


class _WindowsJobObject:
    """Binds all child processes to a Windows Job Object with KILL_ON_JOB_CLOSE (zero orphans)."""

    def __init__(self) -> None:
        self._handle = None
        if os.name != "nt":
            return
        try:
            k32 = ctypes.windll.kernel32
            handle = k32.CreateJobObjectW(None, None)
            if not handle:
                return

            class IO_COUNTERS(ctypes.Structure):
                _fields_ = [(n, ctypes.c_uint64) for n in ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount", "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

            class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", ctypes.c_uint32),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", ctypes.c_uint32),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", ctypes.c_uint32),
                    ("SchedulingClass", ctypes.c_uint32),
                ]

            class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                    ("IoInfo", IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
            info.BasicLimitInformation.LimitFlags = 0x2000
            # JobObjectExtendedLimitInformation = 9
            ok = k32.SetInformationJobObject(handle, 9, ctypes.byref(info), ctypes.sizeof(info))
            if ok:
                self._handle = handle
            else:
                k32.CloseHandle(handle)
        except Exception:
            self._handle = None

    @property
    def active(self) -> bool:
        return bool(self._handle)

    def assign(self, pid: int) -> bool:
        if not self._handle or os.name != "nt":
            return False
        try:
            k32 = ctypes.windll.kernel32
            # PROCESS_SET_QUOTA | PROCESS_TERMINATE = 0x0101
            proc_h = k32.OpenProcess(0x0101, False, int(pid))
            if not proc_h:
                return False
            try:
                return bool(k32.AssignProcessToJobObject(self._handle, proc_h))
            finally:
                k32.CloseHandle(proc_h)
        except Exception:
            return False

    def close(self) -> None:
        if self._handle and os.name == "nt":
            try:
                ctypes.windll.kernel32.CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = None


@dataclass
class ManagedProc:
    name: str
    cmd: list[str]
    cwd: Path
    proc: subprocess.Popen[bytes] | None = None


class JobSupervisor:
    """Manages enabled DaFeiYu-Box child services cleanly under a single Job Object."""

    def __init__(self, mgr: SSOTManager):
        self.mgr = mgr
        self._lock = threading.Lock()
        self._job = _WindowsJobObject()
        self._procs: dict[str, ManagedProc] = {}

    def _python_bin(self) -> str:
        for cand in (
            self.mgr.paths.runtime_python_dir / "Scripts" / "python.exe",
            self.mgr.paths.runtime_python_dir / "python.exe",
        ):
            if cand.is_file():
                return str(cand)
        return sys.executable

    def _node_bin(self) -> str:
        for cand in (
            self.mgr.paths.snowluma_dir / "node.exe",
            Path.home() / "AppData" / "Local" / "Programs" / "nodejs" / "node.exe",
        ):
            if cand.is_file():
                return str(cand)
        return shutil.which("node") or "node"

    def _build_service_specs(self) -> dict[str, tuple[list[str], Path, dict[str, str]]]:
        cfg = self.mgr.load()
        p = self.mgr.paths
        specs: dict[str, tuple[list[str], Path, dict[str, str]]] = {}

        # 1. Local CPU retrieval (llama-swap)
        if cfg.models.slots.embedding.backend == "local_llama_swap" or cfg.models.slots.reranker.enabled:
            ls_exe = p.llama_dir / "llama-swap.exe"
            if ls_exe.is_file() and p.llama_swap_yaml.is_file():
                specs["llama"] = (
                    [str(ls_exe), "-config", str(p.llama_swap_yaml), "-listen", "127.0.0.1:11434", "-watch-config"],
                    p.llama_dir,
                    {},
                )

        # 2. Voice proxy (Breeze on-demand + SenseVoice ASR)
        if cfg.voice.mode == "local_breeze" or cfg.voice.asr_enabled:
            vp_script = p.engine / "voice_proxy" / "local_voice_server.py"
            if vp_script.is_file():
                specs["voice"] = ([self._python_bin(), str(vp_script)], p.root, {})

        # 3. Managed SnowLuma
        if cfg.protocol.mode == "managed_snowluma":
            sl_node = p.snowluma_dir / "node.exe"
            sl_entry = p.snowluma_dir / "index.mjs"
            if sl_node.is_file() and sl_entry.is_file():
                specs["snowluma"] = ([str(sl_node), str(sl_entry)], p.snowluma_dir, {})

        # 4. AstrBot core (invoked via python -m astrbot.cli so zero hardcoded .exe wrapper paths exist)
        py_bin = self._python_bin()
        if p.astrbot_data.is_dir() and Path(py_bin).is_file():
            marker = p.astrbot_dir / ".astrbot"
            if not marker.exists():
                try:
                    marker.touch()
                except OSError:
                    pass
            specs["astrbot"] = (
                [py_bin, "-m", "astrbot.cli", "run", "--port", str(cfg.hub.astrbot_http_port)],
                p.astrbot_dir,
                {},
            )

        # 5. Desktop Dual Pet Host (internal port 3093; bottom-right tray opens DaFeiYu-Box 3091!)
        if cfg.modules.desktop_pet.enabled:
            pet_entry = p.pet_app_dir / "lib" / "standalone.js"
            if pet_entry.is_file():
                pet_env: dict[str, str] = {
                    "DSH_HOME": str(p.pet_data_dir),
                    "DAFEIYU_HUB_PORT": str(cfg.hub.port),
                }
                if p.electron_exe.is_file():
                    pet_env["DSH_PET_ELECTRON_PATH"] = str(p.electron_exe)
                specs["pet"] = (
                    [self._node_bin(), "lib/standalone.js", "--port", str(cfg.modules.desktop_pet.pet_host_port)],
                    p.pet_app_dir,
                    pet_env,
                )

        return specs

    def _base_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["DAFEIYU_BOX_ROOT"] = str(self.mgr.paths.root)
        env["DAFEIYU_BOX_USERDATA"] = str(self.mgr.paths.userdata)
        env["PYTHONUTF8"] = "1"
        env.pop("ELECTRON_RUN_AS_NODE", None)
        ff = self.mgr.paths.ffmpeg_bin_dir
        if ff.is_dir():
            env["PATH"] = str(ff) + os.pathsep + env.get("PATH", "")
        return env

    def start_service(self, name: str) -> dict[str, Any]:
        specs = self._build_service_specs()
        if name not in specs:
            return {"ok": False, "service": name, "detail": "Not enabled or runtime binary not installed yet"}
        cmd, cwd, extra_env = specs[name]
        with self._lock:
            existing = self._procs.get(name)
            if existing and existing.proc and existing.proc.poll() is None:
                return {"ok": True, "service": name, "pid": existing.proc.pid, "status": "already_running"}
            log_dir = self.mgr.paths.logs_dir
            log_dir.mkdir(parents=True, exist_ok=True)
            out_f = (log_dir / f"{name}.out.log").open("ab")
            err_f = (log_dir / f"{name}.err.log").open("ab")
            proc_env = self._base_env()
            proc_env.update(extra_env)
            proc = subprocess.Popen(
                cmd,
                cwd=str(cwd),
                env=proc_env,
                stdout=out_f,
                stderr=err_f,
                creationflags=_SUBPROC_FLAGS,
            )
            self._job.assign(proc.pid)
            self._procs[name] = ManagedProc(name=name, cmd=cmd, cwd=cwd, proc=proc)
            return {"ok": True, "service": name, "pid": proc.pid, "status": "started"}

    def stop_service(self, name: str) -> dict[str, Any]:
        with self._lock:
            mp = self._procs.pop(name, None)
            if not mp or not mp.proc or mp.proc.poll() is not None:
                return {"ok": True, "service": name, "status": "not_running"}
            try:
                mp.proc.terminate()
                mp.proc.wait(timeout=8)
            except Exception:
                try:
                    mp.proc.kill()
                except Exception:
                    pass
            return {"ok": True, "service": name, "status": "stopped"}

    def start_all(self) -> list[dict[str, Any]]:
        results = []
        for svc in ("llama", "voice", "snowluma", "astrbot", "pet"):
            if svc in self._build_service_specs():
                results.append(self.start_service(svc))
        return results

    def restart_service(self, name: str) -> dict[str, Any]:
        if name == "all":
            self.stop_all(keep_job=True)
            time.sleep(0.5)
            return {"ok": True, "restarted": self.start_all()}
        self.stop_service(name)
        time.sleep(0.4)
        return self.start_service(name)

    def stop_all(self, keep_job: bool = False) -> None:
        for name in list(self._procs.keys()):
            self.stop_service(name)
        if not keep_job:
            self._job.close()


def open_hub_window(url: str, prefer_app_window: bool = True) -> str:
    """Open 3091 UI in Edge/Chrome --app borderless mode (0MB Electron overhead), falling back to browser."""
    if prefer_app_window and os.name == "nt":
        candidates = [
            Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
            Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
            Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
            Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
        ]
        for exe in candidates:
            if exe.is_file():
                try:
                    subprocess.Popen(
                        [str(exe), f"--app={url}", "--window-size=1360,860"],
                        creationflags=_SUBPROC_FLAGS,
                    )
                    return f"app_window:{exe.name}"
                except Exception:
                    pass
        which_edge = shutil.which("msedge") or shutil.which("chrome")
        if which_edge:
            subprocess.Popen([which_edge, f"--app={url}"], creationflags=_SUBPROC_FLAGS)
            return f"app_window:{Path(which_edge).name}"
    webbrowser.open(url)
    return "default_browser"
