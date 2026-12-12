"""Server-side neural TTS.

Engine order:
1. Fish Audio (https://fish.audio) — cloud, very natural, used when FISH_API_KEY
   is set in .env. Returns mp3.
2. Piper — fully local fallback (no keys, no network). The voice model lives in
   backend/voice/ (gitignored — download on first run). Loaded lazily once and
   kept warm; synthesis is CPU-bound so it runs in a worker thread.
"""

from __future__ import annotations

import io
import re
import threading
import wave
from pathlib import Path

import httpx

from . import config

_VOICE_DIR = Path(__file__).parent / "voice"
_lock = threading.Lock()
_voice = None  # PiperVoice, loaded once
_failed = False

# Markdown / emoji / URL scrubbing so Piper never speaks decoration.
_MD_PATTERNS = [
    (re.compile(r"```[\w+-]*\n?([\s\S]*?)```"), r" \1 "),  # keep code content
    (re.compile(r"`([^`]+)`"), r"\1"),
    (re.compile(r"\[([^\]]+)\]\([^)]+\)"), r"\1"),
    (re.compile(r"https?://\S+"), " link. "),
    (re.compile(r"(?m)^\s*[-•*]\s+"), " "),               # bullet markers
    (re.compile(r"\$\s+"), " "),               # shell prompt "$ cmd" → "cmd"
    (re.compile(r"[*_#>|~]"), " "),
    (re.compile(r"[\u2500-\u257f]"), " "),     # box-drawing
    (re.compile(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F]"), " "),  # emoji/symbols
    (re.compile(r"\s*·\s*"), ", "),            # mid-dot separator → spoken pause
    (re.compile(r"\s+"), " "),
]


def sanitize(text: str) -> str:
    out = str(text or "")
    for pattern, repl in _MD_PATTERNS:
        out = pattern.sub(repl, out)
    return out.strip()


# ---------------------------------------------------------------------------
# Fish Audio (cloud, optional — tried before Piper when a key is configured)
# ---------------------------------------------------------------------------

def fish_available() -> bool:
    return bool(config.FISH_API_KEY)


async def speak_fish(text: str) -> tuple[bytes, str] | None:
    """Synthesize via Fish Audio. Returns (audio_bytes, mime), or None so the
    caller falls back to Piper (bad key, no credits, network, rate limit)."""
    key = config.FISH_API_KEY
    clean = sanitize(text)[:1200]
    if not key or not clean:
        return None
    body: dict = {
        "text": clean,
        "format": "mp3",
        "mp3_bitrate": 128,
        "latency": config.FISH_LATENCY or "balanced",
        "normalize": True,
        "chunk_length": 300,
    }
    if config.FISH_REFERENCE_ID:
        body["reference_id"] = config.FISH_REFERENCE_ID
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=4.0)) as client:
            res = await client.post(
                "https://api.fish.audio/v1/tts",
                headers={
                    "Authorization": f"Bearer {key}",
                    "Content-Type": "application/json",
                    "model": config.FISH_MODEL or "s1",
                },
                json=body,
            )
        if res.status_code == 200 and res.content:
            return res.content, "audio/mpeg"
        detail = ""
        try:
            detail = str(res.json().get("message") or "")[:120]
        except Exception:
            detail = res.text[:120]
        print(f"[tts] fish audio failed ({res.status_code}) {detail} — falling back to piper", flush=True)
    except Exception as exc:
        print(f"[tts] fish audio unreachable ({exc}) — falling back to piper", flush=True)
    return None


def available() -> bool:
    model = _resolve_model()
    return model is not None


def _resolve_model() -> Path | None:
    configured = getattr(config, "TTS_VOICE", "") or ""
    if configured:
        p = Path(configured).expanduser()
        if p.is_file():
            return p
        cand = _VOICE_DIR / f"{configured}.onnx"
        if cand.is_file():
            return cand
    if _VOICE_DIR.is_dir():
        onnx = sorted(_VOICE_DIR.glob("*.onnx"))
        if onnx:
            return onnx[0]
    return None


def _load():
    global _voice, _failed
    if _voice is not None or _failed:
        return _voice
    with _lock:
        if _voice is not None or _failed:
            return _voice
        model = _resolve_model()
        if model is None:
            _failed = True
            return None
        try:
            from piper_tts import PiperVoice

            _voice = PiperVoice.load(str(model))
        except Exception:
            _failed = True
            _voice = None
    return _voice


def warmup() -> bool:
    """Preload the model (call at startup) so the first speak is instant."""
    return _load() is not None


def speak_wav(text: str, rate: float = 1.0) -> bytes | None:
    """Synthesize text to a complete WAV file in memory. None if unavailable."""
    voice = _load()
    if voice is None:
        return None
    clean = sanitize(text)[:1200]
    if not clean:
        return None
    buf = io.BytesIO()
    from piper_tts.config import SynthesisConfig

    syn = SynthesisConfig(length_scale=max(0.5, 1.0 / max(0.5, rate)))
    try:
        with wave.open(buf, "wb") as wav:
            voice.synthesize_wav(clean, wav, syn_config=syn)
    except Exception:
        return None
    return buf.getvalue()
