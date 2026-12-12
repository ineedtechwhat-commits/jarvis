"""The brain: provider-agnostic chat + tool-calling loop.

Works with any OpenAI-compatible /chat/completions endpoint.

Clear operator commands (open an app, volume, screenshot, system status,
timers, shell, ...) never wait for a model at all: a local intent router
matches them and executes the tool immediately.  Only anything the router
cannot handle is sent to the LLM.  With no API key configured, the router
is the whole brain and conversational questions get a helpful fallback.
"""

from __future__ import annotations

import asyncio
import json
import os
import platform
import re
import uuid
from datetime import datetime
from typing import Any, Awaitable, Callable
from urllib.parse import quote_plus

from . import config, memory, tools

SendFn = Callable[[dict], Awaitable[None]]
ConfirmFn = Callable[[str, dict, str], Awaitable[bool]]


class JarvisBrain:
    def __init__(self) -> None:
        self._client = None
        self._client_key = ""

    # -- client ------------------------------------------------------------
    def _get_client(self):
        key = config.LLM_API_KEY
        if not config.llm_configured():
            return None
        if self._client is None or self._client_key != key:
            from openai import AsyncOpenAI

            self._client = AsyncOpenAI(
                api_key=key,
                base_url=config.LLM_BASE_URL,
                timeout=config.LLM_TIMEOUT,
                max_retries=1,
            )
            self._client_key = key
        return self._client

    # -- prompt ------------------------------------------------------------
    def _system_prompt(self) -> str:
        now = datetime.now().astimezone()
        facts = memory.list_facts(30)
        fact_txt = "\n".join(f"- {f['key']}: {f['value']}" for f in facts) or "(none yet)"
        return f"""You are {config.ASSISTANT_NAME}, a personal AI operator running on the user's Linux workstation.
The user is {config.USER_NAME}. Address them as "{config.USER_NAME}" occasionally, not every sentence.

Environment:
- OS: {platform.system()} {platform.release()} ({platform.machine()})
- Host: {platform.node()}
- Local time: {now:%A %d %B %Y, %H:%M %Z}
- Home: {os.path.expanduser('~')}

Your abilities: you have REAL tools for launching apps, controlling windows, volume, brightness,
media, screenshots, files, shell commands, web search, weather, timers, notifications and durable memory.
Use them whenever the request implies an action. Never claim you did something without calling a tool.
Never invent system readings — call system_status instead of guessing.

Style:
- Replies land in a chat HUD that renders markdown, and are spoken aloud (markdown, emoji and
  links are stripped before speech — never rely on formatting to carry meaning).
- Default to 1–3 sentences. Be direct, calm, dry wit allowed.
- Use **bold** for key numbers and names. Short bullet lists only when genuinely listing items.
- At most one emoji per reply, drawn from the tool domain (💻 📡 🌐 🌤 📁 ⏲ 🧠 ✅ ⚠️ 🔐).
- When you show command output or code, use a fenced code block.
- If a task needs several steps, do them silently and report the result briefly.
- Risky actions are confirmed automatically by the system; do not ask again in text.
- If a tool fails, say what failed in one line and suggest the next move.
- Remember durable preferences with the remember tool when the user shares them.

Known facts about the user:
{fact_txt}
"""

    # -- background jobs ----------------------------------------------------
    # Netsec actions that always take tens of seconds+ : background instantly
    # instead of racing the sync budget, so the ack lands sub-second.
    _SLOW_NETSEC = {"scan", "devices", "ports", "capture", "crack", "deauth"}

    # Shell commands that are long by nature: don't race the budget at all.
    _SHELL_LONG_RE = re.compile(
        r"^\s*(sudo\s+)?(sleep|watch|ping|tail\s+-f|tcpdump|yes|top|btop|htop|iotop)\b")

    def _is_slow(self, name: str, args: dict[str, Any]) -> bool:
        """True → skip the inline race and hand the tool to the background
        right away (with its confirm gate still intact)."""
        if name == "netsec" and (args.get("action") or "").lower() in self._SLOW_NETSEC:
            return True
        if name == "run_shell":
            return bool(self._SHELL_LONG_RE.match(str(args.get("command") or "")))
        if name in ("web_search", "screenshot", "system_status"):
            return False  # usually fast; worth racing the budget
        risky, _ = tools.is_risky(name, args)
        return bool(risky)
    def _bg_label(self, name: str, args: dict[str, Any]) -> str:
        """Human label for a long-running job, used in acks and completion."""
        if name == "netsec":
            action = (args.get("action") or "").lower()
            target = (args.get("target") or "").strip()
            labels = {
                "scan": "a network scan",
                "devices": "a device sweep",
                "ports": f"a port scan of {target or 'the target'}",
                "capture": "an access-point capture",
                "deauth": "the deauth frames",
                "crack": "the handshake crack",
            }
            return labels.get(action, "a network job")
        if name == "run_shell":
            cmd = (args.get("command") or "").strip()
            return f"the command '{cmd[:48]}'"
        if name == "web_search":
            return f"the web search for '{(args.get('query') or '')[:48]}'"
        return name.replace("_", " ")

    async def _bg_finish(self, task: "asyncio.Task[str]", name: str, args: dict[str, Any],
                         session: str, send: SendFn, label: str) -> None:
        """Deliver a backgrounded tool's result as a chat bubble + notification."""
        try:
            result = await task
        except Exception as exc:  # pragma: no cover - defensive
            result = f"error: {exc}"
        if result.startswith("denied"):
            reply = f"🚫 I called off {label}."
        elif result.startswith("error"):
            reply = f"⚠️ {label.capitalize()} hit a snag: {result.splitlines()[0][:160]}"
        else:
            reply = f"✅ {label.capitalize()} finished — {self._summarize_result(name, args, result)}"
        memory.add_message(session, "assistant", reply)
        # assistant_final already renders the bubble and speaks it; add only a
        # silent log line — a notification toast would speak a second time.
        await send({"type": "assistant_final", "text": reply})
        await send({"type": "log", "level": "ok", "msg": f"background job done: {reply[:160]}"})

    async def _run_inline(self, name: str, args: dict[str, Any], send: SendFn,
                          confirm: ConfirmFn) -> tuple[bool, Any]:
        """Run a tool inline if it finishes within SYNC_TOOL_BUDGET. Anything
        slower keeps running as a background task; returns (False, task)."""
        task = asyncio.ensure_future(self._execute_tool(name, args, send, confirm))
        done, _pending = await asyncio.wait({task}, timeout=config.SYNC_TOOL_BUDGET)
        if done:
            try:
                return True, task.result()
            except Exception as exc:  # pragma: no cover - defensive
                return True, f"error: {exc}"
        return False, task

    # -- public entry ------------------------------------------------------
    async def respond(self, text: str, session: str, send: SendFn, confirm: ConfirmFn) -> None:
        memory.add_message(session, "user", text)
        sid = uuid.uuid4().hex[:8]  # stream id so parallel turns render apart

        async def tsend(payload: dict) -> None:
            await send({**payload, "sid": sid})

        # 1. Instant path: clear operator commands bypass the LLM completely.
        # This gives ~0ms perceived latency for apps, volume, media, screenshots,
        # status, timers and shell commands instead of waiting on a network turn.
        # Every command in the breath LAUNCHES AT ONCE (capped): three quick
        # actions take as long as one, and known-slow jobs (nmap sweeps,
        # captures, raw shell, risky tools) go straight to the background —
        # JARVIS reports back as each finishes while you keep chatting.
        commands = self._match_commands(text)
        if commands:
            sem = asyncio.Semaphore(config.MAX_PARALLEL_TOOLS)

            async def launch(name: str, args: dict[str, Any]):
                async with sem:
                    return await self._run_inline(name, args, tsend, confirm)

            jobs: list[tuple[str, dict[str, Any], Any, bool]] = []
            for name, args in commands:
                if self._is_slow(name, args):
                    # Straight to the background: confirm gate still applies,
                    # the reply below never waits on the tool.
                    task = asyncio.ensure_future(
                        self._execute_tool(name, args, tsend, confirm))
                    jobs.append((name, args, task, True))
                else:
                    jobs.append((name, args, asyncio.ensure_future(launch(name, args)), False))

            parts: list[str] = []
            bg_labels: list[str] = []
            for name, args, runner, slow in jobs:
                if slow:
                    label = self._bg_label(name, args)
                    bg_labels.append(label)
                    asyncio.ensure_future(
                        self._bg_finish(runner, name, args, session, tsend, label))
                    continue
                done, outcome = await runner
                if not done:
                    label = self._bg_label(name, args)
                    bg_labels.append(label)
                    asyncio.ensure_future(
                        self._bg_finish(outcome, name, args, session, tsend, label))
                    continue
                result = outcome
                if name == "open_app" and result.startswith("error: no installed application"):
                    # Recover gracefully: search the web in the background.
                    query = args.get("name") or ""
                    slabel = self._bg_label("web_search", {"query": query})
                    bg_labels.append(slabel)
                    stask = asyncio.ensure_future(
                        self._execute_tool("web_search", {"query": query}, tsend, confirm))
                    asyncio.ensure_future(
                        self._bg_finish(stask, "web_search", {"query": query},
                                        session, tsend, slabel))
                    parts.append(f"🤔 I couldn't find an app called '{query}' on this machine — "
                                 f"{slabel} is running in the background, I'll report back.")
                    continue
                parts.append(self._summarize_result(name, args, result))
            if bg_labels:
                if len(bg_labels) == 1:
                    parts.append(f"⏳ {bg_labels[0].capitalize()} is running in the "
                                 "background — I'll report back when it's done.")
                else:
                    listing = ", ".join(bg_labels[:-1]) + f" and {bg_labels[-1]}"
                    parts.append(f"⏳ {listing.capitalize()} are running in the background "
                                 "— I'll report back as each finishes.")
            reply = " ".join(p for p in parts if p).strip() or "Done."
            memory.add_message(session, "assistant", reply)
            await tsend({"type": "assistant_final", "text": reply})
            return

        # 2. Conversational path: needs the language core.
        client = self._get_client()
        if client is None:
            await self._offline_reply(text, session, tsend, confirm)
            return

        messages: list[dict[str, Any]] = [{"role": "system", "content": self._system_prompt()}]
        messages += memory.recent_messages(session, config.HISTORY_MESSAGES)

        for step in range(config.MAX_TOOL_STEPS):
            try:
                final_text, tool_calls = await self._stream_turn(messages, tsend)
            except Exception as exc:
                await tsend({"type": "log", "level": "warn", "msg": f"LLM error: {exc}"})
                await tsend({"type": "assistant_final",
                            "text": f"I couldn't reach my language core, {config.USER_NAME}. {exc}"})
                return

            if not tool_calls:
                final_text = final_text.strip() or "Done."
                memory.add_message(session, "assistant", final_text)
                await tsend({"type": "assistant_final", "text": final_text})
                return

            # Append the assistant tool-call turn exactly as required by the API.
            messages.append({
                "role": "assistant",
                "content": final_text or None,
                "tool_calls": [
                    {
                        "id": tc["id"],
                        "type": "function",
                        "function": {"name": tc["name"], "arguments": json.dumps(tc["args"])},
                    }
                    for tc in tool_calls
                ],
            })

            # The model asked for several tools → run them all at once.
            runners = [asyncio.ensure_future(
                self._run_inline(tc["name"], tc["args"], tsend, confirm))
                for tc in tool_calls]
            for tc, runner in zip(tool_calls, runners):
                name = tc["name"]
                done, outcome = await runner
                if done:
                    result = outcome
                else:
                    label = self._bg_label(name, tc["args"])
                    asyncio.ensure_future(
                        self._bg_finish(outcome, name, tc["args"], session, tsend, label))
                    result = (f"The tool is still running in the background. Do NOT wait "
                              f"for it or call it again — tell {config.USER_NAME} the job "
                              f"started and that you'll report back when it finishes.")
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": result,
                })

        # Ran out of steps (32 by default — very rare)
        memory.add_message(session, "assistant", "Long task paused at the step limit.")
        await tsend({"type": "assistant_final",
                    "text": "That was a marathon, so I've paused after a long run of steps. "
                            "Say 'continue' and I'll pick up where I left off."})

    # -- one streamed model turn ------------------------------------------
    async def _stream_turn(self, messages: list[dict], send: SendFn) -> tuple[str, list[dict]]:
        client = self._get_client()
        assert client is not None

        kwargs: dict[str, Any] = {
            "model": config.LLM_MODEL,
            "messages": messages,
            "temperature": config.LLM_TEMPERATURE,
            "max_tokens": config.LLM_MAX_TOKENS,
            "stream": True,
        }
        if config.LLM_MODEL:
            kwargs["tools"] = tools.TOOL_SPECS
            kwargs["tool_choice"] = "auto"

        try:
            stream = await client.chat.completions.create(**kwargs)
        except Exception as exc:
            # Some free endpoints reject the tools field; retry as plain chat.
            if "tool" in str(exc).lower():
                await send({"type": "log", "level": "warn",
                            "msg": "Model rejected tools; continuing in chat-only mode"})
                kwargs.pop("tools", None)
                kwargs.pop("tool_choice", None)
                stream = await client.chat.completions.create(**kwargs)
            else:
                raise

        text_parts: list[str] = []
        calls: dict[int, dict[str, Any]] = {}
        buffer = ""
        last_flush = 0.0

        async def flush(final: bool = False) -> None:
            nonlocal buffer
            if buffer and (final or len(buffer) > 18):
                await send({"type": "assistant_delta", "text": buffer})
                buffer = ""

        import time as _time

        async for chunk in stream:
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta
            if delta is None:
                continue
            if delta.content:
                text_parts.append(delta.content)
                buffer += delta.content
                now = _time.monotonic()
                if now - last_flush > 0.08:
                    await flush()
                    last_flush = now
            for tc in (delta.tool_calls or []):
                entry = calls.setdefault(tc.index, {"id": "", "name": "", "arguments": ""})
                if tc.id:
                    entry["id"] = tc.id
                if tc.function:
                    if tc.function.name:
                        entry["name"] += tc.function.name
                    if tc.function.arguments:
                        entry["arguments"] += tc.function.arguments

        await flush(final=True)

        tool_calls: list[dict[str, Any]] = []
        for idx in sorted(calls):
            entry = calls[idx]
            if not entry["name"]:
                continue
            try:
                args = json.loads(entry["arguments"] or "{}")
                if not isinstance(args, dict):
                    args = {}
            except json.JSONDecodeError:
                args = {}
            tool_calls.append({
                "id": entry["id"] or f"call_{idx}",
                "name": entry["name"],
                "args": args,
            })

        return "".join(text_parts), tool_calls

    # -- instant intent router --------------------------------------------
    # Deterministic matches for clear operator commands. These never touch
    # the network/LLM: matched text is executed directly so system control
    # feels instantaneous. Anything unmatched falls through to the language
    # core.

    _LEAD_FILLERS = re.compile(
        r"^(?:hey|ok|okay|yo|hi|hello|um+|uh+|hmm+|hm+|er+|ah+|so|please|"
        r"jarvis|could you|can you|would you|will you|"
        r"i want you to|i need you to|i want to|i need to|i'd like you to)\s+",
        re.I)
    _TAIL_FILLERS = re.compile(
        r"\s+(?:please|now|for me|thanks|thank you|jarvis|will you)$", re.I)

    @classmethod
    def _clean(cls, text: str) -> str:
        """Lowercase, collapse elongations ('hmmm'→'hmm'), strip polite filler."""
        t = text.lower().strip().rstrip(" .?!")
        t = re.sub(r"([a-z])\1\1+", r"\1\1", t)          # soooo → soo
        for _ in range(5):
            t2 = cls._LEAD_FILLERS.sub("", t)
            t2 = cls._TAIL_FILLERS.sub("", t2).strip(" .?!")
            if t2 == t:
                break
            t = t2
        return t.strip(" .?!")

    # connectors that can chain several commands in one breath
    _SPLIT_RE = re.compile(
        r"\s+(?:and\s+then|and\s+also|and\s+after\s+that|and\s+afterwards|"
        r"after\s+that|afterwards|then|and)\s+|,\s+|\s*;\s*", re.I)

    def _match_commands(self, text: str) -> list[tuple[str, dict[str, Any]]]:
        """Match one or several commands in a single user message.

        Strategy: split on connectors first and chain only when EVERY segment
        matches a command ("open firefox and take a screenshot"). Otherwise the
        full phrase is matched as one command, so 'search for cats and dogs'
        stays a single query.
        """
        cleaned = self._clean(text)
        if not cleaned:
            return []
        # Long single utterances are conversation, not a command chain — but
        # long MULTI-command chains (ten actions in one breath) are legit.
        pre_segments = [s.strip() for s in self._SPLIT_RE.split(cleaned) if s.strip()]
        if (len(cleaned) > 190 and len(pre_segments) < 2) or len(cleaned) > 600:
            return []
        # 'type …' keeps the raw text verbatim: case, punctuation, spelling.
        if re.match(r"^(?:type|write)\s+", cleaned):
            tm = re.search(r"\b(?:type|write)\s+(?:out\s+|in\s+)?(.+?)\s*$",
                           text.strip(), re.I | re.S)
            if tm and tm.group(1).strip():
                return [("type_text", {"text": tm.group(1).strip()})]
        segments = [s.strip() for s in self._SPLIT_RE.split(cleaned) if s.strip()]
        raw_segments = [s.strip() for s in self._SPLIT_RE.split(text.strip()) if s.strip()]
        if len(segments) > 1 and len(raw_segments) == len(segments):
            pairs = [(s, r, self._match_command(s, r)) for s, r in zip(segments, raw_segments)]
            if all(mc for *_, mc in pairs) and len(pairs) >= 2:
                return [mc for _, _, mc in pairs]
        whole = self._match_command(cleaned, text.strip())
        if whole and len(pre_segments) > 1 and whole[0] == "run_shell":
            # Multi-clause sentence that didn't fully route ("run sleep 5 and make
            # coffee") — running the leftovers as one shell command would be
            # garbage. Let the conversational path handle it instead.
            whole = None
        return [whole] if whole else []

    def _match_command(self, text: str, raw: str | None = None) -> tuple[str, dict[str, Any]] | None:
        lowered = text.lower().strip().rstrip(" .?!")
        if not lowered or len(lowered) > 190:
            return None
        raw = (raw or text).strip()

        def m(pattern: str) -> re.Match | None:
            return re.search(pattern, lowered)

        # URLs win early — "open https://..." should open_url, not open_app.
        if m(r"(https?://\S+|www\.\S+|open\s+([\w-]+\.[a-z]{2,}))"):
            urlm = m(r"(https?://\S+|www\.\S+)")
            url = (urlm.group(1) if urlm else m(r"(?:open\s+)([\w-]+\.[a-z]{2,}\S*)").group(1))  # type: ignore[union-attr]
            if not url.startswith("http"):
                url = "https://" + url
            return "open_url", {"url": url}

        if m(r"\b(?:what('|i) s? (?:the )?time|current time|time is it)\b"):
            return "get_time", {}
        if m(r"\b(?:what('|i) s? (?:the )?date|what day is it|today('s)? (?:date|day)|current date)\b"):
            return "get_time", {}

        if m(r"\b(?:system status|status report|status check|diagnostics?|health check|how (?:is|are) (?:the )?(?:system|machine|pc|computer|server)|cpu (?:usage|load|use)|ram (?:usage|free|use)|memory (?:usage|free|use)|battery (?:level|status|life)|disk (?:usage|space|free)|how' s the (?:cpu|machine|system))\b"):
            return "system_status", {}
        if m(r"\b(?:top (?:processes|5 processes)|what' s running|what is running|process (?:list|monitor))\b"):
            return "list_processes", {"sort": "cpu"}

        # -- power ----------------------------------------------------------
        if m(r"\b(?:shut\s?down|power\s?off|turn\s+off)\s+(?:the\s+)?(?:pc|computer|machine|laptop|system)\b") \
                or lowered in {"shutdown", "power off", "shut it down"}:
            return "power", {"action": "shutdown"}
        if m(r"\b(?:reboot|restart)\s+(?:the\s+)?(?:pc|computer|machine|laptop|system)\b") \
                or lowered == "reboot":
            return "power", {"action": "reboot"}
        if m(r"\b(?:suspend|hibernate)\b|\b(?:go\s+to|put\s+(?:the\s+)?(?:pc|computer|machine|laptop)\s+to)\s+sleep\b"):
            return "power", {"action": "suspend"}
        if m(r"\b(?:log\s?out|sign\s?out|end (?:the |my )?session)\b"):
            return "power", {"action": "logout"}

        # -- network / bluetooth --------------------------------------------
        if m(r"\b(?:turn\s+)?(?:wifi|wi-?fi|wireless)\s+on\b|\b(?:enable|turn\s+on)\s+(?:the\s+)?(?:wifi|wi-?fi|wireless)\b"):
            return "network", {"action": "on"}
        if m(r"\b(?:turn\s+)?(?:wifi|wi-?fi|wireless)\s+off\b|\b(?:disable|turn\s+off)\s+(?:the\s+)?(?:wifi|wi-?fi|wireless)\b"):
            return "network", {"action": "off"}
        if m(r"\b(?:list|show|scan(?:\s+for)?)\s+(?:the\s+)?(?:wifi|wi-?fi|wireless)\s*(?:networks?)?\b"):
            return "network", {"action": "list"}
        nm = m(r"\b(?:connect|join)\s+(?:to\s+)?(?:the\s+)?(?:wifi|wi-?fi|network)\s+(.+)")
        if nm and nm.group(1).strip():
            ssid = nm.group(1).strip()
            if ssid.lower() not in {"wifi", "network", "internet"}:
                return "network", {"action": "connect", "ssid": ssid}
        cm = m(r"\b(?:connect|join)\s+(?:to\s+)?(?:the\s+)?(.+)")
        if cm and re.search(r"wi-?fi|wireless|network", cm.group(1)):
            ssid = re.sub(r"\b(?:the\s+)?(?:wifi|wi-?fi|wireless|network)\b\s*",
                          "", cm.group(1)).strip(" .")
            if ssid:
                return "network", {"action": "connect", "ssid": ssid}
            return "network", {"action": "status"}
        if m(r"\b(?:network|internet|wifi|wi-?fi)\s+status\b|\bis\s+(?:the\s+)?(?:network|internet|wifi)\s+(?:up|working|on)\b"):
            return "network", {"action": "status"}
        if m(r"\b(?:turn\s+)?bluetooth\s+on\b"):
            return "bluetooth", {"action": "on"}
        if m(r"\b(?:turn\s+)?bluetooth\s+off\b"):
            return "bluetooth", {"action": "off"}
        if m(r"\b(?:bluetooth|bt)\s+(?:devices|list)\b|\blist\s+(?:the\s+)?bluetooth\b"):
            return "bluetooth", {"action": "list"}
        bm = m(r"\b(?:connect|pair)\s+(?:to\s+)?(?:the\s+)?bluetooth\s+(.+)")
        if bm and bm.group(1).strip():
            return "bluetooth", {"action": "connect", "target": bm.group(1).strip()}

        # -- network security ops (nmap / aircrack-ng) -------------------------
        if m(r"\b(?:scan|sweep)\s+(?:the\s+|my\s+|local\s+|home\s+|whole\s+|entire\s+)*network\b"
             r"|\bnetwork\s+(?:scan|sweep)\b|\bnmap\s+(?:scan|sweep)\b|\bping\s+sweep\b"):
            return "netsec", {"action": "scan"}
        if m(r"\bwhat(?:'s| is)? (?:on|connected to|attached to|using) (?:the |my )?(?:network|lan|wifi)\b"
             r"|\bwhat\s+devices?\s+(?:are\s+)?(?:on|connected to|attached to|using)\b"
             r"|\bwho(?:'s| is)? (?:on|using|connected to) (?:the |my )?(?:network|lan|wifi)\b"
             r"|\b(?:list|show|find|see)\s+(?:all\s+)?(?:the\s+)?(?:devices?|hosts?)\s+(?:on|connected to|in)\s+(?:the\s+|my\s+)?(?:network|lan|wifi)\b"
             r"|\bdevices?\s+(?:on|in)\s+(?:the\s+|my\s+)?(?:network|lan|wifi)\b"):
            return "netsec", {"action": "devices"}
        pm = m(r"\b(?:port\s+scan|scan\s+(?:the\s+)?ports?\s+(?:on|of))\s+(.+)$")
        if pm and pm.group(1).strip():
            return "netsec", {"action": "ports", "target": pm.group(1).strip()}
        if m(r"\b(?:enable|start|turn\s+on|put)\b.*\bmonitor\s+mode\b|\bmonitor\s+mode\s+(?:on|enable|start)\b"):
            return "netsec", {"action": "monitor_on"}
        if m(r"\b(?:disable|stop|turn\s+off|leave|exit)\b.*\bmonitor\s+mode\b|\bmonitor\s+mode\s+(?:off|disable|stop)\b"):
            return "netsec", {"action": "monitor_off"}
        dm = m(r"\bde-?auth(?:enticate|ication)?\s+(.+)$")
        km = m(r"\bkick\s+(.+?)\s+off\s+(?:the\s+|my\s+)?(?:network|wifi|lan)\b")
        if dm or km:
            tgt = ((dm.group(1) if dm else "") or (km.group(1) if km else "")).strip()
            cnt = re.search(r"\b(\d{1,3})\b", tgt)
            dcount = int(cnt.group(1)) if cnt and int(cnt.group(1)) <= 250 else 5
            tgt = re.sub(r"\b\d{1,3}\b\s*(?:packets?|frames?|times?)?", " ", tgt).strip()
            tgt = re.sub(r"\s+(?:packets?|frames?|times?|on|via|from)\s+\S+$", "", tgt).strip()
            dargs: dict[str, Any] = {"action": "deauth", "count": dcount}
            if tgt:
                dargs["target"] = tgt
            return "netsec", dargs
        if m(r"\b(?:capture|grab|get|sniff)\b.*\bhandshake\b|\b(?:start|run)\s+airodump\b"
             r"|\bscan\s+(?:for\s+)?(?:access\s+points?|aps)\b"):
            return "netsec", {"action": "capture"}
        cm = m(r"\bcrack\s+(?:the\s+)?(?:handshake|wpa|cap(?:ture)?|wifi(?:\s+password)?)\s*(?:file)?\s*(?:with|using)?\s*(.*)$")
        if cm:
            rest = (cm.group(1) or "").strip()
            cargs: dict[str, Any] = {"action": "crack"}
            capm = re.search(r"(\S+\.(?:cap|pcap))(?:\s|$)|(\S*jarvis-captures\S*)", rest)
            if capm:
                cargs["target"] = capm.group(1) or capm.group(2)
            wlm = re.search(r"(\S*rockyou\S*|\S+wordlist\S*|\S+\.txt|\S+dic\S*)", rest)
            if wlm:
                cargs["wordlist"] = wlm.group(1)
            return "netsec", cargs

        # -- keyboard / mouse -------------------------------------------------
        # 'type ...' keeps the raw text (case, elongations, punctuation intact).
        if re.match(r"^(?:type|write)\s+", lowered):
            tm = re.search(r"\b(?:type|write)\s+(?:out\s+|in\s+)?(.+?)\s*$", text.strip(), re.I | re.S)
            if tm and tm.group(1).strip():
                return "type_text", {"text": tm.group(1).strip()}
        km = m(r"\b(?:press|hit|tap)\s+(?:the\s+)?([\w+ ]+?)(?:\s+keys?)?$")
        if km:
            keys = [k for k in re.split(r"[\s+]+", km.group(1).strip()) if k]
            if keys:
                return "press_keys", {"keys": keys}
        if m(r"\bright\s*click\b|\bmiddle\s*click\b|\bclick\b"):
            button = "left"
            if m(r"\bright\s*click\b"):
                button = "right"
            elif m(r"\bmiddle\s*click\b"):
                button = "middle"
            return "mouse", {"action": "click", "button": button}
        if m(r"\bscroll\s+(?:up|down)\b"):
            return "mouse", {"action": "scroll", "direction": "up" if "up" in lowered else "down"}
        mm = m(r"\b(?:move|put)\s+(?:the\s+)?(?:mouse|cursor|pointer)\s+(?:to|at)\s+(\d{1,5})\s*[, ]\s*(\d{1,5})")
        if mm:
            return "mouse", {"action": "move", "x": int(mm.group(1)), "y": int(mm.group(2))}

        # -- workspace / windows ----------------------------------------------
        if m(r"\b(?:next|following) workspace\b"):
            return "workspace", {"action": "next", "number": 1}
        if m(r"\b(?:previous|prior|last) workspace\b"):
            return "workspace", {"action": "prev", "number": 1}
        wm = m(r"\b(?:go\s+to|switch\s+to|move\s+to|jump\s+to)?\s*workspace\s+(\d{1,2})\b")
        if wm:
            return "workspace", {"action": "switch", "number": int(wm.group(1))}
        if m(r"\bclose\s+(?:this|the|that|active)?\s*window\b"):
            return "close_window", {"match": ""}
        cw = m(r"\bclose\s+(?:the\s+)?(.+?)\s*(?:window|app|application)$")
        if cw:
            return "close_window", {"match": cw.group(1).strip()}
        fm = m(r"\bfocus\s+(?:the\s+)?(.+?)(?:\s+window)?$")
        if fm and not m(r"\bfocus\s+on\b"):
            target = fm.group(1).strip()
            if target and not target.startswith("on ") and target not in {"me"}:
                return "focus_window", {"match": target}

        if m(r"\b(?:mute|unmute|silence)\b"):
            action = "unmute" if "unmute" in lowered else "toggle"
            return "volume", {"action": action}
        if m(r"\b(?:volume|sound|audio)\b.*\b(\d{1,3})\s*%?"):
            num = m(r"\b(\d{1,3})\s*%") or m(r"\b(\d{1,3})\b")
            if num is None:
                return None
            level = max(0, min(100, int(num.group(1))))
            return "volume", {"action": "set", "value": level}
        if m(r"\b(?:volume|sound|audio)\b.*\b(?:up|louder|increase|raise|higher)\b"):
            return "volume", {"action": "up"}
        if m(r"\b(?:volume|sound|audio)\b.*\b(?:down|quieter|decrease|lower|reduce|soften)\b"):
            return "volume", {"action": "down"}
        if m(r"\b(?:volume|sound|audio)\b.*\b(?:get|what|level|show|current|how (?:is|loud))\b"):
            return "volume", {"action": "get"}

        if m(r"\bbrightness\b.*\b(\d{1,3})\s*%?"):
            num = m(r"\b(\d{1,3})\s*%") or m(r"\b(\d{1,3})\b")
            if num is None:
                return None
            level = max(0, min(100, int(num.group(1))))
            return "brightness", {"action": "set", "value": level}
        if m(r"\bbrightness\b.*\b(?:up|increase|raise|brighter|higher)\b"):
            return "brightness", {"action": "up"}
        if m(r"\bbrightness\b.*\b(?:down|decrease|lower|dim|darker)\b"):
            return "brightness", {"action": "down"}
        if m(r"\bbrightness\b.*\b(?:get|what|level|show|current)\b"):
            return "brightness", {"action": "get"}

        if m(r"\b(?:screenshot|capture (?:the )?(?:screen|display)|take (?:a )?screenshot|grab (?:the )?screen)\b"):
            return "screenshot", {}
        if m(r"\block (?:the |my )?(?:screen|session|pc|computer|laptop|display|machine)\b"):
            return "lock_screen", {}

        if m(r"\b(?:pause|play|resume|stop)\b.*\b(?:music|song|track|playback|media|video)\b") \
                or m(r"\b(?:next|previous|prev)\b.*\b(?:track|song|song|song|song)\b"):
            action = "play-pause"
            if m(r"\bnext\b"):
                action = "next"
            elif m(r"\b(?:previous|prev)\b"):
                action = "previous"
            elif m(r"\bstop\b"):
                action = "stop"
            return "media", {"action": action}
        if m(r"\b(?:what (?:song|track|music) (?:is )?playing|now playing)\b"):
            return "media", {"action": "status"}

        # -- site-specific search: "search ai on youtube" ----------------------
        ym = m(r"\b(?:search|find|look\s?up|play|watch)\s+(?:for\s+)?(.+?)\s+(?:on|in|via)\s+youtube\b")
        if ym and ym.group(1).strip():
            return "open_url", {"url": "https://www.youtube.com/results?search_query=" + quote_plus(ym.group(1).strip())}
        sm = m(r"^(?:open|go\s+to|launch|start)\s+(youtube|reddit|github|gmail|google)$")
        if sm:
            return "open_url", {"url": f"https://{'youtube' if sm.group(1) == 'gmail' else sm.group(1)}.com"}

        if m(r"\b(?:open|launch|start|fire up|bring up)\s+(?:the\s+)?(.+)"):
            app = re.sub(r"^(?:please\s+)?(?:open|launch|start|fire up|bring up)\s+(?:the\s+)?", "", lowered).strip(" .!")
            app = re.sub(r"\b(?:and|then|please)\b.*$", "", app).strip(" .!")
            # don't swallow search-like phrases — those are web_search material
            if app and len(app) <= 60 \
                    and not m(r"\bopen\s+(?:a|an|the|source|the source|a file|the file|a window|a tab|a link)\b") \
                    and not re.search(r"\b(?:search|look\s?up|google|find|youtube|reddit)\b", app):
                return "open_app", {"name": app}
        rm = re.match(r"^(?:run|execute|shell)\s+(?:the\s+)?(?:command\s+)?(.+)", lowered)
        if rm:
            cmd = rm.group(1).strip()
            if cmd:
                # keep the original case — shell tools like nmap need -sS, not -ss
                rm2 = re.match(r"^(?:run|execute|shell)\s+(?:the\s+)?(?:command\s+)?(.+)",
                               raw, re.I | re.S)
                cmd = (rm2.group(1) if rm2 else cmd).strip()
                return "run_shell", {"command": cmd}

        if m(r"\b(?:set\s+)?(?:a\s+)?timer\b"):
            mins = re.search(r"(\d+)\s*(?:min|minute)", lowered)
            secs = re.search(r"(\d+)\s*(?:sec|second)", lowered)
            hrs = re.search(r"(\d+)\s*(?:hour|hr)", lowered)
            total = (int(hrs.group(1)) * 3600 if hrs else 0) + (int(mins.group(1)) * 60 if mins else 0) + (int(secs.group(1)) if secs else 0)
            if total > 0:
                return "set_timer", {"seconds": total, "label": "Timer complete"}

        if m(r"\b(?:search|look up|google|find out about)\b\s+(?:for\s+)?(.+)"):
            q = re.sub(r"^.*?\b(?:search|look up|google|find out about)\b\s+(?:for\s+)?", "", lowered).strip(" .?!")
            if q and len(q) <= 120:
                return "web_search", {"query": q}

        return None

    # -- execute one tool with the confirm gate ---------------------------
    async def _execute_tool(self, name: str, args: dict[str, Any], send: SendFn, confirm: ConfirmFn) -> str:
        tid = uuid.uuid4().hex[:6]  # pairs tool_call ↔ tool_result when parallel
        risky, reason = tools.is_risky(name, args)
        approved = True
        if risky and config.CONFIRM_RISKY:
            await send({"type": "state", "state": "WARNING"})
            approved = await confirm(name, args, reason)
        if not approved:
            await send({"type": "log", "level": "warn", "msg": f"Denied: {name}"})
            return "denied by user"
        await send({"type": "tool_call", "name": name, "args": args, "tid": uuid.uuid4().hex[:6]})
        await send({"type": "state", "state": "PROCESSING"})
        result = await tools.execute(name, args)
        await send({"type": "log", "level": "info", "msg": f"{name} → {result.splitlines()[0][:160]}"})
        await send({"type": "tool_result", "name": name, "result": result[:1500], "tid": tid})
        return result

    # -- turn a tool result into a short spoken line ----------------------
    def _summarize_result(self, name: str, args: dict[str, Any], result: str) -> str:
        if result.startswith("denied"):
            return f"🚫 Authorization denied — I won't run that, {config.USER_NAME}."
        if result.startswith("error: that needs root"):
            return "🔐 That needs root — the one-time fix command is in the log."
        if result.startswith("error"):
            return f"⚠️ That hit a snag: {result.splitlines()[0][:160]}"
        lines = [ln for ln in result.strip().splitlines() if ln.strip()]
        if not lines:
            return "Done."

        def plain(s: str) -> str:
            s = re.sub(r"[*`]", "", s).strip()
            # strip a leading emoji + space so prefixes are never doubled
            return re.sub(r"^\uFE0F?[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF]\uFE0F?\s*", "", s)

        def grab(pattern: str, s: str) -> str:
            m = re.search(pattern, s)
            return m.group(1) if m else ""

        if name == "web_search":
            titles = [t for t in (grab(r"\*\*\[([^\]]+)\]\(", ln) for ln in lines) if t]
            if titles:
                shown = ", ".join(titles[:3])
                if len(titles) > 3:
                    shown += f" and {len(titles) - 3} more"
                return f"🌐 Top results: {shown}."
            return "🌐 I searched but found nothing solid — try rephrasing."
        if name == "get_time":
            return f"🕐 {plain(lines[0])[:200]}"
        if name == "screenshot":
            fn = grab(r"(jarvis_[\w]+\.png)", result)
            return (f"📸 Saved **{fn}** to your Pictures folder." if fn
                    else "📸 Saved to your Pictures folder.")
        if name == "open_app":
            app = (args.get("name") or "the app")
            return (f"🚀 Opening **{app}**." if "error" not in result.lower()
                    else f"⚠️ Couldn't open **{app}**: {plain(lines[0])[:120]}")
        if name == "open_url":
            url = str(args.get("url") or "")
            if "youtube.com/results" in url:
                return "▶️ Searching YouTube."
            return "🌐 Opening it in the browser."
        if name == "lock_screen":
            return f"🔒 Locking up. Be well, {config.USER_NAME}."
        if name == "system_status":
            cpu = grab(r"\*\*CPU\*\* (\d+)%", result)
            mem = grab(r"\*\*Memory\*\* (\d+)%", result)
            disk = grab(r"Disk /\*\* (\d+)%", result)
            temp = grab(r"(\d+)°C", result)
            bits = []
            if cpu:
                bits.append(f"CPU **{cpu}%**")
            if mem:
                bits.append(f"memory **{mem}%**")
            if disk:
                bits.append(f"disk **{disk}%**")
            if temp:
                bits.append(f"temp **{temp}°C**")
            if bits:
                return "💻 " + ", ".join(bits) + " — full report in the log."
            return "💻 " + plain(lines[0])[:200]
        if name == "weather":
            place = grab(r"\*\*(.+?)\*\* — ", lines[0])
            desc = grab(r"\*\* — (.+)$", lines[0])
            now_m = re.search(r"\*\*Now\*\* (\d+)°C \(feels (\d+)°C\)", result)
            if place and now_m:
                return (f"🌤 **{place}** — {desc}, currently **{now_m.group(1)}°C** "
                        f"(feels {now_m.group(2)}°C).")
            if place:
                return f"🌤 **{place}** — {desc}."
            return "🌤 " + plain(lines[0])[:200]
        if name == "media":
            if lines[0].startswith("🚫"):
                detail = re.sub(r"^failed \(exit \d+\)\s*[—-]*\s*", "", plain(lines[0]))[:160]
                return f"⚠️ {detail or 'media control failed'}"
            if args.get("action") == "status":
                txt = plain(lines[0])[:200]
                if not txt or "nothing" in txt.lower() or "no players" in txt.lower() \
                        or txt == "done (no output)":
                    return "🎵 Nothing is playing."
                return f"🎵 {txt}"
            if lines[0] == "done (no output)":
                return "🎵 Done."
            return " · ".join(plain(ln) for ln in lines[:2])[:200]
        if name == "notify":
            return "🔔 Notification sent." if lines[0] == "done (no output)" \
                else " · ".join(plain(ln) for ln in lines[:2])[:200]
        if name == "clipboard":
            if lines[0] == "clipboard updated":
                return "📋 Copied to clipboard."
            if lines[0] == "done (no output)" or "(no output)" in lines[0]:
                return "📋 The clipboard is empty."
            return f"📋 Clipboard: {plain(lines[0])[:160]}"
        if name == "volume":
            if lines[0] == "done (no output)":
                return "🔊 Done."
            return plain(lines[0])[:160]
        if name == "brightness":
            if lines[0] == "done (no output)":
                return "☀️ Done."
            return f"☀️ {plain(lines[0])[:140]}"
        if name == "set_timer":
            try:
                secs = int(float(args.get("seconds") or 0))
            except (TypeError, ValueError):
                secs = 0
            label = plain(str(args.get("label") or "Timer"))
            bits = []
            if secs >= 3600:
                bits.append(f"{secs // 3600}h")
            if secs % 3600 >= 60:
                bits.append(f"{secs % 3600 // 60}m")
            if secs % 60:
                bits.append(f"{secs % 60}s")
            return (f"⏲ **{label}** set — I'll ping you in {' '.join(bits) or 'a moment'}.")
        if name == "type_text":
            return "⌨️ Typed."
        if name == "netsec":
            action = (args.get("action") or "").lower()
            first = plain(lines[0])
            if action == "devices":
                ips = [plain(ln).lstrip("- ").split()[0] for ln in lines[1:]
                       if plain(ln).lstrip("- ").split()]
                n = grab(r"\*\*(\d+) devices", lines[0]) or str(len(ips))
                listing = ", ".join(ips[:6]) + (f" and {len(ips) - 6} more" if len(ips) > 6 else "")
                return f"📡 **{n} devices** on the network: {listing}." if ips else f"📡 {first[:200]}"
            if action == "scan":
                n = grab(r"\*\*(\d+) hosts? up on ([^*]+)\*\*", lines[0])
                if n:
                    tgt = grab(r"up on ([^*]+)\*\*", lines[0])
                    return f"📡 **{n} hosts** up on {tgt}."
                return f"📡 {first[:200]}"
            if action == "ports":
                if lines[0].startswith("📡"):
                    body = " · ".join(plain(ln).lstrip("- ") for ln in lines[1:3])
                    return f"📡 {body[:240]}" if body else f"📡 {first[:200]}"
                return f"📡 {first[:200]}"
            return f"📡 {first[:220]}"
        if name in {"remember", "recall", "forget"}:
            return " · ".join(plain(ln) for ln in lines[:2])[:280]
        if name == "list_files":
            n = grab(r"· (\d+) entr", lines[0])
            path_ = grab(r"\*\*(.+?)\*\*", lines[0]) or "that folder"
            return f"📁 **{n or 'Some'} entries** in {path_} — details in the log."
        if name == "read_file":
            path_ = grab(r"\[([^ \]]+)", lines[0])
            fn = path_.rsplit("/", 1)[-1] if path_ else "the file"
            nchars = grab(r"· (\d[\d,]*|\d+) chars", lines[0])
            snippet = "\n".join(lines[1:4])
            return (f"📄 **{fn}** ({nchars} chars) — first lines:\n"
                    f"```\n{snippet[:300]}\n```")
        if name == "write_file":
            return f"📝 {' · '.join(plain(ln) for ln in lines[:2])[:280]}"
        if name == "search_files":
            n = grab(r"\*\*(\d+) match", lines[0])
            q = str(args.get("query") or "")
            return f"🔍 **{n or len(lines)} matches** for '{q}'."
        if name == "move_file":
            return "📦 " + plain(lines[0])[:200]
        if name == "delete_file":
            return "🗑️ " + plain(lines[0])[:200]
        if name in {"press_keys", "mouse", "workspace", "close_window",
                    "focus_window", "network", "bluetooth", "power"}:
            emoji = {"press_keys": "⌨️", "mouse": "🖱️", "workspace": "🗂️", "close_window": "🪟",
                     "focus_window": "🪟", "network": "🌐", "bluetooth": "📶", "power": "⚡"}[name]
            if result.strip().endswith("(no output)"):
                return f"{emoji} Done."
            txt = plain(lines[0])[:200]
            return f"{emoji} {txt[:1].upper() + txt[1:]}" if txt else f"{emoji} Done."
        if name == "run_shell":
            if result.startswith("🚫"):
                return result[:800]  # _fmt_run already formatted the failure
            cmd = str(args.get("command") or "").strip()
            shown = cmd if len(cmd) <= 80 else cmd[:77] + "…"
            if result.strip() == "done (no output)":
                return f"**`$ {shown}`** finished — no output."
            tail = "\n".join(lines[-6:])
            return f"**`$ {shown}`** finished\n```\n{tail[:800]}\n```"
        return " · ".join(plain(ln) for ln in lines[:3])[:300]

    # -- no-API-key mode ---------------------------------------------------
    async def _offline_reply(self, text: str, session: str, send: SendFn, confirm: ConfirmFn) -> None:
        lowered = text.lower().strip().rstrip(" .?!")
        cmd_list = self._match_commands(text)

        if cmd_list:
            parts: list[str] = []
            for name, args in cmd_list:
                result = await self._execute_tool(name, args, send, confirm)
                if name == "open_app" and result.startswith("error: no installed application"):
                    query = args.get("name") or ""
                    search_result = await self._execute_tool(
                        "web_search", {"query": query}, send, confirm)
                    parts.append(f"I couldn't find an app called '{query}' — I searched the web instead. "
                                 f"{self._summarize_result('web_search', {}, search_result)}")
                    continue
                parts.append(self._summarize_result(name, args, result))
            reply = " ".join(p for p in parts if p).strip() or "Done."
        else:
            reply = None
            if re.search(r"\b(?:remember|note)\b\s+(?:that\s+)?(.+)", lowered):
                body = re.sub(r"^.*?\b(?:remember|note)\b\s+(?:that\s+)?", "", text, flags=re.I).strip()
                reply = (f"Noted, {config.USER_NAME}: {body}. " if body else "Noted. ") + \
                        "My language core isn't connected yet, so that's session-only for now."
            elif re.search(r"\b(?:hello|hi|hey|jarvis|good (?:morning|evening|afternoon))\b", lowered) and len(lowered) < 30:
                reply = (f"Online and listening, {config.USER_NAME}. "
                         "Add a free LLM key in .env (or point me at FreeLLMAPI) and I'll be fully conversational. "
                         "For now I still run every system command instantly.")
            elif re.search(r"\b(?:help|what can you do)\b", lowered):
                reply = ("I control this machine: apps, windows, workspace, volume, brightness, media, screenshots, "
                         "files, shell, web search, weather, timers, clipboard and memory. "
                         "Connect an LLM key for open conversation; system commands work instantly either way.")
            else:
                reply = (f"My language core isn't connected yet, {config.USER_NAME}. "
                         "Set LLM_API_KEY in .env and restart me. Meanwhile I'll still run system commands "
                         "like 'open firefox', 'system status' or 'volume 40' immediately.")

        memory.add_message(session, "assistant", reply)
        await send({"type": "assistant_final", "text": reply})
