"""JARVIS tool layer — the part that makes it an operator, not a chatbot.

Every tool works on Linux (Wayland/Hyprland preferred, with graceful
fallbacks).  Handlers are async and never raise; they return a string that
goes back to the model as the tool result.
"""

from __future__ import annotations

import asyncio
import csv
import json
import os
import platform
import re
import shlex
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
    detail = err or out
    first = detail.splitlines()[0][:160] if detail else ""
    head = f"🚫 **failed (exit {result['code']})**" + (f" — {first}" if first else "")
    rest = "\n".join(detail.splitlines()[1:]).strip()
    return _truncate(head + (f"\n{rest[:600]}" if rest else ""), 1400)


def _expand(path: str) -> Path:
    return Path(os.path.expanduser(os.path.expandvars(path))).resolve()


def _has(binary: str) -> bool:
    return shutil.which(binary) is not None


def _session_env() -> dict[str, str]:
    """Environment for driving the user's graphical session."""
    env = dict(os.environ)
    env.setdefault("DISPLAY", ":0")
    env.setdefault("WAYLAND_DISPLAY", "wayland-1")
    env.setdefault("XDG_CURRENT_DESKTOP", "Hyprland")
    return env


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
    # Launch fully detached so we never block on the app's lifetime: start_new_session
    # + stdin devnull means JARVIS returns in ~10ms while the app opens in parallel.
    exec_cmd = re.sub(r"\s%[fFuUdDnNickvm]", "", entry["exec"]).strip() or entry["id"]
    try:
        asyncio.create_subprocess_exec(
            "setsid", "sh", "-c", exec_cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )
        return f"launched {entry['name']}"
    except Exception as exc:
        return f"error: could not launch {entry['name']}: {exc}"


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


def _lua_str(s: str) -> str:
    """Escape a string for use inside a hyprctl Lua dispatcher expression."""
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ") + '"'


async def tool_focus_window(args: dict) -> str:
    match = (args.get("match") or "").strip()
    if not match:
        return "the active window is already focused"
    clients = await asyncio.to_thread(_hyprctl_clients)
    c = _match_client(clients, match)
    if not c:
        return f"error: no window matching '{match}'"
    sel = (c.get("initialClass") or c.get("class") or "").strip()
    if not sel:
        return f"error: cannot identify the window class for '{match}'"
    expr = f"hl.dsp.focus({{window=hl.get_window({_lua_str(sel)})}})"
    res = await _run(["hyprctl", "dispatch", expr], timeout=5)
    return f"focused {sel}." if res["ok"] else _fmt_run(res)


async def tool_close_window(args: dict) -> str:
    match = (args.get("match") or "").strip()
    if not match:
        res = await _run(["hyprctl", "dispatch", "hl.dsp.window.close()"], timeout=5)
        return "closed the active window." if res["ok"] else _fmt_run(res)
    clients = await asyncio.to_thread(_hyprctl_clients)
    c = _match_client(clients, match)
    if not c:
        return f"error: no window matching '{match}'"
    sel = (c.get("initialClass") or c.get("class") or "").strip()
    if not sel:
        return f"error: cannot identify the window class for '{match}'"
    expr = f"hl.dsp.window.close(hl.get_window({_lua_str(sel)}))"
    res = await _run(["hyprctl", "dispatch", expr], timeout=5)
    return f"closed {sel}." if res["ok"] else _fmt_run(res)


async def tool_workspace(args: dict) -> str:
    action = (args.get("action") or "switch").strip()
    number = _bounded_int(args.get("number"), 1, 30, 1)
    if action == "move":
        # move the active window to workspace N (Hyprland 0.57 Lua dispatchers)
        expr = f"hl.dsp.window.move({{workspace={number}}})"
    elif action == "next":
        expr = 'hl.dsp.focus({workspace="e+1"})'
    elif action == "prev":
        expr = 'hl.dsp.focus({workspace="e-1"})'
    else:
        expr = f'hl.dsp.focus({{workspace="{number}"}})'
    res = await _run(["hyprctl", "dispatch", expr], timeout=5)
    if not res["ok"]:
        return _fmt_run(res)
    if action == "move":
        return f"moved the active window to workspace {number}."
    if action == "next":
        return "switched to the next workspace."
    if action == "prev":
        return "switched to the previous workspace."
    return f"switched to workspace {number}."


# ---------------------------------------------------------------------------
# Keyboard / mouse input (Wayland)
# ---------------------------------------------------------------------------

