# JARVIS — real AI operator on the OMEGA X HUD

A working personal AI operator for Linux. The cinematic **JARVIS OMEGA X** interface
(from [`jigar62784-eng/jarvis`](https://github.com/jigar62784-eng/jarvis)) is kept as the
face; everything behind it is real now:

- real LLM conversation with **tool calling**
- real system telemetry (CPU, RAM, disk, temps, battery, network, processes)
- real system control (apps, windows, volume, brightness, media, files, shell)
- real voice input (browser speech recognition, Whisper fallback)
- real voice output (browser TTS, JARVIS-style voice selection)
- real logs, real notifications, real timers
- persistent memory (conversation history + long-term facts in SQLite)

```
┌──────────────────────────────┐
│  OMEGA X HUD  (app/)         │  canvas + Three.js visuals
│  voice · telemetry · logs    │
└───────────────┬──────────────┘
                │ WebSocket /ws  (streaming tokens, tool events, metrics)
┌───────────────▼──────────────┐
│  FastAPI backend (backend/)  │
│  ├─ llm.py     agent loop    │
│  ├─ tools.py   32 real tools │
│  ├─ memory.py  SQLite        │
│  └─ main.py    WS + metrics  │
└───────────────┬──────────────┘
                │
        OS: Hyprland / PipeWire / filesystem / web
```

---

## Quick start

```bash
cd ~/Projects/jarvis
./run.sh                      # first run creates .venv and .env
```

Open **http://127.0.0.1:8000** in Brave/Chrome. Wait for the boot sequence (~6 s),
or add `?fast` to the URL to skip most of it while developing.

Without an API key JARVIS still works in **local core mode**: time, system status,
open apps/URLs, volume, media, screenshots, weather, web search, timers, lock screen.

### Add a brain (free options)

Put a key in `.env` and restart. Any OpenAI-compatible endpoint works.

**Groq** — free, fastest, best for voice:
```dotenv
LLM_BASE_URL=https://api.groq.com/openai/v1
LLM_MODEL=llama-3.3-70b-versatile
LLM_API_KEY=gsk_...
```
Key: https://console.groq.com/keys

**OpenRouter** (current default; many free models):
```dotenv
LLM_BASE_URL=https://openrouter.ai/api/v1
LLM_MODEL=meta-llama/llama-3.3-70b-instruct:free
LLM_API_KEY=sk-or-...
```
Key: https://openrouter.ai/keys

**Google Gemini** (free tier):
```dotenv
LLM_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/
LLM_MODEL=gemini-2.0-flash
LLM_API_KEY=AIza...
```
Key: https://aistudio.google.com/apikey

**Local** (Ollama / llama.cpp):
```dotenv
LLM_BASE_URL=http://127.0.0.1:11434/v1
LLM_MODEL=llama3.1
LLM_API_KEY=local
```

Check what the backend sees: `curl localhost:8000/api/health`.

### Run it permanently (optional)

```bash
./install-service.sh          # systemd --user unit, starts on login
journalctl --user -u jarvis -f
```

---

## Using it

| Action | How |
| --- | --- |
| Talk | Click the 🎤 button or press **Space**, speak, pause |
| Type | Type in the input, press **Enter** |
| Stop talking / stop listening | Click 🎤 again |
| Mute/unmute JARVIS's voice | **V** |
| Assembly Protocol overlay | **A** |
| Clear conversation memory | **Ctrl+Shift+K** |
| Manual AI-state preview | keys **1–9** |

Voice input uses the browser's Web Speech API first. If that's unavailable
(Brave without Google speech, no network to the recognizer), it automatically
falls back to recording audio and transcribing it on-device with Whisper.
For the fallback:

```bash
.venv/bin/pip install -r backend/requirements-stt.txt
```

The first transcription downloads the `base.en` model (~75 MB).

### What it can do

`backend/tools.py` exposes 33 tools, all callable by the model:

- **System** — `system_status`, `get_time`, `list_processes`, `kill_process`
- **Apps** — `list_apps`, `open_app`, `open_url`, `open_path`
- **Windows** (Hyprland) — `list_windows`, `focus_window`, `close_window`, `workspace`
- **Hardware** — `volume`, `media`, `brightness`, `screenshot`, `lock_screen`, `clipboard`, `notify`
- **Files** — `list_files`, `read_file`, `write_file`, `search_files`, `move_file`, `delete_file`
- **Shell** — `run_shell` (any command)
- **Web** — `web_search`, `fetch_url`, `weather`
- **Memory/timers** — `remember`, `recall`, `forget`, `set_timer`

### Safety

Destructive actions require explicit approval in a HUD modal:
`delete_file`, `kill_process`, destructive shell patterns (`rm -rf`, `mkfs`,
`dd of=/dev/...`), and writes outside `$HOME`. Set `JARVIS_CONFIRM_RISKY=false`
in `.env` only if you know what you're doing.

Conversation history and facts live in `data/jarvis.db`. Nothing leaves the
machine except requests to your chosen LLM endpoint, web search/weather lookups,
and the browser's speech recognizer (when it's used).

---

## Project layout

```
jarvis/
├── run.sh                 start script (venv bootstrap)
├── .env.example           config template
├── app/
│   ├── index.html         OMEGA X HUD (patched: simulation disabled)
│   └── jarvis.js          the link: WS client, voice in/out, real telemetry
├── backend/
│   ├── main.py            FastAPI, WebSocket, metrics, STT endpoint
│   ├── llm.py             agent loop + offline intent router
│   ├── tools.py           33 tools + risk policy
│   ├── memory.py          SQLite history and facts
│   ├── config.py          env config
│   └── requirements*.txt
└── data/jarvis.db         created on first run
```

## Customizing

- **Name / address** — `JARVIS_NAME`, `JARVIS_USER_NAME` in `.env`.
- **Personality** — edit the system prompt in `backend/llm.py`.
- **Voice** — `pickVoice()` in `app/jarvis.js` lists preferred voices; rate/pitch too.
- **Look** — CSS tokens at the top of `app/index.html` (`--c1`…`--c7`).
- **New tool** — add a handler in `backend/tools.py`, register it in `TOOLS`, add a
  schema to `TOOL_SPECS`. That's it; the agent can use it immediately.

## Notes / limits

- The HUD's quantum grid, agent roster and mission cards are decorative panels from
  the original demo; the telemetry, logs, processes, ticker and conversation are real.
- `brightnessctl` needs your user in the `video` group on some distros.
- Hyprland-specific tools degrade gracefully (window listing falls back to `wmctrl`).
- Three.js and the fonts still load from CDNs, so the HUD needs network on first paint.
- This is a personal operator, not a hardened service: bind it to `127.0.0.1` unless you
  add auth and TLS (`JARVIS_HOST`), because anyone who can reach the port can run tools.
