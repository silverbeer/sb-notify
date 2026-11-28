"""Shared fixtures. No test touches the network: sinks get an httpx.MockTransport."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest

from sb_notify import router
from sb_notify.state import STATE_ENV, StateStore

# Assembled so secret scanners don't read a test fixture as a real credential.
SLACK_URL = "https://hooks.slack.com/" + "/".join(["services", "TEAM1", "BOT2", "slacksecret3"])
DISCORD_URL = "https://discord.com/api/webhooks/" + "/".join(["123", "discord-secret_4"])
TELEGRAM_CHAT = "-1001234567890"
TELEGRAM_TOKEN = "123:" + "tg-secret-token"
RESEND_KEY = "re_" + "resend-secret-key"
EMAIL_FROM = "alerts@example.net"
EMAIL_TO = "ops@example.com, oncall@example.org"

# A valid destination per registered sink, and the strings that must never
# leak from it. A new sink fails the contract suite until it has an entry.
DESTINATIONS = {
    "slack": SLACK_URL,
    "discord": DISCORD_URL,
    "telegram": TELEGRAM_CHAT,
    "email": EMAIL_TO,
}
SECRETS = {
    "slack": ("slacksecret3", SLACK_URL),
    "discord": ("discord-secret_4", DISCORD_URL),
    "telegram": ("tg-secret-token", TELEGRAM_CHAT),
    "email": ("resend-secret-key", "ops@example.com", "oncall@example.org"),
}
# A body each sink's provider sends back for a successful post.
OK_BODIES: dict[str, httpx.Response] = {
    "slack": httpx.Response(200, text="ok"),
    "discord": httpx.Response(204),
    "telegram": httpx.Response(200, json={"ok": True, "result": {"message_id": 77}}),
    "email": httpx.Response(200, json={"id": "4ef9a417-02e9-4d39-ad75-9611e0fcc33c"}),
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


@pytest.fixture(autouse=True)
def _state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Every test gets its own state file, never ~/.local/state/sb-notify."""
    path = tmp_path / "state" / "state.db"
    monkeypatch.setenv(STATE_ENV, str(path))
    router.clear_state_cache()
    opened: list[StateStore] = []
    real_open = StateStore._open

    def tracked(self: StateStore, target: str) -> None:
        opened.append(self)
        real_open(self, target)

    # Close every store a test opened, so none leaks a connection.
    monkeypatch.setattr(StateStore, "_open", tracked)
    yield path
    router.clear_state_cache()
    for store in opened:
        if hasattr(store, "_conn"):
            store.close()


@pytest.fixture
def telegram_token(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TELEGRAM_TOKEN)
    return TELEGRAM_TOKEN


@pytest.fixture
def resend_env(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("RESEND_API_KEY", RESEND_KEY)
    monkeypatch.setenv("SB_NOTIFY_EMAIL_FROM", EMAIL_FROM)
    return RESEND_KEY


def answer(response: httpx.Response) -> Recorder:
    return Recorder(lambda _request: response)