def _wtype_env_hint() -> str:
    return "error: 'wtype' is not installed — run: sudo pacman -S wtype"


async def tool_type_text(args: dict) -> str:
    text = str(args.get("text") or "")
    if not text:
        return "error: text is required"
    if not _has("wtype"):
        return _wtype_env_hint()
    res = await _run(["wtype", text], timeout=8, env=_session_env())
    return "typed." if res["ok"] else _fmt_run(res)


_WTYPE_KEYS = {
    "enter": "Return", "return": "Return", "esc": "Escape", "escape": "Escape",
    "tab": "Tab", "space": "space", "spacebar": "space",
    "backspace": "BackSpace", "delete": "Delete", "del": "Delete",
    "up": "Up", "down": "Down", "left": "Left", "right": "Right",
    "home": "Home", "end": "End", "pageup": "Prior", "pagedown": "Next",
    "ctrl": "ctrl", "control": "ctrl", "shift": "shift", "alt": "alt",
    "super": "logo", "logo": "logo", "win": "logo", "cmd": "logo", "meta": "logo",
}


async def tool_press_keys(args: dict) -> str:
    raw = [str(k).lower().strip() for k in (args.get("keys") or []) if str(k).strip()]
    if not raw:
        return "error: keys list is required (e.g. ['ctrl','c'])"
    if not _has("wtype"):
        return _wtype_env_hint()
    # treat every recognised modifier as a held modifier; the rest go to the tap
    mod_names = {"ctrl", "control", "shift", "alt", "super", "logo", "win", "cmd", "meta", "altgr"}
    mods = [_WTYPE_KEYS.get(k, k) for k in raw[:-1]]
    key = _WTYPE_KEYS.get(raw[-1], raw[-1].capitalize() if len(raw[-1]) > 1 else raw[-1])
    cmd = ["wtype"]
    for mk in mods:
        cmd += ["-M", mk]
    cmd += ["-P", key, "-p", key]
    for mk in reversed(mods):
        cmd += ["-m", mk]
    res = await _run(cmd, timeout=8, env=_session_env())
    return f"pressed {'+'.join(raw)}." if res["ok"] else _fmt_run(res)


async def tool_mouse(args: dict) -> str:
    action = (args.get("action") or "click").strip()
    env = _session_env()
    if action == "move":
        x = _bounded_int(args.get("x"), 0, 20000, 0)
        y = _bounded_int(args.get("y"), 0, 20000, 0)
        if _has("hyprctl"):
            res = await _run(["hyprctl", "dispatch", f"hl.dsp.cursor.move({{x={x}, y={y}}})"],
                             timeout=5, env=env)
            return f"moved the cursor to {x},{y}." if res["ok"] else _fmt_run(res)
        return "error: no pointer-move backend available (install Hyprland tools)"
    if not _has("ydotool"):
        return ("error: 'ydotool' is not installed — run: "
                "sudo pacman -S ydotool && sudo systemctl enable --now ydotool")
    if action == "click":
        button = (args.get("button") or "left").lower()
        code = {"left": "0xC0", "right": "0xC1", "middle": "0xC2"}.get(button, "0xC0")
        res = await _run(["ydotool", "click", code], timeout=6, env=env)
    elif action == "scroll":
        direction = (args.get("direction") or "down").lower()
        res = await _run(["ydotool", "click", "0x80" if direction.startswith("up") else "0x81"],
                         timeout=6, env=env)
    else:
        return f"error: unknown mouse action '{action}'"
    return "done." if res["ok"] else _fmt_run(res)


# ---------------------------------------------------------------------------
# Network / Bluetooth
# ---------------------------------------------------------------------------

async def tool_network(args: dict) -> str:
    action = (args.get("action") or "status").strip().lower()
    if not _has("nmcli"):
        return "error: NetworkManager (nmcli) not found on this system"
    if action == "on":
        res = await _run(["nmcli", "radio", "wifi", "on"], timeout=10)
        return "wifi enabled." if res["ok"] else _fmt_run(res)
    if action == "off":
        res = await _run(["nmcli", "radio", "wifi", "off"], timeout=10)
        return "wifi disabled." if res["ok"] else _fmt_run(res)
    if action == "list":
        res = await _run(["nmcli", "-t", "-f", "SSID,SIGNAL,SECURITY", "dev", "wifi", "list"], timeout=15)
        return _fmt_run(res) if res["out"].strip() else "no networks found"
    if action == "connect":
        ssid = (args.get("ssid") or "").strip()
        password = (args.get("password") or "").strip()
        if not ssid:
            return "error: ssid is required"
        cmd = ["nmcli", "dev", "wifi", "connect", ssid]
        if password:
            cmd += ["password", password]
        res = await _run(cmd, timeout=40)
        return f"connected to {ssid}." if res["ok"] else _fmt_run(res)
    # status
    res = await _run(
        ["nmcli", "-t", "-f", "NAME,TYPE,DEVICE", "connection", "show", "--active"], timeout=10)
    lines = [ln for ln in res["out"].splitlines()
             if ln.strip() and "loopback" not in ln and "docker" not in ln and "bridge" not in ln]
    return "\n".join(lines) or "network is down"


