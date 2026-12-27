"""Button presses coming back (SB-2323)."""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx
import pytest
from conftest import TELEGRAM_CHAT, Recorder, answer

from sb_notify import Dispatcher, Press, receive_telegram
from sb_notify.event import SETTLED_ACTION
from sb_notify.presses import (
    DONE_TEXT,
    FAILED_TEXT,
    REFUSED_TEXT,
    SETTLED_TEXT,
    UNKNOWN_TEXT,
    Outcome,
    telegram_press,
)
from sb_notify.sinks.base import DeliveryError
from sb_notify.sinks.telegram import ANSWER_LIMIT, TelegramSink

pytestmark = pytest.mark.usefixtures("telegram_token")

OWNER = "111"
STRANGER = "999"
OK = httpx.Response(200, json={"ok": True, "result": True})


def _update(data: Any = "trd.run|NFLX", user: Any = OWNER, **query: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": "cbq-1",
        "from": {"id": int(user) if isinstance(user, str) else user},
        "message": {"message_id": 42, "chat": {"id": int(TELEGRAM_CHAT), "type": "private"}},
        "data": data,
    }
    body.update(query)
    return {"update_id": 7, "callback_query": body}


def _press(action_id: str | None = "trd.run", user: str = OWNER) -> Press:
    return Press(
        platform="telegram",
        action_id=action_id,
        payload="NFLX",
        user_id=user,
        chat_id=TELEGRAM_CHAT,
        message_ref="42",
        press_ref="cbq-1",
    )


def _calls(recorder: Recorder) -> list[tuple[str, dict[str, Any]]]:
    return [
        (request.url.path.rsplit("/", 1)[-1], json.loads(request.content))
        for request in recorder.requests
    ]


class TestTelegramPress:
    def test_reads_a_callback_query(self) -> None:
        assert telegram_press(_update()) == _press()

    def test_not_a_press(self) -> None:
        assert telegram_press({"update_id": 1, "message": {"text": "/run NFLX"}}) is None
        assert telegram_press({"callback_query": "x"}) is None

    @pytest.mark.parametrize("field", ["id", "from"])
    def test_press_without_id_or_sender_is_ignored(self, field: str) -> None:
        update = _update()
        del update["callback_query"][field]
        assert telegram_press(update) is None

    @pytest.mark.parametrize("data", [None, "", "not data", 5])
    def test_foreign_data_reads_as_no_action(self, data: Any) -> None:
        press = telegram_press(_update(data=data))
        assert press is not None and press.action_id is None and press.payload == ""

    def test_message_may_be_missing(self) -> None:
        update = _update()
        del update["callback_query"]["message"]
        press = telegram_press(update)
        assert press is not None and press.chat_id is None and press.message_ref is None


