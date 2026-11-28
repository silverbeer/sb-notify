"""Per-platform behaviour: payloads, escaping and validation, ported from MT."""

from __future__ import annotations

import json
import re

import httpx
import pytest
from conftest import DISCORD_URL, SLACK_URL, TELEGRAM_CHAT, TELEGRAM_TOKEN, answer

from sb_notify import Event, Level
from sb_notify.formatting import LEVEL_MARKERS
from sb_notify.sinks import discord, slack, telegram
from sb_notify.sinks.base import (
    DeliveryError,
    DeliveryResult,
    InvalidDestinationError,
    NotificationConfigError,
)
from sb_notify.sinks.discord import NO_MENTIONS, DiscordSink
from sb_notify.sinks.slack import SlackSink
from sb_notify.sinks.telegram import TelegramSink


def _body(request: httpx.Request) -> dict[str, object]:
    data = json.loads(request.content)
    assert isinstance(data, dict)
    return data


class TestSlack:
    def test_accepts_a_webhook_url(self) -> None:
        SlackSink().validate_destination(SLACK_URL)

    @pytest.mark.parametrize(
        "value",
        [
            SLACK_URL.replace("https", "http", 1),
            SLACK_URL.replace("hooks.slack.com", "hooks.slack.com.evil.test"),
            SLACK_URL.replace("hooks.slack.com", "hooksXslack.com"),
            SLACK_URL + "/extra",
        ],
    )
    def test_rejects_lookalikes(self, value: str) -> None:
        with pytest.raises(InvalidDestinationError):
            SlackSink().validate_destination(value)

    def test_escapes_ampersand_first(self) -> None:
        assert slack.escape("A&B <!channel>") == "A&amp;B &lt;!channel&gt;"

    def test_send_posts_escaped_plain_text(self) -> None:
        recorder = answer(httpx.Response(200, text="ok"))
        result = SlackSink(transport=recorder.transport).send(SLACK_URL, "<!channel> *scored*")
        assert str(recorder.last.url) == SLACK_URL
        assert _body(recorder.last) == {"text": "&lt;!channel&gt; *scored*", "mrkdwn": False}
        assert result == DeliveryResult(message_ref=None)

    def test_send_event_posts_mrkdwn(self) -> None:
        recorder = answer(httpx.Response(200, text="ok"))
        SlackSink(transport=recorder.transport).send_event(SLACK_URL, Event(source="a", title="t"))
        assert _body(recorder.last)["mrkdwn"] is True

    def test_format_event(self) -> None:
        event = Event(
            source="jt",
            level=Level.WARN,
            title="Disk <!channel> & co",
            body="a > b",
            links=(("Run <1>", "https://ci.test/r?a=1&b=2|x"),),
        )
        assert SlackSink().format_event(event) == (
            "⚠️ *Disk &lt;!channel&gt; &amp; co*\n\n"
            "a &gt; b\n\n"
            "<https://ci.test/r?a=1&amp;b=2%7Cx|Run &lt;1&gt;>\n\n"
            "jt"
        )

    def test_footer_is_escaped(self) -> None:
        event = Event(source="a<b>&c", kind="jt.disk", title="t")
        assert SlackSink().format_event(event).endswith("\n\na&lt;b&gt;&amp;c · jt.disk")

    def test_does_not_claim_threads(self) -> None:
        assert SlackSink().capabilities == frozenset()


