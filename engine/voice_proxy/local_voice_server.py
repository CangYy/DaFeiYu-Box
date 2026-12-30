from __future__ import annotations

import atexit
import io
import json
import logging
import os
import re
import signal
import socket
import struct
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from typing import Any

import psutil
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def _resolve_box_root() -> Path:
    env_r = os.environ.get("DAFEIYU_BOX_ROOT", "").strip()
    if env_r:
        return Path(env_r).resolve()
    return Path(__file__).resolve().parents[2]


ROOT = _resolve_box_root()
USERDATA_DIR = Path(os.environ.get("DAFEIYU_BOX_USERDATA", str(ROOT / "userdata"))).resolve()
RUNTIME_DIR = ROOT / "runtime"
VOICE_PROXY_CONFIG_PATH = Path(
    os.environ.get("DAFEIYU_VOICE_CONFIG", str(RUNTIME_DIR / "voice" / "voice_proxy_config.json"))
).resolve()
_PROXY_CFG_CACHE: dict[str, Any] = {"cfg": {}, "mtime": -1.0}


def _load_voice_proxy_config() -> dict[str, Any]:
    try:
        if VOICE_PROXY_CONFIG_PATH.is_file():
            mt = VOICE_PROXY_CONFIG_PATH.stat().st_mtime
            if mt != _PROXY_CFG_CACHE["mtime"]:
                raw = json.loads(VOICE_PROXY_CONFIG_PATH.read_text(encoding="utf-8-sig"))
                if isinstance(raw, dict):
                    _PROXY_CFG_CACHE["cfg"] = raw
                    _PROXY_CFG_CACHE["mtime"] = mt
    except Exception:
        pass
    return _PROXY_CFG_CACHE["cfg"]


_INIT_VP = _load_voice_proxy_config()
BREEZE_PORT = int(_INIT_VP.get("breeze_port", 8138))
BREEZE_URL = f"http://127.0.0.1:{BREEZE_PORT}/v1/audio/speech"
BREEZE_EXE = Path(_INIT_VP.get("breeze_exe", str(RUNTIME_DIR / "voice" / "tts" / "breeze-server.exe")))
BREEZE_DIR = BREEZE_EXE.parent
BREEZE_MODEL = Path(_INIT_VP.get("breeze_model", str(RUNTIME_DIR / "voice" / "models" / "breeze-tts-2-q8_0.gguf")))
BREEZE_VOICES = Path(_INIT_VP.get("voices_dir", str(USERDATA_DIR / "voices")))
BREEZE_IDLE_DAY_SECONDS = float(_INIT_VP.get("breeze_idle_unload_sec", 12.0))
BREEZE_IDLE_NIGHT_SECONDS = float(_INIT_VP.get("breeze_idle_unload_sec", 12.0))
BREEZE_IDLE_SECONDS = BREEZE_IDLE_NIGHT_SECONDS
BREEZE_START_TIMEOUT = float(_INIT_VP.get("breeze_start_timeout_sec", 180.0))
OLLAMA_BASE_URL = os.environ.get(
    "DAFEIYU_OLLAMA_BASE_URL",
    str(_INIT_VP.get("llama_swap_base_url", "http://127.0.0.1:11434")),
).strip().rstrip("/")
OLLAMA_PROTECTED_MODELS = tuple(
    _INIT_VP.get("protected_models", ("bge-m3", "qwen3-embedding", "bge-reranker", "qwen3-reranker", "reranker"))
)
OLLAMA_PS_TIMEOUT = 2.0
OLLAMA_UNLOAD_TIMEOUT = 4.0
OLLAMA_UNLOAD_SETTLE_SECONDS = 0.3
OLLAMA_UNLOAD_VERIFY_SECONDS = 8.0
CLOUD_TTS_CONFIG_PATH = VOICE_PROXY_CONFIG_PATH
CMD_CONFIG_PATH = RUNTIME_DIR / "astrbot" / "data" / "cmd_config.json"
USAGE_LOG_PATH = USERDATA_DIR / "logs" / "model-usage.jsonl"
LAST_ASR_META_PATH = Path(_INIT_VP.get("asr_meta_path", str(USERDATA_DIR / "logs" / "last-asr-meta.json")))
ASR_MAX_CONCURRENCY = 2
ASR_MAX_UPLOAD_BYTES = 25 * 1024 * 1024
ASR_MAX_DURATION_SECONDS = 300
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_ASR_SEM = threading.Semaphore(ASR_MAX_CONCURRENCY)
_SUBPROC_FLAGS = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def current_breeze_idle_seconds() -> float:
    """动态读取 voice_proxy_config.json 空闲卸载秒数（默认 12 秒自动卸载 Breeze 释放显存）。"""
    cfg = _load_voice_proxy_config()
    try:
        return max(3.0, float(cfg.get("breeze_idle_unload_sec", BREEZE_IDLE_DAY_SECONDS)))
    except Exception:
        return BREEZE_IDLE_DAY_SECONDS


STATE_PATH = RUNTIME_DIR / "astrbot" / "data" / "plugin_data" / "astrbot_plugin_fish_heart" / "state.json"
FFMPEG = RUNTIME_DIR / "ffmpeg" / "bin" / "ffmpeg.exe"
_ASR_DIR = Path(_INIT_VP.get("asr_dir", str(RUNTIME_DIR / "voice" / "asr")))
ASR = _ASR_DIR / "sherpa-onnx-offline.exe"
ASR_MODEL = _ASR_DIR / "model.int8.onnx"
ASR_TOKENS = _ASR_DIR / "tokens.txt"

ACTION_RE = re.compile(
    r"(（[^）]{1,80}）|\([^)]{1,80}\)|【[^】]{1,80}】|\[[^\]]{1,80}\]|"
    r"［[^］]{1,80}］|\*[^*]{1,80}\*|＊[^＊]{1,80}＊)",
    re.DOTALL,
)

VOICE_TAGS = ("[笑]", "[轻笑]", "[叹气]", "[哈欠]", "[耳语]", "[清嗓子]", "[咳嗽]")
VOICE_TAG_RE = re.compile(r"^\s*(\[[^\]\r\n]{1,12}\])\s*")
TAG_INSTRUCTIONS = {
    "[哈欠]": "Speak drowsily and slowly, with a soft, tired voice, as if just woken up; let a natural yawn show at the start.",
    "[耳语]": "Speak in a soft, close whisper throughout. Keep the volume consistently low and intimate from beginning to end. Do not raise your voice, add strong emphasis, or increase volume at the end of a sentence, including closing lines or goodbyes.",
    "[笑]": "Speak with a warm, natural laugh; keep it light and unforced.",
    "[轻笑]": "Speak with a soft, natural chuckle; keep it restrained.",
    "[叹气]": "Speak with a soft sigh, a little tired or reluctant.",
    "[清嗓子]": "Clear the throat softly, then speak clearly.",
    "[咳嗽]": "Give a soft cough, then speak.",
}

TAG_INSTRUCTIONS_ZH = {
    "[哈欠]": "带着刚睡醒的困倦感，语速放慢，声音软而轻，开头自然带一点哈欠气息。",
    "[耳语]": "全程贴近耳边轻声耳语，音量始终轻柔低沉亲密，不要在句尾提高音量。",
    "[笑]": "带着温暖自然的笑意开口，语调轻松舒展，不刻意。",
    "[轻笑]": "带着克制柔和的一点轻笑说话，亲近自然。",
    "[叹气]": "先轻轻叹一口气，带着一点点无奈或疲惫，语速放柔。",
    "[清嗓子]": "先轻轻清一下嗓子，再自然清晰地开口说话。",
    "[咳嗽]": "轻轻咳一下，再接着自然说话。",
}

_CLOUD_TTS_LOCK = threading.Lock()
_CLOUD_TTS_STATS = {
    "synth_count": 0,
    "total_ms": 0.0,
    "fallback_count": 0,
    "last_error": "",
    "last_model": "",
}
_DASHSCOPE_KEY_CACHE = {"key": "", "mtime": 0.0}
_CLOUD_CFG_CACHE = {"cfg": {}, "mtime": 0.0}


def _load_cloud_tts_config() -> dict:
    try:
        st = CLOUD_TTS_CONFIG_PATH.stat()
        if st.st_mtime != _CLOUD_CFG_CACHE["mtime"]:
            data = json.loads(CLOUD_TTS_CONFIG_PATH.read_text(encoding="utf-8-sig"))
            _CLOUD_CFG_CACHE["cfg"] = data if isinstance(data, dict) else {}
            _CLOUD_CFG_CACHE["mtime"] = st.st_mtime
    except OSError:
        _CLOUD_CFG_CACHE["cfg"] = {}
        _CLOUD_CFG_CACHE["mtime"] = 0.0
    except Exception:
        pass
    return dict(_CLOUD_CFG_CACHE["cfg"])