async def tool_bluetooth(args: dict) -> str:
    action = (args.get("action") or "list").strip().lower()
    target = (args.get("target") or "").strip()
    if not _has("bluetoothctl"):
        return "error: bluetoothctl not found on this system"
    if action == "on":
        res = await _run(["bluetoothctl", "power", "on"], timeout=10)
        return "bluetooth on." if res["ok"] else _fmt_run(res)
    if action == "off":
        res = await _run(["bluetoothctl", "power", "off"], timeout=10)
        return "bluetooth off." if res["ok"] else _fmt_run(res)
    if action in {"connect", "disconnect"}:
        if not target:
            return f"error: target device (MAC or name) required to {action}"
        # resolve name -> MAC if it isn't already a MAC
        mac = target if re.fullmatch(r"[0-9A-Fa-f:]{17}", target) else None
        if not mac:
            res = await _run(["bluetoothctl", "devices"], timeout=10)
            for ln in res["out"].splitlines():
                parts = ln.split(None, 3)
                if len(parts) >= 3 and target.lower() in parts[-1].lower():
                    mac = parts[1]
                    break
        if not mac:
            return f"error: no known bluetooth device matches '{target}'"
        res = await _run(["bluetoothctl", action, mac], timeout=20)
        return f"{action}ed {target}." if res["ok"] else _fmt_run(res)
    # list
    res = await _run(["bluetoothctl", "devices"], timeout=10)
    return res["out"].strip() or "no paired bluetooth devices"


# ---------------------------------------------------------------------------
# Network security ops (nmap / aircrack-ng / arp-scan) — Kali-style toolset.
# Only point these at networks you own or are authorized to test; aggressive
# actions are gated behind user confirmation via is_risky().
# ---------------------------------------------------------------------------

def _root_hint(res: dict[str, Any] | None = None) -> str | None:
    """Return the one-line sudoers fix if a command failed for lack of root."""
    if res is not None:
        blob = f"{res.get('err', '')} {res.get('out', '')}"
        if "password" not in blob and "no tty" not in blob:
            return None
    return ("error: that needs root. One-time fix — run this in a terminal:\n"
            f"  echo '{USER_NAME} ALL=(root) NOPASSWD: /usr/bin/airmon-ng, /usr/bin/airodump-ng, "
            "/usr/bin/aireplay-ng, /usr/bin/arp-scan' | sudo tee /etc/sudoers.d/jarvis-netsec")


def _local_cidr() -> str:
    """Best-effort /24 for the primary interface (skips lo/docker/bridges)."""
    try:
        out = subprocess.run(["ip", "-4", "-o", "addr", "show", "scope", "global"],
                             capture_output=True, text=True, timeout=5).stdout
        for line in out.splitlines():
            parts = line.split()
            if len(parts) < 4 or parts[2] != "inet":
                continue
            iface = parts[1]
            if iface.startswith(("docker", "br-", "veth", "virbr", "wg", "tailscale", "lo")):
                continue
            cidr = parts[3]
            m = re.match(r"(\d+\.\d+\.\d+)\.\d+/\d+$", cidr)
            if m:
                return f"{m.group(1)}.0/24"
    except Exception:
        pass
    return "192.168.1.0/24"


def _wifi_iface() -> str:
    try:
        out = subprocess.run(["nmcli", "-t", "-f", "DEVICE,TYPE", "device"],
                             capture_output=True, text=True, timeout=5).stdout
        for line in out.splitlines():
            dev, _, typ = line.partition(":")
            if typ == "wifi" and dev and not dev.startswith("/"):
                return dev
    except Exception:
        pass
    return "wlan0"


def _monitor_iface() -> str:
    """Find an interface already in monitor mode via iw."""
    try:
        out = subprocess.run(["iw", "dev"], capture_output=True, text=True, timeout=5).stdout
        cur = ""
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("Interface "):
                cur = line.split(None, 1)[1]
            elif line.startswith("type ") and cur:
                if line.split(None, 1)[1] == "monitor":
                    return cur
                cur = ""
    except Exception:
        pass
    return ""


