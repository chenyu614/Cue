"""Telegram bot intake: send a title to your own bot, Cue forwards it to the search group.

Why this shape
--------------
A bot cannot post into a group it does not administer, so it can never type ``/s`` in a
third-party resource group. Instead:

1. You message **your bot** with a title (e.g. "流浪地球").
2. Cue (this module) uses **your account session** to send ``/s 流浪地球`` into the
   resource group, because a normal account already has posting rights there.
3. The group's search bot answers in the group; Cue reads that reply and returns the
   Quark share links.

Only the configured owner chat is answered, so a leaked bot token cannot leak your drive.
"""

from __future__ import annotations

import asyncio
import re

from .telegram_search import TelegramSearch, TelegramSearchError, resolve_proxy

DEFAULT_POLL_INTERVAL = 2.0
MAX_QUERY_LEN = 120


def sanitize_title(raw: str) -> str:
    """Clean a title typed into the bot: strip the /s prefix and stray whitespace."""
    text = (raw or "").strip()
    # Longest alternatives first so "/search" is not consumed by the "/s" branch.
    text = re.sub(r"^/(?:search|搜|s)\s*", "", text, flags=re.I)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:MAX_QUERY_LEN]


def parse_owner_ids(raw) -> set[str]:
    """Normalise allowed owner chat ids ('123, 456' / [123] / '@me')."""
    if isinstance(raw, (list, tuple, set)):
        items = raw
    else:
        items = re.split(r"[,;\s]+", str(raw or ""))
    return {str(i).strip() for i in items if str(i).strip()}


def is_allowed_sender(sender_id, allowed: set[str]) -> bool:
    """An empty allow-list means 'not configured yet' and rejects everything."""
    if not allowed:
        return False
    return str(sender_id) in allowed


def reply_summary(hits: list[dict]) -> str:
    """Human-readable answer posted back to the owner."""
    if not hits:
        return "没有在资源群里找到夸克链接，换个片名试试。"
    lines = [f"找到 {len(hits)} 条夸克资源："]
    for i, h in enumerate(hits[:10], 1):
        lines.append(f"{i}. {h['title']}\n{h['share_url']}")
    return "\n".join(lines)


class BotIntake:
    """Long-polls your own bot for titles and forwards them to the search group."""

    def __init__(self, config: dict, on_title=None):
        self.config = dict(config or {})
        self.search = TelegramSearch(self.config)
        self.group = str(self.config.get("chat") or "").strip()
        if not self.group:
            raise TelegramSearchError("请先配置要转发到的资源群")
        self.bot_token = str(self.config.get("bot_token") or "").strip()
        if not self.bot_token:
            raise TelegramSearchError("请先填写你自己的 bot token")
        self.owners = parse_owner_ids(self.config.get("owner_ids"))
        self.poll_interval = float(self.config.get("poll_interval") or DEFAULT_POLL_INTERVAL)
        self.on_title = on_title
        self._offset = 0

    async def _get_updates(self, http):
        """Fetch new bot updates over the Bot API."""
        r = await http.get(
            f"https://api.telegram.org/bot{self.bot_token}/getUpdates",
            params={"offset": self._offset, "timeout": 0, "allowed_updates": '["message"]'},
            timeout=20,
        )
        r.raise_for_status()
        return (r.json() or {}).get("result") or []

    async def _send(self, http, chat_id, text: str):
        await http.post(
            f"https://api.telegram.org/bot{self.bot_token}/sendMessage",
            json={"chat_id": chat_id, "text": text[:3800], "disable_web_page_preview": True},
            timeout=20,
        )

    async def _poll_once(self, http) -> int:
        """Handle one batch of updates; returns how many titles were processed."""
        handled = 0
        updates = await self._get_updates(http)
        for upd in updates:
            self._offset = max(self._offset, int(upd.get("update_id", 0)) + 1)
            msg = upd.get("message") or {}
            text = msg.get("text") or ""
            sender = (msg.get("from") or {}).get("id")
            chat_id = (msg.get("chat") or {}).get("id")
            if not text or sender is None:
                continue
            if not is_allowed_sender(sender, self.owners):
                await self._send(http, chat_id, "未授权的发送者，已忽略。")
                continue
            title = sanitize_title(text)
            if not title:
                await self._send(http, chat_id, "请直接发送片名，例如：流浪地球2")
                continue
            if self.on_title is not None:
                try:
                    self.on_title(title)
                except Exception:
                    pass
            try:
                hits = await asyncio.to_thread(self.search.search, title)
            except TelegramSearchError as exc:
                await self._send(http, chat_id, f"搜索失败：{exc}")
                continue
            await self._send(http, chat_id, reply_summary(hits))
            handled += 1
        return handled

    async def run_once(self) -> int:
        """Process one polling round (used by tests and by the background loop)."""
        import httpx

        proxy = resolve_proxy(self.config) or None
        async with httpx.AsyncClient(
            proxy=proxy, timeout=httpx.Timeout(25.0, connect=10.0), trust_env=False
        ) as http:
            return await self._poll_once(http)

    def loop_forever(self, stop_event) -> None:
        """Blocking loop for a background thread; exits when stop_event is set."""
        while not stop_event.is_set():
            try:
                asyncio.run(self.run_once())
            except Exception:
                # Network hiccups must not kill the listener.
                pass
            stop_event.wait(self.poll_interval)
