"""Relative-path resolver for DaFeiYu-Box (zero hardcoded absolute user paths)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _detect_box_root() -> Path:
    env_root = os.environ.get("DAFEIYU_BOX_ROOT", "").strip()
    if env_root:
        return Path(env_root).resolve()
    # engine/control_hub/ssot/paths.py -> parents[3] == box root
    return Path(__file__).resolve().parents[3]


@dataclass(frozen=True)
class BoxPaths:
    root: Path
    engine: Path
    runtime: Path
    userdata: Path

    @property
    def templates(self) -> Path:
        return self.engine / "templates"

    @property
    def manifests(self) -> Path:
        return self.engine / "manifests"

    @property
    def engine_plugins(self) -> Path:
        return self.engine / "plugins"

    @property
    def config_dir(self) -> Path:
        return self.userdata / "config"

    @property
    def ecosystem_yaml(self) -> Path:
        return self.config_dir / "ecosystem.yaml"

    @property
    def snapshots_dir(self) -> Path:
        return self.config_dir / "snapshots"

    @property
    def secrets_dir(self) -> Path:
        return self.userdata / "secrets"

    @property
    def secrets_env(self) -> Path:
        return self.secrets_dir / "secrets.env"

    @property
    def debug_token_file(self) -> Path:
        return self.secrets_dir / "debug-token.txt"

    @property
    def prompts_dir(self) -> Path:
        return self.userdata / "prompts"

    @property
    def persona_md(self) -> Path:
        return self.prompts_dir / "persona.md"

    @property
    def style_overrides_yaml(self) -> Path:
        return self.prompts_dir / "style_overrides.yaml"

    @property
    def db_dir(self) -> Path:
        return self.userdata / "db"

    @property
    def voices_dir(self) -> Path:
        return self.userdata / "voices"

    @property
    def stickers_dir(self) -> Path:
        return self.userdata / "stickers"

    @property
    def logs_dir(self) -> Path:
        return self.userdata / "logs"

    @property
    def backups_dir(self) -> Path:
        return self.userdata / "backups"

    # Runtime generated / managed directories
    @property
    def runtime_python_dir(self) -> Path:
        return self.runtime / "python"

    @property
    def astrbot_dir(self) -> Path:
        return self.runtime / "astrbot"

    @property
    def astrbot_data(self) -> Path:
        return self.astrbot_dir / "data"

    @property
    def astrbot_config_dir(self) -> Path:
        return self.astrbot_data / "config"

    @property
    def astrbot_plugins_dir(self) -> Path:
        return self.astrbot_data / "plugins"

    @property
    def astrbot_cmd_config(self) -> Path:
        return self.astrbot_data / "cmd_config.json"

    @property
    def astrbot_db(self) -> Path:
        return self.astrbot_data / "data_v4.db"

    @property
    def snowluma_dir(self) -> Path:
        return self.runtime / "snowluma"

    @property
    def llama_dir(self) -> Path:
        return self.runtime / "llama"

    @property
    def llama_swap_yaml(self) -> Path:
        return self.llama_dir / "llama-swap.yaml"

    @property
    def voice_runtime_dir(self) -> Path:
        return self.runtime / "voice"

    @property
    def voice_proxy_config(self) -> Path:
        return self.voice_runtime_dir / "voice_proxy_config.json"

    @property
    def ffmpeg_bin_dir(self) -> Path:
        return self.runtime / "ffmpeg" / "bin"

    @property
    def electron_exe(self) -> Path:
        return self.runtime / "electron" / "electron.exe"

    @property
    def pet_app_dir(self) -> Path:
        return self.runtime / "pet-app"

    @property
    def pet_data_dir(self) -> Path:
        return self.runtime / "pet-data"

    @property
    def balance_snapshot_file(self) -> Path:
        return self.db_dir / "aliyun-coupon.json"

    @property
    def official_balance_jsonl(self) -> Path:
        return self.db_dir / "official-balance.jsonl"

    def resolve_rel(self, rel_or_abs: str | Path) -> Path:
        p = Path(rel_or_abs)
        if p.is_absolute():
            return p
        return (self.root / p).resolve()

    def ensure_userdata_layout(self) -> None:
        for d in (
            self.config_dir,
            self.snapshots_dir,
            self.secrets_dir,
            self.prompts_dir,
            self.db_dir,
            self.voices_dir,
            self.stickers_dir,
            self.logs_dir,
            self.backups_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)


def get_box_paths(root_override: str | Path | None = None) -> BoxPaths:
    root = Path(root_override).resolve() if root_override else _detect_box_root()
    env_ud = os.environ.get("DAFEIYU_BOX_USERDATA", "").strip()
    userdata = Path(env_ud).resolve() if env_ud else (root / "userdata")
    return BoxPaths(
        root=root,
        engine=root / "engine",
        runtime=root / "runtime",
        userdata=userdata,
    )