def _parse_airodump_csv(path: Path) -> list[dict[str, str]]:
    """Parse the AP section of an airodump-ng CSV."""
    aps: list[dict[str, str]] = []
    try:
        with open(path, newline="", errors="replace") as fh:
            rows = list(csv.reader(fh))
        for row in rows[1:]:
            if len(row) > 13 and re.fullmatch(r"([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", row[0].strip()):
                aps.append({
                    "bssid": row[0].strip(),
                    "ch": row[3].strip(),
                    "privacy": row[5].strip(),
                    "pwr": row[8].strip(),
                    "essid": row[13].strip(),
                })
            elif aps and not row[0].strip():  # station section begins after a blank BSSID
                break
    except Exception:
        pass
    return aps


async def tool_netsec(args: dict) -> str:
    action = (args.get("action") or "scan").strip().lower()
    target = (args.get("target") or "").strip()
    count = _bounded_int(args.get("count"), 1, 250, 5)

    # Interface/CIDR probes are sync subprocess calls (up to 5s timeout each);
    # push them off the event loop so parallel chat keeps streaming.
    _loop = asyncio.get_running_loop()

    # -- discovery (safe, no confirmation) ---------------------------------
    if action in ("scan", "devices"):
        tgt = target or await _loop.run_in_executor(None, _local_cidr)
        if _has("nmap"):
            res = await _run(["nmap", "-sn", tgt], timeout=90)
        elif _has("arp-scan"):
            res = await _run(["sudo", "-n", "arp-scan", "--localnet"], timeout=60)
        else:
            res = await _run(["ip", "neigh", "show"], timeout=10)
        if not res["ok"]:
            return _root_hint(res) or _fmt_run(res)
        lines = [ln.strip() for ln in res["out"].splitlines() if ln.strip()]
        if action == "devices":
            dev_lines: list[str] = []
            host = ""
            for ln in lines:
                if "Nmap scan report" in ln:
                    host = ln.replace("Nmap scan report for", "").strip()
                    dev_lines.append(host)
                elif re.match(r"^MAC Address:", ln) and dev_lines:
                    rest = ln.split("Address:", 1)[1].strip()
                    mac = rest.split()[0] if rest.split() else ""
                    vendor = rest.split("(", 1)[1].rstrip(")") if "(" in rest else ""
                    dev_lines[-1] = f"{host}  ({mac}" + (f", {vendor})" if vendor else ")")
            if not dev_lines:
                return f"📡 No devices answered on {tgt}."
            body = "\n".join(
                f"- **{d.split()[0]}**" + (f" · {d.split('(', 1)[1].rstrip(')')}" if "(" in d else "")
                for d in dev_lines
            )
            return _truncate(f"📡 **{len(dev_lines)} devices on the network** · target {tgt}\n{body}")
        hosts = [ln for ln in lines
                 if "Nmap scan report" in ln or re.match(r"^\d+\.\d+\.\d+\.\d+\s", ln)]
        if not hosts:
            return f"📡 No hosts answered on {tgt}."
        addrs = [re.sub(r"^Nmap scan report for\s*", "", h).strip() for h in hosts]
        body = "\n".join(f"- **{a}**" for a in addrs)
        return _truncate(f"📡 **{len(addrs)} hosts up on {tgt}**\n{body}")

    if action == "ports":
        if not target:
            return "error: target host or CIDR is required (e.g. 192.168.1.1)"
        if not _has("nmap"):
            return "error: nmap is not installed — run: sudo pacman -S nmap"
        res = await _run(["nmap", "-Pn", "-T4", "--top-ports", "100", target], timeout=240)
        if not res["ok"]:
            return _root_hint(res) or _fmt_run(res)
        out = res["out"] or ""
        host_blocks = re.split(r"Nmap scan report for\s+", out)[1:]
        if not host_blocks:
            return _fmt_run(res)
        rows: list[str] = []
        for block in host_blocks:
            host = block.splitlines()[0].strip()
            opened = re.findall(
                r"^(\S+)\s+open\s+(\S+)", block.split("PORT")[1] if "PORT" in block else "",
                flags=re.M)
            if opened:
                svc = ", ".join(f"**{p}** ({s})" for p, s in opened[:12])
                extra = f" · +{len(opened) - 12} more" if len(opened) > 12 else ""
                rows.append(f"- **{host}** — {svc}{extra}")
            else:
                rows.append(f"- **{host}** — no open ports of the top 100")
        return _truncate(f"📡 **Port scan — {target}** · top 100\n" + "\n".join(rows))

    # -- wifi attack chain (confirmation-gated) -----------------------------
    if action in ("monitor_on", "monitor_off"):
        if not _has("airmon-ng"):
            return "error: aircrack-ng is not installed — run: sudo pacman -S aircrack-ng"
        iface = target or await _loop.run_in_executor(None, _wifi_iface)
        sub = "start" if action == "monitor_on" else "stop"
        res = await _run(["sudo", "-n", "airmon-ng", sub, iface], timeout=60)
        if not res["ok"]:
            return _root_hint(res) or _fmt_run(res)
        if action == "monitor_on":
            mon = await _loop.run_in_executor(None, _monitor_iface)
            return (f"monitor mode enabled on {mon or iface}. "
                    "Your wifi connection drops while it is in monitor mode.")
        return "monitor mode disabled — say 'connect to <network>' to get back online."

    if action == "capture":
        if not _has("airodump-ng"):
            return "error: aircrack-ng is not installed — run: sudo pacman -S aircrack-ng"
        iface = target or await _loop.run_in_executor(None, _monitor_iface)
        if not iface:
            return "error: no monitor-mode interface yet — say 'enable monitor mode' first."
        capdir = Path.home() / "jarvis-captures"
        capdir.mkdir(parents=True, exist_ok=True)
        prefix = str(capdir / f"airodump_{datetime.now():%Y%m%d_%H%M%S}")
        res = await _run(["sudo", "-n", "timeout", "20", "airodump-ng", "-w", prefix, iface],
                         timeout=35)
        hint = _root_hint(res)
        if hint:
            return hint
        csv_path = Path(prefix + "-01.csv")
        if not csv_path.exists():
            return _fmt_run(res) if not res["ok"] else "capture finished but produced no CSV."
        aps = _parse_airodump_csv(csv_path)
        if not aps:
            return "📡 Capture finished — no access points seen."
        rows = [f"- **{a['essid'] or '(hidden)'}** · {a['bssid']} · ch{a['ch'] or '?'} · "
                f"{a['pwr'] or '?'}dBm · {a['privacy']}" for a in aps]
        return _truncate(f"📡 **{len(aps)} access point(s) seen** · capture in ~/jarvis-captures\n"
                         + "\n".join(rows[:20]))

    if action == "deauth":
        if not _has("aireplay-ng"):
            return "error: aircrack-ng is not installed — run: sudo pacman -S aircrack-ng"
        bssid = target
        iface = (args.get("iface") or "").strip() or await _loop.run_in_executor(None, _monitor_iface)
        client = (args.get("client") or "").strip()
        if not bssid:
            return "error: deauth needs a target BSSID (from 'scan for access points')."
        if not iface:
            return "error: no monitor-mode interface — say 'enable monitor mode' first."
        cmd = ["sudo", "-n", "aireplay-ng", "--deauth", str(count), "-a", bssid]
        if client:
            cmd += ["-c", client]
        cmd.append(iface)
        res = await _run(cmd, timeout=40)
        if not res["ok"]:
            return _root_hint(res) or _fmt_run(res)
        sent_to = f" to {bssid}" + (f" client {client}" if client else "")
        return (f"sent {count} deauth frame(s){sent_to}. "
                "Note: only do this on networks you own or are authorized to test.")

    if action == "crack":
        if not _has("aircrack-ng"):
            return "error: aircrack-ng is not installed — run: sudo pacman -S aircrack-ng"
        if not target:
            return "error: capture file path required (e.g. ~/jarvis-captures/airodump_...-01.cap)"
        cap = _expand(target)
        if not cap.exists():
            return f"error: {cap} does not exist"
        wordlist = (args.get("wordlist") or "").strip() or "/usr/share/wordlists/rockyou.txt"
        wl = _expand(wordlist)
        if not wl.exists():
            return (f"error: wordlist {wl} not found. Get one (e.g. rockyou.txt into "
                    "/usr/share/wordlists/) or tell me the path.")
        res = await _run(["aircrack-ng", "-w", str(wl), str(cap)], timeout=600)
        return _fmt_run(res)

    return f"error: unknown netsec action '{action}'"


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
    if res["ok"] and action == "get":
        m = re.search(r"([\d.]+)", res.get("out") or "")
        if m:
            icon = "🎤" if (args.get("device") == "mic") else "🔊"
            return f"{icon} {round(float(m.group(1)) * 100)}%"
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
            return f"📸 saved to {target}"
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
    cpu = psutil.cpu_percent(interval=0.05)
    mem = psutil.virtual_memory()
    swap = psutil.swap_memory()
    disk = psutil.disk_usage("/")
    temps = _temps()
    gpu = _gpu_load()
    battery = None
    try:
        b = psutil.sensors_battery()
        if b:
            battery = f"{b.percent:.0f}%" + (" ⚡charging" if b.power_plugged else "")
    except Exception:
        pass
    up = time.time() - psutil.boot_time()
    ups = f"{int(up//3600)}h {int(up%3600//60)}m"
    top = sorted(
        (p.info for p in psutil.process_iter(["name", "cpu_percent", "memory_percent"])),
        key=lambda p: p.get("cpu_percent") or 0,
        reverse=True,
    )[:4]
    top_txt = ", ".join(
        f"{p['name']} {p.get('cpu_percent') or 0:.0f}%"
        for p in top if p.get("name")
    ) or "quiet"
    temp_txt = " · ".join(f"{k} {v:.0f}°C" for k, v in temps.items()) or "n/a"
    gpu_txt = f"{gpu:.0f}%" if gpu is not None else "n/a"
    lines = [
        f"💻 **{socket.gethostname()}** · {platform.system()} {platform.release()} · up {ups}",
        f"**CPU** {cpu:.0f}% of {os.cpu_count()} cores · load {os.getloadavg()[0]:.2f}",
        f"**Memory** {mem.percent:.0f}% of {mem.total/1e9:.1f} GB ({mem.used/1e9:.1f} GB)",
        f"**Swap** {swap.percent:.0f}% · **Disk /** {disk.percent:.0f}% of {disk.total/1e9:.0f} GB",
        f"**Temp** {temp_txt} · **GPU** {gpu_txt}",
    ]
    if battery:
        lines.append(f"**Battery** {battery}")
    lines.append(f"**Hottest:** {top_txt}")
    return "\n".join(lines)


