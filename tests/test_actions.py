"""Follow-up buttons on an event (SB-2322), drawn per platform."""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx
import pytest
from conftest import DESTINATIONS, OK_BODIES, TELEGRAM_CHAT, Recorder, answer

from sb_notify import Action, ActionStyle, Event, parse_callback_data, registry
from sb_notify.sinks.base import Capability, Sink, without_buttons
from sb_notify.sinks.slack import SECTION_LIMIT, SlackSink
from sb_notify.sinks.telegram import TelegramSink, keyboard
from sb_notify.state import decode_event, encode_event

SINKS = registry.all_sinks()

pytestmark = pytest.mark.usefixtures("telegram_token", "resend_env")

RUN = Action("Let it run", action_id="trd.run", payload="NFLX", style="primary")
KEEP = Action("Keep", action_id="trd.keep", payload="NFLX")
CHART = Action("Chart", url="https://example.com/chart/NFLX")


def _fresh(sink: Sink, recorder: Recorder) -> Sink:
    return type(sink)(transport=recorder.transport)


def _payload(recorder: Recorder, index: int = -1) -> dict[str, Any]:
    return json.loads(recorder.requests[index].content)


def _event(**fields: Any) -> Event:
    fields.setdefault("actions", (RUN, KEEP, CHART))
    return Event(source="trd", title="NFLX hit its target", **fields)


class TestAction:
    def test_callback_data_carries_id_and_payload(self) -> None:
        assert RUN.callback_data == "trd.run|NFLX"
        assert Action("Dots", action_id="trd.dots").callback_data == "trd.dots"
        assert CHART.callback_data == ""

    def test_parse_inverts_callback_data(self) -> None:
        assert parse_callback_data(RUN.callback_data) == ("trd.run", "NFLX")
        assert parse_callback_data("trd.dots") == ("trd.dots", "")
        assert parse_callback_data("trd.x|a|b") == ("trd.x", "a|b")

    @pytest.mark.parametrize("data", ["", "|NFLX", "not an id|x", "trd.|x"])
    def test_parse_refuses_foreign_data(self, data: str) -> None:
        with pytest.raises(ValueError, match="action_id"):
            parse_callback_data(data)

    def test_style_accepts_its_string(self) -> None:
        assert RUN.style is ActionStyle.PRIMARY
        assert KEEP.style is ActionStyle.DEFAULT

    @pytest.mark.parametrize(
        ("fields", "match"),
        [
            ({"label": " "}, "label"),
            ({"label": "x" * 76, "action_id": "a.b"}, "75"),
            ({"label": "x"}, "exactly one"),
            ({"label": "x", "action_id": "a.b", "url": "https://e.com"}, "exactly one"),
            ({"label": "x", "action_id": "has space"}, "dotted"),
            ({"label": "x", "action_id": "a|b"}, "dotted"),
            ({"label": "x", "url": "ftp://e.com"}, "http"),
            ({"label": "x", "url": "https://e.com/a b"}, "http"),
            ({"label": "x", "url": "https://e.com", "payload": "p"}, "payload"),
            ({"label": "x", "action_id": "a.b", "payload": 3}, "payload"),
            ({"label": "x", "action_id": "a.b", "style": "loud"}, "loud"),
        ],
    )
    def test_invalid_actions_are_refused(self, fields: dict[str, Any], match: str) -> None:
        with pytest.raises(ValueError, match=match):
            Action(**fields)

    def test_callback_data_must_fit_telegrams_64_bytes(self) -> None:
        Action("ok", action_id="trd.run", payload="x" * (64 - len("trd.run|")))
        with pytest.raises(ValueError, match="65 bytes"):
            Action("no", action_id="trd.run", payload="x" * (65 - len("trd.run|")))

    def test_size_is_counted_in_utf8_bytes(self) -> None:
        with pytest.raises(ValueError, match="bytes"):
            Action("no", action_id="trd.run", payload="é" * 30)


