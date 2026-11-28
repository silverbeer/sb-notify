"""Shared fixtures. No test touches the network: sinks get an httpx.MockTransport."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

import httpx
import pytest

# Assembled so secret scanners don't read a test fixture as a real credential.
SLACK_URL = "https://hooks.slack.com/" + "/".join(["services", "TEAM1", "BOT2", "slacksecret3"])
DISCORD_URL = "https://discord.com/api/webhooks/" + "/".join(["123", "discord-secret_4"])
TELEGRAM_CHAT = "-1001234567890"
TELEGRAM_TOKEN = "123:" + "tg-secret-token"

# A valid destination per registered sink, and the strings that must never
# leak from it. A new sink fails the contract suite until it has an entry.
DESTINATIONS = {"slack": SLACK_URL, "discord": DISCORD_URL, "telegram": TELEGRAM_CHAT}
SECRETS = {
    "slack": ("slacksecret3", SLACK_URL),
    "discord": ("discord-secret_4", DISCORD_URL),
    "telegram": ("tg-secret-token", TELEGRAM_CHAT),
}
# A body each sink's provider sends back for a successful post.
OK_BODIES: dict[str, httpx.Response] = {
    "slack": httpx.Response(200, text="ok"),
    "discord": httpx.Response(204),
    "telegram": httpx.Response(200, json={"ok": True, "result": {"message_id": 77}}),
}


@dataclass
class Recorder:
    """A MockTransport that records requests and answers with `respond`."""

    respond: Callable[[httpx.Request], httpx.Response]
    requests: list[httpx.Request] = field(default_factory=list)

    @property
    def transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return self.respond(request)

        return httpx.MockTransport(handler)

    @property
    def last(self) -> httpx.Request:
        return self.requests[-1]


@pytest.fixture
def telegram_token(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TELEGRAM_TOKEN)
    return TELEGRAM_TOKEN


def answer(response: httpx.Response) -> Recorder:
    return Recorder(lambda _request: response)