class TestDiscord:
    @pytest.mark.parametrize(
        "value",
        [
            "https://discord.com/api/webhooks/123/abc-DEF_1",
            "https://discordapp.com/api/webhooks/123/abc",
        ],
    )
    def test_accepts(self, value: str) -> None:
        DiscordSink().validate_destination(value)

    @pytest.mark.parametrize(
        "value",
        [
            "http://discord.com/api/webhooks/123/abc",
            "https://discord.com.evil.test/api/webhooks/123/abc",
        ],
    )
    def test_rejects_lookalikes(self, value: str) -> None:
        with pytest.raises(InvalidDestinationError):
            DiscordSink().validate_destination(value)

    def test_send_is_unescaped_and_has_no_ref_on_204(self) -> None:
        recorder = answer(httpx.Response(204))
        result = DiscordSink(transport=recorder.transport).send(DISCORD_URL, "IFA 2-1 NEFC.")
        assert _body(recorder.last) == {
            "content": "IFA 2-1 NEFC.",
            "allowed_mentions": NO_MENTIONS,
        }
        assert result == DeliveryResult(message_ref=None)

    @pytest.mark.parametrize("path", ["send", "send_event", "send_in_thread"])
    def test_every_payload_suppresses_mentions(self, path: str) -> None:
        recorder = answer(httpx.Response(200, json={"id": 1, "channel_id": 2}))
        sink = DiscordSink(transport=recorder.transport)
        if path == "send":
            sink.send(DISCORD_URL, "@everyone")
        elif path == "send_event":
            sink.send_event(DISCORD_URL, Event(source="a", title="@everyone"))
        else:
            sink.send_in_thread(DISCORD_URL, "@everyone", None, "Match")
        assert _body(recorder.last)["allowed_mentions"] == {"parse": []}

    def test_send_returns_the_id_when_discord_answers(self) -> None:
        recorder = answer(httpx.Response(200, json={"id": 99}))
        result = DiscordSink(transport=recorder.transport).send(DISCORD_URL, "x")
        assert result == DeliveryResult(message_ref="99")

    def test_non_object_json_has_no_ref(self) -> None:
        recorder = answer(httpx.Response(200, json=[1]))
        assert DiscordSink(transport=recorder.transport).send(DISCORD_URL, "x").message_ref is None

    @pytest.mark.parametrize(
        "text", ["@everyone look", "@here", "hi <@123>", "<@&456> role", "a@b.test"]
    )
    def test_escape_defangs_mentions(self, text: str) -> None:
        escaped = discord.escape(text)
        assert "@everyone" not in escaped and "@here" not in escaped
        assert re.search("@(?!\u200b)", escaped) is None
        assert escaped.count("@\u200b") == text.count("@")

    def test_escape_neutralises_markdown(self) -> None:
        assert discord.escape("**bold** _i_ `c` ||s|| [x](y)") == (
            r"\*\*bold\*\* \_i\_ \`c\` \|\|s\|\| \[x\]\(y\)"
        )

    def test_escape_neutralises_line_start_markers(self) -> None:
        assert discord.escape("> q\n# h\n- l\n  + l\n1. n\nmid - dash") == (
            "\\> q\n\\# h\n\\- l\n  \\+ l\n\\1. n\nmid - dash"
        )

    def test_format_event_defangs_title_and_body(self) -> None:
        event = Event(source="mt-backend", title="@everyone joined", body="team @here")
        text = DiscordSink().format_event(event)
        assert (
            text == f"{LEVEL_MARKERS[Level.INFO]} **@\u200beveryone joined**\n\nteam @\u200bhere"
            "\n\nmt-backend"
        )

    def test_link_survives_parentheses(self) -> None:
        event = Event(source="a", title="t", links=(("Docs", "https://w.test/A_(b) c"),))
        assert (
            DiscordSink().format_event(event).endswith("[Docs](https://w.test/A_%28b%29%20c)\n\na")
        )

    def test_footer_is_escaped_and_defanged(self) -> None:
        event = Event(source="@everyone_x", kind="mt.invite_request", title="t")
        assert (
            DiscordSink()
            .format_event(event)
            .endswith("\n\n@\u200beveryone\\_x · mt.invite\\_request")
        )

    def test_starts_a_thread(self) -> None:
        recorder = answer(httpx.Response(200, json={"id": 1, "channel_id": 555}))
        result = DiscordSink(transport=recorder.transport).send_in_thread(
            DISCORD_URL, "Kick-off", None, "M" * 150
        )
        assert recorder.last.url.params["wait"] == "true"
        assert "thread_id" not in recorder.last.url.params
        assert _body(recorder.last) == {
            "content": "Kick-off",
            "thread_name": "M" * 100,
            "allowed_mentions": NO_MENTIONS,
        }
        assert result == DeliveryResult(message_ref="1", thread_ref="555")

    def test_posts_into_an_existing_thread(self) -> None:
        recorder = answer(httpx.Response(200, json={"id": 2}))
        result = DiscordSink(transport=recorder.transport).send_in_thread(
            DISCORD_URL, "Goal", "555", "ignored"
        )
        assert recorder.last.url.params["thread_id"] == "555"
        assert "thread_name" not in _body(recorder.last)
        assert _body(recorder.last)["allowed_mentions"] == {"parse": []}
        assert result == DeliveryResult(message_ref="2", thread_ref="555")

    def test_thread_answer_without_ids(self) -> None:
        recorder = answer(httpx.Response(204))
        result = DiscordSink(transport=recorder.transport).send_in_thread(
            DISCORD_URL, "x", None, None
        )
        assert result == DeliveryResult()

    def test_rate_limit_body_gives_the_wait(self) -> None:
        recorder = answer(httpx.Response(429, json={"message": "slow", "retry_after": 1.5}))
        with pytest.raises(DeliveryError) as exc:
            DiscordSink(transport=recorder.transport).send(DISCORD_URL, "x")
        assert (exc.value.retryable, exc.value.retry_after) == (True, 1.5)


