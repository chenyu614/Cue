"""Telegram-backed Quark share search.

Many Chinese Telegram groups expose a search bot: you send ``/s <title>`` and the bot
replies with Quark share links. This module drives that flow with a real user session
(MTProto via Telethon), because the Bot API cannot read messages a third-party bot posts
into a group.

Design notes
------------
* Telethon is imported lazily so Cue still starts when the optional dependency is absent.
* Every I/O method returns plain data; parsing lives in pure helpers that are unit-tested.
* Credentials (api_hash, session string) are never logged and are stored encrypted by Store.
"""

from __future__ import annotations

import asyncio
import re
import time

from .connectors import _classify_resolved_ip, _discover_system_http_proxy

# pan.quark.cn/s/<id>  (optionally with a ?pwd= passcode)
QUARK_LINK_RE = re.compile(r"https?://pan\.quark\.cn/s/([A-Za-z0-9]+)(\?[^\s<>\"'）)]*)?")

DEFAULT_SEARCH_COMMAND = "/s {q}"
DEFAULT_TIMEOUT = 35.0


def extract_share_links(text: str) -> list[str]:
    """Return de-duplicated Quark share URLs found in a bot reply."""
    out, seen = [], set()
    for m in QUARK_LINK_RE.finditer(text or ""):
        url = m.group(0).rstrip(".,;:，。；：")
        key = m.group(1)
        if key in seen:
            continue
        seen.add(key)
        out.append(url)
    return out


def _split_blocks(text: str) -> list[str]:
    """Group a bot reply into entries, each anchored on its share link.

    A title line without a link belongs to the link that follows it, so we scan line by
    line and cut a new entry whenever a link arrives after accumulated text.
    """
    text = (text or "").strip()
    if not text:
        return []
    blocks: list[str] = []
    pending: list[str] = []
    has_link = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            if has_link and pending:
                blocks.append("\n".join(pending))
                pending, has_link = [], False
            continue
        line_has_link = bool(QUARK_LINK_RE.search(line))
        if has_link:
            # Any line after a completed link starts the next entry.
            blocks.append("\n".join(pending))
            pending, has_link = [line], line_has_link
        else:
            pending.append(line)
            has_link = has_link or line_has_link
    if pending:
        blocks.append("\n".join(pending))
    return blocks


def parse_search_reply(text: str, query: str = "") -> list[dict]:
    """Turn a bot reply into Cue resource entries.

    Each entry carries the first Quark link of its block plus a best-effort title.
    """
    entries, seen = [], set()
    for block in _split_blocks(text):
        links = extract_share_links(block)
        if not links:
            continue
        link = links[0]
        share_id = QUARK_LINK_RE.match(link).group(1) if QUARK_LINK_RE.match(link) else link
        if share_id in seen:
            continue
        seen.add(share_id)
        # Title: first line carrying real text once the URL and list numbering are removed.
        title = ""
        for line in block.splitlines():
            candidate = QUARK_LINK_RE.sub("", line)
            candidate = re.sub(r"^\d+[.)]\s+", "", candidate)
            candidate = candidate.strip(" -–—|:：\t")
            # Drop lines that are only emoji / bullet decoration.
            if len(re.sub(r"[^\w\u4e00-\u9fff]", "", candidate)) < 2:
                continue
            title = candidate
            break
        if not title:
            title = query or "Telegram 资源"
        entries.append(
            {
                "title": title[:200],
                "name": title[:500],
                "year": None,
                "resolution": 0,
                "size": 0,
                "share_url": link,
                "format": "quark_share",
            }
        )
    return entries


def _proxy_tuple(proxy_url: str):
    """Convert an http://host:port proxy URL into Telethon's proxy tuple."""
    if not proxy_url:
        return None
    m = re.match(r"^(?:https?|socks5)://(?:[^@]*@)?([^:/]+):(\d+)/?$", proxy_url)
    if not m:
        return None
    return ("http", m.group(1), int(m.group(2)), True, None, None)


def resolve_proxy(config: dict) -> str:
    """Pick an explicit proxy from config, else fall back to the system/env proxy.

    Telegram is unreachable from mainland China in the plain case (connection timeout),
    which the Fake-IP heuristic cannot see, so env vars are consulted unconditionally.
    """
    explicit = str(config.get("proxy") or "").strip()
    if explicit:
        return explicit
    env_proxy = _discover_system_http_proxy(allow_port_probe=False)
    if env_proxy:
        return env_proxy
    if _classify_resolved_ip("api.telegram.org") == "fake_ip":
        return _discover_system_http_proxy(allow_port_probe=True)
    return ""


