"""Pre-rendered messages (SB-2325): an app's finished text or HTML, sent as-is."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from conftest import DESTINATIONS, OK_BODIES, TELEGRAM_CHAT, Recorder, answer

from sb_notify import Event, MessageFormat, registry
from sb_notify.formatting import ELLIPSIS, utf16_len
from sb_notify.markup import to_text
from sb_notify.sinks.base import DeliveryError, Sink
from sb_notify.sinks.discord import DiscordSink
from sb_notify.sinks.email import EmailSink
from sb_notify.sinks.slack import SlackSink
from sb_notify.sinks.telegram import TelegramSink
from sb_notify.state import decode_event, encode_event

SINKS = registry.all_sinks()
IDS = [sink.id for sink in SINKS]

pytestmark = pytest.mark.usefixtures("telegram_token", "resend_env")

HTML = (
    "<b>FILLED</b> BUY <code>NFLX</code> 0.44 @ 64.98\n"
    "<i>scan saw</i> 64.90 &amp; target &lt;70&gt; · "
    '<a href="https://example.com/x">details</a>'
)


def _fresh(sink: Sink, recorder: Recorder) -> Sink:
    return type(sink)(transport=recorder.transport)


def _payload(recorder: Recorder, index: int = -1) -> dict[str, Any]:
    return json.loads(recorder.requests[index].content)


def _html(message: str = HTML, title: str = "fill") -> Event:
    return Event(source="trd", title=title, message=message, message_format="html")


class TestEvent:
    def test_defaults_to_no_message(self) -> None:
        event = Event(source="s", title="t")
        assert event.message is None
        assert event.message_format is MessageFormat.TEXT

    def test_format_accepts_its_string(self) -> None:
        assert _html().message_format is MessageFormat.HTML

    @pytest.mark.parametrize("message", ["", "  \n "])
    def test_blank_message_is_refused(self, message: str) -> None:
        with pytest.raises(ValueError, match="message"):
            Event(source="s", title="t", message=message)

    def test_html_without_a_message_is_refused(self) -> None:
        with pytest.raises(ValueError, match="message_format"):
            Event(source="s", title="t", message_format="html")

    def test_unknown_format_is_refused(self) -> None:
        with pytest.raises(ValueError):
            Event(source="s", title="t", message="m", message_format="markdown")

    def test_outbox_round_trip_keeps_both_fields(self) -> None:
        event = _html()
        assert decode_event(encode_event(event)) == event

    def test_outbox_rows_from_older_versions_still_decode(self) -> None:
        row = json.loads(encode_event(Event(source="s", title="t")))
        del row["message"], row["message_format"]
        assert decode_event(json.dumps(row)) == Event(source="s", title="t")


class TestToText:
    def test_drops_tags_and_reads_entities(self) -> None:
        assert to_text("<b>a</b> &amp; <i>b</i> &lt;c&gt;") == "a & b <c>"

    def test_spells_out_a_link(self) -> None:
        assert to_text('<a href="https://x.io">site</a>') == "site (https://x.io)"

    def test_a_link_showing_its_own_url_is_not_doubled(self) -> None:
        assert to_text('<a href="https://x.io">https://x.io</a>') == "https://x.io"

    def test_unknown_tags_keep_their_text(self) -> None:
        assert to_text("<span>kept</span><marquee>too</marquee>") == "kepttoo"

    def test_stray_end_tag_is_ignored(self) -> None:
        assert to_text("a</b>b") == "ab"

    def test_br_is_a_line_break(self) -> None:
        assert to_text("a<br/>b") == "a\nb"


@pytest.mark.parametrize("sink", SINKS, ids=IDS)
class TestEverySink:
    def test_text_message_goes_literally_whatever_the_layout(self, sink: Sink) -> None:
        recorder = answer(OK_BODIES[sink.id])
        event = Event(source="trd", title="t", message="*not bold* <b>x</b> _y_")
        for layout in ("full", "compact", "feed"):
            _fresh(sink, recorder).send_event(DESTINATIONS[sink.id], event, layout=layout)
        sent = [_payload(recorder, i) for i in range(3)]
        assert sent[0] == sent[1] == sent[2]
        body = json.dumps(sent[0], ensure_ascii=False)
        assert "not bold" in body
        assert "source" not in body  # no footer: the caller's words only

    def test_html_message_is_sent(self, sink: Sink) -> None:
        recorder = answer(OK_BODIES[sink.id])
        _fresh(sink, recorder).send_event(DESTINATIONS[sink.id], _html())
        body = json.dumps(_payload(recorder), ensure_ascii=False)
        assert "FILLED" in body and "NFLX" in body and "details" in body

    def test_over_the_limit_falls_back_to_cut_plain_text(self, sink: Sink) -> None:
        recorder = answer(OK_BODIES[sink.id])
        long = "<b>head</b>\n" + "word " * (sink.message_limit // 2)
        _fresh(sink, recorder).send_event(DESTINATIONS[sink.id], _html(long))
        payload = _payload(recorder)
        text = payload.get("text") or payload.get("content")
        if sink.id == "email":
            assert payload["text"] == to_text(long)  # email has room for all of it
            return
        assert text is not None and text.endswith(ELLIPSIS)
        assert "<b>" not in text and "*head*" not in text
        assert utf16_len(text) <= sink.message_limit

    def test_failure_is_still_sanitized(self, sink: Sink) -> None:
        recorder = answer(httpx.Response(500))
        with pytest.raises(DeliveryError) as raised:
            _fresh(sink, recorder).send_event(DESTINATIONS[sink.id], _html())
        assert raised.value.retryable


class TestTelegram:
    def test_html_goes_as_written_with_no_preview(self) -> None:
        recorder = answer(OK_BODIES["telegram"])
        result = _fresh(TelegramSink(), recorder).send_event(TELEGRAM_CHAT, _html())
        payload = _payload(recorder)
        assert payload["text"] == HTML
        assert payload["parse_mode"] == "HTML"
        assert payload["disable_web_page_preview"] is True
        assert result.message_ref == "77"

    def test_text_goes_with_no_parse_mode_and_no_escaping(self) -> None:
        recorder = answer(OK_BODIES["telegram"])
        event = Event(source="s", title="t", message="50% off (today) - ok.")
        _fresh(TelegramSink(), recorder).send_event(TELEGRAM_CHAT, event)
        payload = _payload(recorder)
        assert payload["text"] == "50% off (today) - ok."
        assert "parse_mode" not in payload

    def test_unparseable_html_is_resent_as_plain_text(self) -> None:
        responses = iter([httpx.Response(400, json={"ok": False}), OK_BODIES["telegram"]])
        recorder = Recorder(lambda _request: next(responses))
        _fresh(TelegramSink(), recorder).send_event(TELEGRAM_CHAT, _html())
        assert len(recorder.requests) == 2
        retry = _payload(recorder)
        assert "parse_mode" not in retry
        assert retry["text"] == to_text(HTML)

    def test_other_errors_are_not_resent(self) -> None:
        recorder = answer(httpx.Response(403, json={"ok": False}))
        with pytest.raises(DeliveryError):
            _fresh(TelegramSink(), recorder).send_event(TELEGRAM_CHAT, _html())
        assert len(recorder.requests) == 1


class TestSlack:
    def test_html_becomes_mrkdwn(self) -> None:
        recorder = answer(OK_BODIES["slack"])
        _fresh(SlackSink(), recorder).send_event(DESTINATIONS["slack"], _html())
        payload = _payload(recorder)
        assert payload["mrkdwn"] is True
        assert payload["text"] == (
            "*FILLED* BUY `NFLX` 0.44 @ 64.98\n"
            "_scan saw_ 64.90 &amp; target &lt;70&gt; · <https://example.com/x|details>"
        )

    def test_markup_inside_code_stays_literal(self) -> None:
        assert SlackSink().format_message(_html("<pre><b>x</b> &lt;!here&gt;</pre>")) == (
            "```x &lt;!here&gt;```"
        )

    def test_quote_strike_and_edge_spaces(self) -> None:
        out = SlackSink().format_message(_html("<blockquote>a\nb</blockquote><s> gone </s>"))
        assert out == "> a\n> b ~gone~ "


class TestDiscord:
    def test_html_becomes_markdown(self) -> None:
        out = DiscordSink().format_message(
            _html('<b>A</b> <i>b</i> <u>c</u> <s>d</s> <a href="https://x.io">e</a>')
        )
        assert out == "**A** *b* __c__ ~~d~~ [e](https://x.io)"

    def test_mentions_are_defanged_and_markdown_escaped(self) -> None:
        out = DiscordSink().format_message(_html("@everyone *star*"))
        assert out is not None
        assert "@everyone" not in out
        assert "\\*star\\*" in out

    def test_pre_cannot_be_closed_early(self) -> None:
        out = DiscordSink().format_message(_html("<pre>a```b</pre>"))
        assert out is not None
        assert out.startswith("```\n") and out.endswith("\n```")
        assert out.count("```") == 2


class TestEmail:
    def test_title_is_the_subject_and_html_is_rebuilt(self) -> None:
        recorder = answer(OK_BODIES["email"])
        event = _html(
            '<b>x</b>\n<script>alert(1)</script><a href="https://x.io?a=1&amp;b=2">y</a>'
        )
        _fresh(EmailSink(), recorder).send_event(DESTINATIONS["email"], event)
        payload = _payload(recorder)
        assert payload["subject"] == "fill"
        assert payload["text"] == "x\nalert(1)y (https://x.io?a=1&b=2)"
        assert payload["html"] == (
            '<b>x</b><br>\nalert(1)<a href="https://x.io?a=1&amp;b=2">y</a>'
        )

    def test_text_message_keeps_its_words(self) -> None:
        recorder = answer(OK_BODIES["email"])
        event = Event(source="s", title="Daily report", message="line 1\nline <2>")
        _fresh(EmailSink(), recorder).send_event(DESTINATIONS["email"], event)
        payload = _payload(recorder)
        assert payload["subject"] == "Daily report"
        assert payload["text"] == "line 1\nline <2>"
        assert "&lt;2&gt;" in payload["html"]


class TestTelegramToken:
    def test_an_explicit_token_wins_and_never_leaks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("TELEGRAM_BOT_TOKEN")
        recorder = answer(OK_BODIES["telegram"])
        sink = TelegramSink(transport=recorder.transport, token="999:own-token")
        sink.send_event(TELEGRAM_CHAT, _html())
        assert "999:own-token" in str(recorder.last.url)
        failing = TelegramSink(transport=answer(httpx.Response(500)).transport, token="999:own")
        with pytest.raises(DeliveryError) as raised:
            failing.send_event(TELEGRAM_CHAT, _html())
        assert "999:own" not in str(raised.value)

    def test_no_token_anywhere_is_a_config_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from sb_notify import NotificationConfigError

        monkeypatch.delenv("TELEGRAM_BOT_TOKEN")
        with pytest.raises(NotificationConfigError):
            TelegramSink().check_config()
