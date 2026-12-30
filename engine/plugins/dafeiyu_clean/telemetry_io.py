"""大肥鱼遥测落盘模块（Wave 4 外提自 dafeiyu_clean/main.py）：
- append_turn_trace: 轮次分层日志 upsert 写入 logs/turn-trace.jsonl
- record_model_usage: 模型 token 用量追加写入 logs/model-usage.jsonl
"""

from __future__ import annotations

from collections import deque
import json
import logging
import os
import threading
import time
from pathlib import Path

logger = logging.getLogger("astrbot")

# turn-trace.jsonl 体积护栏：正常单步轮 O(1) 追加；超过上限才原子裁剪保留最新 600 条
_TRACE_MAX_LINES = 600
_TRACE_TRIM_HIGH_WATER = 720
_TRACE_UPSERT_SCAN_TAIL = 120
_TRACE_SIZE_TRIM_BYTES = 1536 * 1024  # 1.5 MB
_RECENT_TRACE_IDS: deque[str] = deque(maxlen=256)
_RECENT_TRACE_ID_SET: set[str] = set()

USAGE_PROVIDER_MAP = {
    "dashscope/qwen3.8-flash": "judge",
    "dashscope/deepseek-v4.1-flash-1214-router": "judge",
    "deepseek/deepseek-flash-judge-low": "judge",
    "dashscope/qwen3.8-flash-chat": "chat",
    "dashscope/qwen4-max-chat": "chat",
    "dashscope/deepseek-v4-pro-chat": "chat",
    "dashscope/deepseek-v4.1-flash-1214-chat": "chat",
    "deepseek/deepseek-flash": "chat",
    "dashscope/qwen4-max": "diary",
    "dashscope/deepseek-v4.1-flash-1214": "memory",
    "dashscope/deepseek-v4.1-flash-1214-memory": "memory",
    "dashscope/deepseek-v4-pro-memory": "memory",
    "dashscope/deepseek-v4.1-flash-1214-selfreflection-high": "self",
    "deepseek/deepseek-flash-selfreflection-high": "self",
    "dashscope/qwen4-35b-a3b-vision": "vision",
    "dashscope/qwen4-max-vision": "vision",
    "dashscope/deepseek-v4.1-flash-1214-vision": "vision",
}


def _remember_trace_id(rid: str) -> None:
    if not rid or rid in _RECENT_TRACE_ID_SET:
        return
    if len(_RECENT_TRACE_IDS) >= _RECENT_TRACE_IDS.maxlen:
        evicted = _RECENT_TRACE_IDS.popleft()
        _RECENT_TRACE_ID_SET.discard(evicted)
    _RECENT_TRACE_IDS.append(rid)
    _RECENT_TRACE_ID_SET.add(rid)


def _atomic_write_lines(trace_path: Path, lines: list[str]) -> None:
    tmp = trace_path.with_name(
        f"{trace_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tmp.replace(trace_path)


def append_turn_trace(record: dict, trace_path: Path, lock: threading.Lock) -> None:
    """写入或按 id 原地更新轮次追踪记录（新轮 O(1) 追加，同轮多步更新原地合并，定期按上限裁剪防膨胀）。"""
    try:
        trace_path.parent.mkdir(parents=True, exist_ok=True)
        rid = str(record.get("id") or "")
        line = json.dumps(record, ensure_ascii=False)
        with lock:
            # 仅当本进程刚写过同 rid（工具调用分步发出）时才读文件做原地合并，避免每轮全量读盘
            if rid and rid in _RECENT_TRACE_ID_SET and trace_path.exists():
                lines = trace_path.read_text(encoding="utf-8", errors="replace").splitlines()
                match_idx = -1
                scan_floor = max(-1, len(lines) - _TRACE_UPSERT_SCAN_TAIL - 1)
                for idx in range(len(lines) - 1, scan_floor, -1):
                    cand = lines[idx]
                    if rid not in cand:
                        continue
                    try:
                        parsed = json.loads(cand)
                        if isinstance(parsed, dict) and str(parsed.get("id") or "") == rid:
                            match_idx = idx
                            break
                    except Exception:
                        continue
                if match_idx >= 0:
                    lines[match_idx] = line
                    if len(lines) > _TRACE_TRIM_HIGH_WATER:
                        lines = lines[-_TRACE_MAX_LINES:]
                    _atomic_write_lines(trace_path, lines)
                    return

            with trace_path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
            _remember_trace_id(rid)

            # 文件体积超 1.5 MB 时执行一次滞回裁剪，保持 turn-trace.jsonl 长期轻快
            try:
                if trace_path.stat().st_size > _TRACE_SIZE_TRIM_BYTES:
                    lines = trace_path.read_text(encoding="utf-8", errors="replace").splitlines()
                    if len(lines) > _TRACE_TRIM_HIGH_WATER:
                        _atomic_write_lines(trace_path, lines[-_TRACE_MAX_LINES:])
            except OSError:
                pass
    except Exception as exc:  # noqa: BLE001
        logger.debug("[dafeiyu_clean] 写入轮次追踪日志失败：%s", exc)


def record_model_usage(provider_id: str, usage, usage_path: Path, lock: threading.Lock) -> None:
    """按 provider 归类将 token 消耗追加到 logs/model-usage.jsonl。"""
    bucket = USAGE_PROVIDER_MAP.get(str(provider_id or ""))
    if not bucket or usage is None:
        return
    try:
        row = {
            "ts": time.time(),
            "provider": provider_id,
            "model": bucket,
            "input_other": int(getattr(usage, "input_other", 0) or 0),
            "input_cached": int(getattr(usage, "input_cached", 0) or 0),
            "output": int(getattr(usage, "output", 0) or 0),
        }
        if row["input_other"] + row["input_cached"] + row["output"] <= 0:
            return
        usage_path.parent.mkdir(parents=True, exist_ok=True)
        with lock:
            with usage_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception as exc:  # noqa: BLE001
        logger.debug("[dafeiyu_clean] 用量记账失败：%s", exc)
