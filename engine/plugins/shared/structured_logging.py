"""为 AstrBot 增加 JSONL 结构化日志；保留原有人类可读日志。"""

from __future__ import annotations

try:
    from . import box_runtime as _dfy_br
except ImportError:
    import importlib.util as _ilu, pathlib as _pl
    _br_spec = _ilu.spec_from_file_location("_dfy_box_runtime_shared", str(_pl.Path(__file__).resolve().with_name("box_runtime.py")))
    _dfy_br = _ilu.module_from_spec(_br_spec)
    _br_spec.loader.exec_module(_dfy_br)

import json
import logging
import re
from datetime import datetime
from pathlib import Path


LOG_PATH = _dfy_br.logs_dir() / "events.jsonl"
MAX_BYTES = 30 * 1024 * 1024
_SECRET = re.compile(
    r"(?i)(sk-[A-Za-z0-9_-]{8,}|Bearer\s+[A-Za-z0-9._~+/=-]{12,}|"
    r"(?:token|password|secret|jwt)[=:]\s*[^\s,;}]+)"
)
_SESSION = re.compile(r"(?:[\w.-]+:)?(?:FriendMessage|GroupMessage):[\w!@.-]+")
_BRACKET_MODULE = re.compile(r"^\[([^\]]{1,40})\]")
_ERROR_CODE = re.compile(r"\b(?:HTTP|ERR|E\d{2,}|[45]\d{2})\b")
_ELAPSED = re.compile(r"(?:耗时|elapsed|took)[=:：\s]+([0-9.]+)\s*(ms|秒|s)?", re.I)
_RETRY = re.compile(r"(?:retry|重试)[=:：\s]+(\d+)", re.I)


def _redact(text: str) -> str:
    return _SECRET.sub("[REDACTED]", text)


def _result(message: str, level: int) -> str:
    low = message.lower()
    if level >= logging.ERROR or any(
        word in low for word in ("failed", "failure", "失败", "异常", "traceback")
    ):
        return "error"
    if any(word in low for word in ("skip", "跳过", "dedup", "去重", "忽略")):
        return "skipped"
    if any(word in low for word in ("ok", "success", "成功", "sent", "已发送")):
        return "ok"
    return "info"


class JsonLineHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = _redact(record.getMessage())
            module = (record.name or "root").split(".")[-1]
            match = _BRACKET_MODULE.search(message)
            if match:
                module = match.group(1)
            session_match = _SESSION.search(message)
            elapsed_match = _ELAPSED.search(message)
            retry_match = _RETRY.search(message)
            item = {
                "ts": datetime.fromtimestamp(record.created).astimezone().isoformat(
                    timespec="milliseconds"
                ),
                "level": record.levelname,
                "module": module[:80],
                "logger": record.name[:120],
                "result": _result(message, record.levelno),
                "message": message[:8000],
            }
            if session_match:
                item["session"] = session_match.group(0)[:200]
            error_match = _ERROR_CODE.search(message)
            if error_match:
                item["error_code"] = error_match.group(0)
            if elapsed_match:
                try:
                    value = float(elapsed_match.group(1))
                    unit = (elapsed_match.group(2) or "ms").lower()
                    item["elapsed_ms"] = round(
                        value * 1000 if unit in ("s", "秒") else value, 2
                    )
                except ValueError:
                    pass
            if retry_match:
                item["retries"] = int(retry_match.group(1))
            if record.exc_info:
                item["exception"] = _redact(
                    logging.Formatter().formatException(record.exc_info)
                )[:8000]
            if LOG_PATH.is_file() and LOG_PATH.stat().st_size >= MAX_BYTES:
                rotated = LOG_PATH.with_suffix(".1.jsonl")
                rotated.unlink(missing_ok=True)
                LOG_PATH.replace(rotated)
            with LOG_PATH.open("a", encoding="utf-8") as fp:
                fp.write(
                    json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n"
                )
        except Exception:
            self.handleError(record)


_handler: JsonLineHandler | None = None


def install_json_logging() -> JsonLineHandler:
    global _handler
    if _handler is not None:
        return _handler
    root = logging.getLogger()
    marker = "dafeiyu_jsonl"
    for existing in root.handlers:
        if getattr(existing, "_dafeiyu_marker", None) == marker:
            _handler = existing  # type: ignore[assignment]
            return existing  # type: ignore[return-value]
    handler = JsonLineHandler()
    handler._dafeiyu_marker = marker  # type: ignore[attr-defined]
    root.addHandler(handler)
    _handler = handler
    return handler


def uninstall_json_logging() -> None:
    global _handler
    if _handler is None:
        return
    logging.getLogger().removeHandler(_handler)
    _handler.close()
    _handler = None
