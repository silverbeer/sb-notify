from __future__ import annotations

import pytest

import sb_notify
from sb_notify import registry
from sb_notify.sinks.base import UnsupportedPlatformError
from sb_notify.sinks.discord import DiscordSink
from sb_notify.sinks.email import EmailSink
from sb_notify.sinks.slack import SlackSink
from sb_notify.sinks.telegram import TelegramSink


def test_registers_the_v1_sinks_in_order() -> None:
    assert registry.sink_ids() == ["slack", "discord", "telegram", "email"]
    assert [type(s) for s in registry.all_sinks()] == [
        SlackSink,
        DiscordSink,
        TelegramSink,
        EmailSink,
    ]


def test_get_sink() -> None:
    assert isinstance(registry.get_sink("slack"), SlackSink)
    assert sb_notify.get_sink is registry.get_sink


def test_unknown_platform_raises() -> None:
    with pytest.raises(UnsupportedPlatformError, match="Unsupported platform: sms"):
        registry.get_sink("sms")


def test_unknown_platform_is_a_value_error() -> None:
    with pytest.raises(ValueError):
        registry.get_sink("sms")


def test_duplicate_id_is_refused() -> None:
    with pytest.raises(ValueError, match="already registered"):
        registry.register(TelegramSink())


def test_all_sinks_is_a_copy() -> None:
    registry.all_sinks().clear()
    assert len(registry.all_sinks()) == 4


def test_public_api() -> None:
    assert set(sb_notify.__all__) == {
        "Action",
        "ActionStyle",
        "Config",
        "ConfigError",
        "DeliveryError",
        "DeliveryResult",
        "Dispatcher",
        "Event",
        "FlushResult",
        "InvalidDestinationError",
        "Level",
        "MessageFormat",
        "NotificationConfigError",
        "NotifyError",
        "NotifyResult",
        "NotifyStatus",
        "Press",
        "SinkFlush",
        "SinkOutcome",
        "StateError",
        "StateStore",
        "SuppressReason",
        "UnsupportedPlatformError",
        "__version__",
        "flush",
        "get_sink",
        "load_config",
        "notify",
        "parse_callback_data",
        "receive_telegram",
    }
    for name in sb_notify.__all__:
        assert hasattr(sb_notify, name)