async def tool_get_time(args: dict) -> str:
    now = datetime.now().astimezone()
    return "🕐 " + now.strftime("%A %d %B %Y, %H:%M:%S %Z (UTC%z)")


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
        return f"📄 **{path.name}** — {path.stat().st_size:,} bytes ({path})"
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
    n = len([ln for ln in lines if not ln.startswith("…")])
    return _truncate(f"📁 **{path}** · {n} entr{'y' if n == 1 else 'ies'}\n" + "\n".join(lines)
                     or f"📁 {path} is empty")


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
    return f"📝 Wrote **{len(content):,} characters** to {path}"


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
            return _truncate(f"🔍 **{len(lines)} match(es) for '{query}'** under {root}\n"
                             + "\n".join(f"- {ln}" for ln in lines))
        if res["code"] == 1:
            return f"🔍 No matches for '{query}' under {root}."
        if res["err"]:
            return _fmt_run(res)
    # fallback: filename search
    hits = []
    for p in root.rglob(f"*{query}*") if root.is_dir() else []:
        hits.append(str(p))
        if len(hits) >= limit:
            break
    return _truncate("\n".join(hits) or f"🔍 No matches for '{query}'.")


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
    return f"📦 Moved **{src.name}** → {dst}"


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
    return f"🗑️ Deleted {path}"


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

    def clean_title(t: str) -> str:
        return re.sub(r"[\[\]`*_]", "", str(t or "")).strip()[:120]

    # 1) Optional SearXNG instance (full web results when configured)
    if SEARX_URL:
        try:
            status, body = await _http_get(
                f"{SEARX_URL.rstrip('/')}/search?q={q}&format=json", timeout=12
            )
            if status == 200:
                data = json.loads(body)
                for r in (data.get("results") or [])[:6]:
                    title, url = clean_title(r.get("title")), (r.get("url") or "").strip()
                    snippet = re.sub(r"\s+", " ", str(r.get("content") or ""))[:200]
                    if title and url.startswith("http"):
                        parts.append(f"- **[{title}]({url})**" + (f" — {snippet}" if snippet else ""))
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
                    src = data.get("AbstractURL", "")
                    src_link = f" ([{data.get('AbstractSource', 'source')}]({src}))" if src.startswith("http") else ""
                    parts.append(f"- **{data['AbstractText']}**{src_link}")
                for topic in (data.get("RelatedTopics") or [])[:5]:
                    if topic.get("Text") and topic.get("FirstURL"):
                        text = re.sub(r"\s+", " ", topic["Text"])[:200]
                        url = topic["FirstURL"]
                        parts.append(f"- **[{clean_title(text.split(' - ')[0])}]({url})** — {text}")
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
            if hits and parts:
                parts.append("")
            for h in hits:
                snippet = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", h.get("snippet", "")))
                title = clean_title(h.get("title", ""))
                url = "https://en.wikipedia.org/wiki/" + urllib.parse.quote(
                    str(h.get("title", "")).replace(" ", "_"))
                parts.append(f"- **[{title}]({url})**" + (f" — {snippet}" if snippet else ""))
    except Exception:
        pass

    if not parts:
        return (f"🔍 No solid results for '{query}' — no-key search is limited; set JARVIS_SEARX_URL "
                "for full web results.")
    return _truncate(f"🌐 **Results for \"{query}\"**\n" + "\n".join(parts))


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
        emoji = _weather_emoji(desc)
        lines = [f"{emoji} **{place or 'your area'}** — {desc}"]
        lines.append(f"- **Now** {cur['temp_C']}°C (feels {cur['FeelsLikeC']}°C)"
                     f" · humidity {cur['humidity']}% · wind {cur['windspeedKmph']} km/h")
        for day in data.get("weather", [])[:3]:
            try:
                day_name = datetime.strptime(day["date"], "%Y-%m-%d").strftime("%a")
            except Exception:
                day_name = day["date"]
            lines.append(
                f"- **{day_name}** {day['mintempC']}–{day['maxtempC']}°C · "
                f"{day['hourly'][4]['weatherDesc'][0]['value']}"
            )
        return "\n".join(lines)
    except Exception as exc:
        return f"error: weather lookup failed ({exc})"


