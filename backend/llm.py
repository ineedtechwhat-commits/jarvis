"""The brain: provider-agnostic chat + tool-calling loop.

Works with any OpenAI-compatible /chat/completions endpoint.  When no API
key is configured JARVIS falls back to a small local intent router so the
HUD is still usable for system commands (time, apps, volume, shell...).
"""

from __future__ import annotations

import asyncio
import json
import os
import platform
import re
from datetime import datetime
from typing import Any, Awaitable, Callable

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
- This is a voice-first interface. Default to 1–3 spoken sentences. Be direct, calm, dry wit allowed.
- No markdown, no bullet lists, no emoji in spoken replies unless the user asks for detail or code.
- If a task needs several steps, do them silently and report the result briefly.
- Risky actions are confirmed automatically by the system; do not ask again in text.
- If a tool fails, say what failed in one line and suggest the next move.
- Remember durable preferences with the remember tool when the user shares them.

Known facts about the user:
{fact_txt}
"""

    # -- public entry ------------------------------------------------------
    async def respond(self, text: str, session: str, send: SendFn, confirm: ConfirmFn) -> None:
        memory.add_message(session, "user", text)

        client = self._get_client()
        if client is None:
            await self._offline_reply(text, session, send, confirm)
            return

        messages: list[dict[str, Any]] = [{"role": "system", "content": self._system_prompt()}]
        messages += memory.recent_messages(session, config.HISTORY_MESSAGES)

        for step in range(config.MAX_TOOL_STEPS):
            try:
                final_text, tool_calls = await self._stream_turn(messages, send)
            except Exception as exc:
                await send({"type": "log", "level": "warn", "msg": f"LLM error: {exc}"})
                await send({"type": "assistant_final",
                            "text": f"I couldn't reach my language core, {config.USER_NAME}. {exc}"})
                return

            if not tool_calls:
                final_text = final_text.strip() or "Done."
                memory.add_message(session, "assistant", final_text)
                await send({"type": "assistant_final", "text": final_text})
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

            for tc in tool_calls:
                name, args = tc["name"], tc["args"]
                risky, reason = tools.is_risky(name, args)
                approved = True
                if risky and config.CONFIRM_RISKY:
                    await send({"type": "state", "state": "WARNING"})
                    approved = await confirm(name, args, reason)
                if not approved:
                    result = "denied by user"
                    await send({"type": "log", "level": "warn", "msg": f"Denied: {name}"})
                else:
                    await send({"type": "tool_call", "name": name, "args": args})
                    await send({"type": "state", "state": "PROCESSING"})
                    result = await tools.execute(name, args)
                    await send({"type": "log", "level": "info", "msg": f"{name} → {result.splitlines()[0][:160]}"})
                await send({"type": "tool_result", "name": name, "result": result[:1500]})
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": result,
                })

        # Ran out of steps
        memory.add_message(session, "assistant", "Task chain limit reached.")
        await send({"type": "assistant_final",
                    "text": "I hit my action limit on that one. Narrow it down and I'll finish it."})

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

    # -- no-API-key mode ---------------------------------------------------
    async def _offline_reply(self, text: str, session: str, send: SendFn, confirm: ConfirmFn) -> None:
        lowered = text.lower().strip()
        reply: str | None = None
        tool_name: str | None = None
        tool_args: dict[str, Any] = {}

        def m(pattern: str) -> re.Match | None:
            return re.search(pattern, lowered)

        if m(r"\b(time|what time)\b"):
            tool_name, tool_args = "get_time", {}
        elif m(r"\b(date|what day)\b"):
            tool_name, tool_args = "get_time", {}
        elif m(r"\b(status|system|diagnostic|how are you|health|cpu|ram|memory|battery)\b"):
            tool_name, tool_args = "system_status", {}
        elif m(r"(https?://|www\.)"):
            url = m(r"(https?://\S+|www\.\S+)").group(1)  # type: ignore[union-attr]
            tool_name, tool_args = "open_url", {"url": url}
        elif m(r"\b(?:open|launch|start)\s+(?:the\s+)?(.+)"):
            app = re.sub(r"^(?:please\s+)?(?:open|launch|start)\s+(?:the\s+)?", "", lowered).strip(" .!")
            tool_name, tool_args = "open_app", {"name": app}
        elif m(r"\b(?:volume|sound)\b.*\b(\d{1,3})\s*%"):
            level = int(m(r"(\d{1,3})\s*%").group(1))  # type: ignore[union-attr]
            tool_name, tool_args = "volume", {"action": "set", "value": level}
        elif m(r"\b(?:mute|silence)\b"):
            tool_name, tool_args = "volume", {"action": "toggle"}
        elif m(r"\b(?:pause|play|resume)\b.*\b(?:music|song|track|media)\b"):
            tool_name, tool_args = "media", {"action": "play-pause"}
        elif m(r"\b(?:screenshot|capture)\b"):
            tool_name, tool_args = "screenshot", {}
        elif m(r"\b(?:lock|lock the screen)\b"):
            tool_name, tool_args = "lock_screen", {}
        elif m(r"\bweather\b"):
            tool_name, tool_args = "weather", {}
        elif m(r"\b(?:run|execute)\s+(?:the\s+)?(?:command\s+)?(.+)"):
            cmd = re.sub(r"^.*?\b(?:run|execute)\s+(?:the\s+)?(?:command\s+)?", "", text, flags=re.I).strip()
            tool_name, tool_args = "run_shell", {"command": cmd}
        elif m(r"\b(?:set\s+)?(?:a\s+)?timer\b"):
            mins = re.search(r"(\d+)\s*(?:min|minute)", lowered)
            secs = re.search(r"(\d+)\s*(?:sec|second)", lowered)
            hrs = re.search(r"(\d+)\s*(?:hour|hr)", lowered)
            total = (int(hrs.group(1)) * 3600 if hrs else 0) + (int(mins.group(1)) * 60 if mins else 0) + (int(secs.group(1)) if secs else 0)
            tool_name, tool_args = "set_timer", {"seconds": total or 60, "label": "Timer complete"}
        elif m(r"\b(?:search|look up|google)\b\s+(?:for\s+)?(.+)"):
            q = re.sub(r"^.*?\b(?:search|look up|google)\b\s+(?:for\s+)?", "", lowered).strip(" .?!")
            tool_name, tool_args = "web_search", {"query": q}
        elif m(r"\b(?:remember|note)\b\s+(?:that\s+)?(.+)"):
            body = re.sub(r"^.*?\b(?:remember|note)\b\s+(?:that\s+)?", "", text, flags=re.I).strip()
            reply = (f"Noted, {config.USER_NAME}: {body}. " if body else "") + \
                    "My language core isn't connected yet, so I can only store that in this session's context."
        elif m(r"\b(?:hello|hi|hey|jarvis)\b") and len(lowered) < 30:
            reply = (f"Online and listening, {config.USER_NAME}. "
                     "My language core isn't configured yet — add a free API key and I'll be fully conversational.")
        elif m(r"\b(?:help|what can you do)\b"):
            reply = ("I can already control this machine: open apps, windows, volume, brightness, media, "
                     "screenshots, files, shell commands, web search, weather, timers and memory. "
                     "Natural conversation needs an LLM key in .env.")

        if tool_name:
            risky, reason = tools.is_risky(tool_name, tool_args)
            approved = True
            if risky and config.CONFIRM_RISKY:
                await send({"type": "state", "state": "WARNING"})
                approved = await confirm(tool_name, tool_args, reason)
            if approved:
                await send({"type": "tool_call", "name": tool_name, "args": tool_args})
                await send({"type": "state", "state": "PROCESSING"})
                result = await tools.execute(tool_name, tool_args)
                await send({"type": "tool_result", "name": tool_name, "result": result[:1500]})
                await send({"type": "log", "level": "info", "msg": f"{tool_name} → {result.splitlines()[0][:160]}"})
                lines = [ln for ln in result.strip().splitlines() if ln.strip()]
                if tool_name == "web_search":
                    titles = [ln[2:].strip() for ln in lines if ln.startswith("- ")]
                    if titles:
                        reply = "Top results: " + ", ".join(titles[:3]) + ". Details in the log."
                    else:
                        reply = "I searched but found nothing solid. Try rephrasing."
                else:
                    reply = " · ".join(lines[:3])[:280] if lines else "Done."
                    if len(result) > 220:
                        reply += " — details in the log."
            else:
                await send({"type": "log", "level": "warn", "msg": f"Denied: {tool_name}"})
                reply = "Authorization denied. I won't run that."

        if reply is None:
            reply = (f"My language core isn't connected yet, {config.USER_NAME}. "
                     "Put an API key in .env (LLM_API_KEY) and restart me, or ask for a system command "
                     "like 'open firefox', 'system status' or 'volume 40'.")

        memory.add_message(session, "assistant", reply)
        await send({"type": "assistant_final", "text": reply})
