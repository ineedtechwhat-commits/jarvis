"""JARVIS backend: WebSocket bridge between the HUD and the real world."""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import time
import uuid
import wave
from pathlib import Path

import psutil
from fastapi import FastAPI, File, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import config, memory, tools
from .llm import JarvisBrain

ROOT = Path(__file__).resolve().parent.parent
APP_DIR = ROOT / "app"

app = FastAPI(title="JARVIS", version="1.0")
brain = JarvisBrain()

clients: set["Client"] = set()


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------

_last_net: tuple[float, int, int] | None = None


def _gather_metrics() -> dict:
    global _last_net
    now = time.monotonic()
    net = psutil.net_io_counters()
    rx_mbps = tx_mbps = 0.0
    if _last_net:
        dt = max(1e-6, now - _last_net[0])
        rx_mbps = max(0.0, (net.bytes_recv - _last_net[1]) * 8 / dt / 1e6)
        tx_mbps = max(0.0, (net.bytes_sent - _last_net[2]) * 8 / dt / 1e6)
    _last_net = (now, net.bytes_recv, net.bytes_sent)

    temps = tools._temps()
    temp = max(temps.values()) if temps else None
    mem = psutil.virtual_memory()
    swap = psutil.swap_memory()
    disk = psutil.disk_usage("/")
    load = os.getloadavg()[0] if hasattr(os, "getloadavg") else 0.0

    battery = None
    try:
        b = psutil.sensors_battery()
        if b:
            battery = {"percent": round(b.percent), "charging": bool(b.power_plugged)}
    except Exception:
        pass

    procs = []
    for p in psutil.process_iter(["pid", "name", "cpu_percent", "memory_percent"]):
        try:
            procs.append({
                "pid": p.info["pid"],
                "name": (p.info["name"] or "?")[:22],
                "cpu": round(p.info.get("cpu_percent") or 0, 1),
                "mem": round(p.info.get("memory_percent") or 0, 1),
            })
        except Exception:
            continue
    procs.sort(key=lambda x: (x["cpu"], x["mem"]), reverse=True)

    return {
        "type": "metrics",
        "ts": time.time(),
        "cpu": round(psutil.cpu_percent(interval=None)),
        "ram": round(mem.percent),
        "swap": round(swap.percent),
        "disk": round(disk.percent),
        "temp": round(temp, 1) if temp is not None else None,
        "gpu": tools._gpu_load(),
        "load": round(load / max(1, os.cpu_count() or 1) * 100),
        "net_in": round(rx_mbps, 1),
        "net_out": round(tx_mbps, 1),
        "battery": battery,
        "uptime": round(time.time() - psutil.boot_time()),
        "procs": procs[:6],
        "host": os.uname().nodename,
        "cores": os.cpu_count() or 1,
    }


# ---------------------------------------------------------------------------
# WebSocket client
# ---------------------------------------------------------------------------

