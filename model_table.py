"""Every cloud model name AirGPT sends, in one table. The next rename is one edit here.

Code asks model_id(key, env); the page reads rows() through GET /api/models. A row's
`override` names an env.local / environment variable that replaces the id without a
code change. `source` is the vendor page the id was read from on CHECKED. No id here
has been proved by a live call with a real key.
"""
from __future__ import annotations

import os
import re

CHECKED = "2026-12-25"

_ANTHROPIC = "https://platform.claude.com/docs/en/models/overview"
_OPENAI = "https://developers.openai.com/api/docs/models"
_GEMINI = "https://ai.google.dev/gemini-api/docs/deprecations"
_GROQ = "https://console.groq.com/docs/models"
_OPENROUTER = "https://openrouter.ai/api/v1/models"
_DEEPSEEK = "https://api-docs.deepseek.com/quick_start/pricing"
_SEALION = "https://docs.sea-lion.ai/guides/inferencing/api"
_OLLAMA = "https://ollama.com/library/qwen3"

# key: (provider, what it is used for, model id, override variable or "", source)
TABLE: dict[str, tuple[str, str, str, str, str]] = {
    "anthropic": ("Anthropic", "chat", "claude-sonnet-5-6", "ANTHROPIC_MODEL", _ANTHROPIC),
    "openai": ("OpenAI", "chat", "gpt-6-luna", "OPENAI_MODEL", _OPENAI),
    "google": ("Google", "chat, images, routing", "gemini-3.5-flash-lite", "AIRGPT_GEMINI_MODEL", _GEMINI),
    "google_research": ("Google", "idea to paper", "gemini-3.6-flash", "", _GEMINI),
    "groq_1": ("Groq", "chat, first choice", "openai/gpt-oss-120b", "", _GROQ),
    "groq_2": ("Groq", "chat, second choice (preview model)", "qwen/qwen3.8-27b", "", _GROQ),
    "groq_fast": ("Groq", "chat fallback and routing", "openai/gpt-oss-20b", "", _GROQ),
    "openrouter_llama": ("OpenRouter", "chat", "meta-llama/llama-3.3-70b-instruct", "", _OPENROUTER),
    "openrouter_gemini": ("OpenRouter", "chat and images", "google/gemini-3.5-flash-lite",
                          "AIRGPT_OPENROUTER_GEMINI_MODEL", _OPENROUTER),
    "openrouter_openai": ("OpenRouter", "images fallback", "openai/gpt-6-luna", "", _OPENROUTER),
    "deepseek": ("DeepSeek", "chat", "deepseek-flash", "AIRGPT_DEEPSEEK_CHAT_MODEL", _DEEPSEEK),
    "deepseek_reasoner": ("DeepSeek", "thinking", "deepseek-flash",
                          "AIRGPT_DEEPSEEK_REASONER_MODEL", _DEEPSEEK),
    "sea_lion": ("SEA-LION", "Southeast Asian languages", "aisingapore/Qwen-SEA-LION-v5-27B",
                 "SEA_LION_MODEL", _SEALION),
    "ollama": ("Ollama (this PC)", "local chat", "qwen3:8b", "OLLAMA_MODEL", _OLLAMA),
}

_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,79}$")


def model_id(key: str, env: dict | None = None) -> str:
    """The id for `key`: the override variable when it holds a plausible id, else the table."""
    _provider, _use, default, override, _source = TABLE[key]
    if override:
        raw = str((env or {}).get(override) or os.environ.get(override) or "").strip()
        if raw and _MODEL_ID_RE.match(raw):
            return raw
    return default


def rows(env: dict | None = None) -> list[dict]:
    """What the page shows: the id that will really be sent, per use."""
    return [
        {"key": k, "provider": p, "use": use, "model": model_id(k, env),
         "override": override, "source": source, "checked": CHECKED}
        for k, (p, use, _default, override, source) in TABLE.items()
    ]