class TestTelegram:
    @pytest.mark.parametrize("value", ["-1001234567890", "12345", "@my_channel"])
    def test_accepts(self, value: str) -> None:
        TelegramSink().validate_destination(value)

    def test_escape_matches_telegram_notify(self) -> None:
        assert telegram.escape("Score: 2-1 (Final).") == r"Score: 2\-1 \(Final\)\."
        assert telegram.escape("a\\b") == "a\\\\b"

    def test_send_escapes_and_returns_the_message_id(self, telegram_token: str) -> None:
        recorder = answer(httpx.Response(200, json={"ok": True, "result": {"message_id": 77}}))
        result = TelegramSink(transport=recorder.transport).send(TELEGRAM_CHAT, "IFA 2-1 NEFC.")
        assert (
            str(recorder.last.url) == f"https://api.telegram.org/bot{telegram_token}/sendMessage"
        )
        assert _body(recorder.last) == {
            "chat_id": TELEGRAM_CHAT,
            "text": r"IFA 2\-1 NEFC\.",
            "parse_mode": "MarkdownV2",
        }
        assert result == DeliveryResult(message_ref="77")

    def test_result_without_message_id(self, telegram_token: str) -> None:
        recorder = answer(httpx.Response(200, json={"ok": True}))
        assert (
            TelegramSink(transport=recorder.transport).send(TELEGRAM_CHAT, "x").message_ref is None
        )

    def test_missing_token_raises_config_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
        recorder = answer(httpx.Response(200, json={"ok": True}))
        with pytest.raises(NotificationConfigError, match="TELEGRAM_BOT_TOKEN"):
            TelegramSink(transport=recorder.transport).send(TELEGRAM_CHAT, "text")
        with pytest.raises(NotificationConfigError):
            TelegramSink().check_config()
        assert recorder.requests == []

    def test_check_config_passes_with_a_token(self, telegram_token: str) -> None:
        TelegramSink().check_config()

    @pytest.mark.parametrize(
        "body",
        [{"ok": False, "description": f"bad token {TELEGRAM_TOKEN}"}, ["not", "a", "dict"]],
    )
    def test_ok_false_is_final_and_sanitized(self, telegram_token: str, body: object) -> None:
        recorder = answer(httpx.Response(200, json=body))
        with pytest.raises(DeliveryError) as exc:
            TelegramSink(transport=recorder.transport).send(TELEGRAM_CHAT, "x")
        assert str(exc.value) == "telegram send failed: ProviderError"
        assert exc.value.retryable is False
        assert TELEGRAM_TOKEN not in str(exc.value)

    def test_ok_false_with_a_wait_is_retryable(self, telegram_token: str) -> None:
        body = {"ok": False, "parameters": {"retry_after": 3}}
        recorder = answer(httpx.Response(200, json=body))
        with pytest.raises(DeliveryError) as exc:
            TelegramSink(transport=recorder.transport).send(TELEGRAM_CHAT, "x")
        assert (exc.value.retryable, exc.value.retry_after) == (True, 3.0)

    def test_rate_limit_parameters_give_the_wait(self, telegram_token: str) -> None:
        body = {"ok": False, "parameters": {"retry_after": 12}}
        recorder = answer(httpx.Response(429, json=body))
        with pytest.raises(DeliveryError) as exc:
            TelegramSink(transport=recorder.transport).send(TELEGRAM_CHAT, "x")
        assert (exc.value.retryable, exc.value.retry_after) == (True, 12.0)

    def test_format_event(self) -> None:
        event = Event(
            source="trd",
            level=Level.CRITICAL,
            title="Order failed (AAPL)",
            body="qty=1.5",
            links=(("Run #1", "https://ci.test/r(1)"),),
        )
        assert TelegramSink().format_event(event) == (
            "🚨 *Order failed \\(AAPL\\)*\n\nqty\\=1\\.5\n\n[Run \\#1](https://ci.test/r(1\\))"
            "\n\ntrd"
        )

    def test_footer_is_escaped(self) -> None:
        event = Event(source="cycle-runner", kind="jt.disk", title="t")
        assert TelegramSink().format_event(event).endswith("\n\ncycle\\-runner · jt\\.disk")

    def test_has_no_threads(self) -> None:
        assert TelegramSink().capabilities == frozenset()