class Client:
    def __init__(self, ws: WebSocket, session: str | None = None) -> None:
        self.ws = ws
        self.session = session or f"session-{uuid.uuid4().hex[:8]}"
        self.pending: dict[str, asyncio.Future] = {}
        self._turns: set[asyncio.Task] = set()
        self._active = 0  # turns in flight, drives THINKING/IDLE

    async def send(self, payload: dict) -> None:
        try:
            await self.ws.send_json(payload)
        except Exception:
            pass

    async def confirm(self, tool: str, args: dict, reason: str) -> bool:
        cid = uuid.uuid4().hex[:8]
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self.pending[cid] = fut
        await self.send({
            "type": "confirm_request",
            "id": cid,
            "tool": tool,
            "args": args,
            "reason": reason,
        })
        try:
            return bool(await asyncio.wait_for(fut, 180))
        except asyncio.TimeoutError:
            return False
        finally:
            self.pending.pop(cid, None)

    async def metrics_loop(self) -> None:
        while True:
            await self.send(_gather_metrics())
            await asyncio.sleep(config.METRICS_INTERVAL)

    async def handle_user_text(self, text: str) -> None:
        if not text.strip():
            return
        self._active += 1
        if self._active == 1:
            await self.send({"type": "state", "state": "THINKING"})
        try:
            await brain.respond(text, self.session, self.send, self.confirm)
        except Exception as exc:  # pragma: no cover - defensive
            await self.send({"type": "log", "level": "warn", "msg": f"Agent error: {exc}"})
            await self.send({"type": "assistant_final", "text": "Something broke on my side. Check the logs."})
        finally:
            self._active -= 1
            if self._active <= 0:
                self._active = 0
                await self.send({"type": "state", "state": "IDLE"})

    async def run(self) -> None:
        await self.ws.accept()
        clients.add(self)
        await self.send({"type": "hello", "config": config.public_config(), "session": self.session})
        await self.send(_gather_metrics())
        metrics_task = asyncio.create_task(self.metrics_loop())

        try:
            while True:
                raw = await self.ws.receive_text()
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                kind = msg.get("type")

                if kind == "user_text":
                    text = str(msg.get("text") or "")
                    if not text.strip():
                        continue
                    if len(self._turns) >= config.MAX_PARALLEL_TURNS:
                        await self.send({"type": "log", "level": "warn",
                                         "msg": "That's more than I can juggle at once — one moment."})
                        continue
                    # Each message becomes its own concurrent turn: chat freely
                    # while a big job runs. Events are tagged with a stream id
                    # so replies render as separate bubbles in order.
                    turn = asyncio.create_task(self.handle_user_text(text))
                    self._turns.add(turn)
                    turn.add_done_callback(self._turns.discard)

                elif kind == "confirm_response":
                    fut = self.pending.get(msg.get("id"))
                    if fut and not fut.done():
                        fut.set_result(bool(msg.get("approved")))

                elif kind == "clear_history":
                    memory.clear_session(self.session)
                    await self.send({"type": "log", "level": "ok", "msg": "Conversation history cleared"})

                elif kind == "ping":
                    await self.send({"type": "pong"})

        except WebSocketDisconnect:
            pass
        except Exception as exc:  # pragma: no cover
            print(f"[ws] error: {exc}")
        finally:
            metrics_task.cancel()
            for turn in list(self._turns):
                turn.cancel()
            clients.discard(self)


# ---------------------------------------------------------------------------
# Timer notifications → all connected HUDs
# ---------------------------------------------------------------------------

async def _notify_all(title: str, message: str) -> None:
    for client in list(clients):
        await client.send({"type": "notification", "title": title, "message": message})
        await client.send({"type": "log", "level": "ok", "msg": f"{title}: {message}"})


tools.set_notifier(_notify_all)


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket, session: str = "") -> None:
    clean = re.sub(r"[^A-Za-z0-9_-]", "", session)[:64] or None
    await Client(ws, clean).run()


# ---------------------------------------------------------------------------
# Speech-to-text (optional fallback for browsers without Web Speech API)
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Speech-to-text (faster-whisper, fully local) — streaming over /ws/stt
# ---------------------------------------------------------------------------

_whisper = None
_whisper_lock = asyncio.Lock()


async def _get_whisper():
    """Load the local whisper model once (warmed at startup)."""
    global _whisper
    async with _whisper_lock:
        if _whisper is None:
            from faster_whisper import WhisperModel  # type: ignore
            _whisper = await asyncio.to_thread(
                WhisperModel, config.STT_MODEL, device="cpu", compute_type="int8"
            )
    return _whisper


def _pcm_wav(pcm: bytes, rate: int = 16000) -> io.BytesIO:
    out = io.BytesIO()
    with wave.open(out, "wb") as fh:
        fh.setnchannels(1)
        fh.setsampwidth(2)
        fh.setframerate(rate)
        fh.writeframes(pcm)
    out.seek(0)
    return out


