# Third-Party Notices & Attributions

`DaFeiYu-Box` is released under the **GNU Affero General Public License v3.0 (AGPL-3.0)** (see `LICENSE`) to remain fully compatible with AstrBot and vendored AGPL-3.0 community plugins.

This repository incorporates or integrates with the following open-source projects and community plugins. Each vendored component retains its original `LICENSE` file and copyright notice in its directory.

## Core Framework & Vendored Plugins

| Component | Upstream Author / Project | Upstream License | Notes |
|---|---|---|---|
| **AstrBot** | AstrBotDevs (`https://github.com/AstrBotDevs/AstrBot`) | AGPL-3.0 | Core bot framework (installed into `runtime/` at setup time) |
| **astrbot_plugin_livingmemory** | lxfight (`https://github.com/lxfight-s-Astrbot-Plugins/astrbot_plugin_livingmemory`) | AGPL-3.0 | Vendored modified version in `engine/plugins/vendor/livingmemory` (sqlite-vec, reranker, dual-ID recall, health guard, emotion weight) |
| **astrbot_plugin_vision** | rytte (`https://github.com/rytte/astrbot_plugin_vision`) | AGPL-3.0 | Vendored modified version in `engine/plugins/vendor/vision` (tiered video grid sampling & source metadata) |
| **astrbot_plugin_fish_heart** | LLL, Vivy33 (`https://github.com/Vivy33/astrbot_plugin_fish_heart`) | MIT | Vendored modified version in `engine/plugins/vendor/fish_heart` (growth layer, prospective threads, anti-spam self-heal) |
| **dafeiyu_clean / dafeiyu_signature** | Original scaffold by zexuan604; rewritten & extended by DaFeiYu-Box | AGPL-3.0 | Rewritten 2-Call routing, externalized config, dynamic tool gating, explicit voice tag protocol |

## Optional External Runtimes & Services (Downloaded On Demand via `manifest.json`)

- **SnowLuma**: OneBot v11 QQ protocol adapter (optional managed mode; users may also connect any external OneBot v11 implementation such as NapCat or LLOneBot).
- **llama-swap** & **llama.cpp**: Declarative local model router and inference engine (MIT).
- **Breeze TTS 2**: Local Vulkan GPU text-to-speech engine (optional `voice-pack`).
- **SenseVoice / sherpa-onnx**: Local CPU ONNX speech recognition engine (Apache-2.0, optional `voice-pack`).
- **FFmpeg**: Video/audio transcoding and frame extraction (LGPL/GPL, optional `media-pack`).
- **dsh-nekowhale-stickers** (`https://github.com/Loping151/dsh-nekowhale-stickers`): Community sticker metadata/generator integration (optional `sticker-pack`).
- **Keenable Search API** (`https://keenable.ai`): Standalone zero-LLM-cost web search endpoint used by `dafeiyu_web`.