def _load_dashscope_api_key() -> str:
    env_key = (os.environ.get("DASHSCOPE_API_KEY") or "").strip()
    if env_key:
        return env_key
    try:
        st = CMD_CONFIG_PATH.stat()
        if st.st_mtime == _DASHSCOPE_KEY_CACHE["mtime"] and _DASHSCOPE_KEY_CACHE["key"]:
            return _DASHSCOPE_KEY_CACHE["key"]
        cfg = json.loads(CMD_CONFIG_PATH.read_text(encoding="utf-8-sig"))
        found = ""
        for bucket in ("provider_sources", "provider"):
            for item in (cfg.get(bucket) or []):
                if not isinstance(item, dict):
                    continue
                pid = str(item.get("id") or "").lower()
                base = str(item.get("api_base") or "").lower()
                if "dashscope" in pid or "dashscope.aliyuncs.com" in base:
                    raw = item.get("key") or item.get("api_key")
                    if isinstance(raw, list) and raw:
                        found = str(raw[0]).strip()
                    elif isinstance(raw, str) and raw.strip():
                        found = raw.strip()
                    if found:
                        break
            if found:
                break
        _DASHSCOPE_KEY_CACHE["key"] = found
        _DASHSCOPE_KEY_CACHE["mtime"] = st.st_mtime
        return found
    except Exception:
        return _DASHSCOPE_KEY_CACHE.get("key", "")


def affect_instruction_zh(affect: dict, tag: str = "") -> str:
    if tag and tag in TAG_INSTRUCTIONS_ZH:
        return TAG_INSTRUCTIONS_ZH[tag]
    last_woken = float(affect.get("last_woken_ts", 0) or 0)
    if last_woken > 0 and 0 <= time.time() - last_woken < 300:
        return TAG_INSTRUCTIONS_ZH["[哈欠]"]
    mode = affect.get("mode", "calm")
    if mode in {"angry", "生气"}:
        return "语速放慢、声音沉一点，带着克制但不尖锐的小脾气。"
    if mode in {"wronged", "委屈"}:
        return "声音放轻放慢，带着一点点小委屈。"
    if mode in {"afraid", "害怕"}:
        return "轻声试探着慢慢说，带着一点小心翼翼。"
    if mode in {"avoidant", "avoid", "回避"}:
        return "简短平淡、微微冷一点的口吻。"
    if affect.get("fatigue", 0) >= 62:
        return "略带倦意，软软地放慢语速说。"
    if affect.get("joy", 0) >= 78:
        return "带着轻快温暖的笑意，自然放松地说。"
    if affect.get("intimacy", 0) >= 72:
        return "温柔亲密，像贴近身边撒娇又宠着人的姐姐口吻，语速舒缓自然。"
    if affect.get("stress", 0) >= 42:
        return "稍微有点急促和紧绷的口吻。"
    return "自然放松、温暖清晰的日常聊天口吻，语速舒缓。"


def _record_tts_usage(model: str, chars: int, elapsed_ms: float) -> None:
    try:
        USAGE_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        row = {
            "ts": time.time(),
            "provider": f"dashscope/{model}",
            "model": model,
            "role": "tts",
            "input_other": int(chars),
            "input_cached": 0,
            "output": 0,
            "chars": int(chars),
            "elapsed_ms": round(float(elapsed_ms), 1),
        }
        with USAGE_LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


def cloud_tts_status() -> dict:
    cfg = _load_cloud_tts_config()
    with _CLOUD_TTS_LOCK:
        cnt = _CLOUD_TTS_STATS["synth_count"]
        avg = (_CLOUD_TTS_STATS["total_ms"] / cnt) if cnt else 0.0
        return {
            "enabled": bool(cfg.get("enabled")),
            "provider": str(cfg.get("provider") or "dashscope"),
            "model": str(cfg.get("model") or ""),
            "voice_ready": bool(cfg.get("voice_id")),
            "synth_count": cnt,
            "avg_ms": round(avg, 1),
            "fallback_count": _CLOUD_TTS_STATS["fallback_count"],
            "last_error": _CLOUD_TTS_STATS["last_error"],
        }


def synth_cloud_dashscope(
    text: str,
    *,
    tag: str,
    affect: dict,
    explicit_instructions: str | None = None,
) -> tuple[bytes | None, str, float]:
    """优先走百炼 CosyVoice v3.5-flash 克隆音色合成 24kHz WAV（0 本地显存、~1s 出声）。"""
    cfg = _load_cloud_tts_config()
    if not cfg.get("enabled"):
        return None, "disabled", 0.0
    model = str(cfg.get("model") or "").strip()
    voice_id = str(cfg.get("voice_id") or "").strip()
    if not model or not voice_id:
        return None, "missing_model_or_voice", 0.0
    api_key = _load_dashscope_api_key()
    if not api_key:
        return None, "missing_api_key", 0.0
    try:
        import dashscope  # type: ignore
        from dashscope.audio.tts_v2 import AudioFormat, SpeechSynthesizer  # type: ignore
    except Exception as exc:  # noqa: BLE001
        return None, f"dashscope_import:{exc}", 0.0

    instr = (explicit_instructions or "").strip() or affect_instruction_zh(affect, tag)
    t0 = time.monotonic()
    try:
        dashscope.api_key = api_key
        syn = SpeechSynthesizer(
            model=model,
            voice=voice_id,
            format=AudioFormat.WAV_24000HZ_MONO_16BIT,
            instruction=instr,
        )
        audio = syn.call(text)
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        if not audio or len(audio) < 44:
            raise RuntimeError("empty_audio")
        wav = fix_wav_header(bytes(audio))
        with _CLOUD_TTS_LOCK:
            _CLOUD_TTS_STATS["synth_count"] += 1
            _CLOUD_TTS_STATS["total_ms"] += elapsed_ms
            _CLOUD_TTS_STATS["last_error"] = ""
            _CLOUD_TTS_STATS["last_model"] = model
        _record_tts_usage(model, len(text), elapsed_ms)
        logging.info(
            "CloudTTS ok model=%s tag=%s chars=%d ms=%.0f bytes=%d",
            model,
            tag or "-",
            len(text),
            elapsed_ms,
            len(wav),
        )
        return wav, "", elapsed_ms
    except Exception as exc:  # noqa: BLE001
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        err = f"{type(exc).__name__}: {str(exc)[:180]}"
        with _CLOUD_TTS_LOCK:
            _CLOUD_TTS_STATS["fallback_count"] += 1
            _CLOUD_TTS_STATS["last_error"] = err
        logging.warning("CloudTTS failed (%s) in %.0fms; falling back to local Breeze", err, elapsed_ms)
        return None, err, elapsed_ms


# ── 常驻内存 SenseVoice ASR 单例（0 显存，纯 CPU ~70-150ms 解码 + 情绪/副语言事件识别）──
_ASR_MODEL_LOCK = threading.Lock()
_ASR_RECOGNIZER: Any = None
_ASR_LOAD_FAILED = False
_ASR_STATS = {"count": 0, "total_ms": 0.0, "mode": "unloaded"}

_EMOTION_ZH = {
    "HAPPY": "笑意开心",
    "SAD": "有点低落",
    "ANGRY": "带点生气急躁",
    "FEARFUL": "有点紧张不安",
    "SURPRISED": "惊讶",
    "DISGUSTED": "嫌弃无奈",
}
_EVENT_ZH = {
    "Laughter": "带着笑声",
    "Crying": "带着哭腔",
    "Sigh": "轻轻叹了口气",
    "Applause": "背景有掌声",
    "BGM": "背景有音乐",
    "Cough": "轻轻咳了一下",
}


def _clean_sv_token(raw: str) -> str:
    return re.sub(r"[<|>]", "", str(raw or "")).strip()


