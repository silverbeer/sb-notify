"""The set of platforms sb-notify can deliver to.

This is the only list of platforms in the package. To add one, write a sink in
`sb_notify/sinks/` and register it below; `tests/test_sink_contract.py` holds
every registered sink to the contract automatically.
"""

from __future__ import annotations

from sb_notify.sinks.base import Sink, UnsupportedPlatformError
from sb_notify.sinks.discord import DiscordSink
from sb_notify.sinks.email import EmailSink
from sb_notify.sinks.slack import SlackSink
from sb_notify.sinks.telegram import TelegramSink

_sinks: dict[str, Sink] = {}


def register(sink: Sink) -> None:
    """Add a platform. A duplicate id is a programming error, so it raises."""
    if sink.id in _sinks:
        raise ValueError(f"Platform already registered: {sink.id}")
    _sinks[sink.id] = sink


def get_sink(platform: str) -> Sink:
    """Return the sink for `platform`, or raise UnsupportedPlatformError."""
    try:
        return _sinks[platform]
    except KeyError:
        raise UnsupportedPlatformError(f"Unsupported platform: {platform}") from None


def all_sinks() -> list[Sink]:
    """Every platform, in registration order."""
    return list(_sinks.values())


def sink_ids() -> list[str]:
    return list(_sinks)


register(SlackSink())
register(DiscordSink())
register(TelegramSink())
register(EmailSink())
