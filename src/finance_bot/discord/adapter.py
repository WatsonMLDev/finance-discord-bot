"""Discord adapter protocol, FakeDiscordAdapter for tests, and live discord.py adapter."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import json
import os
from typing import Any, Protocol, runtime_checkable
import urllib.error
import urllib.request


@dataclass(frozen=True)
class DiscordChannelConfig:
    """Four-channel Discord server topology (ADR 0004)."""

    inquiries_channel_id: str
    vault_conflicts_channel_id: str
    digests_channel_id: str
    chat_channel_id: str

    @classmethod
    def from_env(cls) -> DiscordChannelConfig:
        inquiries = os.environ.get("DISCORD_INQUIRIES_CHANNEL_ID", "").strip()
        conflicts = os.environ.get("DISCORD_VAULT_CONFLICTS_CHANNEL_ID", "").strip()
        digests = os.environ.get("DISCORD_DIGESTS_CHANNEL_ID", "").strip()
        chat = os.environ.get("DISCORD_CHAT_CHANNEL_ID", "").strip()
        missing = [
            name
            for name, val in (
                ("DISCORD_INQUIRIES_CHANNEL_ID", inquiries),
                ("DISCORD_VAULT_CONFLICTS_CHANNEL_ID", conflicts),
                ("DISCORD_DIGESTS_CHANNEL_ID", digests),
                ("DISCORD_CHAT_CHANNEL_ID", chat),
            )
            if not val
        ]
        if missing:
            raise ValueError(f"Missing Discord channel env vars: {', '.join(missing)}")
        return cls(
            inquiries_channel_id=inquiries,
            vault_conflicts_channel_id=conflicts,
            digests_channel_id=digests,
            chat_channel_id=chat,
        )


@dataclass(frozen=True)
class PostedMessage:
    channel_id: str
    message_id: str
    content: str


@dataclass(frozen=True)
class CreatedThread:
    channel_id: str
    thread_id: str
    message_id: str
    title: str
    initial_content: str


@dataclass(frozen=True)
class ThreadReply:
    thread_id: str
    message_id: str
    content: str


@runtime_checkable
class DiscordAdapter(Protocol):
    """Thin adapter over Discord channel messaging and threads."""

    def post_message(self, channel_id: str, content: str) -> PostedMessage: ...

    def create_thread(
        self,
        channel_id: str,
        title: str,
        content: str,
    ) -> CreatedThread: ...

    def post_thread_reply(self, thread_id: str, content: str) -> ThreadReply: ...


class FakeDiscordAdapter:
    """In-memory DiscordAdapter capturing messages, threads, and replies for tests."""

    def __init__(self) -> None:
        self.messages: list[PostedMessage] = []
        self.threads: list[CreatedThread] = []
        self.thread_replies: list[ThreadReply] = []
        self._seq = 0

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}_{self._seq}"

    def post_message(self, channel_id: str, content: str) -> PostedMessage:
        msg = PostedMessage(
            channel_id=channel_id,
            message_id=self._next_id("msg"),
            content=content,
        )
        self.messages.append(msg)
        return msg

    def create_thread(
        self,
        channel_id: str,
        title: str,
        content: str,
    ) -> CreatedThread:
        thread = CreatedThread(
            channel_id=channel_id,
            thread_id=self._next_id("thread"),
            message_id=self._next_id("tmsg"),
            title=title,
            initial_content=content,
        )
        self.threads.append(thread)
        return thread

    def post_thread_reply(self, thread_id: str, content: str) -> ThreadReply:
        reply = ThreadReply(
            thread_id=thread_id,
            message_id=self._next_id("rmsg"),
            content=content,
        )
        self.thread_replies.append(reply)
        return reply

    def messages_in(self, channel_id: str) -> list[PostedMessage]:
        return [m for m in self.messages if m.channel_id == channel_id]

    def threads_in(self, channel_id: str) -> list[CreatedThread]:
        return [t for t in self.threads if t.channel_id == channel_id]

    def replies_in(self, thread_id: str) -> list[ThreadReply]:
        return [r for r in self.thread_replies if r.thread_id == thread_id]


def _split_discord_chunks(text: str, limit: int = 1950) -> list[str]:
    """Split a long Discord message into <= limit-char chunks on line boundaries."""
    if not text:
        return [""]
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    current: list[str] = []
    current_len = 0

    for line in text.splitlines(keepends=True):
        if len(line) > limit:
            if current:
                chunks.append("".join(current).rstrip())
                current = []
                current_len = 0
            start = 0
            while start < len(line):
                chunks.append(line[start : start + limit].rstrip())
                start += limit
            continue

        if current and current_len + len(line) > limit:
            chunks.append("".join(current).rstrip())
            current = [line]
            current_len = len(line)
        else:
            current.append(line)
            current_len += len(line)

    if current:
        chunks.append("".join(current).rstrip())
    return [c for c in chunks if c] or [""]


class DiscordRestAdapter:
    """Stdlib Discord REST API v10 adapter for one-shot CLI posting (sync/digest)."""

    def __init__(
        self,
        *,
        token: str,
        base_url: str = "https://discord.com/api/v10",
        timeout_seconds: float = 30.0,
    ) -> None:
        self._token = token
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout_seconds

    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            f"{self._base_url}{path}",
            data=data,
            headers={
                "Authorization": f"Bot {self._token}",
                "Content-Type": "application/json",
                "User-Agent": "finance-discord-bot/0.1",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(
                f"Discord REST {path} failed with HTTP {exc.code}: {err_body}"
            ) from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Discord REST {path} network error: {exc.reason}") from exc

    def post_message(self, channel_id: str, content: str) -> PostedMessage:
        chunks = _split_discord_chunks(content)
        first_id = ""
        for chunk in chunks:
            sent = self._post(
                f"/channels/{channel_id}/messages",
                {"content": chunk},
            )
            if not first_id:
                first_id = str(sent["id"])
        return PostedMessage(
            channel_id=str(channel_id),
            message_id=first_id,
            content=content,
        )

    def create_thread(
        self,
        channel_id: str,
        title: str,
        content: str,
    ) -> CreatedThread:
        chunks = _split_discord_chunks(content)
        starter = self._post(
            f"/channels/{channel_id}/messages",
            {"content": chunks[0]},
        )
        message_id = str(starter["id"])
        thread = self._post(
            f"/channels/{channel_id}/messages/{message_id}/threads",
            {"name": title[:100], "auto_archive_duration": 10080},
        )
        thread_id = str(thread["id"])
        for chunk in chunks[1:]:
            self._post(f"/channels/{thread_id}/messages", {"content": chunk})
        return CreatedThread(
            channel_id=str(channel_id),
            thread_id=thread_id,
            message_id=message_id,
            title=title[:100],
            initial_content=content,
        )

    def post_thread_reply(self, thread_id: str, content: str) -> ThreadReply:
        chunks = _split_discord_chunks(content)
        first_id = ""
        for chunk in chunks:
            sent = self._post(
                f"/channels/{thread_id}/messages",
                {"content": chunk},
            )
            if not first_id:
                first_id = str(sent["id"])
        return ThreadReply(
            thread_id=str(thread_id),
            message_id=first_id,
            content=content,
        )


class DiscordPyAdapter:
    """Live discord.py adapter bridging sync orchestrator calls onto a running event loop."""

    def __init__(self, client: Any, loop: asyncio.AbstractEventLoop) -> None:
        self._client = client
        self._loop = loop

    def _run_coro(self, coro: Any) -> Any:
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return fut.result(timeout=30.0)

    def post_message(self, channel_id: str, content: str) -> PostedMessage:
        async def _send() -> PostedMessage:
            ch = self._client.get_channel(int(channel_id)) or await self._client.fetch_channel(
                int(channel_id)
            )
            first_id = ""
            for chunk in _split_discord_chunks(content):
                sent = await ch.send(chunk)
                if not first_id:
                    first_id = str(sent.id)
            return PostedMessage(
                channel_id=str(channel_id),
                message_id=first_id,
                content=content,
            )

        return self._run_coro(_send())

    def create_thread(
        self,
        channel_id: str,
        title: str,
        content: str,
    ) -> CreatedThread:
        async def _create() -> CreatedThread:
            ch = self._client.get_channel(int(channel_id)) or await self._client.fetch_channel(
                int(channel_id)
            )
            chunks = _split_discord_chunks(content)
            starter = await ch.send(chunks[0])
            thread = await starter.create_thread(name=title[:100])
            for chunk in chunks[1:]:
                await thread.send(chunk)
            return CreatedThread(
                channel_id=str(channel_id),
                thread_id=str(thread.id),
                message_id=str(starter.id),
                title=title[:100],
                initial_content=content,
            )

        return self._run_coro(_create())

    def post_thread_reply(self, thread_id: str, content: str) -> ThreadReply:
        async def _reply() -> ThreadReply:
            th = self._client.get_channel(int(thread_id)) or await self._client.fetch_channel(
                int(thread_id)
            )
            first_id = ""
            for chunk in _split_discord_chunks(content):
                sent = await th.send(chunk)
                if not first_id:
                    first_id = str(sent.id)
            return ThreadReply(
                thread_id=str(thread_id),
                message_id=first_id,
                content=content,
            )

        return self._run_coro(_reply())


def run_discord_bot(
    *,
    token: str,
    bot_factory: Callable[[DiscordAdapter], Any],
) -> None:
    """Start the live discord.py client and route messages to FinanceDiscordBot."""
    import discord  # type: ignore[import-untyped]

    intents = discord.Intents.default()
    intents.message_content = True
    client = discord.Client(intents=intents)
    bot_holder: dict[str, Any] = {}

    @client.event
    async def on_ready() -> None:
        loop = asyncio.get_running_loop()
        adapter = DiscordPyAdapter(client, loop)
        bot_holder["bot"] = bot_factory(adapter)

    @client.event
    async def on_message(message: Any) -> None:
        if message.author == client.user or getattr(message.author, "bot", False):
            return
        bot = bot_holder.get("bot")
        if bot is None:
            return

        is_thread = isinstance(message.channel, discord.Thread)
        if is_thread:
            parent_id = str(message.channel.parent_id)
            thread_id = str(message.channel.id)
        else:
            parent_id = str(message.channel.id)
            thread_id = None

        from finance_bot.llm import ImageAttachment

        ext_mime = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".webp": "image/webp",
            ".gif": "image/gif",
        }
        images: list[ImageAttachment] = []
        for att in list(getattr(message, "attachments", ()) or ())[:4]:
            ctype = (getattr(att, "content_type", None) or "").split(";")[0].strip().lower()
            fname = str(getattr(att, "filename", "") or "")
            if not ctype.startswith("image/"):
                for ext, mime in ext_mime.items():
                    if fname.lower().endswith(ext):
                        ctype = mime
                        break
            if not ctype.startswith("image/"):
                continue
            size = int(getattr(att, "size", 0) or 0)
            if size > 10 * 1024 * 1024:
                continue
            raw = await att.read()
            images.append(ImageAttachment(mime_type=ctype, data=raw, filename=fname))

        async with message.channel.typing():
            await asyncio.to_thread(
                bot.dispatch_incoming_message,
                parent_id,
                message.content or "",
                thread_id=thread_id,
                images=tuple(images),
            )

    client.run(token)