class TestDispatcher:
    def _dispatcher(
        self, handler: Any = lambda press: f"queued: let {press.payload} run"
    ) -> Dispatcher:
        dispatcher = Dispatcher()
        dispatcher.on("trd.run", handler, allowed_users={int(OWNER)})
        return dispatcher

    def test_runs_the_handler_and_returns_its_line(self) -> None:
        result = self._dispatcher().dispatch(_press())
        assert result.outcome is Outcome.DONE and result.text == "queued: let NFLX run"

    def test_handler_returning_nothing_gets_a_tick(self) -> None:
        result = self._dispatcher(lambda press: None).dispatch(_press())
        assert result.text == DONE_TEXT

    def test_prefix_takes_children_and_longest_wins(self) -> None:
        seen: list[str] = []
        dispatcher = Dispatcher()
        dispatcher.on("trd", lambda p: seen.append("trd"), allowed_users=[OWNER])
        dispatcher.on("trd.run", lambda p: seen.append("run"), allowed_users=[OWNER])
        dispatcher.dispatch(_press("trd.run.now"))
        dispatcher.dispatch(_press("trd.keep"))
        dispatcher.dispatch(_press("trd.runner"))  # not under trd.run
        assert seen == ["run", "trd", "trd"]

    def test_stranger_is_refused_and_the_handler_never_runs(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        called: list[Press] = []
        dispatcher = self._dispatcher(lambda press: called.append(press))
        with caplog.at_level(logging.WARNING, logger="sb_notify"):
            result = dispatcher.dispatch(_press(user=STRANGER))
        assert result.outcome is Outcome.REFUSED and result.text == REFUSED_TEXT
        assert called == []
        assert "user 999 is not allowed" in caplog.text

    @pytest.mark.parametrize("action_id", ["mt.motw", None])
    def test_unhandled_or_unreadable_is_unknown(self, action_id: str | None) -> None:
        result = self._dispatcher().dispatch(_press(action_id))
        assert result.outcome is Outcome.UNKNOWN and result.text == UNKNOWN_TEXT

    def test_failing_handler_is_logged_by_type_only(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        def boom(press: Press) -> str:
            raise RuntimeError("secret detail")

        with caplog.at_level(logging.ERROR, logger="sb_notify"):
            result = self._dispatcher(boom).dispatch(_press())
        assert result.outcome is Outcome.FAILED and result.text == FAILED_TEXT
        assert "RuntimeError" in caplog.text and "secret detail" not in caplog.text

    def test_settled_button_goes_nowhere(self) -> None:
        result = self._dispatcher().dispatch(_press(SETTLED_ACTION))
        assert result.outcome is Outcome.SETTLED and result.text == SETTLED_TEXT

    def test_registration_rules(self) -> None:
        dispatcher = self._dispatcher()
        with pytest.raises(ValueError, match="already"):
            dispatcher.on("trd.run", lambda p: None, allowed_users=[OWNER])
        with pytest.raises(ValueError, match="nobody"):
            dispatcher.on("trd.keep", lambda p: None, allowed_users=[])
        with pytest.raises(ValueError):
            dispatcher.on("not an id", lambda p: None, allowed_users=[OWNER])


class TestReceiveTelegram:
    def _receive(self, update: dict[str, Any], recorder: Recorder) -> Any:
        dispatcher = Dispatcher()
        dispatcher.on("trd.run", lambda p: "✅ queued: let NFLX run", allowed_users=[OWNER])
        return receive_telegram(update, dispatcher, TelegramSink(transport=recorder.transport))

    def test_done_press_is_answered_and_its_buttons_settled(self) -> None:
        recorder = answer(OK)
        result = self._receive(_update(), recorder)
        assert result.outcome is Outcome.DONE
        assert _calls(recorder) == [
            (
                "answerCallbackQuery",
                {"callback_query_id": "cbq-1", "text": "✅ queued: let NFLX run"},
            ),
            (
                "editMessageReplyMarkup",
                {
                    "chat_id": TELEGRAM_CHAT,
                    "message_id": 42,
                    "reply_markup": {
                        "inline_keyboard": [
                            [{"text": "✅ queued: let NFLX run", "callback_data": SETTLED_ACTION}]
                        ]
                    },
                },
            ),
        ]

    @pytest.mark.parametrize(
        ("update", "text"),
        [
            (_update(user=STRANGER), REFUSED_TEXT),
            (_update(data="mt.motw|1"), UNKNOWN_TEXT),
            (_update(data=SETTLED_ACTION), SETTLED_TEXT),
        ],
    )
    def test_other_outcomes_are_answered_and_buttons_kept(
        self, update: dict[str, Any], text: str
    ) -> None:
        recorder = answer(OK)
        self._receive(update, recorder)
        assert _calls(recorder) == [
            ("answerCallbackQuery", {"callback_query_id": "cbq-1", "text": text})
        ]

    def test_not_a_press_touches_nothing(self) -> None:
        recorder = answer(OK)
        assert self._receive({"update_id": 1, "message": {"text": "hi"}}, recorder) is None
        assert recorder.requests == []

    def test_a_show_only_handler_keeps_its_buttons(self) -> None:
        recorder = answer(OK)
        dispatcher = Dispatcher()
        dispatcher.on("trd.dots", lambda p: "sent", allowed_users=[OWNER], settle=False)
        sink = TelegramSink(transport=recorder.transport)
        result = receive_telegram(_update(data="trd.dots"), dispatcher, sink)
        assert result is not None and result.outcome is Outcome.DONE and not result.settle
        assert [method for method, _ in _calls(recorder)] == ["answerCallbackQuery"]

    def test_no_message_means_no_settling(self) -> None:
        recorder = answer(OK)
        update = _update()
        del update["callback_query"]["message"]
        self._receive(update, recorder)
        assert [method for method, _ in _calls(recorder)] == ["answerCallbackQuery"]

    def test_telegram_failures_do_not_undo_the_work(
        self, caplog: pytest.LogCaptureFixture, telegram_token: str
    ) -> None:
        recorder = answer(httpx.Response(400, json={"ok": False}))
        with caplog.at_level(logging.WARNING, logger="sb_notify"):
            result = self._receive(_update(), recorder)
        assert result.outcome is Outcome.DONE
        assert "could not answer" in caplog.text and "could not settle" in caplog.text
        assert telegram_token not in caplog.text and "api.telegram.org" not in caplog.text


class TestTelegramHelpers:
    def test_answer_text_is_cut_to_the_limit_and_optional(self) -> None:
        recorder = answer(OK)
        sink = TelegramSink(transport=recorder.transport)
        sink.answer_press("q", "x" * 500)
        sink.answer_press("q")
        (_, first), (_, second) = _calls(recorder)
        assert len(first["text"]) == ANSWER_LIMIT
        assert second == {"callback_query_id": "q"}

    def test_react_sets_and_clears(self) -> None:
        recorder = answer(OK)
        sink = TelegramSink(transport=recorder.transport)
        sink.react(TELEGRAM_CHAT, "42", "👀")
        sink.react(TELEGRAM_CHAT, "42", None)
        assert _calls(recorder) == [
            (
                "setMessageReaction",
                {
                    "chat_id": TELEGRAM_CHAT,
                    "message_id": 42,
                    "reaction": [{"type": "emoji", "emoji": "👀"}],
                },
            ),
            ("setMessageReaction", {"chat_id": TELEGRAM_CHAT, "message_id": 42, "reaction": []}),
        ]

    def test_provider_refusal_is_a_safe_delivery_error(self, telegram_token: str) -> None:
        recorder = answer(
            httpx.Response(200, json={"ok": False, "description": "REACTION_INVALID"})
        )
        with pytest.raises(DeliveryError) as raised:
            TelegramSink(transport=recorder.transport).react(TELEGRAM_CHAT, "42", "✅")
        assert telegram_token not in str(raised.value)
        assert not raised.value.retryable
