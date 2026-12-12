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


# LRU cache of synthesized clips — repeated short replies (acks, greetings)
# play back instantly instead of paying synthesis latency again.
from collections import OrderedDict  # noqa: E402

_CLIP_CACHE: "OrderedDict[str, tuple[bytes, str]]" = OrderedDict()
_CLIP_CACHE_MAX = 16  # smaller for testing; bump to 32 for prod


def _cache_key(text: str) -> str:
    import hashlib

    seed = f"{config.FISH_MODEL}|{config.FISH_REFERENCE_ID}|{text}"
    return hashlib.sha1(seed.encode()).hexdigest()


def _cache_get(text: str) -> tuple[bytes, str] | None:
    hit = _CLIP_CACHE.get(_cache_key(text))
    if hit is not None:
        _CLIP_CACHE.move_to_end(_cache_key(text))
    return hit


def _cache_put(text: str, item: tuple[bytes, str]) -> None:
    _CLIP_CACHE[_cache_key(text)] = item
    _CLIP_CACHE.move_to_end(_cache_key(text))
    while len(_CLIP_CACHE) > _CLIP_CACHE_MAX:
        _CLIP_CACHE.popitem(last=False)


async def open_fish(text: str) -> tuple | None:
    """Open a Fish Audio streaming synthesis.

    Returns (async_chunk_iterator, mime) with the first chunk already
    buffered — the caller can start sending audio to the browser while Fish
    is still generating the rest. Returns None (and logs) on any failure so
    the caller falls back to Piper: bad key, no credits, rate limit, network.
    """
    key = config.FISH_API_KEY
    clean = sanitize(text)[:1200]
    if not key or not clean:
        return None
    hit = _cache_get(clean)
    if hit is not None:

        async def _from_cache():
            yield hit[0]

        return _from_cache(), hit[1]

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
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "model": config.FISH_MODEL or "s1",
    }
    client = httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=4.0))
    try:
        req = client.build_request("POST", "https://api.fish.audio/v1/tts", headers=headers, json=body)
        res = await client.send(req, stream=True)
    except Exception as exc:
        await client.aclose()
        print(f"[tts] fish audio unreachable ({exc}) — falling back to piper", flush=True)
        return None
    if res.status_code != 200:
        detail = ""
        try:
            detail = str(res.json().get("message") or "")[:120]
        except Exception:
            detail = (res.text or "")[:120]
        print(f"[tts] fish audio failed ({res.status_code}) {detail} — falling back to piper", flush=True)
        await res.aclose()
        await client.aclose()
        return None

    async def _gen():
        got = bytearray()
        try:
            async for chunk in res.aiter_bytes(4096):
                got.extend(chunk)
                yield chunk
            if len(got) <= 600_000:  # keep only reasonable clips
                _cache_put(clean, (bytes(got), "audio/mpeg"))
        except Exception:
            pass  # client walked away mid-clip; nothing to salvage
        finally:
            await res.aclose()
            await client.aclose()

    return _gen(), "audio/mpeg"


async def speak_fish(text: str) -> tuple[bytes, str] | None:
    """Full-clip Fish synthesis (used for probing; the server streams instead).
    Returns (audio_bytes, mime), or None so the caller falls back to Piper."""
    opened = await open_fish(text)
    if opened is None:
        return None
    gen, mime = opened
    chunks = []
    try:
        async for chunk in gen:
            chunks.append(chunk)
    except Exception:
        return None
    data = b"".join(chunks)
    return (data, mime) if data else None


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