def _get_resident_asr():
    global _ASR_RECOGNIZER, _ASR_LOAD_FAILED
    if _ASR_RECOGNIZER is not None:
        return _ASR_RECOGNIZER
    if _ASR_LOAD_FAILED:
        return None
    with _ASR_MODEL_LOCK:
        if _ASR_RECOGNIZER is not None:
            return _ASR_RECOGNIZER
        if _ASR_LOAD_FAILED:
            return None
        try:
            import sherpa_onnx  # type: ignore

            t0 = time.monotonic()
            _ASR_RECOGNIZER = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=str(ASR_MODEL),
                tokens=str(ASR_TOKENS),
                language="zh",
                use_itn=True,
                num_threads=4,
                provider="cpu",
            )
            _ASR_STATS["mode"] = "resident_onnx"
            logging.info("Resident SenseVoice ASR loaded in %.0fms (CPU, 0 VRAM)", (time.monotonic() - t0) * 1000.0)
            return _ASR_RECOGNIZER
        except Exception as exc:  # noqa: BLE001
            _ASR_LOAD_FAILED = True
            _ASR_STATS["mode"] = "cli_fallback"
            logging.warning("Resident sherpa_onnx load failed (%s), will fallback to CLI", exc)
            return None


def _decode_audio_to_float32(file_bytes: bytes) -> tuple[Any, int]:
    """优先内存直解 WAV/FLAC/OGG，其它格式走 ffmpeg 内存管道转 16kHz mono float32（零临时文件落盘）。"""
    import numpy as np  # type: ignore

    try:
        import soundfile as sf  # type: ignore

        data, sr = sf.read(io.BytesIO(file_bytes), dtype="float32")
        if data.ndim > 1:
            data = data.mean(axis=1)
        if len(data) > int(sr) * ASR_MAX_DURATION_SECONDS:
            data = data[: int(sr) * ASR_MAX_DURATION_SECONDS]
        if len(data) > 0:
            return np.ascontiguousarray(data, dtype=np.float32), int(sr)
    except Exception:
        pass

    proc = subprocess.run(
        [
            str(FFMPEG),
            "-v",
            "error",
            "-i",
            "pipe:0",
            "-t",
            str(ASR_MAX_DURATION_SECONDS),
            "-ar",
            "16000",
            "-ac",
            "1",
            "-f",
            "s16le",
            "pipe:1",
        ],
        input=file_bytes,
        capture_output=True,
        timeout=60,
        creationflags=_SUBPROC_FLAGS,
    )
    if proc.returncode != 0 or not proc.stdout:
        raise OSError(f"ffmpeg pipe decode failed (rc={proc.returncode}): {proc.stderr.decode('utf-8','replace')[:200]}")
    samples = np.frombuffer(proc.stdout, dtype=np.int16).astype(np.float32) / 32768.0
    return np.ascontiguousarray(samples, dtype=np.float32), 16000


def _write_last_asr_meta(text: str, emotion: str, event: str, lang: str, elapsed_ms: float) -> None:
    try:
        hints: list[str] = []
        if emotion in _EMOTION_ZH:
            hints.append(_EMOTION_ZH[emotion])
        if event in _EVENT_ZH:
            hints.append(_EVENT_ZH[event])
        payload = {
            "ts": time.time(),
            "text": text[:200],
            "emotion": emotion,
            "event": event,
            "lang": lang,
            "hint": "、".join(hints),
            "elapsed_ms": round(elapsed_ms, 1),
        }
        tmp = LAST_ASR_META_PATH.with_name(f".last-asr-meta.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(str(tmp), str(LAST_ASR_META_PATH))
    except OSError:
        pass


def _resolve_breeze_voice(requested: Any) -> str:
    """将未知/云端音色名归一化为本地已保存的 Breeze 音色，避免 Breeze 404 -> 502。"""
    raw = str(requested or "").strip()
    if not raw:
        return "design1"
    try:
        saved = {p.stem for p in BREEZE_VOICES.glob("*.breeze")}
    except OSError:
        saved = {"design1"}
    if raw in saved:
        return raw
    logging.debug(
        "Requested voice %r not in local Breeze voices %s; normalizing to 'design1'",
        raw,
        sorted(saved),
    )
    return "design1"

# 同一轮回复通常会被拆成多句，每句单独请求 Breeze。这里保留上一段的
# WAV/文字，在很短的时间窗内作为下一段的参考音频，让第二句不是从零起调。
# 只做“承接上一段”，不做音量归一化或压缩。
_REF_LOCK = threading.Lock()
_BREEZE_LOCK = threading.Lock()
_LAST_REF = {
    "wav": b"",
    "text": "",
    "tag": "",
    "instruction": "",
    "ts": 0.0,
}
REF_WINDOW_SECONDS = 6.0


def split_breeze_tag(text: str) -> tuple[str, str]:
    """取正文最前面的 Breeze 标签；标签只用于声音，不算正文。"""
    match = VOICE_TAG_RE.match(text or "")
    if not match or match.group(1) not in VOICE_TAGS:
        return "", text
    return match.group(1), (text or "")[match.end():]


def load_affect() -> dict:
    try:
        with STATE_PATH.open("r", encoding="utf-8") as handle:
            state = json.load(handle)
        drives = state.get("drives") or {}
        return {
            "mode": str(state.get("mode") or "calm").lower(),
            "fatigue": float(drives.get("fatigue", 0)),
            "joy": float(drives.get("joy", 0)),
            "intimacy": float(drives.get("intimacy", 0)),
            "stress": float(drives.get("stress", 0)),
            "last_woken_ts": float(state.get("last_woken_ts", 0) or 0),
        }
    except (OSError, ValueError, TypeError):
        return {}


def affect_instruction(affect: dict) -> str:
    last_woken = float(affect.get("last_woken_ts", 0) or 0)
    if last_woken > 0 and 0 <= time.time() - last_woken < 300:
        # 夜间刚醒的 5 分钟：困倦压过开心/亲密等其它语气。
        return TAG_INSTRUCTIONS["[哈欠]"]
    mode = affect.get("mode", "calm")
    if mode in {"angry", "生气"}:
        return "Speak slowly and low, gently firm and restrained rather than sharp."
    if mode in {"wronged", "委屈"}:
        return "Speak softly and slowly, with a slight hurt in the voice."
    if mode in {"afraid", "害怕"}:
        return "Speak quietly and a little slowly, tentatively, as if unsure."
    if mode in {"avoidant", "avoid", "回避"}:
        return "Speak briefly, flatly, and a little coldly."
    if affect.get("fatigue", 0) >= 62:
        return "Speak drowsily and slowly, with a soft tired voice."
    if affect.get("joy", 0) >= 78:
        return "Speak warmly and brightly at a relaxed, slightly slower pace, with gentle warmth."
    if affect.get("intimacy", 0) >= 72:
        return "Speak warmly and affectionately at a relaxed, slightly slower pace, like a gentle, caring older sister."
    if affect.get("stress", 0) >= 42:
        return "Speak with a slightly tense, impatient edge."
    return "Speak naturally and clearly at a relaxed, slightly slower pace, with a warm, gentle, mature voice."


def clean_for_tts(text: str) -> str:
    text = ACTION_RE.sub("，", text)
    text = text.replace("~", "，").replace("～", "，")
    text = re.sub(r"[…\.]{2,}", "，", text)
    text = re.sub(r"[*＊_]+", "", text)
    text = re.sub(r"[ \t\r\n]+", " ", text)
    text = re.sub(r"，{2,}", "，", text)
    return text.strip("， ")


def fix_wav_header(data: bytes) -> bytes:
    if len(data) < 44 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return data
    result = bytearray(data)
    struct.pack_into("<I", result, 4, len(result) - 8)
    offset = result.find(b"data", 12)
    if offset >= 0 and offset + 8 <= len(result):
        struct.pack_into("<I", result, offset + 4, len(result) - offset - 8)
    return bytes(result)


def pcm_to_wav(data: bytes, sample_rate: int = 24000) -> bytes:
    """Breeze 的 multipart 响应是裸 PCM，转成 AstrBot 能收的 WAV。"""
    header = (
        b"RIFF"
        + struct.pack("<I", 36 + len(data))
        + b"WAVEfmt "
        + struct.pack("<IHHIIHH", 16, 1, 1, sample_rate, sample_rate * 2, 2, 16)
        + b"data"
        + struct.pack("<I", len(data))
    )
    return header + data


def normalize_audio(data: bytes, content_type: str) -> bytes:
    if "pcm" in str(content_type or "").lower():
        return pcm_to_wav(data)
    return fix_wav_header(data)


def build_multipart(fields: dict[str, str], ref_audio: bytes):
    boundary = "----breeze-" + uuid.uuid4().hex
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")
        )
    chunks.append(
        (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="ref_audio"; filename="reference.wav"\r\n'
            "Content-Type: audio/wav\r\n\r\n"
        ).encode("utf-8")
        + ref_audio
        + b"\r\n"
    )
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return boundary, b"".join(chunks)