def _run_whisper(model, src) -> str:
    """Fast transcription profile: greedy decode, no timestamps, VAD trims
    silence (kills hallucinations on quiet audio), no cross-segment state."""
    segments, _info = model.transcribe(
        src,
        language="en",
        beam_size=1,
        temperature=0.0,
        vad_filter=True,
        without_timestamps=True,
        condition_on_previous_text=False,
    )
    return " ".join(s.text.strip() for s in segments).strip()


async def _transcribe_pcm(pcm: bytes, rate: int = 16000) -> str:
    if len(pcm) < rate:  # < 0.5 s of audio — nothing worth a decode pass
        return ""
    model = await _get_whisper()
    bio = _pcm_wav(pcm, rate)
    return await asyncio.to_thread(_run_whisper, model, bio)


@app.post("/api/stt")
async def stt(file: UploadFile = File(...)):
    if not config.STT_ENABLED:
        return JSONResponse({"error": "server STT disabled"}, status_code=503)
    data = await file.read()
    if not data:
        return JSONResponse({"error": "empty upload"}, status_code=400)

    suffix = Path(file.filename or "audio.webm").suffix or ".webm"
    tmp = Path("/tmp/opencode") / f"jarvis-stt-{uuid.uuid4().hex[:8]}{suffix}"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_bytes(data)

    try:
        model = await _get_whisper()
        try:
            text = await asyncio.to_thread(_run_whisper, model, str(tmp))
        except Exception:
            text = await asyncio.to_thread(_run_whisper, model, io.BytesIO(data))
        return {"text": text}
    except ImportError:
        return JSONResponse(
            {"error": "faster-whisper not installed (pip install faster-whisper)"},
            status_code=503,
        )
    except Exception as exc:
        return JSONResponse({"error": f"transcription failed: {exc}"}, status_code=500)
    finally:
        tmp.unlink(missing_ok=True)


@app.websocket("/ws/stt")
async def ws_stt(ws: WebSocket):
    """Live streaming STT.

    The client pushes 16 kHz mono PCM-16 binary frames; while the user is
    still talking the server re-decodes a rolling window every ~0.6 s and
    sends {"type":"partial","text":...}. When the client sends
    {"type":"stop"} (voice paused or mic released) it decodes the whole
    utterance and answers {"type":"final","text":...}.
    """
    await ws.accept()
    buf = bytearray()
    scanned = 0      # bytes already covered by the last partial pass
    last_text = ""
    try:
        while True:
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                return
            if msg.get("bytes"):
                buf.extend(msg["bytes"])
                if len(buf) - scanned >= 9600:  # ≥0.6 s of new audio
                    scanned = len(buf)
                    window = bytes(buf[-480000:])  # partials look back 15 s max
                    try:
                        text = await _transcribe_pcm(window)
                    except Exception as exc:
                        try:
                            await ws.send_json({"type": "error", "error": str(exc)[:140]})
                        except Exception:
                            return
                        continue
                    if text and text != last_text:
                        last_text = text
                        try:
                            await ws.send_json({"type": "partial", "text": text})
                        except Exception:
                            return
            elif msg.get("text"):
                try:
                    ctl = json.loads(msg["text"])
                except ValueError:
                    continue
                if ctl.get("type") in ("stop", "flush"):
                    break
    except WebSocketDisconnect:
        return
    # Final decode of the whole utterance (capped at 60 s).
    text = ""
    if buf:
        try:
            text = await _transcribe_pcm(bytes(buf[-1_920_000:]))
        except Exception as exc:
            try:
                await ws.send_json({"type": "error", "error": str(exc)[:140]})
            except Exception:
                pass
    try:
        await ws.send_json({"type": "final", "text": text})
        await ws.close()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Text-to-speech (Piper, fully local neural voice)
# ---------------------------------------------------------------------------

_tts_warm = False


