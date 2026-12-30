"""Write-only secrets storage (never echoes plaintext keys over HTTP)."""

from __future__ import annotations

import os
import secrets
from pathlib import Path
from typing import Any


KNOWN_SECRET_KEYS = (
    "DFY_PRIMARY_API_KEY",
    "DFY_DASHSCOPE_API_KEY",
    "DFY_DEEPSEEK_API_KEY",
    "DFY_OPENROUTER_API_KEY",
    "DFY_SILICONFLOW_API_KEY",
    "DFY_CUSTOM_API_KEY",
    "DFY_ONEBOT_TOKEN",
    "DFY_KEENABLE_API_KEY",
    "DFY_CLOUD_TTS_API_KEY",
    "DFY_CLOUD_EMBEDDING_API_KEY",
    "DFY_ALIYUN_AK_ID",
    "DFY_ALIYUN_AK_SECRET",
)


def mask_secret(value: str) -> str:
    val = (value or "").strip()
    if not val:
        return ""
    if len(val) <= 6:
        return "*" * len(val)
    if len(val) <= 10:
        return val[:2] + "****" + val[-2:]
    return val[:4] + "****" + val[-4:]


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(str(tmp), str(path))


class SecretsStore:
    def __init__(self, env_path: Path, debug_token_path: Path):
        self.env_path = env_path
        self.debug_token_path = debug_token_path

    def load_raw(self) -> dict[str, str]:
        """Internal use only (compiler/probes). Never expose directly in API responses."""
        data: dict[str, str] = {}
        if not self.env_path.is_file():
            return data
        for line in self.env_path.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k:
                data[k] = v
        return data

    def get_secret(self, key: str, default: str = "") -> str:
        raw = self.load_raw()
        val = raw.get(key, "").strip()
        if val:
            return val
        return os.environ.get(key, default).strip()

    def status_summary(self) -> dict[str, dict[str, Any]]:
        """Safe API view: configured flag + masked preview only."""
        raw = self.load_raw()
        all_keys = list(KNOWN_SECRET_KEYS) + [k for k in sorted(raw.keys()) if k not in KNOWN_SECRET_KEYS]
        out: dict[str, dict[str, Any]] = {}
        for k in all_keys:
            val = raw.get(k, "").strip()
            out[k] = {
                "configured": bool(val),
                "masked": mask_secret(val),
                "length": len(val),
            }
        return out

    def update_secrets(self, updates: dict[str, str | None]) -> dict[str, dict[str, Any]]:
        """Update or clear secret keys atomically. Empty string / None clears a key."""
        current = self.load_raw()
        for k, v in updates.items():
            key = str(k).strip()
            if not key or not key.replace("_", "").isalnum():
                raise ValueError(f"Invalid secret key name: {key!r}")
            if v is None or str(v).strip() == "":
                current.pop(key, None)
            else:
                val = str(v).strip()
                if "\n" in val or "\r" in val:
                    raise ValueError(f"Secret value for {key} cannot contain newlines")
                current[key] = val
        lines = [
            "# DaFeiYu-Box local secrets (DO NOT COMMIT TO GIT)",
        ]
        for k in sorted(current.keys()):
            lines.append(f"{k}={current[k]}")
        _atomic_write_text(self.env_path, "\n".join(lines) + "\n")
        return self.status_summary()

    def ensure_onebot_token(self) -> str:
        tok = self.get_secret("DFY_ONEBOT_TOKEN")
        if not tok:
            tok = "dfy_ob_" + secrets.token_urlsafe(24)
            self.update_secrets({"DFY_ONEBOT_TOKEN": tok})
        return tok

    def ensure_debug_token(self) -> str:
        if self.debug_token_path.is_file():
            tok = self.debug_token_path.read_text(encoding="utf-8", errors="replace").strip()
            if len(tok) >= 24:
                return tok
        tok = "dfy_dbg_" + secrets.token_urlsafe(32)
        _atomic_write_text(self.debug_token_path, tok + "\n")
        return tok