def is_protected_ollama_model(
    model_name: str,
    protected_models: tuple[str, ...] | list[str] | set[str] | None = None,
) -> bool:
    """判定 Ollama 运行中模型是否受保护（严禁卸载 bge-m3 向量模型及其带 tag/前缀变体）。"""
    raw = str(model_name or "").strip().lower()
    if not raw:
        return False
    short = raw.rsplit("/", 1)[-1]
    base = short.split(":", 1)[0]
    protected_list = OLLAMA_PROTECTED_MODELS if protected_models is None else protected_models
    for item in protected_list:
        p = str(item or "").strip().lower()
        if not p:
            continue
        p_short = p.rsplit("/", 1)[-1]
        p_base = p_short.split(":", 1)[0]
        if base == p_base or base.startswith(p_base + "-") or base.startswith(p_base + "_"):
            return True
    return False


def _ollama_unload_one(base_url: str, model_name: str, timeout: float) -> tuple[bool, str]:
    """兼容 llama-swap (/api/models/unload/{model} & /unload) 与 Ollama (keep_alive=0) 和平卸载。"""
    # 先尝试 llama-swap 精准单模型卸载（仅当非受保护模型）
    try:
        req_ls = urllib.request.Request(
            f"{base_url}/api/models/unload/{urllib.request.quote(model_name, safe='')}",
            data=b"",
            method="POST",
        )
        with _NO_PROXY_OPENER.open(req_ls, timeout=timeout) as resp:
            resp.read()
            if 200 <= getattr(resp, "status", 200) < 300:
                return True, ""
    except urllib.error.HTTPError as exc:
        if exc.code not in {404, 405}:
            pass
    except Exception:
        pass

    attempts = [
        (
            f"{base_url}/api/generate",
            {"model": model_name, "prompt": "", "stream": False, "keep_alive": 0},
        ),
        (
            f"{base_url}/api/chat",
            {"model": model_name, "messages": [], "stream": False, "keep_alive": 0},
        ),
    ]
    last_err = ""
    for idx, (url, payload) in enumerate(attempts):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
                resp.read()
                if 200 <= getattr(resp, "status", 200) < 300:
                    return True, ""
                last_err = f"HTTP {resp.status}"
        except urllib.error.HTTPError as exc:
            last_err = f"HTTP {exc.code}"
            if idx == 0 and exc.code in {400, 404, 405}:
                continue
            return False, last_err
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return False, f"{type(exc).__name__}: {exc}"
    return False, last_err or "unload_failed"


def _list_ollama_running(base: str, timeout: float) -> tuple[bool, list[str], str]:
    """查询 llama-swap (/running) 或 Ollama (/api/ps) 返回当前驻留模型名列表（不走系统代理）。"""
    # 优先尝试 Ollama /api/ps（若不存在再试 llama-swap /running）
    for endpoint, list_key in (("/api/ps", "models"), ("/running", "running")):
        try:
            req = urllib.request.Request(f"{base}{endpoint}", method="GET")
            with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
            data = json.loads(raw) if raw.strip() else {}
            models = data.get(list_key) if isinstance(data, dict) else None
            if not isinstance(models, list):
                continue
            names: list[str] = []
            seen: set[str] = set()
            for entry in models:
                if not isinstance(entry, dict):
                    continue
                if endpoint == "/running" and str(entry.get("state") or "").lower() in {"stopped", "unloaded"}:
                    continue
                name = str(entry.get("name") or entry.get("model") or "").strip()
                if not name or name in seen:
                    continue
                seen.add(name)
                names.append(name)
            return True, names, ""
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                continue
            return False, [], f"ps_failed: HTTP {exc.code}"
        except Exception as exc:  # noqa: BLE001
            return False, [], f"ps_failed: {type(exc).__name__}: {exc}"
    return False, [], "ps_failed: no compatible endpoint"


def yield_ollama_vram(
    *,
    ollama_base_url: str | None = None,
    protected_models: tuple[str, ...] | list[str] | set[str] | None = None,
    ps_timeout: float | None = None,
    unload_timeout: float | None = None,
    settle_seconds: float | None = None,
    verify_wait_seconds: float | None = None,
) -> dict:
    """Breeze 冷启动前和平卸载 Ollama 中非 bge-m3 生成模型，并轮询 /api/ps 确认真正释出显存；Ollama 离线/超时静默降级。"""
    base = (OLLAMA_BASE_URL if ollama_base_url is None else str(ollama_base_url)).strip().rstrip("/")
    if not base:
        return {
            "ok": True,
            "skipped": True,
            "reachable": False,
            "running_before": [],
            "unloaded": [],
            "still_loaded": [],
            "kept_protected": [],
            "errors": [],
        }

    t_ps = OLLAMA_PS_TIMEOUT if ps_timeout is None else float(ps_timeout)
    t_unload = OLLAMA_UNLOAD_TIMEOUT if unload_timeout is None else float(unload_timeout)
    t_settle = OLLAMA_UNLOAD_SETTLE_SECONDS if settle_seconds is None else float(settle_seconds)
    t_verify = OLLAMA_UNLOAD_VERIFY_SECONDS if verify_wait_seconds is None else float(verify_wait_seconds)

    reachable, running_before, ps_err = _list_ollama_running(base, t_ps)
    if not reachable:
        logging.debug("Breeze pre-start Ollama /api/ps unavailable (ignored): %s", ps_err)
        return {
            "ok": False,
            "reachable": False,
            "running_before": [],
            "unloaded": [],
            "still_loaded": [],
            "kept_protected": [],
            "errors": [ps_err],
        }

    targets: list[str] = []
    kept_protected: list[str] = []
    for name in running_before:
        if is_protected_ollama_model(name, protected_models):
            kept_protected.append(name)
        else:
            targets.append(name)

    unloaded: list[str] = []
    errors: list[str] = []
    for model_name in targets:
        ok, err = _ollama_unload_one(base, model_name, timeout=t_unload)
        if ok:
            unloaded.append(model_name)
            logging.info("Breeze pre-start: unloaded Ollama model %s to free 4060 VRAM", model_name)
        else:
            errors.append(f"{model_name}: {err}")
            logging.warning("Breeze pre-start: failed to unload Ollama model %s (%s)", model_name, err)

    still_loaded: list[str] = []
    if targets:
        verify_deadline = time.monotonic() + max(0.0, t_verify)
        ps_fail_streak = 0
        while True:
            ok_ps, now_running, _ = _list_ollama_running(base, t_ps)
            if not ok_ps:
                ps_fail_streak += 1
                # 单次瞬时超时继续重试，避免高负载抖动误判显存已释放；连续失联才视为 Ollama 已不可达
                if ps_fail_streak >= 3 or time.monotonic() >= verify_deadline:
                    still_loaded = []
                    break
                time.sleep(min(0.3, max(0.05, verify_deadline - time.monotonic())))
                continue
            ps_fail_streak = 0
            still_loaded = [
                n for n in now_running if not is_protected_ollama_model(n, protected_models)
            ]
            if not still_loaded or time.monotonic() >= verify_deadline:
                break
            time.sleep(min(0.25, max(0.05, verify_deadline - time.monotonic())))
        if still_loaded:
            logging.error(
                "Breeze pre-start: Ollama models still loaded after %.1fs wait: %s",
                t_verify,
                still_loaded,
            )

    if unloaded and not still_loaded and t_settle > 0:
        time.sleep(t_settle)

    return {
        "ok": len(errors) == 0 and len(still_loaded) == 0,
        "reachable": True,
        "running_before": running_before,
        "unloaded": unloaded,
        "still_loaded": still_loaded,
        "kept_protected": kept_protected,
        "errors": errors,
    }


def breeze_read(request: urllib.request.Request, timeout: int = 300):
    """Breeze 的 HTTP 服务一次只跑一个流，代理这边串行化并重试连接失败（强制绕过系统代理）。

    之前出现过 Breeze 端口还在监听、代理却偶发 WinError 10061；把连接和
    读取都放在同一把锁里，并给连接失败一次短重试，避免一轮语音直接掉成文字。
    """
    last_error: Exception | None = None
    with _BREEZE_LOCK:
        for attempt in range(2):
            try:
                with _NO_PROXY_OPENER.open(request, timeout=timeout) as response:
                    return (
                        response.read(),
                        response.headers.get("Content-Type", "audio/wav"),
                        response.status,
                    )
            except urllib.error.HTTPError:
                raise
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = exc
                if attempt == 0:
                    time.sleep(0.6)
    if last_error is not None:
        raise last_error
    raise RuntimeError("Breeze request failed")


