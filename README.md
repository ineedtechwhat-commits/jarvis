# JARVIS — a real AI operator for Linux

A working personal AI operator with a single holographic core, a conversation dock,
and a command palette. It is not a demo: every number, reply and action comes from
the machine it runs on.

- real LLM conversation with **tool calling**
- real system telemetry (CPU, RAM, disk, temps, battery, network, processes)
- real system control (apps, windows, volume, brightness, media, files, shell)
- real voice input (browser speech recognition, Whisper fallback)
- real voice output (browser TTS, JARVIS-style voice selection)
- real logs, notifications and timers
- persistent memory (conversation history + long-term facts in SQLite)

```
┌────────────────────────────────┐
│  holographic UI  (app/)        │  WebGL orb · chat · palette · panels
│  voice · telemetry · logs      │
└───────────────┬────────────────┘
                │ WebSocket /ws  (streaming tokens, tool events, metrics)
┌───────────────▼────────────────┐
│  FastAPI backend (backend/)    │
│  ├─ llm.py     agent loop      │
│  ├─ tools.py   33 real tools   │
│  ├─ memory.py  SQLite          │
│  └─ main.py    WS + metrics    │
└───────────────┬────────────────┘
                │
        OS: Hyprland / PipeWire / filesystem / web
```

---

## Quick start

```bash
cd ~/Projects/jarvis
./run.sh                      # first run creates .venv and .env
```

Open **http://127.0.0.1:8000** in Brave/Chrome. The interface is ready immediately —
no boot sequence, no canned telemetry.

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
| Talk | Hold **Space** (push-to-talk), or click the mic and click again to stop |
| Type | Type, press **Enter** (**Shift+Enter** for a new line) |
| Command palette | **Ctrl+K** — every action, panel and tool in one search |
| Mute/unmute JARVIS's voice | **V** or the speaker button |
| Stop JARVIS talking | Click the mic, or **Esc** |
| Clear conversation memory | **Ctrl+Shift+K** or `/clear` |
| Panels | Right rail: telemetry, tools, memory, log, settings |
| Drop a file | Drag it anywhere — it lands in `~/Downloads/JARVIS` with its path inserted |

Slash commands: `/help`, `/stats`, `/tools`, `/memory`, `/logs`, `/settings`,
`/clear`, `/new`, `/mute`, `/stop`, `/theme teal|amber|violet|green|mono`,
`/session`, `/model`.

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

Destructive actions require explicit approval in an authorization modal:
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
│   ├── index.html         the interface: orb stage, chat dock, rail, palette
│   ├── app.css            themes, layout, panels
│   ├── app.js             orb adapter, WS client, voice in/out, panels, palette
│   └── vendor/aura.min.js WebGL shader orb (aura-fx, MIT)
├── backend/
│   ├── main.py            FastAPI, WebSocket, metrics, STT endpoint
│   ├── llm.py             agent loop + offline intent router
│   ├── tools.py           33 tools + risk policy
│   ├── memory.py          SQLite history and facts
│   ├── config.py          env config
│   └── requirements*.txt
└── data/jarvis.db         created on first run
```

The interface has no build step and no frontend dependencies to install: the orb is the
vendored [aura-fx](https://github.com/stas4000/aura-fx) WebGL shader component
(`app/vendor/aura.min.js`, MIT — see `aura.LICENSE`), driven by a small adapter in
`app/app.js` that retargets its palette to the active accent theme and reacts to the
assistant's state. If WebGL2 is unavailable it falls back to a hand-drawn 2D hologram.
Fonts load from a CDN with a system fallback.

## Customizing

- **Name / address** — `JARVIS_NAME`, `JARVIS_USER_NAME` in `.env`.
- **Personality** — edit the system prompt in `backend/llm.py`.
- **Voice** — `pickVoice()` in `app/app.js` lists preferred voices; rate/pitch are in settings.
- **Look** — accent themes in `app/app.css` (`[data-accent]`); the orb's effect lives in
  `ORB_EFFECT` in `app/app.js` (any aura-fx effect id works — e.g. `plasma-orb`,
  `neural-orb`, `liquid-orb`, `voice-orb`).
- **New tool** — add a handler in `backend/tools.py`, register it in `TOOLS`, add a
  schema to `TOOL_SPECS`. That's it; the agent can use it immediately.

## Credits

- Orb: [aura-fx](https://github.com/stas4000/aura-fx) by stas4000 (MIT), vendored in
  `app/vendor/` with its license next to it.

## Notes / limits

- `brightnessctl` needs your user in the `video` group on some distros.
- Hyprland-specific tools degrade gracefully (window listing falls back to `wmctrl`).
- The UI needs network only for the Google Fonts; everything else is local.
- This is a personal operator, not a hardened service: bind it to `127.0.0.1` unless you
  add auth and TLS (`JARVIS_HOST`), because anyone who can reach the port can run tools.
