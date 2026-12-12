"""Runtime configuration for JARVIS.

Everything is driven by environment variables (a .env file at the project
root is loaded automatically).  Any OpenAI-compatible endpoint works:
Groq, OpenRouter, Google Gemini's OpenAI shim, OpenAI, a local llama.cpp
server, Ollama's /v1 endpoint, etc.
"""

from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(exist_ok=True)


def _load_dotenv(path: Path) -> None:
    """Tiny .env loader (no external dependency)."""
    if not path.exists():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:]
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip("'").strip('"')
        # Real environment always wins over .env
        os.environ.setdefault(key, value)


_load_dotenv(ROOT / ".env")


def _str(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


HOST = _str("JARVIS_HOST", "127.0.0.1")
PORT = int(_str("JARVIS_PORT", "8000"))

# --- LLM -------------------------------------------------------------------
LLM_BASE_URL = _str("LLM_BASE_URL", "https://openrouter.ai/api/v1")
LLM_API_KEY = _str("LLM_API_KEY", "")
LLM_MODEL = _str("LLM_MODEL", "meta-llama/llama-3.3-70b-instruct:free")
LLM_TEMPERATURE = float(_str("LLM_TEMPERATURE", "0.4"))
LLM_MAX_TOKENS = int(_str("LLM_MAX_TOKENS", "1200"))
LLM_TIMEOUT = float(_str("LLM_TIMEOUT", "90"))

# --- Identity --------------------------------------------------------------
USER_NAME = _str("JARVIS_USER_NAME", "Commander")
ASSISTANT_NAME = _str("JARVIS_NAME", "JARVIS")
WAKE_WORD = _str("JARVIS_WAKE_WORD", "jarvis")

# --- Behaviour -------------------------------------------------------------
CONFIRM_RISKY = _bool("JARVIS_CONFIRM_RISKY", True)
SHELL_TIMEOUT = int(_str("JARVIS_SHELL_TIMEOUT", "30"))
MAX_TOOL_STEPS = int(_str("JARVIS_MAX_TOOL_STEPS", "32"))
# How long a tool may run inline before it drops to the background and JARVIS
# replies "running in the background, I'll report back". Known-slow tools
# (netsec scans, captures, cracks, raw shell, risky actions) skip the race and
# background instantly, so the ack is always sub-second.
SYNC_TOOL_BUDGET = float(_str("JARVIS_SYNC_BUDGET", "2.5"))
# How many user messages may be processed at the same time (true parallel
# conversations: ask a question while a big job is still running).
MAX_PARALLEL_TURNS = int(_str("JARVIS_MAX_PARALLEL_TURNS", "4"))
# How many tools inside one breath ("scan and port scan and status") run at
# the same time instead of one after another.
MAX_PARALLEL_TOOLS = int(_str("JARVIS_MAX_PARALLEL_TOOLS", "4"))
HISTORY_MESSAGES = int(_str("JARVIS_HISTORY_MESSAGES", "24"))
METRICS_INTERVAL = float(_str("JARVIS_METRICS_INTERVAL", "2.0"))

# --- Speech to text (optional server-side fallback) ------------------------
STT_MODEL = _str("JARVIS_STT_MODEL", "base.en")
STT_ENABLED = _bool("JARVIS_STT_ENABLED", True)

# --- Speech synthesis -------------------------------------------------------
# Engine order: Fish Audio (cloud, natural — if FISH_API_KEY is set) →
# Piper (local fallback, always available).
#   FISH_MODEL: s1 (fastest/cheapest), s2.1-pro, s3-pro (best),
#               s3-pro-free (free developer tier).
#   FISH_REFERENCE_ID: a voice model id from https://fish.audio/explore —
#               leave empty for Fish's default voice.
FISH_API_KEY = _str("FISH_API_KEY", "")
FISH_MODEL = _str("FISH_MODEL", "s1")
FISH_REFERENCE_ID = _str("FISH_REFERENCE_ID", "")
FISH_LATENCY = _str("FISH_LATENCY", "balanced")

# Piper fallback: voice name or path (a .onnx file, or a model in backend/voice/).
TTS_VOICE = _str("JARVIS_TTS_VOICE", "en_GB-alan-medium")

# Optional SearXNG instance for richer web search, e.g. http://127.0.0.1:8888
SEARX_URL = _str("JARVIS_SEARX_URL", "")


def llm_configured() -> bool:
    key = LLM_API_KEY
    return bool(key) and not key.lower().startswith(("your", "paste", "changeme", "sk-xxx"))


def public_config() -> dict:
    """Safe subset exposed to the frontend."""
    return {
        "assistant_name": ASSISTANT_NAME,
        "user_name": USER_NAME,
        "wake_word": WAKE_WORD,
        "llm_configured": llm_configured(),
        "llm_model": LLM_MODEL if llm_configured() else "",
        "stt_enabled": STT_ENABLED,
        "tts_engine": "fish" if FISH_API_KEY else "piper",
    }