class TestEvent:
    def test_defaults_to_no_actions(self) -> None:
        assert Event(source="s", title="t").actions == ()

    def test_actions_are_kept_in_order_as_a_tuple(self) -> None:
        assert _event(actions=[RUN, CHART]).actions == (RUN, CHART)

    def test_non_actions_are_refused(self) -> None:
        with pytest.raises(ValueError, match="Action values"):
            _event(actions=[("Run", "trd.run")])

    def test_repeated_button_is_refused(self) -> None:
        with pytest.raises(ValueError, match="repeat"):
            _event(actions=(RUN, Action("Run again", action_id="trd.run", payload="NFLX")))

    def test_too_many_actions_are_refused(self) -> None:
        many = [Action(str(i), action_id="a.b", payload=str(i)) for i in range(26)]
        with pytest.raises(ValueError, match="25"):
            _event(actions=many)

    def test_outbox_round_trip_keeps_actions(self) -> None:
        event = _event()
        assert decode_event(encode_event(event)) == event

    def test_outbox_rows_from_older_versions_still_decode(self) -> None:
        row = json.loads(encode_event(Event(source="s", title="t")))
        del row["actions"]
        assert decode_event(json.dumps(row)) == Event(source="s", title="t")


@pytest.mark.parametrize("sink", SINKS, ids=[sink.id for sink in SINKS])
class TestEverySink:
    """Each sink either draws buttons or degrades them, and still delivers."""

    @pytest.mark.parametrize("message", [None, "<b>NFLX</b> hit its target"])
    def test_delivers_with_actions(self, sink: Sink, message: str | None) -> None:
        recorder = answer(OK_BODIES[sink.id])
        fmt = "html" if message else "text"
        event = _event(message=message, message_format=fmt)
        _fresh(sink, recorder).send_event(DESTINATIONS[sink.id], event)
        body = json.dumps(_payload(recorder), ensure_ascii=False)
        assert "NFLX" in body
        # Every sink shows the link one way or another.
        assert "example.com/chart/NFLX" in body

    def test_buttons_never_leak_into_a_later_plain_send(self, sink: Sink) -> None:
        recorder = answer(OK_BODIES[sink.id])
        fresh = _fresh(sink, recorder)
        fresh.send_event(DESTINATIONS[sink.id], _event())
        fresh.send(DESTINATIONS[sink.id], "plain")
        body = json.dumps(_payload(recorder), ensure_ascii=False)
        assert "trd.run" not in body and "Let it run" not in body


