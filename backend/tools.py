"""JARVIS tool layer — the part that makes it an operator, not a chatbot.

Every tool works on Linux (Wayland/Hyprland preferred, with graceful
fallbacks).  Handlers are async and never raise; they return a string that
goes back to the model as the tool result.
"""

from __future__ import annotations

import asyncio
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import psutil

from . import memory
from .config import SHELL_TIMEOUT, USER_NAME, SEARX_URL

HOME = Path.home()

# Called by set_timer with (title, message); wired up in main.py
_notifier: Callable[[str, str], Any] | None = None


def set_notifier(fn: Callable[[str, str], Any]) -> None:
    global _notifier
    _notifier = fn


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _truncate(text: str, limit: int = 6000) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n…[truncated, {len(text) - limit} more characters]"


def _bounded_int(value: Any, lo: int, hi: int, default: int) -> int:
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return default


async def _run(
    cmd: list[str] | str,
    *,
    timeout: int = 15,
    shell: bool = False,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Run a command, never raise."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=env,
        ) if not shell else await asyncio.create_subprocess_shell(
            cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            cwd=cwd, env=env,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return {"ok": False, "code": -1, "out": "", "err": f"timed out after {timeout}s"}
        return {
            "ok": proc.returncode == 0,
            "code": proc.returncode,
            "out": out.decode("utf-8", "replace"),
            "err": err.decode("utf-8", "replace"),
        }
    except FileNotFoundError as exc:
        return {"ok": False, "code": 127, "out": "", "err": f"not found: {exc}"}
    except Exception as exc:  # pragma: no cover - defensive
        return {"ok": False, "code": -1, "out": "", "err": str(exc)}


def _fmt_run(result: dict[str, Any]) -> str:
    out = (result.get("out") or "").strip()
    err = (result.get("err") or "").strip()
    if result["ok"]:
        return _truncate(out) if out else "done (no output)"
    parts = [f"exit code {result['code']}"]
    if out:
        parts.append(f"stdout: {out}")
    if err:
        parts.append(f"stderr: {err}")
    return _truncate("\n".join(parts))


def _expand(path: str) -> Path:
    return Path(os.path.expanduser(os.path.expandvars(path))).resolve()


def _has(binary: str) -> bool:
    return shutil.which(binary) is not None


# ---------------------------------------------------------------------------
# Applications / windows
# ---------------------------------------------------------------------------

_desktop_cache: list[dict[str, str]] | None = None


def _desktop_entries() -> list[dict[str, str]]:
    global _desktop_cache
    if _desktop_cache is not None:
        return _desktop_cache
    dirs = [
        Path("/usr/share/applications"),
        Path("/usr/local/share/applications"),
        Path.home() / ".local/share/applications",
        Path("/var/lib/flatpak/exports/share/applications"),
        Path.home() / ".local/share/flatpak/exports/share/applications",
    ]
    entries: list[dict[str, str]] = []
    for directory in dirs:
        if not directory.is_dir():
            continue
        for f in directory.glob("*.desktop"):
            try:
                text = f.read_text(errors="ignore")
            except OSError:
                continue
            if "NoDisplay=true" in text:
                continue
            fields: dict[str, str] = {}
            for line in text.splitlines():
                if line.startswith(("Name=", "Exec=", "Comment=", "Keywords=")):
                    key, _, val = line.partition("=")
                    fields.setdefault(key, val)
            name = fields.get("Name")
            if not name:
                continue
            entries.append(
                {
                    "id": f.stem,
                    "name": name,
                    "exec": fields.get("Exec", ""),
                    "keywords": fields.get("Keywords", ""),
                    "comment": fields.get("Comment", ""),
                }
            )
    _desktop_cache = entries
    return entries


def _find_app(query: str) -> dict[str, str] | None:
    q = query.strip().lower()
    entries = _desktop_entries()
    # exact name, then prefix, then substring
    for test in (
        lambda e: e["name"].lower() == q,
        lambda e: e["name"].lower().startswith(q),
        lambda e: q in e["name"].lower() or q in e["keywords"].lower() or q in e["id"].lower(),
    ):
        for e in entries:
            if test(e):
                return e
    return None


async def tool_list_apps(args: dict) -> str:
    query = (args.get("query") or "").strip().lower()
    entries = _desktop_entries()
    if query:
        entries = [e for e in entries if query in e["name"].lower() or query in e["id"].lower()]
    names = sorted({e["name"] for e in entries})
    return _truncate(", ".join(names[:80]) or "no matching applications")


async def tool_open_app(args: dict) -> str:
    name = (args.get("name") or "").strip()
    if not name:
        return "error: name is required"
    entry = _find_app(name)
    if not entry:
        return f"error: no installed application matches '{name}'. Try list_apps."
    env = dict(os.environ)
    env.setdefault("DISPLAY", ":0")
    env.setdefault("WAYLAND_DISPLAY", "wayland-1")
    # gtk-launch knows how to handle desktop-file activation on Wayland.
    if _has("gtk-launch"):
        res = await _run(["gtk-launch", entry["id"]], timeout=10, env=env)
        if res["ok"] or not res["err"]:
            return f"launched {entry['name']} ({entry['id']})"
    exec_cmd = re.sub(r"\s%[fFuUdDnNickvm]", "", entry["exec"]).strip() or entry["id"]
    res = await _run(["setsid", "sh", "-c", exec_cmd], timeout=10, env=env)
    if res["ok"] or not res["err"]:
        return f"launched {entry['name']}"
    return _fmt_run(res)


def _hyprctl_clients() -> list[dict[str, Any]]:
    try:
        out = subprocess.run(
            ["hyprctl", "-j", "clients"], capture_output=True, text=True, timeout=5
        )
        if out.returncode == 0:
            return json.loads(out.stdout or "[]")
    except Exception:
        pass
    return []


async def tool_list_windows(args: dict) -> str:
    clients = await asyncio.to_thread(_hyprctl_clients)
    if not clients:
        # Wayland generic fallback
        if _has("wmctrl"):
            res = await _run(["wmctrl", "-l"], timeout=5)
            return _fmt_run(res)
        return "no window manager data available (Hyprland not detected)"
    lines = [
        f"{c.get('class') or c.get('initialClass') or '?'}: {c.get('title', '')} "
        f"[ws {c.get('workspace', {}).get('id', '?')}]"
        for c in clients
    ]
    return _truncate("\n".join(lines))


def _match_client(clients: list[dict], match: str) -> dict | None:
    m = match.lower().strip()
    for c in clients:
        hay = f"{c.get('class','')} {c.get('initialClass','')} {c.get('title','')}".lower()
        if m and m in hay:
            return c
    return None


async def tool_focus_window(args: dict) -> str:
    match = (args.get("match") or "").strip()
    clients = await asyncio.to_thread(_hyprctl_clients)
    c = _match_client(clients, match)
    if not c:
        return f"error: no window matching '{match}'"
    res = await _run(["hyprctl", "dispatch", "focuswindow", f"address:{c['address']}"], timeout=5)
    return _fmt_run(res)


async def tool_close_window(args: dict) -> str:
    match = (args.get("match") or "").strip()
    clients = await asyncio.to_thread(_hyprctl_clients)
    c = _match_client(clients, match)
    if not c:
        return f"error: no window matching '{match}'"
    res = await _run(["hyprctl", "dispatch", "closewindow", f"address:{c['address']}"], timeout=5)
    return _fmt_run(res)


async def tool_workspace(args: dict) -> str:
    action = (args.get("action") or "switch").strip()
    number = _bounded_int(args.get("number"), 1, 30, 1)
    if action == "move":
        res = await _run(["hyprctl", "dispatch", "movetoworkspace", str(number)], timeout=5)
    else:
        res = await _run(["hyprctl", "dispatch", "workspace", str(number)], timeout=5)
    return _fmt_run(res)


# ---------------------------------------------------------------------------
# Media / hardware
# ---------------------------------------------------------------------------

async def tool_volume(args: dict) -> str:
    action = (args.get("action") or "get").strip().lower()
    target = "@DEFAULT_AUDIO_SOURCE@" if (args.get("device") == "mic") else "@DEFAULT_AUDIO_SINK@"
    if action == "set":
        level = _bounded_int(args.get("value"), 0, 150, 50)
        cmd = ["wpctl", "set-volume", target, f"{level}%"]
    elif action in ("up", "down"):
        step = _bounded_int(args.get("value"), 1, 50, 10)
        cmd = ["wpctl", "set-volume", "-l", "1.5", target, f"{step}%{'+' if action == 'up' else '-'}"]
    elif action in ("mute", "unmute", "toggle"):
        cmd = ["wpctl", "set-mute", target, "0" if action == "unmute" else "1" if action == "mute" else "toggle"]
    else:
        cmd = ["wpctl", "get-volume", target]
    if not _has("wpctl"):
        return "error: wpctl (PipeWire) not available"
    res = await _run(cmd, timeout=5)
    return _fmt_run(res)


async def tool_media(args: dict) -> str:
    action = (args.get("action") or "status").strip().lower()
    if not _has("playerctl"):
        return "error: playerctl not installed"
    allowed = {"play", "pause", "play-pause", "stop", "next", "previous", "status"}
    if action not in allowed:
        return f"error: unknown action '{action}'"
    res = await _run(["playerctl", action], timeout=5)
    return _fmt_run(res)


async def tool_brightness(args: dict) -> str:
    if not _has("brightnessctl"):
        return "error: brightnessctl not installed"
    action = (args.get("action") or "get").strip().lower()
    if action == "set":
        level = _bounded_int(args.get("value"), 1, 100, 50)
        res = await _run(["brightnessctl", "set", f"{level}%"], timeout=5)
    elif action in ("up", "down"):
        step = _bounded_int(args.get("value"), 1, 50, 10)
        res = await _run(["brightnessctl", "set", f"{step}%{'+' if action == 'up' else '-'}"], timeout=5)
    else:
        res = await _run(["brightnessctl", "get"], timeout=5)
    return _fmt_run(res)


async def tool_screenshot(args: dict) -> str:
    outdir = HOME / "Pictures"
    outdir.mkdir(exist_ok=True)
    target = outdir / f"jarvis_{datetime.now():%Y%m%d_%H%M%S}.png"
    if _has("grim"):
        res = await _run(["grim", str(target)], timeout=10)
        if res["ok"] and target.exists():
            return f"screenshot saved to {target}"
        return _fmt_run(res)
    if _has("gnome-screenshot"):
        res = await _run(["gnome-screenshot", "-f", str(target)], timeout=10)
        return _fmt_run(res)
    return "error: no Wayland screenshot tool (grim) available"


async def tool_notify(args: dict) -> str:
    title = (args.get("title") or "JARVIS").strip()
    message = (args.get("message") or "").strip()
    if not _has("notify-send"):
        return "error: notify-send not installed"
    res = await _run(["notify-send", title, message], timeout=5)
    return _fmt_run(res)


async def tool_clipboard(args: dict) -> str:
    action = (args.get("action") or "get").strip()
    if action == "set":
        text = args.get("text") or ""
        if _has("wl-copy"):
            proc = await asyncio.create_subprocess_exec(
                "wl-copy", stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
            )
            _, err = await proc.communicate(text.encode())
            return "clipboard updated" if proc.returncode == 0 else err.decode()
        return "error: wl-copy not available"
    if _has("wl-paste"):
        res = await _run(["wl-paste", "--no-newline"], timeout=5)
        return _fmt_run(res)
    return "error: wl-paste not available"


async def tool_lock_screen(args: dict) -> str:
    res = await _run(["loginctl", "lock-session"], timeout=5)
    if res["ok"]:
        return "screen locked"
    # fallbacks
    for cmd in (["hyprlock"], ["swaylock"], ["xdg-screensaver", "lock"]):
        if _has(cmd[0]):
            await _run(["setsid", *cmd], timeout=5)
            return "screen locked"
    return _fmt_run(res)


# ---------------------------------------------------------------------------
# System information
# ---------------------------------------------------------------------------

def _temps() -> dict[str, float]:
    out: dict[str, float] = {}
    try:
        for name, entries in psutil.sensors_temperatures().items():
            for e in entries:
                if e.current:
                    out[name] = round(e.current, 1)
    except Exception:
        pass
    return out


def _gpu_load() -> float | None:
    """Approximate Intel iGPU busy% from sysfs frequency when exposed."""
    for card in Path("/sys/class/drm").glob("card[0-9]*"):
        for base in (card, card / "device"):
            try:
                cur = int((base / "gt_act_freq_mhz").read_text())
                mx = int((base / "gt_max_freq_mhz").read_text().strip()) or 1300
                return round(min(100.0, cur / mx * 100), 1)
            except Exception:
                continue
    return None


async def tool_system_status(args: dict) -> str:
    cpu = psutil.cpu_percent(interval=0.25)
    mem = psutil.virtual_memory()
    swap = psutil.swap_memory()
    disk = psutil.disk_usage("/")
    temps = _temps()
    gpu = _gpu_load()
    battery = None
    try:
        b = psutil.sensors_battery()
        if b:
            battery = f"{b.percent:.0f}%{' (charging)' if b.power_plugged else ''}"
    except Exception:
        pass
    up = time.time() - psutil.boot_time()
    ups = f"{int(up//3600)}h {int(up%3600//60)}m"
    top = sorted(
        (p.info for p in psutil.process_iter(["name", "cpu_percent", "memory_percent"])),
        key=lambda p: p.get("cpu_percent") or 0,
        reverse=True,
    )[:5]
    top_txt = ", ".join(
        f"{p['name']} {p.get('cpu_percent') or 0:.0f}%cpu/{p.get('memory_percent') or 0:.0f}%mem"
        for p in top if p.get("name")
    )
    lines = [
        f"host: {socket.gethostname()} ({platform.system()} {platform.release()})",
        f"cpu: {cpu:.0f}% ({os.cpu_count()} cores), load {os.getloadavg()[0]:.2f}",
        f"memory: {mem.percent:.0f}% of {mem.total/1e9:.1f} GB used ({mem.used/1e9:.1f} GB)",
        f"swap: {swap.percent:.0f}% of {swap.total/1e9:.1f} GB",
        f"disk /: {disk.percent:.0f}% of {disk.total/1e9:.0f} GB",
        f"temperature: {temps}",
        f"gpu load (iGPU approx): {gpu if gpu is not None else 'n/a'}",
        f"uptime: {ups}",
    ]
    if battery:
        lines.append(f"battery: {battery}")
    lines.append(f"top processes: {top_txt}")
    return "\n".join(lines)


async def tool_get_time(args: dict) -> str:
    now = datetime.now().astimezone()
    return now.strftime("%A %d %B %Y, %H:%M:%S %Z (UTC%z)")


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------

async def tool_list_files(args: dict) -> str:
    raw = args.get("path") or "~"
    try:
        path = _expand(raw)
    except Exception as exc:
        return f"error: {exc}"
    if not path.exists():
        return f"error: {path} does not exist"
    if path.is_file():
        return f"{path} ({path.stat().st_size} bytes)"
    try:
        entries = sorted(path.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
    except PermissionError:
        return f"error: permission denied for {path}"
    show_hidden = bool(args.get("hidden"))
    lines = []
    for p in entries:
        if not show_hidden and p.name.startswith("."):
            continue
        try:
            st = p.stat()
            kind = "dir " if p.is_dir() else "file"
            when = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")
            size = "" if p.is_dir() else f"{st.st_size:>10,} B"
            lines.append(f"{kind} {when} {size:>12}  {p.name}")
        except OSError:
            lines.append(f"??? {p.name}")
        if len(lines) >= 200:
            lines.append("…(listing truncated)")
            break
    return _truncate("\n".join(lines) or "empty directory")


async def tool_read_file(args: dict) -> str:
    path = _expand(args.get("path") or "")
    if not path.is_file():
        return f"error: {path} is not a readable file"
    try:
        data = path.read_bytes()
    except Exception as exc:
        return f"error: {exc}"
    if b"\x00" in data[:2048]:
        return f"error: {path} appears to be a binary file ({len(data)} bytes)"
    text = data.decode("utf-8", "replace")
    start = _bounded_int(args.get("offset"), 0, max(0, len(text)), 0)
    limit = _bounded_int(args.get("max_chars"), 200, 40000, 12000)
    chunk = text[start:start + limit]
    header = f"[{path} · {len(text)} chars · showing {start}-{start+len(chunk)}]\n"
    return _truncate(header + chunk, 20000)


async def tool_write_file(args: dict) -> str:
    path = _expand(args.get("path") or "")
    content = args.get("content") or ""
    if len(content) > 500_000:
        return "error: content too large (max 500k chars)"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    except Exception as exc:
        return f"error: {exc}"
    return f"wrote {len(content)} characters to {path}"


async def tool_search_files(args: dict) -> str:
    query = (args.get("query") or "").strip()
    if not query:
        return "error: query is required"
    root = _expand(args.get("path") or "~")
    limit = _bounded_int(args.get("max_results"), 1, 100, 30)
    if _has("rg"):
        res = await _run(
            ["rg", "-n", "-i", "--no-heading", "--max-columns", "200", "-m", "3", query, str(root)],
            timeout=20,
        )
        if res["ok"] and res["out"].strip():
            lines = res["out"].strip().splitlines()[:limit]
            return _truncate("\n".join(lines))
        if res["code"] == 1:
            return f"no matches for '{query}' under {root}"
        if res["err"]:
            return _fmt_run(res)
    # fallback: filename search
    hits = []
    for p in root.rglob(f"*{query}*") if root.is_dir() else []:
        hits.append(str(p))
        if len(hits) >= limit:
            break
    return _truncate("\n".join(hits) or f"no matches for '{query}'")


async def tool_move_file(args: dict) -> str:
    src = _expand(args.get("source") or "")
    dst = _expand(args.get("destination") or "")
    if not src.exists():
        return f"error: {src} does not exist"
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
    except Exception as exc:
        return f"error: {exc}"
    return f"moved {src} → {dst}"


async def tool_delete_file(args: dict) -> str:
    path = _expand(args.get("path") or "")
    if not path.exists():
        return f"error: {path} does not exist"
    try:
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
    except Exception as exc:
        return f"error: {exc}"
    return f"deleted {path}"


# ---------------------------------------------------------------------------
# Shell
# ---------------------------------------------------------------------------

async def tool_run_shell(args: dict) -> str:
    command = (args.get("command") or "").strip()
    if not command:
        return "error: command is required"
    env = dict(os.environ)
    env.setdefault("DISPLAY", ":0")
    cwd = args.get("cwd")
    if cwd:
        cwd = str(_expand(cwd))
    res = await _run(command, shell=True, timeout=_bounded_int(args.get("timeout"), 1, 300, SHELL_TIMEOUT), cwd=cwd, env=env)
    return _fmt_run(res)


# ---------------------------------------------------------------------------
# Web
# ---------------------------------------------------------------------------

async def _http_get(url: str, timeout: float = 15.0, ua: str | None = None) -> tuple[int, str]:
    import httpx

    headers = {
        "User-Agent": ua or (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
        ),
        "Accept-Language": "en-US,en;q=0.9",
    }
    async with httpx.AsyncClient(follow_redirects=True, timeout=timeout, headers=headers) as client:
        r = await client.get(url)
        return r.status_code, r.text


def _html_to_text(html: str) -> str:
    from html.parser import HTMLParser

    class TextExtractor(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.parts: list[str] = []
            self.skip = 0

        def handle_starttag(self, tag, attrs):
            if tag in ("script", "style", "noscript", "svg"):
                self.skip += 1
            elif tag in ("p", "br", "div", "li", "h1", "h2", "h3", "tr"):
                self.parts.append("\n")

        def handle_endtag(self, tag):
            if tag in ("script", "style", "noscript", "svg") and self.skip:
                self.skip -= 1

        def handle_data(self, data):
            if not self.skip:
                self.parts.append(data)

    parser = TextExtractor()
    parser.feed(html)
    text = "".join(parser.parts)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text.strip()


async def tool_web_search(args: dict) -> str:
    """No-key search: DDG instant answers + Wikipedia, optional SearXNG."""
    query = (args.get("query") or "").strip()
    if not query:
        return "error: query is required"

    import urllib.parse

    q = urllib.parse.quote_plus(query)
    parts: list[str] = []

    # 1) Optional SearXNG instance (full web results when configured)
    if SEARX_URL:
        try:
            status, body = await _http_get(
                f"{SEARX_URL.rstrip('/')}/search?q={q}&format=json", timeout=12
            )
            if status == 200:
                data = json.loads(body)
                for r in (data.get("results") or [])[:6]:
                    parts.append(f"- {r.get('title', '')}\n  {r.get('url', '')}\n  {r.get('content', '')[:200]}")
        except Exception:
            pass

    # 2) DuckDuckGo instant answer
    if not parts:
        try:
            status, body = await _http_get(
                f"https://api.duckduckgo.com/?q={q}&format=json&no_html=1&skip_disambig=1",
                timeout=12,
            )
            if status == 200:
                data = json.loads(body)
                if data.get("AbstractText"):
                    parts.append(
                        f"Instant answer: {data['AbstractText']}\n"
                        f"Source: {data.get('AbstractSource', '')} {data.get('AbstractURL', '')}"
                    )
                for topic in (data.get("RelatedTopics") or [])[:5]:
                    if topic.get("Text") and topic.get("FirstURL"):
                        parts.append(f"- {topic['Text']}\n  {topic['FirstURL']}")
        except Exception:
            pass

    # 3) Wikipedia search (good coverage for factual topics)
    try:
        status, body = await _http_get(
            "https://en.wikipedia.org/w/api.php?action=query&list=search&format=json&utf8=1"
            f"&srlimit=6&srsearch={q}",
            timeout=12,
            ua="JARVIS/1.0 (personal AI assistant; local)",
        )
        if status == 200:
            data = json.loads(body)
            hits = data.get("query", {}).get("search", [])
            if hits:
                if parts:
                    parts.append("")
                for h in hits:
                    snippet = re.sub(r"<[^>]+>", "", h.get("snippet", ""))
                    title = h.get("title", "")
                    parts.append(
                        f"- {title}\n  https://en.wikipedia.org/wiki/{urllib.parse.quote(title.replace(' ', '_'))}\n"
                        f"  {snippet}"
                    )
    except Exception:
        pass

    if not parts:
        return (f"no web results for '{query}' (no-key search is limited; set JARVIS_SEARX_URL "
                "for full web results)")
    return _truncate("\n".join(parts))


async def tool_fetch_url(args: dict) -> str:
    url = (args.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        return "error: url must start with http:// or https://"
    try:
        status, body = await _http_get(url, timeout=20)
    except Exception as exc:
        return f"error: fetch failed ({exc})"
    text = _html_to_text(body) if "<html" in body[:2000].lower() or "<!doctype" in body[:200].lower() else body
    return _truncate(f"[HTTP {status}] {url}\n\n{text}", 12000)


async def tool_weather(args: dict) -> str:
    location = (args.get("location") or "").strip().replace(" ", "+") or ""
    url = f"https://wttr.in/{location}?format=j1"
    try:
        status, body = await _http_get(url, timeout=15)
        data = json.loads(body)
        cur = data["current_condition"][0]
        area = data.get("nearest_area", [{}])[0]
        place = ", ".join(
            x["value"] for x in (area.get("areaName", [{}])[0], area.get("country", [{}])[0]) if x.get("value")
        )
        desc = cur["weatherDesc"][0]["value"]
        lines = [
            f"{place or 'local'}: {cur['temp_C']}°C (feels {cur['FeelsLikeC']}°C), {desc}",
            f"humidity {cur['humidity']}%, wind {cur['windspeedKmph']} km/h, pressure {cur['pressure']} hPa",
        ]
        for day in data.get("weather", [])[:3]:
            lines.append(
                f"{day['date']}: {day['mintempC']}–{day['maxtempC']}°C, "
                f"{day['hourly'][4]['weatherDesc'][0]['value']}"
            )
        return "\n".join(lines)
    except Exception as exc:
        return f"error: weather lookup failed ({exc})"


# ---------------------------------------------------------------------------
# Memory
# ---------------------------------------------------------------------------

async def tool_remember(args: dict) -> str:
    key = (args.get("key") or "").strip()
    value = (args.get("value") or "").strip()
    if not key or not value:
        return "error: key and value are required"
    memory.set_fact(key.lower(), value)
    return f"remembered: {key} = {value}"


async def tool_recall(args: dict) -> str:
    key = (args.get("key") or "").strip().lower()
    if key:
        value = memory.get_fact(key)
        return f"{key}: {value}" if value else f"nothing stored under '{key}'"
    facts = memory.list_facts()
    return _truncate("\n".join(f"- {f['key']}: {f['value']}" for f in facts) or "memory is empty")


async def tool_forget(args: dict) -> str:
    key = (args.get("key") or "").strip().lower()
    return f"forgot '{key}'" if memory.delete_fact(key) else f"nothing stored under '{key}'"


# ---------------------------------------------------------------------------
# Timers / processes
# ---------------------------------------------------------------------------

_timers: set[asyncio.Task] = set()


async def tool_set_timer(args: dict) -> str:
    seconds = _bounded_int(args.get("seconds"), 1, 86400 * 7, 60)
    label = (args.get("label") or "Timer complete").strip()

    async def fire() -> None:
        await asyncio.sleep(seconds)
        if _notifier:
            await _notifier("JARVIS // TIMER", label)

    task = asyncio.create_task(fire())
    _timers.add(task)
    task.add_done_callback(_timers.discard)
    mins, secs = divmod(seconds, 60)
    pretty = f"{mins}m {secs}s" if mins else f"{secs}s"
    return f"timer set for {pretty} ({label})"


async def tool_list_processes(args: dict) -> str:
    sort_by = (args.get("sort") or "cpu").strip()
    procs = []
    for p in psutil.process_iter(["pid", "name", "cpu_percent", "memory_percent"]):
        try:
            procs.append(p.info)
        except Exception:
            continue
    key = "memory_percent" if sort_by == "memory" else "cpu_percent"
    procs.sort(key=lambda x: x.get(key) or 0, reverse=True)
    lines = [
        f"{p['pid']:>7} {p['name'][:28]:<28} {p.get('cpu_percent') or 0:>5.0f}%cpu {p.get('memory_percent') or 0:>5.1f}%mem"
        for p in procs[:15]
    ]
    return _truncate("\n".join(lines))


async def tool_kill_process(args: dict) -> str:
    pid = _bounded_int(args.get("pid"), 2, 2**31, 0)
    if not pid:
        return "error: valid pid required"
    try:
        proc = psutil.Process(pid)
        name = proc.name()
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except psutil.TimeoutExpired:
            proc.kill()
        return f"terminated {name} (pid {pid})"
    except Exception as exc:
        return f"error: {exc}"


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

TOOLS: dict[str, Callable[[dict], Any]] = {
    "get_time": tool_get_time,
    "system_status": tool_system_status,
    "list_apps": tool_list_apps,
    "open_app": tool_open_app,
    "open_url": None,  # filled below (needs xdg-open helper)
    "list_windows": tool_list_windows,
    "focus_window": tool_focus_window,
    "close_window": tool_close_window,
    "workspace": tool_workspace,
    "volume": tool_volume,
    "media": tool_media,
    "brightness": tool_brightness,
    "screenshot": tool_screenshot,
    "notify": tool_notify,
    "clipboard": tool_clipboard,
    "lock_screen": tool_lock_screen,
    "list_files": tool_list_files,
    "read_file": tool_read_file,
    "write_file": tool_write_file,
    "search_files": tool_search_files,
    "move_file": tool_move_file,
    "delete_file": tool_delete_file,
    "run_shell": tool_run_shell,
    "web_search": tool_web_search,
    "fetch_url": tool_fetch_url,
    "weather": tool_weather,
    "remember": tool_remember,
    "recall": tool_recall,
    "forget": tool_forget,
    "set_timer": tool_set_timer,
    "list_processes": tool_list_processes,
    "kill_process": tool_kill_process,
}


async def tool_open_url(args: dict) -> str:
    url = (args.get("url") or "").strip()
    if not url:
        return "error: url is required"
    if not re.match(r"^(https?://|mailto:)", url):
        url = "https://" + url
    res = await _run(["setsid", "xdg-open", url], timeout=5)
    if res["ok"] or not res["err"]:
        return f"opened {url}"
    return _fmt_run(res)


async def tool_open_path(args: dict) -> str:
    path = _expand(args.get("path") or "~")
    if not path.exists():
        return f"error: {path} does not exist"
    res = await _run(["setsid", "xdg-open", str(path)], timeout=5)
    return f"opened {path}" if (res["ok"] or not res["err"]) else _fmt_run(res)


TOOLS["open_url"] = tool_open_url
TOOLS["open_path"] = tool_open_path


def _p(name: str, desc: str, props: dict[str, Any], required: list[str] | None = None) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": desc,
            "parameters": {
                "type": "object",
                "properties": props,
                "required": required or [],
            },
        },
    }


_path_prop = {"type": "string", "description": "Absolute path, ~ is expanded."}

TOOL_SPECS: list[dict] = [
    _p("get_time", "Current local date and time.", {}),
    _p("system_status", "CPU, memory, disk, temperature, GPU, battery, uptime and top processes.", {}),
    _p("list_apps", "List installed desktop applications, optionally filtered.",
       {"query": {"type": "string", "description": "Filter substring."}}),
    _p("open_app", "Launch an installed desktop application by name.",
       {"name": {"type": "string", "description": "Application name, e.g. 'firefox' or 'spotify'."}}, ["name"]),
    _p("open_url", "Open a URL in the default browser.",
       {"url": {"type": "string"}}, ["url"]),
    _p("open_path", "Open a file or directory in the default application.",
       {"path": _path_prop}, ["path"]),
    _p("list_windows", "List open windows with app class and title.", {}),
    _p("focus_window", "Focus/raise a window by app class, title fragment or name.",
       {"match": {"type": "string"}}, ["match"]),
    _p("close_window", "Close a window by app class, title fragment or name.",
       {"match": {"type": "string"}}, ["match"]),
    _p("workspace", "Switch to a Hyprland workspace or move the active window to one.",
       {"action": {"type": "string", "enum": ["switch", "move"]},
        "number": {"type": "integer", "minimum": 1, "maximum": 30}}, ["action", "number"]),
    _p("volume", "Control audio volume or mute. Use device='mic' for the microphone.",
       {"action": {"type": "string", "enum": ["get", "set", "up", "down", "mute", "unmute", "toggle"]},
        "value": {"type": "integer", "description": "Percent for set/up/down."},
        "device": {"type": "string", "enum": ["speaker", "mic"]}}, ["action"]),
    _p("media", "Control media playback via playerctl.",
       {"action": {"type": "string", "enum": ["play", "pause", "play-pause", "stop", "next", "previous", "status"]}},
       ["action"]),
    _p("brightness", "Get or change screen brightness.",
       {"action": {"type": "string", "enum": ["get", "set", "up", "down"]},
        "value": {"type": "integer"}}, ["action"]),
    _p("screenshot", "Capture the screen and save it to ~/Pictures.", {}),
    _p("notify", "Show a desktop notification.",
       {"title": {"type": "string"}, "message": {"type": "string"}}, ["title", "message"]),
    _p("clipboard", "Read or write the clipboard.",
       {"action": {"type": "string", "enum": ["get", "set"]}, "text": {"type": "string"}}, ["action"]),
    _p("lock_screen", "Lock the session immediately.", {}),
    _p("list_files", "List a directory's contents.",
       {"path": _path_prop, "hidden": {"type": "boolean"}}, []),
    _p("read_file", "Read a text file, optionally from an offset.",
       {"path": _path_prop, "offset": {"type": "integer"}, "max_chars": {"type": "integer"}}, ["path"]),
    _p("write_file", "Create or overwrite a text file (parents are created).",
       {"path": _path_prop, "content": {"type": "string"}}, ["path", "content"]),
    _p("search_files", "Search file contents recursively with ripgrep.",
       {"query": {"type": "string"}, "path": _path_prop, "max_results": {"type": "integer"}}, ["query"]),
    _p("move_file", "Move or rename a file/directory.",
       {"source": _path_prop, "destination": _path_prop}, ["source", "destination"]),
    _p("delete_file", "Delete a file or directory recursively. Requires confirmation.",
       {"path": _path_prop}, ["path"]),
    _p("run_shell", "Run a shell command on the local machine. Use for anything the other tools do not cover.",
       {"command": {"type": "string"}, "cwd": _path_prop, "timeout": {"type": "integer"}}, ["command"]),
    _p("web_search", "Search the web for facts, definitions and links (instant answers + Wikipedia).",
       {"query": {"type": "string"}}, ["query"]),
    _p("fetch_url", "Fetch a web page and return readable text.",
       {"url": {"type": "string"}}, ["url"]),
    _p("weather", "Current weather and 3-day forecast for a location.",
       {"location": {"type": "string", "description": "City name; omit for auto-detect."}}),
    _p("remember", "Store a durable fact about the user or environment.",
       {"key": {"type": "string"}, "value": {"type": "string"}}, ["key", "value"]),
    _p("recall", "Read one remembered fact, or list all if no key given.",
       {"key": {"type": "string"}}),
    _p("forget", "Delete a remembered fact.", {"key": {"type": "string"}}, ["key"]),
    _p("set_timer", "Set a timer that notifies the user when it fires.",
       {"seconds": {"type": "integer"}, "label": {"type": "string"}}, ["seconds"]),
    _p("list_processes", "List running processes by CPU or memory usage.",
       {"sort": {"type": "string", "enum": ["cpu", "memory"]}}),
    _p("kill_process", "Terminate a process by PID. Requires confirmation.",
       {"pid": {"type": "integer"}}, ["pid"]),
]


_DANGEROUS_PATTERNS = [
    r"\brm\s+(-[a-z]*[rf][a-z]*\s+)?/(\s|$)",
    r"\brm\s+-[a-z]*r[a-z]*f\b",
    r"\bmkfs\b", r"\bdd\s+.*of=/dev/", r">\s*/dev/sd",
    r"\bshutdown\b", r"\breboot\b", r"\bpoweroff\b", r"\binit\s+0\b",
    r":\(\)\s*\{", r"\bchmod\s+-R\s+777\s+/",
    r"\bpacman\s+-R", r"\byay\s+-R", r"\buserdel\b", r"\bpasswd\b",
    r"\biptables\s+-F", r"\bnft\s+flush", r"\bgit\s+clean\s+-[a-z]*f",
    r"\btruncate\s+-s\s*0\b", r"\bmv\s+.*\s+/dev/null",
]


def is_risky(tool: str, args: dict) -> tuple[bool, str]:
    if tool in {"delete_file", "kill_process"}:
        return True, f"{tool} permanently affects the system"
    if tool == "run_shell":
        command = (args.get("command") or "").lower()
        for pat in _DANGEROUS_PATTERNS:
            if re.search(pat, command):
                return True, "command matches a destructive pattern"
    if tool == "write_file":
        path = str(_expand(args.get("path") or "/"))
        if not path.startswith(str(HOME)):
            return True, "writing outside the home directory"
    if tool == "move_file":
        dst = str(_expand(args.get("destination") or "/"))
        if not dst.startswith(str(HOME)):
            return True, "moving outside the home directory"
    return False, ""


async def execute(name: str, args: dict) -> str:
    handler = TOOLS.get(name)
    if not handler:
        return f"error: unknown tool '{name}'"
    try:
        return await handler(args or {})
    except Exception as exc:  # pragma: no cover - defensive
        return f"error: tool '{name}' failed: {exc}"
