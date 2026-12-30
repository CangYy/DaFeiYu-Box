"""Built-in provider templates and one-click model routing presets."""

from __future__ import annotations

from typing import Any

PROVIDER_TEMPLATES: dict[str, dict[str, Any]] = {
    "dashscope": {
        "label": "阿里云百炼 DashScope (OpenAI 兼容)",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "api_key_env": "DFY_DASHSCOPE_API_KEY",
        "recommended_models": {
            "chat_main": "deepseek-v4-pro",
            "router_fast": "deepseek-v4.1-flash-1214",
            "vision_image": "qwen4-35b-a3b",
            "vision_video": "deepseek-v4.1-flash-1214",
            "memory_writer": "deepseek-v4-pro",
            "embedding": "text-embedding-v3",
        },
    },
    "deepseek": {
        "label": "DeepSeek 官方 API",
        "base_url": "https://api.deepseek.com/v1",
        "api_key_env": "DFY_DEEPSEEK_API_KEY",
        "recommended_models": {
            "chat_main": "deepseek-chat",
            "router_fast": "deepseek-chat",
            "vision_image": "deepseek-chat",
            "vision_video": "deepseek-chat",
            "memory_writer": "deepseek-chat",
        },
    },
    "openrouter": {
        "label": "OpenRouter",
        "base_url": "https://openrouter.ai/api/v1",
        "api_key_env": "DFY_OPENROUTER_API_KEY",
        "recommended_models": {
            "chat_main": "deepseek/deepseek-chat",
            "router_fast": "google/gemini-2.5-flash",
            "vision_image": "google/gemini-2.5-flash",
            "vision_video": "google/gemini-2.5-flash",
            "memory_writer": "deepseek/deepseek-chat",
        },
    },
    "siliconflow": {
        "label": "硅基流动 SiliconFlow",
        "base_url": "https://api.siliconflow.cn/v1",
        "api_key_env": "DFY_SILICONFLOW_API_KEY",
        "recommended_models": {
            "chat_main": "deepseek-ai/DeepSeek-V3",
            "router_fast": "Qwen/Qwen2.5-7B-Instruct",
            "vision_image": "Qwen/Qwen2.5-VL-72B-Instruct",
            "vision_video": "Qwen/Qwen2.5-VL-72B-Instruct",
            "memory_writer": "deepseek-ai/DeepSeek-V3",
            "embedding": "BAAI/bge-m3",
        },
    },
    "custom": {
        "label": "自定义 OpenAI 兼容反代 / 本地网关",
        "base_url": "http://127.0.0.1:8000/v1",
        "api_key_env": "DFY_CUSTOM_API_KEY",
        "recommended_models": {},
    },
}