def _weather_emoji(desc: str) -> str:
    d = desc.lower()
    if "thunder" in d or "storm" in d:
        return "⛈️"
    if "rain" in d or "drizzle" in d or "shower" in d:
        return "🌧️"
    if "snow" in d or "sleet" in d or "ice" in d:
        return "❄️"
    if "fog" in d or "mist" in d or "haze" in d:
        return "🌫️"
    if "cloud" in d or "overcast" in d:
        return "☁️"
    if "sunny" in d or "clear" in d:
        return "☀️"
    return "🌤️"


# ---------------------------------------------------------------------------
# Memory
# ---------------------------------------------------------------------------

async def tool_remember(args: dict) -> str:
    key = (args.get("key") or "").strip()
    value = (args.get("value") or "").strip()
    if not key or not value:
        return "error: key and value are required"
    memory.set_fact(key.lower(), value)
    return f"🧠 Remembered **{key}** — {value}"


async def tool_recall(args: dict) -> str:
    key = (args.get("key") or "").strip().lower()
    if key:
        value = memory.get_fact(key)
        return f"🧠 **{key}** — {value}" if value else f"🧠 Nothing stored under '{key}'."
    facts = memory.list_facts()
    return _truncate("\n".join(f"- **{f['key']}** — {f['value']}" for f in facts)
                     or "🧠 Memory is empty — tell me to remember things and I will.")


