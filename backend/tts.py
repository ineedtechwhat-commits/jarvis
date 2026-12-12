"""Server-side neural TTS (Piper). Fully local, no cloud, no keys.

The voice model lives in backend/voice/ (gitignored — download on first run).
Loaded lazily once and kept warm; synthesis is CPU-bound so it runs in a
worker thread to keep the event loop snappy.
"""

from __future__ import annotations

import io
import re
import threading
import wave
from pathlib import Path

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