def apply_model_preset(
    preset_id: str,
    base_provider: str = "dashscope",
    use_local_cpu_retrieval: bool = False,
) -> dict[str, Any]:
    """Build a complete `models` section dict for the requested preset."""
    tpl = PROVIDER_TEMPLATES.get(base_provider, PROVIDER_TEMPLATES["dashscope"])
    rec = tpl.get("recommended_models", {})

    if preset_id == "single_key_minimal":
        main_m = rec.get("chat_main", "deepseek-v4-pro")
        fast_m = rec.get("router_fast", main_m)
        vis_m = rec.get("vision_image", fast_m)
        return {
            "preset": "single_key_minimal",
            "providers": {
                "primary": {
                    "kind": "openai_compatible",
                    "label": tpl["label"],
                    "base_url": tpl["base_url"],
                    "api_key_env": "DFY_PRIMARY_API_KEY",
                    "timeout_sec": 120,
                }
            },
            "slots": {
                "chat_main": {"provider": "primary", "model": main_m, "temperature": 0.9, "enable_thinking": True, "thinking_budget": 320, "max_tokens": 2048, "fallbacks": []},
                "router_fast": {"provider": "primary", "model": fast_m, "temperature": 0.2, "enable_thinking": False, "thinking_budget": 0, "max_tokens": 512, "fallbacks": []},
                "vision_image": {"provider": "primary", "model": vis_m, "temperature": 0.2, "enable_thinking": False, "thinking_budget": 0, "max_tokens": 1600, "fallbacks": []},
                "vision_video": {"provider": "primary", "model": fast_m, "temperature": 0.2, "enable_thinking": False, "thinking_budget": 0, "max_tokens": 1200, "fallbacks": []},
                "memory_writer": {"provider": "primary", "model": main_m, "temperature": 0.3, "enable_thinking": False, "thinking_budget": 0, "max_tokens": 4096, "fallbacks": []},
                "embedding": {
                    "backend": "local_llama_swap" if use_local_cpu_retrieval else "cloud_api",
                    "provider": "primary",
                    "model": rec.get("embedding", "text-embedding-v3"),
                    "local_url": "http://127.0.0.1:11434/v1",
                    "local_model": "qwen3-embedding-0.6b",
                },
                "reranker": {
                    "enabled": use_local_cpu_retrieval,
                    "backend": "local_llama_swap",
                    "provider": "primary",
                    "model": "gte-rerank",
                    "local_url": "http://127.0.0.1:11434/v1/rerank",
                    "local_model": "bge-reranker-v2-m3",
                },
            },
        }

    if preset_id == "budget_saver":
        fast_m = rec.get("router_fast", "deepseek-v4.1-flash-1214")
        vis_m = rec.get("vision_image", fast_m)
        return {
            "preset": "budget_saver",
            "providers": {
                "primary": {
                    "kind": "openai_compatible",
                    "label": tpl["label"],
                    "base_url": tpl["base_url"],
                    "api_key_env": "DFY_PRIMARY_API_KEY",
                    "timeout_sec": 120,
                }
            },
            "slots": {
                "chat_main": {"provider": "primary", "model": fast_m, "temperature": 0.85, "enable_thinking": False, "thinking_budget": 0, "max_tokens": 1536, "fallbacks": []},
                "router_fast": {"provider": "primary", "model": fast_m, "temperature": 0.2, "enable_thinking": False, "thinking_budget": 0, "max_tokens": 512, "fallbacks": []},
                "vision_image": {"provider": "primary", "model": vis_m, "temperature": 0.2, "enable_thinking": False, "thinking_budget": 0, "max_tokens": 1200, "fallbacks": []},
                "vision_video": {"provider": "primary", "model": fast_m, "temperature": 0.2, "enable_thinking": False, "thinking_budget": 0, "max_tokens": 1000, "fallbacks": []},
                "memory_writer": {"provider": "primary", "model": fast_m, "temperature": 0.3, "enable_thinking": False, "thinking_budget": 0, "max_tokens": 2048, "fallbacks": []},
                "embedding": {
                    "backend": "local_llama_swap" if use_local_cpu_retrieval else "cloud_api",
                    "provider": "primary",
                    "model": rec.get("embedding", "text-embedding-v3"),
                    "local_url": "http://127.0.0.1:11434/v1",
                    "local_model": "qwen3-embedding-0.6b",
                },
                "reranker": {
                    "enabled": use_local_cpu_retrieval,
                    "backend": "local_llama_swap",
                    "provider": "primary",
                    "model": "gte-rerank",
                    "local_url": "http://127.0.0.1:11434/v1/rerank",
                    "local_model": "bge-reranker-v2-m3",
                },
            },
        }

    # multi_slot_flagship (recommended production multi-model routing)
    return {
        "preset": "multi_slot_flagship",
        "providers": {
            "dashscope": {
                "kind": "openai_compatible",
                "label": PROVIDER_TEMPLATES["dashscope"]["label"],
                "base_url": PROVIDER_TEMPLATES["dashscope"]["base_url"],
                "api_key_env": "DFY_DASHSCOPE_API_KEY",
                "timeout_sec": 120,
            },
            "deepseek": {
                "kind": "openai_compatible",
                "label": PROVIDER_TEMPLATES["deepseek"]["label"],
                "base_url": PROVIDER_TEMPLATES["deepseek"]["base_url"],
                "api_key_env": "DFY_DEEPSEEK_API_KEY",
                "timeout_sec": 120,
            },
        },
        "slots": {
            "chat_main": {
                "provider": "dashscope",
                "model": "deepseek-v4-pro",
                "temperature": 0.9,
                "enable_thinking": True,
                "thinking_budget": 320,
                "max_tokens": 2048,
                "fallbacks": ["dashscope/qwen4-max", "dashscope/deepseek-v4.1-flash-1214", "deepseek/deepseek-chat"],
            },
            "router_fast": {
                "provider": "dashscope",
                "model": "deepseek-v4.1-flash-1214",
                "temperature": 0.2,
                "enable_thinking": False,
                "thinking_budget": 0,
                "max_tokens": 512,
                "fallbacks": ["deepseek/deepseek-chat"],
            },
            "vision_image": {
                "provider": "dashscope",
                "model": "qwen4-35b-a3b",
                "temperature": 0.2,
                "enable_thinking": False,
                "thinking_budget": 0,
                "max_tokens": 1600,
                "fallbacks": ["dashscope/qwen4-max"],
            },
            "vision_video": {
                "provider": "dashscope",
                "model": "deepseek-v4.1-flash-1214",
                "temperature": 0.2,
                "enable_thinking": False,
                "thinking_budget": 0,
                "max_tokens": 1200,
                "fallbacks": [],
            },
            "memory_writer": {
                "provider": "dashscope",
                "model": "deepseek-v4-pro",
                "temperature": 0.3,
                "enable_thinking": False,
                "thinking_budget": 0,
                "max_tokens": 4096,
                "fallbacks": ["dashscope/deepseek-v4.1-flash-1214"],
            },
            "embedding": {
                "backend": "local_llama_swap" if use_local_cpu_retrieval else "cloud_api",
                "provider": "dashscope",
                "model": "text-embedding-v3",
                "local_url": "http://127.0.0.1:11434/v1",
                "local_model": "qwen3-embedding-0.6b",
            },
            "reranker": {
                "enabled": use_local_cpu_retrieval,
                "backend": "local_llama_swap",
                "provider": "dashscope",
                "model": "gte-rerank",
                "local_url": "http://127.0.0.1:11434/v1/rerank",
                "local_model": "bge-reranker-v2-m3",
            },
        },
    }