class TestWithoutButtons:
    def test_layout_event_gets_url_actions_as_links(self) -> None:
        event, dropped = without_buttons(_event(links=(("Docs", "https://e.com/d"),)))
        assert event.actions == ()
        assert event.links == (("Docs", "https://e.com/d"), ("Chart", CHART.url))
        assert dropped == 2

    def test_html_message_gets_escaped_anchors(self) -> None:
        tricky = Action("A & <B>", url="https://e.com/?a=1&b=2")
        event, dropped = without_buttons(
            _event(message="<b>hi</b>", message_format="html", actions=(tricky, RUN))
        )
        assert (
            event.message
            == '<b>hi</b>\n\n<a href="https://e.com/?a=1&amp;b=2">A &amp; &lt;B&gt;</a>'
        )
        assert dropped == 1

    def test_text_message_gets_label_and_url_lines(self) -> None:
        event, _ = without_buttons(_event(message="hi"))
        assert event.message == f"hi\n\nChart: {CHART.url}"

    def test_callback_only_message_is_unchanged(self) -> None:
        event, dropped = without_buttons(_event(message="hi", actions=(RUN,)))
        assert event.message == "hi" and dropped == 1

    def test_dropping_is_logged_without_destination(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        discord = next(sink for sink in SINKS if sink.id == "discord")
        assert Capability.BUTTONS not in discord.capabilities
        recorder = answer(OK_BODIES["discord"])
        with caplog.at_level(logging.INFO, logger="sb_notify"):
            _fresh(discord, recorder).send_event(
                DESTINATIONS["discord"], _event(kind="trd.target")
            )
        assert "discord has no buttons: left out 2 action(s) of a trd.target event" in caplog.text
        assert DESTINATIONS["discord"] not in caplog.text


class TestTelegram:
    def test_keyboard_rows_of_three_in_order(self) -> None:
        more = tuple(Action(str(i), action_id="a.b", payload=str(i)) for i in range(4))
        rows = keyboard((RUN, KEEP, CHART, *more))["inline_keyboard"]
        assert [len(row) for row in rows] == [3, 3, 1]
        assert rows[0] == [
            {"text": "Let it run", "callback_data": "trd.run|NFLX"},
            {"text": "Keep", "callback_data": "trd.keep|NFLX"},
            {"text": "Chart", "url": CHART.url},
        ]

    @pytest.mark.parametrize("message", [None, "plain", "<b>html</b>"])
    def test_every_path_carries_the_keyboard(self, message: str | None) -> None:
        recorder = answer(OK_BODIES["telegram"])
        fmt = "html" if message and message.startswith("<") else "text"
        event = _event(message=message, message_format=fmt)
        _fresh(TelegramSink(), recorder).send_event(TELEGRAM_CHAT, event)
        assert _payload(recorder)["reply_markup"] == keyboard(event.actions)

    def test_html_refused_resends_plain_with_the_keyboard(self) -> None:
        responses = iter([httpx.Response(400, json={"ok": False}), OK_BODIES["telegram"]])
        recorder = Recorder(lambda _request: next(responses))
        event = _event(message="<b>broken", message_format="html")
        _fresh(TelegramSink(), recorder).send_event(TELEGRAM_CHAT, event)
        retry = _payload(recorder)
        assert "parse_mode" not in retry
        assert retry["reply_markup"] == keyboard(event.actions)

    def test_no_actions_no_reply_markup(self) -> None:
        recorder = answer(OK_BODIES["telegram"])
        _fresh(TelegramSink(), recorder).send_event(TELEGRAM_CHAT, _event(actions=()))
        assert "reply_markup" not in _payload(recorder)


class TestSlack:
    def _send(self, event: Event) -> dict[str, Any]:
        recorder = answer(OK_BODIES["slack"])
        _fresh(SlackSink(), recorder).send_event(DESTINATIONS["slack"], event)
        return _payload(recorder)

    def test_buttons_follow_the_text_as_block_kit(self) -> None:
        payload = self._send(_event(message="<b>NFLX</b> hit", message_format="html"))
        section, actions = payload["blocks"]
        assert section == {"type": "section", "text": {"type": "mrkdwn", "text": "*NFLX* hit"}}
        assert payload["text"] == "*NFLX* hit"  # the notification fallback
        assert actions["type"] == "actions"
        run, keep, chart = actions["elements"]
        assert run == {
            "type": "button",
            "text": {"type": "plain_text", "text": "Let it run", "emoji": True},
            "action_id": "trd.run|NFLX",
            "value": "NFLX",
            "style": "primary",
        }
        assert "style" not in keep
        assert chart["url"] == CHART.url and chart["action_id"] == "sb_notify.link.2"

    def test_value_without_payload_is_the_action_id(self) -> None:
        payload = self._send(_event(actions=(Action("Dots", action_id="trd.dots"),)))
        assert payload["blocks"][-1]["elements"][0]["value"] == "trd.dots"

    def test_plain_text_goes_in_a_plain_text_section_unescaped(self) -> None:
        payload = self._send(_event(message="a < b *x*"))
        assert payload["blocks"][0]["text"] == {"type": "plain_text", "text": "a < b *x*"}
        assert payload["text"] == "a &lt; b *x*" and payload["mrkdwn"] is False

    def test_long_text_is_cut_into_sections_at_line_ends(self) -> None:
        line = "x" * 1000
        payload = self._send(_event(message="\n".join([line] * 3 + ["tail"])))
        texts = [block["text"]["text"] for block in payload["blocks"][:-1]]
        assert all(len(text) <= SECTION_LIMIT for text in texts)
        assert "\n".join(texts) == "\n".join([line] * 3 + ["tail"])
        assert len(texts) == 2

    def test_a_line_longer_than_a_section_is_cut(self) -> None:
        payload = self._send(_event(message="y" * (SECTION_LIMIT + 10)))
        texts = [block["text"]["text"] for block in payload["blocks"][:-1]]
        assert [len(text) for text in texts] == [SECTION_LIMIT, 10]

    def test_no_actions_no_blocks(self) -> None:
        assert "blocks" not in self._send(_event(actions=()))