class TelegramSearchError(ValueError):
    """Raised when the Telegram session is missing, unauthorised, or times out."""


class TelegramSearch:
    """Drives ``/s <title>`` against a search bot in a Telegram group."""

    def __init__(self, config: dict):
        self.config = dict(config or {})
        self.api_id = self._int(self.config.get("api_id"))
        self.api_hash = str(self.config.get("api_hash") or "").strip()
        self.session = str(self.config.get("session") or "").strip()
        if not (self.api_id and self.api_hash and self.session):
            raise TelegramSearchError("Telegram 未登录，请先在设置里完成手机号登录")

    @staticmethod
    def _int(value) -> int:
        try:
            return int(str(value).strip())
        except (TypeError, ValueError):
            return 0

    def _client(self):
        try:
            from telethon import TelegramClient
            from telethon.sessions import StringSession
        except ImportError:
            raise TelegramSearchError(
                "服务器缺少 telethon 依赖，请执行 pip install telethon python-socks"
            ) from None
        return TelegramClient(
            StringSession(self.session),
            self.api_id,
            self.api_hash,
            proxy=_proxy_tuple(resolve_proxy(self.config)),
            connection_retries=2,
            timeout=20,
            request_retries=2,
        )

    async def _search_async(self, query: str) -> list[dict]:
        command_tpl = str(self.config.get("command") or DEFAULT_SEARCH_COMMAND)
        command = command_tpl.replace("{q}", query)
        peer = self.config.get("chat") or self.config.get("bot")
        if not peer:
            raise TelegramSearchError("请先配置搜索群组或搜索 bot 的 @用户名 / 链接")
        timeout = float(self.config.get("timeout") or DEFAULT_TIMEOUT)

        client = self._client()
        try:
            await client.connect()
            if not await client.is_user_authorized():
                raise TelegramSearchError("Telegram 登录已失效，请重新登录")
            target = await client.get_input_entity(peer)
            sent_at = time.time()
            message = await client.send_message(target, command)
            # Collect replies after our command until the bot goes quiet.
            deadline = sent_at + timeout
            collected: list[str] = []
            last_activity = time.time()
            while time.time() < deadline:
                await asyncio.sleep(1.0)
                newer = await client.get_messages(target, min_id=message.id - 1, limit=50)
                fresh = [m for m in newer if (m.date.timestamp() if m.date else 0) >= sent_at - 5]
                for m in fresh:
                    text = m.message or getattr(m, "text", "") or ""
                    if text and text not in collected:
                        collected.append(text)
                        last_activity = time.time()
                if collected and time.time() - last_activity >= 3.0:
                    break
            return parse_search_reply("\n\n".join(collected), query)
        finally:
            await client.disconnect()

    def search(self, query: str) -> list[dict]:
        """Blocking wrapper used by the engine's synchronous source protocol."""
        try:
            return asyncio.run(self._search_async(query))
        except TelegramSearchError:
            raise
        except Exception as exc:
            msg = str(exc) or type(exc).__name__
            if "auth" in msg.lower() or "unauthorized" in msg.lower():
                raise TelegramSearchError("Telegram 登录已失效，请重新登录") from None
            raise TelegramSearchError(f"Telegram 搜索失败：{msg[:160]}") from None


async def send_login_code(api_id: int, api_hash: str, phone: str, proxy: str = ""):
    """Request a login code. Returns (client, phone_code_hash) held across the next step."""
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    client = TelegramClient(
        StringSession(), api_id, api_hash, proxy=_proxy_tuple(proxy), connection_retries=2, timeout=20
    )
    await client.connect()
    sent = await client.send_code_request(phone)
    return client, sent.phone_code_hash


async def complete_login(client, phone: str, code: str, phone_code_hash: str) -> str:
    """Sign in with the SMS/app code and return an exportable StringSession."""
    await client.sign_in(phone=phone, code=code, phone_code_hash=phone_code_hash)
    return client.session.save()


async def complete_login_password(client, password: str) -> str:
    """Finish sign-in for accounts protected by two-step verification."""
    await client.sign_in(password=password)
    return client.session.save()