async def tool_forget(args: dict) -> str:
    key = (args.get("key") or "").strip().lower()
    return (f"🧠 Forgot '{key}'." if memory.delete_fact(key)
            else f"🧠 Nothing stored under '{key}'.")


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
    "type_text": tool_type_text,
    "press_keys": tool_press_keys,
    "mouse": tool_mouse,
    "network": tool_network,
    "bluetooth": tool_bluetooth,
    "netsec": tool_netsec,
}


async def tool_open_url(args: dict) -> str:
    url = (args.get("url") or "").strip()
    if not url:
        return "error: url is required"
    if not re.match(r"^(https?://|mailto:)", url):
        url = "https://" + url
    env = dict(os.environ)
    env.setdefault("DISPLAY", ":0")
    env.setdefault("WAYLAND_DISPLAY", "wayland-1")
    # Fire-and-forget: never block on the browser's startup (~10ms return).
    try:
        asyncio.create_subprocess_exec(
            "setsid", "sh", "-c", f"exec xdg-open {shlex.quote(url)}",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )
        return f"opened {url}"
    except Exception as exc:
        return f"error: could not open {url}: {exc}"


async def tool_open_path(args: dict) -> str:
    path = _expand(args.get("path") or "~")
    if not path.exists():
        return f"error: {path} does not exist"
    env = dict(os.environ)
    env.setdefault("DISPLAY", ":0")
    env.setdefault("WAYLAND_DISPLAY", "wayland-1")
    try:
        asyncio.create_subprocess_exec(
            "setsid", "sh", "-c", f"exec xdg-open {shlex.quote(str(path))}",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )
        return f"opened {path}"
    except Exception as exc:
        return f"error: could not open {path}: {exc}"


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
    _p("type_text", "Type text into the focused window as if typed on the keyboard.",
       {"text": {"type": "string"}}, ["text"]),
    _p("press_keys", "Press a key combination, e.g. ['ctrl','c'] or ['return'].",
       {"keys": {"type": "array", "items": {"type": "string"},
                 "description": "Modifier keys first, then the key to tap."}}, ["keys"]),
    _p("mouse", "Move the cursor, click, or scroll the mouse wheel.",
       {"action": {"type": "string", "enum": ["move", "click", "scroll"]},
        "x": {"type": "integer"}, "y": {"type": "integer"},
        "button": {"type": "string", "enum": ["left", "right", "middle"]},
        "direction": {"type": "string", "enum": ["up", "down"]}}, ["action"]),
    _p("network", "Control Wi-Fi via NetworkManager: status, on, off, list networks, connect.",
       {"action": {"type": "string", "enum": ["status", "on", "off", "list", "connect"]},
        "ssid": {"type": "string"}, "password": {"type": "string"}}, ["action"]),
    _p("bluetooth", "Control Bluetooth: on, off, list devices, connect, disconnect.",
       {"action": {"type": "string", "enum": ["on", "off", "list", "connect", "disconnect"]},
        "target": {"type": "string", "description": "Device MAC or name for connect/disconnect."}}, ["action"]),
    _p("netsec", "Network security operations for networks the user owns or is authorized to "
       "test. scan: host sweep of a CIDR; devices: list devices on the LAN; ports: top-100 "
       "port+service scan of a host; monitor_on/monitor_off: airmon-ng monitor mode; capture: "
       "20s airodump-ng access-point survey; deauth: send deauth frames to a BSSID; crack: "
       "aircrack-ng a captured handshake with a wordlist. deauth/crack/capture/monitor require "
       "user confirmation.",
       {"action": {"type": "string",
                   "enum": ["scan", "devices", "ports", "monitor_on", "monitor_off",
                            "capture", "deauth", "crack"]},
        "target": {"type": "string",
                   "description": "Host/CIDR for scan+ports, BSSID for deauth, interface for "
                                  "monitor actions, capture file path for crack."},
        "count": {"type": "integer", "description": "Deauth frames to send (default 5)."},
        "client": {"type": "string", "description": "Client MAC to deauth (optional)."},
        "iface": {"type": "string", "description": "Monitor interface override."},
        "wordlist": {"type": "string", "description": "Wordlist path for crack."}},
       ["action"]),
    _p("power", "Power actions on this machine. shutdown/reboot/logout require confirmation.",
       {"action": {"type": "string", "enum": ["suspend", "shutdown", "reboot", "logout"]}}, ["action"]),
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
    if tool == "power" and (args.get("action") or "") in {"shutdown", "reboot", "logout"}:
        return True, f"{args.get('action')} ends your session"
    if tool == "netsec":
        action = (args.get("action") or "").lower()
        if action in {"deauth", "crack", "capture", "monitor_on", "monitor_off"}:
            return True, (f"netsec/{action} disrupts wifi or works with captured "
                          "traffic — confirm it targets a network you own")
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


async def tool_power(args: dict) -> str:
    action = (args.get("action") or "").strip().lower()
    if action == "suspend":
        _ = await _run(["systemctl", "suspend"], timeout=5)
        return "suspending."
    if action == "shutdown":
        res = await _run(["systemctl", "poweroff"], timeout=5)
        return "shutting down." if res["ok"] else _fmt_run(res)
    if action == "reboot":
        res = await _run(["systemctl", "reboot"], timeout=5)
        return "rebooting." if res["ok"] else _fmt_run(res)
    if action == "logout":
        res = await _run(["hyprctl", "dispatch", "hl.dsp.exit()"], timeout=5, env=_session_env())
        return "logging out." if res["ok"] else _fmt_run(res)
    return "error: unknown power action"


TOOLS["power"] = tool_power


async def execute(name: str, args: dict) -> str:
    handler = TOOLS.get(name)
    if not handler:
        return f"error: unknown tool '{name}'"
    try:
        return await handler(args or {})
    except Exception as exc:  # pragma: no cover - defensive
        return f"error: tool '{name}' failed: {exc}"
