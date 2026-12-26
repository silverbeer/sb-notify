"""Per-platform behaviour: payloads, escaping and validation, ported from MT."""

from __future__ import annotations

import json
import logging
import re

import httpx
import pytest
from conftest import (
    DISCORD_URL,
    EMAIL_FROM,
    EMAIL_TO,
    RESEND_KEY,
    SLACK_URL,
    TELEGRAM_CHAT,
    TELEGRAM_TOKEN,
    answer,
)

from sb_notify import Event, Level
from sb_notify.formatting import LEVEL_MARKERS
from sb_notify.sinks import discord, email, slack, telegram
from sb_notify.sinks.base import (
    Capability,
    DeliveryError,
    DeliveryResult,
    InvalidDestinationError,
    NotificationConfigError,
)
from sb_notify.sinks.discord import NO_MENTIONS, DiscordSink
from sb_notify.sinks.email import EmailSink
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
        assert Capability.THREADS not in SlackSink().capabilities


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
        assert Capability.THREADS not in TelegramSink().capabilities


RESEND_OK = httpx.Response(200, json={"id": "email-id-1"})


@pytest.mark.usefixtures("resend_env")
class TestEmail:
    @pytest.mark.parametrize(
        "value", ["a@b.co", "ops@example.com,oncall@example.org", "a@b.co , c+tag@d.e.f"]
    )
    def test_accepts(self, value: str) -> None:
        EmailSink().validate_destination(value)

    @pytest.mark.parametrize(
        "value",
        [
            "no-at.example.com",
            "a@nodot",
            "a@b.co,",
            "a@b.co,,c@d.co",
            "a b@c.co",
            "Ops <ops@example.com>",
            "a@b.co\nBcc: c@d.co",
        ],
    )
    def test_rejects(self, value: str) -> None:
        with pytest.raises(InvalidDestinationError):
            EmailSink().validate_destination(value)

    def test_payload_shape(self) -> None:
        recorder = answer(RESEND_OK)
        event = Event(
            source="jt",
            kind="jt.disk",
            level=Level.WARN,
            title="Disk 91.5% used",
            body="39 GB free",
            links=(("Dashboard", "https://grafana.test/d/1?a=1&b=2"),),
        )
        result = EmailSink(transport=recorder.transport).send_event(EMAIL_TO, event)
        assert str(recorder.last.url) == "https://api.resend.com/emails"
        body = _body(recorder.last)
        text = (
            f"{LEVEL_MARKERS[Level.WARN]} [WARN] jt: Disk 91.5% used\n\n39 GB free\n\n"
            "Dashboard: https://grafana.test/d/1?a=1&b=2\n\njt · jt.disk"
        )
        assert body == {
            "from": EMAIL_FROM,
            "to": ["ops@example.com", "oncall@example.org"],
            "subject": "[WARN] jt: Disk 91.5% used",
            "text": text,
            "html": email.to_html(text),
        }
        assert '<a href="https://grafana.test/d/1?a=1&amp;b=2">' in str(body["html"])
        assert result == DeliveryResult(message_ref="email-id-1")

    def test_single_recipient_is_still_a_list(self) -> None:
        recorder = answer(RESEND_OK)
        EmailSink(transport=recorder.transport).send("solo@example.com", "hi")
        assert _body(recorder.last)["to"] == ["solo@example.com"]

    def test_plain_send_subject(self) -> None:
        recorder = answer(RESEND_OK)
        EmailSink(transport=recorder.transport).send(EMAIL_TO, "  Backup   done \nall good")
        body = _body(recorder.last)
        assert body["subject"] == "sb-notify: Backup done"
        assert body["text"] == "  Backup   done \nall good"

    def test_plain_send_without_a_first_line(self) -> None:
        recorder = answer(RESEND_OK)
        EmailSink(transport=recorder.transport).send(EMAIL_TO, "\nbody only")
        assert _body(recorder.last)["subject"] == "sb-notify"

    def test_subject_is_one_line_and_capped(self) -> None:
        recorder = answer(RESEND_OK)
        event = Event(source="jt\nx", title="T" * 1000 + "\nsecond")
        EmailSink(transport=recorder.transport).send_event(EMAIL_TO, event)
        subject = str(_body(recorder.last)["subject"])
        assert "\n" not in subject and len(subject) <= email.SUBJECT_MAX
        assert subject.startswith("[INFO] jt x: TTT") and subject.endswith("…")

    def test_subject_line_without_a_marker(self) -> None:
        assert email.subject_line("plain first\nrest") == "plain first"

    def test_auth_header_carries_the_key(self) -> None:
        recorder = answer(RESEND_OK)
        EmailSink(transport=recorder.transport).send(EMAIL_TO, "hi")
        assert recorder.last.headers["Authorization"] == f"Bearer {RESEND_KEY}"

    @pytest.mark.parametrize("status", [401, 422, 500])
    def test_key_and_recipients_never_leak(
        self, status: int, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG)
        echo = {"name": "error", "message": f"bad key {RESEND_KEY} for {EMAIL_TO}"}
        recorder = answer(httpx.Response(status, json=echo))
        with pytest.raises(DeliveryError) as exc:
            EmailSink(transport=recorder.transport).send(EMAIL_TO, "hi")
        logging.getLogger("app").exception("send failed")
        for secret in (RESEND_KEY, "ops@example.com", "oncall@example.org"):
            assert secret not in str(exc.value)
            assert secret not in caplog.text
        assert str(exc.value) == f"email send failed: HTTP {status}"

    @pytest.mark.parametrize("name", ["daily_quota_exceeded", "monthly_quota_exceeded"])
    def test_quota_exceeded_is_final(self, name: str) -> None:
        body = {"statusCode": 429, "name": name, "message": "You have reached your quota"}
        recorder = answer(httpx.Response(429, json=body))
        with pytest.raises(DeliveryError) as exc:
            EmailSink(transport=recorder.transport).send(EMAIL_TO, "hi")
        assert str(exc.value) == "email send failed: HTTP 429"
        assert exc.value.retryable is False

    @pytest.mark.parametrize(
        ("status", "body"),
        [
            (429, {"statusCode": 429, "name": "rate_limit_exceeded", "message": "slow"}),
            (429, None),
            (500, {"name": "internal_server_error"}),
            (503, None),
        ],
    )
    def test_rate_limit_and_server_errors_are_retryable(self, status: int, body: object) -> None:
        response = httpx.Response(status, json=body) if body else httpx.Response(status)
        with pytest.raises(DeliveryError) as exc:
            EmailSink(transport=answer(response).transport).send(EMAIL_TO, "hi")
        assert exc.value.retryable is True

    @pytest.mark.parametrize("missing", ["RESEND_API_KEY", "SB_NOTIFY_EMAIL_FROM"])
    def test_missing_env_raises_config_error(
        self, missing: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(missing)
        recorder = answer(RESEND_OK)
        with pytest.raises(NotificationConfigError, match=missing):
            EmailSink(transport=recorder.transport).send(EMAIL_TO, "hi")
        with pytest.raises(NotificationConfigError):
            EmailSink().check_config()
        assert recorder.requests == []

    def test_check_config_passes_with_both(self) -> None:
        EmailSink().check_config()

    @pytest.mark.parametrize("body", [b"", b"not json", b"[1]"])
    def test_success_without_an_id(self, body: bytes) -> None:
        recorder = answer(httpx.Response(200, content=body))
        assert EmailSink(transport=recorder.transport).send(EMAIL_TO, "hi").message_ref is None

    def test_html_escapes_user_text(self) -> None:
        recorder = answer(RESEND_OK)
        event = Event(
            source="mt-backend",
            title="<script>alert(1)</script>",
            body='Name: "Bob" & <b>co</b>\nsee https://x.test/a?b=1&c=2.',
            links=(("<img src=x>", 'https://y.test/"onclick="x'),),
        )
        EmailSink(transport=recorder.transport).send_event(EMAIL_TO, event)
        markup = str(_body(recorder.last)["html"])
        assert "<script>" not in markup and "<b>" not in markup and "<img" not in markup
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in markup
        assert "&quot;Bob&quot; &amp; &lt;b&gt;co&lt;/b&gt;<br>see " in markup
        assert '<a href="https://x.test/a?b=1&amp;c=2">https://x.test/a?b=1&amp;c=2</a>.' in markup
        assert 'href="https://y.test/&quot;onclick=&quot;x"' in markup
        assert markup.count("<a ") == 2

    def test_to_html_paragraphs(self) -> None:
        assert email.to_html("a\nb\n\nc") == "<p>a<br>b</p>\n<p>c</p>"

    def test_link_lines_are_one_line(self) -> None:
        event = Event(source="jt", title="t", links=(("Run\n#1", "https://ci.test/a b\nc"),))
        text = EmailSink().format_event(event)
        assert "Run #1: https://ci.test/a%20bc" in text.split("\n\n")

    def test_has_no_threads(self) -> None:
        with pytest.raises(NotImplementedError):
            EmailSink().send_in_thread(EMAIL_TO, "x", None, "t")


class TestCompactLayout:
    """The Fest score feed as Discord, Slack and Telegram lay it out (SB-1960)."""

    EVENT = Event(
        source="mt-backend",
        kind="mt.match_final",
        title="Queen City Mutiny FC Academy 0-5 IFA Academy",
        body="U17 · Showcase · Group 12",
        links=[("Match", "https://missingtable.com/?matchId=42")],
    )

    def test_discord(self) -> None:
        assert DiscordSink().format_compact(self.EVENT) == (
            "**Queen City Mutiny FC Academy 0-5 IFA Academy**\n"
            "U17 · Showcase · Group 12 · [Match](https://missingtable.com/?matchId=42)"
        )

    @pytest.mark.parametrize("sink", [DiscordSink(), SlackSink(), TelegramSink()])
    def test_no_marker_no_footer(self, sink: object) -> None:
        text = sink.format_compact(self.EVENT)  # type: ignore[attr-defined]
        assert LEVEL_MARKERS[Level.INFO] not in text
        assert "mt.match_final" not in text
        assert text.count("\n") == 1

    def test_email_keeps_the_full_layout(self) -> None:
        sink = EmailSink()
        assert sink.format_compact(self.EVENT) == sink.format_event(self.EVENT)


class TestFeedLayout:
    """`format = "feed"` (SB-2010): boxed score, small details, a gap after."""

    EVENT = Event(
        source="mt-backend",
        kind="mt.match_final",
        title="\u26bd IFA Academy 4\u20130 OV Toros",
        highlight="4\u20130",
        body="U17 AD \u00b7 Showcase \u00b7 Group 45",
        links=[("Match", "https://missingtable.com/?matchId=42")],
    )

    def test_discord(self) -> None:
        assert DiscordSink().format_feed(self.EVENT) == (
            "\u26bd IFA Academy `4\u20130` OV Toros\n"
            "-# U17 AD \u00b7 Showcase \u00b7 Group 45 \u00b7 [Match](https://missingtable.com/?matchId=42)\n"
            "\u200b"
        )

    def test_discord_escapes_names_around_the_box(self) -> None:
        event = Event(source="s", title="*A* 1-0 @everyone", highlight="1-0")
        assert DiscordSink().format_feed(event) == "\\*A\\* `1-0` @\u200beveryone\n\u200b"

    def test_a_backtick_in_the_highlight_is_not_boxed(self) -> None:
        event = Event(source="s", title="A 1`0 B", highlight="1`0")
        assert DiscordSink().format_feed(event) == "A 1\\`0 B\n\u200b"

    @pytest.mark.parametrize("sink", [SlackSink(), TelegramSink()])
    def test_other_platforms_send_compact(self, sink: object) -> None:
        assert sink.format_feed(self.EVENT) == sink.format_compact(self.EVENT)  # type: ignore[attr-defined]

    def test_send_event_layout_feed(self) -> None:
        sink = DiscordSink()
        sent: list[str] = []
        sink._deliver_formatted = lambda destination, text: sent.append(text)  # type: ignore[method-assign]
        sink.send_event("https://discord.com/api/webhooks/1/x", self.EVENT, layout="feed")
        assert sent == [sink.format_feed(self.EVENT)]