@app.on_event("startup")
async def _tts_startup() -> None:
    """Preload Piper AND whisper in the background so the first reply speaks
    fast and the first transcription doesn't pay model-load cost."""

    async def warm():
        global _tts_warm
        from . import tts as tts_mod
        ok = await asyncio.to_thread(tts_mod.warmup)
        _tts_warm = ok
        print(f"[tts] piper voice {'ready' if ok else 'unavailable'}", flush=True)
        if config.STT_ENABLED:
            try:
                await _get_whisper()
                print(f"[stt] whisper '{config.STT_MODEL}' ready", flush=True)
            except Exception as exc:
                print(f"[stt] whisper unavailable: {exc}", flush=True)

    asyncio.create_task(warm())


@app.post("/api/tts")
async def tts_post(payload: dict | None = None):
    return await _tts_serve((payload or {}).get("text", ""))


@app.get("/api/tts")
async def tts_get(text: str = ""):
    return await _tts_serve(text)


async def _tts_serve(text: str):
    from . import tts as tts_mod

    if not text.strip():
        return JSONResponse({"error": "text is required"}, status_code=400)
    # Fish Audio first (natural cloud voice) — streamed, so playback starts as
    # soon as the first audio bytes land instead of after the whole clip.
    if tts_mod.fish_available():
        opened = await tts_mod.open_fish(text)
        if opened:
            gen, mime = opened
            return StreamingResponse(
                gen,
                media_type=mime,
                headers={
                    "Cache-Control": "no-store",
                    "X-Tts-Engine": "fish",
                    "X-Tts-Warm": "1" if _tts_warm else "0",
                },
            )
    # Piper local fallback (bad key, no credits, rate limit, network trouble).
    audio = await asyncio.to_thread(tts_mod.speak_wav, text, 1.0)
    if audio is None:
        return JSONResponse({"error": "tts unavailable"}, status_code=503)
    return Response(
        content=audio,
        media_type="audio/wav",
        headers={
            "Cache-Control": "no-store",
            "X-Tts-Engine": "piper",
            "X-Tts-Warm": "1" if _tts_warm else "0",
        },
    )


# ---------------------------------------------------------------------------
# Static HUD
# ---------------------------------------------------------------------------

@app.get("/")
async def index():
    return FileResponse(APP_DIR / "index.html", headers={"Cache-Control": "no-store"})


@app.get("/api/health")
async def health():
    return {**config.public_config(), "ok": True}


# ---------------------------------------------------------------------------
# UI data endpoints
# ---------------------------------------------------------------------------

@app.get("/api/history")
async def history(session: str = "", limit: int = 200):
    clean = re.sub(r"[^A-Za-z0-9_-]", "", session)[:64]
    if not clean:
        return {"session": "", "messages": []}
    return {"session": clean, "messages": memory.list_messages(clean, limit)}


@app.get("/api/tools")
async def tool_list():
    items = []
    for spec in tools.TOOL_SPECS:
        fn = spec.get("function", {})
        items.append({"name": fn.get("name", ""), "description": fn.get("description", "")})
    return {"tools": [i for i in items if i["name"]]}


@app.get("/api/facts")
async def facts(limit: int = 100):
    return {"facts": memory.list_facts(limit)}


@app.delete("/api/facts/{key}")
async def fact_delete(key: str):
    return {"deleted": memory.delete_fact(key)}


UPLOAD_DIR = Path.home() / "Downloads" / "JARVIS"
MAX_UPLOAD = 100 * 1024 * 1024


@app.post("/api/upload")
async def upload(file: UploadFile = File(...)):
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    name = re.sub(r"[^\w.\- ()\[\]]", "_", Path(file.filename or "file").name)[:120]
    dest = UPLOAD_DIR / name
    stem, suffix = dest.stem, dest.suffix
    n = 1
    while dest.exists():
        dest = UPLOAD_DIR / f"{stem}-{n}{suffix}"
        n += 1
    size = 0
    with dest.open("wb") as fh:
        while chunk := await file.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_UPLOAD:
                fh.close()
                dest.unlink(missing_ok=True)
                return JSONResponse({"error": "file too large (max 100 MB)"}, status_code=413)
            fh.write(chunk)
    return {"name": dest.name, "path": str(dest), "size": size}


app.mount("/", StaticFiles(directory=APP_DIR, html=True), name="static")
