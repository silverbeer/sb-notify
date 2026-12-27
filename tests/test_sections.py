"""Section breaks (<hr>) and collapsible quotes in pre-rendered messages (SB-2328)."""

import json

import httpx

from sb_notify import Action, Event, MessageFormat
from sb_notify.markup import render, strip_rules, to_text
from sb_notify.sinks.discord import DiscordSink
from sb_notify.sinks.email import MARKUP as EMAIL
from sb_notify.sinks.slack import BLOCK_LIMIT, SlackSink, sectioned
from sb_notify.sinks.telegram import TelegramSink

SLACK = "https://hooks.slack.com/services/T000/B000/abc"
DISCORD = "https://discord.com/api/webhooks/1/abc"

MESSAGE = (
    "<b>Week ahead</b>\n<i>calm &amp; steady</i>\n<hr>\n"
    "🌙 <b>Futures</b>\nES +0.20%\n<hr>\n"
    "<blockquote expandable>detail 1\ndetail 2</blockquote>"
)


def event(message: str = MESSAGE, actions: tuple[Action, ...] = ()) -> Event:
    return Event(
        source="app",
        title="Week ahead",
        message=message,
        message_format=MessageFormat.HTML,
        actions=actions,
    )


def capture() -> tuple[list[dict], httpx.MockTransport]:
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        if "telegram" in request.url.host:
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
        if "discord" in request.url.host:
            return httpx.Response(200, json={"id": "1"})
        return httpx.Response(200, text="ok")

    return sent, httpx.MockTransport(handler)


def test_strip_rules_leaves_a_blank_line() -> None:
    assert strip_rules("a\n<hr>\nb\n<HR/>\nc") == "a\n\nb\n\nc"


def test_telegram_gets_no_hr_and_keeps_the_expandable_quote() -> None:
    sent, transport = capture()
    TelegramSink(transport=transport, token="1:x").send_event("1", event())
    text = sent[0]["text"]
    assert "<hr" not in text
    assert "<blockquote expandable>" in text
    assert "Week ahead</b>\n<i>calm &amp; steady</i>\n\n🌙" in text


def test_plain_text_reads_a_break_as_a_blank_line() -> None:
    assert to_text("a\n<hr>\nb") == "a\n\nb"


def test_an_hr_never_swallows_the_text_after_it() -> None:
    assert to_text("a<hr>b <b>c</b>") == "ab c"


def test_email_keeps_the_rule() -> None:
    assert "<hr>" in render("a\n<hr>\nb", EMAIL)


def test_discord_reads_a_break_as_a_blank_line() -> None:
    sent, transport = capture()
    DiscordSink(transport=transport).send_event(DISCORD, event())
    assert "\x1e" not in sent[0]["content"]
    assert "*calm & steady*\n\n🌙" in sent[0]["content"]


def test_slack_draws_a_header_sections_and_dividers() -> None:
    sent, transport = capture()
    SlackSink(transport=transport).send_event(SLACK, event())
    payload = sent[0]
    kinds = [b["type"] for b in payload["blocks"]]
    assert kinds == ["header", "section", "divider", "section", "divider", "section"]
    assert payload["blocks"][0]["text"] == {
        "type": "plain_text",
        "text": "Week ahead",
        "emoji": True,
    }
    assert payload["blocks"][1]["text"]["text"] == "_calm &amp; steady_"
    assert "> detail 1\n> detail 2" in payload["blocks"][5]["text"]["text"]
    assert "\x1e" not in payload["text"]


def test_slack_header_unescapes_entities() -> None:
    blocks = sectioned("*R&amp;D &lt;ok&gt;*\nbody\x1emore")
    assert blocks[0]["text"]["text"] == "R&D <ok>"


def test_slack_without_a_bold_first_line_has_no_header() -> None:
    blocks = sectioned("plain *bold* start\x1emore")
    assert [b["type"] for b in blocks] == ["section", "divider", "section"]


def test_slack_buttons_follow_the_sections() -> None:
    sent, transport = capture()
    button = Action("Dots", action_id="app.dots")
    SlackSink(transport=transport).send_event(SLACK, event(actions=(button,)))
    blocks = sent[0]["blocks"]
    assert blocks[0]["type"] == "header"
    assert blocks[-1]["type"] == "actions"


def test_slack_stays_within_the_block_limit() -> None:
    text = "\x1e".join(f"part {i}" for i in range(60))
    blocks = sectioned(text)
    assert len(blocks) <= BLOCK_LIMIT
    assert all(b["type"] != "divider" for b in blocks)


def test_a_message_without_breaks_is_unchanged_on_slack() -> None:
    sent, transport = capture()
    SlackSink(transport=transport).send_event(SLACK, event("<b>hi</b> there"))
    assert sent[0] == {"text": "*hi* there", "mrkdwn": True}
