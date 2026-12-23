"""The few Slack Web API methods the bot calls, over httpx, with every outgoing text redacted."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from orchestrator.reporting.audit import Redactor

API = "https://slack.com/api/"
MAX_TEXT = 3500
"""Longer messages are cut short: Slack folds anything past about 4,000 characters behind "see more"."""
RATE_LIMIT_RETRIES = 5


class SlackError(Exception):
    """Slack answered `ok: false`; the message is Slack's error code, such as `channel_not_found`."""

    def __init__(self, method: str, error: str) -> None:
        super().__init__(f"{method}: {error}")
        self.error = error


def clip(text: str, limit: int = MAX_TEXT) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _form_value(value: Any) -> str:
    """A form field as Slack reads it: text as it is, anything else (a flag, a number) as JSON."""
    return value if isinstance(value, str) else json.dumps(value)


class SlackWeb:
    """Calls the Web API as the bot. Text is redacted and clipped before it leaves the process."""

    def __init__(
        self,
        token: str,
        redactor: Redactor,
        *,
        base_url: str = API,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._token = token
        self.redactor = redactor
        self._sleep = sleep
        self._http = httpx.AsyncClient(base_url=base_url, timeout=30.0, transport=transport)
        self._names: dict[str, str] = {}

    async def aclose(self) -> None:
        await self._http.aclose()

    async def call(self, method: str, *, token: str | None = None, **params: Any) -> dict[str, Any]:
        """POST a method with form arguments; waits out rate limits and raises SlackError on `ok: false`.

        Form encoding is the one every method accepts: the methods that read (conversations.info,
        users.info, chat.getPermalink) answer `invalid_arguments` to a JSON body.
        """
        headers = {"Authorization": f"Bearer {token or self._token}"}
        form = {name: _form_value(value) for name, value in params.items()}
        for attempt in range(RATE_LIMIT_RETRIES + 1):
            response = await self._http.post(method, data=form, headers=headers)
            if response.status_code == 429 and attempt < RATE_LIMIT_RETRIES:
                await self._sleep(float(response.headers.get("Retry-After", "1")))
                continue
            response.raise_for_status()
            data: dict[str, Any] = response.json()
            if not data.get("ok"):
                raise SlackError(method, str(data.get("error", "unknown_error")))
            return data
        raise SlackError(method, "ratelimited")

    def _text(self, text: str) -> str:
        return clip(self.redactor.redact(text))

    async def post(self, channel: str, text: str, *, thread_ts: str | None = None) -> str:
        """Post a message, in a thread when `thread_ts` is given; returns the new message's ts."""
        params: dict[str, Any] = {"channel": channel, "text": self._text(text), "unfurl_links": False}
        if thread_ts:
            params["thread_ts"] = thread_ts
        data = await self.call("chat.postMessage", **params)
        return str(data["ts"])

    async def update(self, channel: str, ts: str, text: str) -> None:
        params = {"channel": channel, "ts": ts, "text": self._text(text)}
        await self.call("chat.update", **params)

    async def react(self, channel: str, ts: str, name: str) -> None:
        try:
            await self.call("reactions.add", channel=channel, timestamp=ts, name=name)
        except SlackError as e:
            if e.error != "already_reacted":
                raise

    async def permalink(self, channel: str, ts: str) -> str:
        data = await self.call("chat.getPermalink", channel=channel, message_ts=ts)
        return str(data["permalink"])

    async def user_name(self, user: str) -> str:
        """The person's display name, or their real name; the user id when Slack will not say."""
        if user not in self._names:
            try:
                data = await self.call("users.info", user=user)
                profile = data.get("user", {}).get("profile", {})
                self._names[user] = str(
                    profile.get("display_name")
                    or profile.get("real_name")
                    or data["user"].get("name")
                    or user
                )
            except (SlackError, httpx.HTTPError):
                return user
        return self._names[user]

    async def auth_test(self) -> dict[str, Any]:
        return await self.call("auth.test")

    async def is_member(self, channel: str) -> bool:
        data = await self.call("conversations.info", channel=channel)
        return bool(data.get("channel", {}).get("is_member"))

    async def socket_url(self, app_token: str) -> str:
        """A fresh Socket Mode websocket URL; each is good for one connection."""
        data = await self.call("apps.connections.open", token=app_token)
        return str(data["url"])