class VRAMLeaseManager:
    """4060 8GB 全局显存互斥租约表（叶锁：绝不在持锁时调用 Breeze 或网络 I/O）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._leases: dict[str, dict[str, Any]] = {}

    def _prune_locked(self, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else now
        expired = [lid for lid, info in self._leases.items() if float(info.get("expires_at", 0.0)) <= ts]
        for lid in expired:
            self._leases.pop(lid, None)
        if expired:
            self._cond.notify_all()

    def register(
        self,
        owner: str,
        *,
        holder: str,
        ttl_sec: float = 60.0,
        lease_id: str = "",
    ) -> dict[str, Any]:
        ttl = max(5.0, min(300.0, float(ttl_sec or 60.0)))
        now = time.monotonic()
        with self._cond:
            self._prune_locked(now)
            lid = (lease_id or "").strip()
            if not lid or lid not in self._leases or self._leases[lid].get("owner") != owner:
                lid = uuid.uuid4().hex[:16]
            entry = {
                "lease_id": lid,
                "owner": owner,
                "holder": str(holder or "unknown")[:48],
                "created_at": now,
                "expires_at": now + ttl,
                "ttl_sec": ttl,
            }
            self._leases[lid] = entry
            return dict(entry)

    def release(self, lease_id: str) -> dict[str, Any]:
        lid = str(lease_id or "").strip()
        with self._cond:
            self._prune_locked()
            removed = self._leases.pop(lid, None) is not None if lid else False
            if removed:
                self._cond.notify_all()
            ollama_left = sum(1 for x in self._leases.values() if x.get("owner") == "ollama")
            return {
                "ok": True,
                "released": removed,
                "active_ollama_leases": ollama_left,
            }

    def has_active(self, owner: str = "ollama") -> bool:
        with self._cond:
            self._prune_locked()
            return any(x.get("owner") == owner for x in self._leases.values())

    def wait_until_clear(self, owner: str = "ollama", timeout: float = 15.0) -> bool:
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._cond:
            while True:
                now = time.monotonic()
                self._prune_locked(now)
                matching = [x for x in self._leases.values() if x.get("owner") == owner]
                if not matching:
                    return True
                rem = deadline - now
                if rem <= 0:
                    return False
                soonest = min(float(x.get("expires_at", now + rem)) - now for x in matching)
                self._cond.wait(timeout=max(0.05, min(rem, max(0.05, soonest), 0.5)))

    def status(self) -> dict[str, Any]:
        now = time.monotonic()
        with self._cond:
            self._prune_locked(now)
            items = [
                {
                    "lease_id": lid,
                    "owner": str(info.get("owner") or ""),
                    "holder": str(info.get("holder") or ""),
                    "remaining_sec": round(max(0.0, float(info.get("expires_at", now)) - now), 1),
                }
                for lid, info in self._leases.items()
            ]
            ollama_cnt = sum(1 for x in items if x["owner"] == "ollama")
            return {
                "active_count": len(items),
                "ollama_active": ollama_cnt,
                "leases": items,
            }


VRAM_LEASE = VRAMLeaseManager()


class BreezeLifecycle:
    """按需启动 Breeze，空闲后自动退出，并与 VRAMLeaseManager 协同防 4060 显存互踩。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._idle_event = threading.Event()
        self._idle_event.set()
        self._last_used = time.time()
        self._proc: subprocess.Popen[bytes] | None = None
        self._stopping = threading.Event()
        self._warming = False
        self._in_flight = 0
        self._synth_count = 0
        self._synth_ms_ring: list[float] = []
        self._stats_lock = threading.Lock()

    def record_synth(self, elapsed_ms: float) -> None:
        self._last_used = time.time()
        with self._stats_lock:
            self._synth_count += 1
            self._synth_ms_ring.append(round(max(0.0, elapsed_ms), 1))
            if len(self._synth_ms_ring) > 20:
                self._synth_ms_ring = self._synth_ms_ring[-20:]

    def status(self) -> dict:
        pids = self._pids()
        port_up = self._port_open() if pids else False
        if port_up:
            state = "ready"
        elif self._warming or pids:
            state = "warming"
        else:
            state = "idle"
        idle_limit = current_breeze_idle_seconds()
        idle_elapsed = max(0.0, time.time() - self._last_used) if state == "ready" else 0.0
        idle_remaining = max(0.0, idle_limit - idle_elapsed) if state == "ready" else 0.0
        rss_mb = 0.0
        for pid in pids:
            try:
                rss_mb += psutil.Process(pid).memory_info().rss / (1024 * 1024)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        with self._stats_lock:
            count = self._synth_count
            avg_ms = round(sum(self._synth_ms_ring) / len(self._synth_ms_ring), 1) if self._synth_ms_ring else 0.0
        return {
            "state": state,
            "pids": pids,
            "port": BREEZE_PORT,
            "in_flight": self._in_flight,
            "rss_mb": round(rss_mb, 1),
            "idle_limit_sec": int(idle_limit),
            "idle_remaining_sec": int(idle_remaining),
            "synth_count": count,
            "avg_synth_ms": avg_ms,
            "last_used_ts": round(self._last_used, 3) if count > 0 or state == "ready" else 0.0,
            "vram_leases": VRAM_LEASE.status(),
        }

    def acquire_ollama_lease(
        self,
        *,
        holder: str = "ollama",
        ttl_sec: float = 60.0,
        wait_sec: float = 0.0,
        lease_id: str = "",
    ) -> dict[str, Any]:
        """为本机 Ollama 9B 申请 4060 显存租约：等待 Breeze 空闲→和平卸载 Breeze→原子登记租约。"""
        wait_limit = max(0.0, min(30.0, float(wait_sec or 0.0)))
        deadline = time.monotonic() + wait_limit
        last_reason = "lifecycle_busy"
        while True:
            rem = max(0.0, deadline - time.monotonic())
            lock_wait = 0.4 if wait_limit == 0 else min(0.4, max(0.05, rem))
            if self._lock.acquire(timeout=lock_wait):
                try:
                    if self._in_flight > 0:
                        last_reason = "synthesis_in_progress"
                    elif self._warming:
                        last_reason = "breeze_warming"
                    else:
                        pids = self._pids()
                        unloaded = False
                        stopped_pids: list[int] = []
                        if pids:
                            synth_wait = 0.4 if wait_limit == 0 else min(0.4, max(0.05, deadline - time.monotonic()))
                            if not _BREEZE_LOCK.acquire(timeout=synth_wait):
                                last_reason = "synthesis_in_progress"
                            else:
                                try:
                                    self._kill_all(f"vram_lease:{holder}")
                                    unloaded = True
                                    stopped_pids = list(pids)
                                finally:
                                    _BREEZE_LOCK.release()
                                lease = VRAM_LEASE.register(
                                    "ollama",
                                    holder=holder,
                                    ttl_sec=ttl_sec,
                                    lease_id=lease_id,
                                )
                                return {
                                    "ok": True,
                                    "busy": False,
                                    "lease_id": lease["lease_id"],
                                    "expires_in_sec": round(float(lease["ttl_sec"]), 1),
                                    "unloaded": unloaded,
                                    "stopped_pids": stopped_pids,
                                    "breeze": self.status(),
                                }
                        else:
                            lease = VRAM_LEASE.register(
                                "ollama",
                                holder=holder,
                                ttl_sec=ttl_sec,
                                lease_id=lease_id,
                            )
                            return {
                                "ok": True,
                                "busy": False,
                                "lease_id": lease["lease_id"],
                                "expires_in_sec": round(float(lease["ttl_sec"]), 1),
                                "unloaded": False,
                                "stopped_pids": [],
                                "breeze": self.status(),
                            }
                finally:
                    self._lock.release()
            else:
                last_reason = "lifecycle_busy"

            rem = deadline - time.monotonic()
            if rem <= 0:
                return {
                    "ok": False,
                    "busy": True,
                    "reason": last_reason,
                    "breeze": self.status(),
                }
            self._idle_event.wait(timeout=min(0.25, rem))

    def unload(
        self,
        reason: str = "manual",
        *,
        lock_timeout: float = 2.0,
        synth_timeout: float = 1.5,
    ) -> dict:
        if not self._lock.acquire(timeout=lock_timeout):
            return {"ok": False, "busy": True, "reason": "lifecycle_busy", "breeze": self.status()}
        try:
            if self._in_flight > 0:
                return {"ok": False, "busy": True, "reason": "synthesis_in_progress", "breeze": self.status()}
            if self._warming:
                return {"ok": False, "busy": True, "reason": "breeze_warming", "breeze": self.status()}
            pids = self._pids()
            if not pids:
                return {"ok": True, "unloaded": False, "stopped_pids": [], "breeze": self.status()}
            if not _BREEZE_LOCK.acquire(timeout=synth_timeout):
                return {"ok": False, "busy": True, "reason": "synthesis_in_progress", "breeze": self.status()}
            try:
                self._kill_all(reason)
            finally:
                _BREEZE_LOCK.release()
            return {"ok": True, "unloaded": True, "stopped_pids": pids, "breeze": self.status()}
        finally:
            self._lock.release()

    @staticmethod
    def _port_open() -> bool:
        try:
            with socket.create_connection(("127.0.0.1", BREEZE_PORT), timeout=0.5):
                return True
        except OSError:
            return False

    @staticmethod
    def _pids() -> list[int]:
        pids: list[int] = []
        for proc in psutil.process_iter(["pid", "name"]):
            try:
                if str(proc.info.get("name") or "").lower() == "breeze-server.exe":
                    pids.append(int(proc.info["pid"]))
            except (psutil.NoSuchProcess, psutil.AccessDenied, TypeError, ValueError):
                continue
        return pids

    def _kill_all(self, reason: str) -> None:
        pids = self._pids()
        if not pids:
            return
        logging.info("Breeze %s: stopping pid(s) %s", reason, pids)
        for pid in pids:
            try:
                proc = psutil.Process(pid)
                proc.terminate()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        procs = []
        for pid in pids:
            try:
                if psutil.pid_exists(pid):
                    procs.append(psutil.Process(pid))
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        _, alive = psutil.wait_procs(procs, timeout=8) if procs else ([], [])
        for proc in alive:
            try:
                proc.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        if alive:
            psutil.wait_procs(alive, timeout=5)
        self._proc = None

    def _start_locked(self) -> bool:
        if self._port_open():
            self._last_used = time.time()
            return True
        # 端口没起来但旧进程还在：先清掉，避免占着模型文件半死不活。
        self._kill_all("stale process")
        if not BREEZE_EXE.exists() or not BREEZE_MODEL.exists():
            logging.error("Breeze executable/model missing: %s / %s", BREEZE_EXE, BREEZE_MODEL)
            return False
        log_path = USERDATA_DIR / "logs" / "breeze-server.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        logging.info("Breeze cold start: loading %s (this can take a while)", BREEZE_MODEL.name)
        self._warming = True
        self._idle_event.clear()
        try:
            try:
                yield_res = yield_ollama_vram()
                if isinstance(yield_res, dict) and yield_res.get("still_loaded"):
                    logging.error(
                        "Breeze cold start aborted to avoid 4060 OOM: Ollama models still loaded: %s",
                        yield_res.get("still_loaded"),
                    )
                    return False
            except Exception as exc:  # noqa: BLE001
                logging.warning("Breeze pre-start Ollama VRAM yield error (ignored): %r", exc)
            try:
                with log_path.open("ab") as log:
                    self._proc = subprocess.Popen(
                        [
                            str(BREEZE_EXE),
                            str(BREEZE_MODEL),
                            "--host",
                            "127.0.0.1",
                            "--port",
                            str(BREEZE_PORT),
                            "--ws-port",
                            "-1",
                            "--voices-dir",
                            str(BREEZE_VOICES),
                            "--no-warmup",
                        ],
                        cwd=str(BREEZE_DIR),
                        stdin=subprocess.DEVNULL,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        creationflags=subprocess.CREATE_NO_WINDOW,
                    )
            except OSError:
                logging.exception("Breeze spawn failed")
                self._proc = None
                return False
            deadline = time.time() + BREEZE_START_TIMEOUT
            while time.time() < deadline:
                if self._port_open():
                    self._last_used = time.time()
                    logging.info("Breeze ready in %.1fs", BREEZE_START_TIMEOUT - (deadline - time.time()))
                    return True
                if self._proc.poll() is not None:
                    logging.error("Breeze exited during startup with code %s; see logs/breeze-server.log", self._proc.returncode)
                    self._proc = None
                    return False
                time.sleep(0.5)
            logging.error("Breeze startup timed out after %.0fs", BREEZE_START_TIMEOUT)
            self._kill_all("startup timeout")
            return False
        finally:
            self._warming = False
            if self._in_flight == 0:
                self._idle_event.set()

    def ensure(self) -> bool:
        with self._lock:
            self._last_used = time.time()
            if self._port_open():
                return True
            return self._start_locked()

    def acquire_for_speech(self, wait_ollama_sec: float = 15.0) -> tuple[bool, str]:
        """语音请求占槽：等待活跃 Ollama 租约归还→拉起/复用 Breeze→递增 _in_flight 防止空窗期被杀。"""
        deadline = time.monotonic() + max(0.0, float(wait_ollama_sec))
        while True:
            if VRAM_LEASE.has_active("ollama"):
                rem = max(0.0, deadline - time.monotonic())
                if rem <= 0 or not VRAM_LEASE.wait_until_clear("ollama", timeout=rem):
                    logging.warning("Breeze speech rejected: active Ollama VRAM lease did not clear within %.1fs", wait_ollama_sec)
                    return False, "ollama_vram_busy"
            with self._lock:
                if VRAM_LEASE.has_active("ollama"):
                    if time.monotonic() >= deadline:
                        return False, "ollama_vram_busy"
                    continue
                self._last_used = time.time()
                self._in_flight += 1
                self._idle_event.clear()
                try:
                    if self._port_open():
                        return True, ""
                    started = self._start_locked()
                    if started:
                        self._last_used = time.time()
                        return True, ""
                except BaseException:
                    self._in_flight = max(0, self._in_flight - 1)
                    if self._in_flight == 0 and not self._warming:
                        self._idle_event.set()
                    raise
                self._in_flight = max(0, self._in_flight - 1)
                if self._in_flight == 0 and not self._warming:
                    self._idle_event.set()
                return False, "cold_start_failed"

    def release_after_speech(self, elapsed_ms: float | None = None) -> None:
        with self._lock:
            self._in_flight = max(0, self._in_flight - 1)
            self._last_used = time.time()
            if self._in_flight == 0 and not self._warming:
                self._idle_event.set()
        if elapsed_ms is not None:
            self.record_synth(elapsed_ms)

    def idle_loop(self) -> None:
        while not self._stopping.wait(2.0):
            idle_limit = current_breeze_idle_seconds()
            if time.time() - self._last_used < idle_limit:
                continue
            if not self._lock.acquire(timeout=1.0):
                continue
            try:
                if self._in_flight > 0 or self._warming:
                    continue
                idle_limit = current_breeze_idle_seconds()
                if time.time() - self._last_used < idle_limit:
                    continue
                if not self._pids():
                    continue
                # 和实际 TTS 请求共用同一把锁，避免把正在合成的进程杀掉。
                if not _BREEZE_LOCK.acquire(timeout=1.0):
                    continue
                try:
                    reason = (
                        f"idle {int(idle_limit)}s"
                        if idle_limit < 60
                        else f"idle {int(idle_limit // 60)}m"
                    )
                    self._kill_all(reason)
                finally:
                    _BREEZE_LOCK.release()
            finally:
                self._lock.release()


BREEZE = BreezeLifecycle()


def openai_error(handler: BaseHTTPRequestHandler, status: int, message: str) -> None:
    body = json.dumps(
        {
            "error": {
                "message": message,
                "type": "invalid_request_error",
                "param": None,
                "code": None,
            }
        },
        ensure_ascii=False,
    ).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


class VoiceHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30.0
    ALLOW_TTS = True
    ALLOW_ASR = True
    ALLOW_VRAM = True
    SERVICE_NAME = "voice"

    def log_message(self, fmt: str, *args: object) -> None:
        logging.info("%s - %s", self.address_string(), fmt % args)

    def _read_small_json(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if 0 < length <= 65536:
                raw = self.rfile.read(length)
                obj = json.loads(raw.decode("utf-8", "replace"))
                return obj if isinstance(obj, dict) else {}
        except Exception:
            pass
        return {}

    def _send_json(self, status: int, data: dict) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path in {"/health", "/v1/health"}:
            if self.ALLOW_TTS:
                self._send_json(
                    200,
                    {
                        "status": "ok",
                        "service": self.SERVICE_NAME,
                        "cloud_tts": cloud_tts_status(),
                        "breeze": BREEZE.status(),
                    },
                )
            else:
                with _ASR_MODEL_LOCK:
                    asr_snap = dict(_ASR_STATS)
                self._send_json(
                    200,
                    {
                        "status": "ok",
                        "service": self.SERVICE_NAME,
                        "asr": asr_snap,
                    },
                )
            return
        if self.ALLOW_VRAM and path in {"/vram/status", "/v1/vram/status"}:
            self._send_json(200, {"ok": True, "breeze": BREEZE.status(), "leases": VRAM_LEASE.status()})
            return
        openai_error(self, 404, "not found")

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/v1/audio/speech" and self.ALLOW_TTS:
            self._speech()
        elif path == "/v1/audio/transcriptions" and self.ALLOW_ASR:
            self._transcription()
        elif path in {"/breeze/unload", "/v1/breeze/unload"} and self.ALLOW_VRAM:
            reason = "manual_api"
            lock_timeout = 2.0
            synth_timeout = 1.5
            body_obj = self._read_small_json()
            if body_obj.get("reason"):
                reason = str(body_obj["reason"]).strip()[:48] or "manual_api"
            if body_obj.get("fast"):
                lock_timeout = 0.4
                synth_timeout = 0.4
            res = BREEZE.unload(reason, lock_timeout=lock_timeout, synth_timeout=synth_timeout)
            self._send_json(409 if res.get("busy") else 200, res)
        elif path in {"/vram/acquire", "/v1/vram/acquire"} and self.ALLOW_VRAM:
            body_obj = self._read_small_json()
            owner = str(body_obj.get("owner") or "ollama").strip().lower()
            if owner != "ollama":
                openai_error(self, 400, f"unsupported vram owner: {owner}")
                return
            holder = str(body_obj.get("holder") or "ollama").strip()[:48] or "ollama"
            try:
                ttl_sec = float(body_obj.get("ttl_sec", 60.0))
            except (TypeError, ValueError):
                ttl_sec = 60.0
            try:
                wait_sec = float(body_obj.get("wait_sec", 0.0))
            except (TypeError, ValueError):
                wait_sec = 0.0
            lease_id = str(body_obj.get("lease_id") or "").strip()
            res = BREEZE.acquire_ollama_lease(
                holder=holder,
                ttl_sec=ttl_sec,
                wait_sec=wait_sec,
                lease_id=lease_id,
            )
            self._send_json(409 if res.get("busy") else 200, res)
        elif path in {"/vram/release", "/v1/vram/release"} and self.ALLOW_VRAM:
            body_obj = self._read_small_json()
            lease_id = str(body_obj.get("lease_id") or "").strip()
            res = VRAM_LEASE.release(lease_id)
            self._send_json(200, res)
        else:
            openai_error(self, 404, "not found")

    def _speech(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 2 * 1024 * 1024:
                raise ValueError("invalid request size")
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError("request body must be an object")
        except (ValueError, json.JSONDecodeError) as exc:
            openai_error(self, 400, str(exc))
            return

        original = str(payload.get("input") or "").strip()
        tag, body = split_breeze_tag(original)
        text = clean_for_tts(body)
        if not text:
            openai_error(self, 400, "input has no speakable content")
            return
        if not re.search(r"[\u3400-\u9fffA-Za-z0-9]", text):
            openai_error(self, 400, "input has no speakable content")
            return

        # S1 优先路径：百炼云端 CosyVoice v3.5-flash 克隆音色（0 显存、~1s 出声），失败自动降级本地 Breeze
        force_local = str(payload.get("backend") or payload.get("model") or "").strip().lower() in {"breeze-local", "local"}
        affect = load_affect()
        if not force_local:
            cloud_wav, cloud_err, _ = synth_cloud_dashscope(
                text,
                tag=tag,
                affect=affect,
                explicit_instructions=str(payload.get("instructions") or "").strip() or None,
            )
            if cloud_wav:
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Length", str(len(cloud_wav)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-TTS-Backend", "dashscope-cosyvoice-v3.5-flash")
                self.end_headers()
                self.wfile.write(cloud_wav)
                return
            cloud_cfg = _load_cloud_tts_config()
            if cloud_cfg.get("enabled") and not cloud_cfg.get("fallback_local_breeze", True):
                openai_error(self, 502, f"Cloud TTS failed and local fallback disabled: {cloud_err}")
                return

        ok_breeze, breeze_err = BREEZE.acquire_for_speech()
        if not ok_breeze:
            code = 503 if breeze_err == "ollama_vram_busy" else 502
            openai_error(self, code, f"Breeze unavailable: {breeze_err}")
            return

        synth_elapsed_ms: float | None = None
        try:
            spoken = f"{tag} {text}" if tag else text
            if not payload.get("instructions"):
                instructions = (
                    TAG_INSTRUCTIONS.get(tag) if tag else None
                ) or affect_instruction(affect)
                cfg_scale = 2.0
            else:
                instructions = str(payload.get("instructions") or "")
                cfg_scale = None

            now = time.time()
            with _REF_LOCK:
                ref = dict(_LAST_REF)
            use_ref = bool(
                ref.get("wav")
                and ref.get("text")
                and now - float(ref.get("ts") or 0.0) <= REF_WINDOW_SECONDS
                and tag == ref.get("tag")
                and (instructions or "") == ref.get("instruction")
                and len(ref.get("wav") or b"") >= 44
            )

            def json_request() -> urllib.request.Request:
                outbound = {
                    "model": payload.get("model") or "breeze",
                    "input": spoken,
                    "voice": _resolve_breeze_voice(payload.get("voice")),
                    "response_format": "wav",
                    "stream_format": "audio",
                }
                if instructions:
                    outbound["instructions"] = instructions
                if not payload.get("instructions"):
                    outbound["cfg_scale"] = 2.0
                return urllib.request.Request(
                    BREEZE_URL,
                    data=json.dumps(outbound, ensure_ascii=False).encode("utf-8"),
                    headers={"Content-Type": "application/json; charset=utf-8"},
                    method="POST",
                )

            last_woken = float(affect.get("last_woken_ts", 0) or 0)
            drowsy = last_woken > 0 and 0 <= time.time() - last_woken < 300
            logging.info(
                "TTS tag=%s drowsy=%s reference=%s instructions=%s",
                tag or "-",
                drowsy,
                "yes" if use_ref else "no",
                instructions or payload.get("instructions") or "-",
            )

            status = 200
            content_type = "audio/wav"
            audio = b""
            synth_t0 = time.monotonic()
            try:
                if use_ref:
                    fields = {
                        "text": spoken,
                        "instruction": instructions or "",
                        "seed": "42",
                        "response_format": "wav",
                        "ref_text": str(ref["text"]),
                    }
                    if cfg_scale is not None:
                        fields["cfg_scale"] = str(cfg_scale)
                    boundary, body = build_multipart(fields, ref["wav"])
                    request = urllib.request.Request(
                        BREEZE_URL,
                        data=body,
                        headers={
                            "Content-Type": f"multipart/form-data; boundary={boundary}"
                        },
                        method="POST",
                    )
                else:
                    request = json_request()
                raw, content_type, status = breeze_read(request)
                audio = normalize_audio(raw, content_type)
                if "pcm" in str(content_type).lower():
                    content_type = "audio/wav"
            except urllib.error.HTTPError as exc:
                detail = exc.read(1000).decode("utf-8", "replace")
                if use_ref:
                    logging.warning(
                        "Breeze reference request failed (%s): %s; retry without reference",
                        exc.code,
                        detail,
                    )
                    try:
                        raw, content_type, status = breeze_read(json_request())
                        audio = normalize_audio(raw, content_type)
                        if "pcm" in str(content_type).lower():
                            content_type = "audio/wav"
                    except Exception:  # noqa: BLE001
                        logging.exception("Breeze fallback request failed")
                        openai_error(self, 502, f"Breeze returned HTTP {exc.code}")
                        return
                else:
                    logging.error("Breeze returned %s: %s", exc.code, detail)
                    openai_error(self, 502, f"Breeze returned HTTP {exc.code}")
                    return
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if use_ref:
                    logging.warning(
                        "Breeze reference request unavailable (%s); retry without reference",
                        type(exc).__name__,
                    )
                    try:
                        raw, content_type, status = breeze_read(json_request())
                        audio = normalize_audio(raw, content_type)
                        if "pcm" in str(content_type).lower():
                            content_type = "audio/wav"
                    except Exception:  # noqa: BLE001
                        logging.exception("Breeze fallback request failed")
                        openai_error(self, 502, "Breeze unavailable")
                        return
                else:
                    logging.exception("Breeze request failed")
                    openai_error(self, 502, f"Breeze unavailable: {exc}")
                    return

            if len(audio) < 44:
                openai_error(self, 502, "Breeze returned empty audio")
                return
            synth_elapsed_ms = (time.monotonic() - synth_t0) * 1000.0
            if text:
                with _REF_LOCK:
                    _LAST_REF.update(
                        {
                            "wav": audio,
                            "text": text,
                            "tag": tag,
                            "instruction": instructions or "",
                            "ts": time.time(),
                        }
                    )
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(audio)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-TTS-Backend", "local-breeze")
            self.end_headers()
            self.wfile.write(audio)
        finally:
            BREEZE.release_after_speech(synth_elapsed_ms)

    def _transcription(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > ASR_MAX_UPLOAD_BYTES:
                raise ValueError("invalid upload size")
            content_type = self.headers.get("Content-Type", "")
        except ValueError as exc:
            openai_error(self, 400, str(exc))
            return

        if not _ASR_SEM.acquire(timeout=30.0):
            openai_error(self, 503, "ASR busy, please retry later")
            return
        t0 = time.monotonic()
        result: dict[str, Any] | None = None
        try:
            try:
                body = self.rfile.read(length)
                if not body or len(body) < length:
                    raise ValueError("incomplete upload body")
                message = BytesParser(policy=policy.default).parsebytes(
                    (
                        f"Content-Type: {content_type}\r\n"
                        "MIME-Version: 1.0\r\n\r\n"
                    ).encode("ascii")
                    + body
                )
                item = next(
                    (
                        part
                        for part in message.iter_parts()
                        if part.get_param(
                            "name", header="content-disposition"
                        )
                        == "file"
                    ),
                    None,
                )
                file_bytes = item.get_payload(decode=True) if item else None
                if not file_bytes:
                    raise ValueError("file is required")
            except (ValueError, OSError) as exc:
                openai_error(self, 400, str(exc))
                return

            # S3 主路径：进程内常驻 sherpa_onnx SenseVoice 单例（纯 CPU 0 显存，~70-150ms + 情绪/副语言识别）
            rec = _get_resident_asr()
            if rec is not None:
                try:
                    samples, sr = _decode_audio_to_float32(file_bytes)
                    stream = rec.create_stream()
                    stream.accept_waveform(sr, samples)
                    rec.decode_stream(stream)
                    res_obj = stream.result
                    txt = str(getattr(res_obj, "text", "") or "").strip()
                    emo = _clean_sv_token(getattr(res_obj, "emotion", ""))
                    evt = _clean_sv_token(getattr(res_obj, "event", ""))
                    lng = _clean_sv_token(getattr(res_obj, "lang", ""))
                    elapsed_ms = (time.monotonic() - t0) * 1000.0
                    with _ASR_MODEL_LOCK:
                        _ASR_STATS["count"] += 1
                        _ASR_STATS["total_ms"] += elapsed_ms
                    _write_last_asr_meta(txt, emo, evt, lng, elapsed_ms)
                    logging.info(
                        "ResidentASR ok ms=%.0f emotion=%s event=%s chars=%d",
                        elapsed_ms,
                        emo or "-",
                        evt or "-",
                        len(txt),
                    )
                    result = {
                        "text": txt,
                        "emotion": emo,
                        "event": evt,
                        "lang": lng,
                        "elapsed_ms": round(elapsed_ms, 1),
                    }
                except Exception as exc:  # noqa: BLE001
                    logging.warning("ResidentASR failed (%s), falling back to CLI", exc)
                    result = None

            # 兜底路径：旧 sherpa-onnx-offline.exe CLI
            if result is None:
                with tempfile.TemporaryDirectory(prefix="sensevoice-", ignore_cleanup_errors=True) as tmp:
                    source = Path(tmp) / "source"
                    wav = Path(tmp) / "audio.wav"
                    source.write_bytes(file_bytes)
                    subprocess.run(
                        [
                            str(FFMPEG),
                            "-y",
                            "-v",
                            "error",
                            "-i",
                            str(source),
                            "-t",
                            str(ASR_MAX_DURATION_SECONDS),
                            "-ar",
                            "16000",
                            "-ac",
                            "1",
                            str(wav),
                        ],
                        check=True,
                        capture_output=True,
                        timeout=60,
                        creationflags=_SUBPROC_FLAGS,
                    )
                    completed = subprocess.run(
                        [
                            str(ASR),
                            f"--tokens={ASR_TOKENS}",
                            f"--sense-voice-model={ASR_MODEL}",
                            "--sense-voice-language=zh",
                            str(wav),
                        ],
                        check=True,
                        capture_output=True,
                        timeout=120,
                        creationflags=_SUBPROC_FLAGS,
                    )
                output = completed.stdout.decode("utf-8", "replace")
                for line in output.splitlines():
                    line = line.strip()
                    if not line.startswith("{"):
                        continue
                    try:
                        candidate = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(candidate, dict) and "text" in candidate:
                        result = {"text": candidate["text"]}
                        break
        except (subprocess.SubprocessError, OSError) as exc:
            logging.exception("ASR failed")
            openai_error(self, 502, f"ASR failed: {exc}")
            return
        finally:
            _ASR_SEM.release()

        if result is None:
            openai_error(self, 502, "ASR returned no transcript")
            return

        body = json.dumps(result, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class TTSVoiceHandler(VoiceHandler):
    ALLOW_TTS = True
    ALLOW_ASR = False
    ALLOW_VRAM = True
    SERVICE_NAME = "tts"


class ASRVoiceHandler(VoiceHandler):
    ALLOW_TTS = False
    ALLOW_ASR = True
    ALLOW_VRAM = False
    SERVICE_NAME = "asr"


class QuietThreadingHTTPServer(ThreadingHTTPServer):
    """过滤本机探活/Keep-Alive 断连引发的常规 Socket 复位栈，避免污染错误日志。"""

    def handle_error(self, request, client_address) -> None:
        import sys as _sys

        exc = _sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, TimeoutError)):
            return
        super().handle_error(request, client_address)


_SERVERS: list[ThreadingHTTPServer] = []
_STOP_EVENT = threading.Event()


def serve(port: int, handler_cls: type[BaseHTTPRequestHandler] = VoiceHandler) -> None:
    server = QuietThreadingHTTPServer(("127.0.0.1", port), handler_cls)
    _SERVERS.append(server)
    logging.info("voice proxy (%s) listening on 127.0.0.1:%s", getattr(handler_cls, "SERVICE_NAME", "voice"), port)
    server.serve_forever()


def _cleanup_on_exit(*_args: object) -> None:
    BREEZE._stopping.set()
    try:
        BREEZE._kill_all("proxy_exit")
    except Exception:  # noqa: BLE001
        pass


def _request_shutdown(_signum: int, _frame: object) -> None:
    # 异步信号安全：仅置位退出事件，绝不在信号处理器内调用 logging 或 psutil
    _STOP_EVENT.set()


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    for command in (FFMPEG, ASR, ASR_MODEL, ASR_TOKENS):
        if not command.exists():
            raise SystemExit(f"missing dependency: {command}")
    atexit.register(_cleanup_on_exit)
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _request_shutdown)
            except Exception:  # noqa: BLE001
                pass
    tts = threading.Thread(target=serve, args=(8137, TTSVoiceHandler), name="tts-proxy", daemon=True)
    asr = threading.Thread(target=serve, args=(8139, ASRVoiceHandler), name="asr-proxy", daemon=True)
    idle = threading.Thread(target=BREEZE.idle_loop, name="breeze-idle", daemon=True)
    # 启动后后台异步预热 CPU 常驻 SenseVoice 单例（0 显存，不阻塞端口就绪）
    asr_warm = threading.Thread(target=_get_resident_asr, name="asr-warmup", daemon=True)
    tts.start()
    asr.start()
    idle.start()
    asr_warm.start()
    try:
        while not _STOP_EVENT.is_set() and (tts.is_alive() or asr.is_alive()):
            _STOP_EVENT.wait(timeout=0.5)
    except KeyboardInterrupt:
        _STOP_EVENT.set()
    finally:
        for srv in list(_SERVERS):
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:  # noqa: BLE001
                pass
        _cleanup_on_exit()


if __name__ == "__main__":
    main()
