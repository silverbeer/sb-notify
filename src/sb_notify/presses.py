"""Button presses coming back (SB-2323): the inbound half of `Event.actions`.

A press arrives wherever the platform delivers it — for Telegram, as a
`callback_query` update on the bot that sent the message. Telegram allows one
`getUpdates` poller per bot token (a second gets HTTP 409), so sb-notify does
not poll: the application that already polls its bot hands each update to
`receive_telegram`, which reads the press, checks who pressed it, runs the
handler the app registered for its `action_id`, and answers on Telegram.

    dispatcher = Dispatcher()
    dispatcher.on("trd.run", run_handler, allowed_users={"123456789"})
    receive_telegram(update, dispatcher, TelegramSink(token=token))

A handler gets a `Press` and returns the line to show for it ("queued: let
NFLX run"), or None for a plain tick. It is never called for a press from a
user it does not allow, nor for one whose action nobody registered.

Slack presses need a Slack app with interactivity (a request URL or Socket
Mode); that receiver is not built yet. `Press` and `Dispatcher` are
platform-neutral so it can reuse them.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

from sb_notify.event import SETTLED_ACTION, parse_callback_data
from sb_notify.sinks.base import DeliveryError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Press:
    """One button press, whatever platform it came from.

    `action_id` is None when the button's data is not one an Action wrote
    (an old keyboard, another tool's button): it is answered, never handled.
    `press_ref` is the platform's id for the press itself (Telegram's
    callback query id), which the answer must quote.
    """

    platform: str
    action_id: str | None
    payload: str
    user_id: str
    chat_id: str | None
    message_ref: str | None
    press_ref: str


class Outcome(StrEnum):
    DONE = "done"
    REFUSED = "refused"  # the user is not allowed this action
    UNKNOWN = "unknown"  # nobody handles this action (or it was unreadable)
    FAILED = "failed"  # the handler raised
    SETTLED = "settled"  # a button that already did its work


@dataclass(frozen=True)
class Result:
    outcome: Outcome
    # What to show the person who pressed: the handler's line, or a stock one.
    text: str
    # Whether the message's buttons should become one settled button.
    settle: bool = False


Handler = Callable[[Press], str | None]

REFUSED_TEXT = "Not allowed."
UNKNOWN_TEXT = "This button no longer does anything."
FAILED_TEXT = "That failed. Try again, or type the command."
SETTLED_TEXT = "Already done."
DONE_TEXT = "✓"


@dataclass(frozen=True)
class _Route:
    prefix: str
    handler: Handler
    allowed_users: frozenset[str]
    settle: bool


class Dispatcher:
    """Routes a press to the handler registered for its `action_id`.

    `on("trd.run", ...)` takes `trd.run` and anything under it (`trd.run.x`);
    the longest matching prefix wins. `allowed_users` are the platform's
    numeric user ids, as strings: a username can be changed and re-registered,
    so it is not identity. It is checked before the handler runs or the
    payload is read.

    `settle=False` is for a button that only shows something (a report, a
    list): it can be pressed again, so its buttons stay.
    """

    def __init__(self) -> None:
        self._routes: list[_Route] = []

    def on(
        self,
        prefix: str,
        handler: Handler,
        *,
        allowed_users: Iterable[str | int],
        settle: bool = True,
    ) -> None:
        parse_callback_data(prefix)  # the same dotted-identifier rule as action_id
        allowed = frozenset(str(user) for user in allowed_users)
        if not allowed:
            raise ValueError(f"handler for {prefix!r} allows nobody")
        if any(route.prefix == prefix for route in self._routes):
            raise ValueError(f"a handler for {prefix!r} is already registered")
        self._routes.append(_Route(prefix, handler, allowed, settle))

    def _route(self, action_id: str) -> _Route | None:
        matches = [
            route
            for route in self._routes
            if action_id == route.prefix or action_id.startswith(route.prefix + ".")
        ]
        return max(matches, key=lambda route: len(route.prefix), default=None)

    def dispatch(self, press: Press) -> Result:
        if press.action_id == SETTLED_ACTION:
            return Result(Outcome.SETTLED, SETTLED_TEXT)
        route = None if press.action_id is None else self._route(press.action_id)
        if route is None:
            logger.info("%s press of an unhandled action %r", press.platform, press.action_id)
            return Result(Outcome.UNKNOWN, UNKNOWN_TEXT)
        if press.user_id not in route.allowed_users:
            logger.warning(
                "%s press of %s refused: user %s is not allowed",
                press.platform,
                press.action_id,
                press.user_id,
            )
            return Result(Outcome.REFUSED, REFUSED_TEXT)
        try:
            text = route.handler(press)
        except Exception as exc:
            # The type only: an app's exception text can hold anything.
            logger.error("handler for %s failed: %s", press.action_id, type(exc).__name__)
            return Result(Outcome.FAILED, FAILED_TEXT)
        return Result(Outcome.DONE, text or DONE_TEXT, settle=route.settle)


def _ref(value: object) -> str | None:
    return None if value is None or isinstance(value, bool) else str(value)


def telegram_press(update: Mapping[str, Any]) -> Press | None:
    """The press in a Telegram update; None when the update is not one.

    The message may be "inaccessible" (older than Telegram keeps it for
    bots); its chat and id are still there, and that is all this reads.
    """
    query = update.get("callback_query")
    if not isinstance(query, Mapping):
        return None
    press_ref = _ref(query.get("id"))
    sender = query.get("from")
    user_id = _ref(sender.get("id")) if isinstance(sender, Mapping) else None
    if press_ref is None or user_id is None:
        return None
    message = query.get("message")
    chat_id = message_ref = None
    if isinstance(message, Mapping):
        chat = message.get("chat")
        chat_id = _ref(chat.get("id")) if isinstance(chat, Mapping) else None
        message_ref = _ref(message.get("message_id"))
    data = query.get("data")
    try:
        action_id, payload = parse_callback_data(data if isinstance(data, str) else "")
    except ValueError:
        action_id, payload = None, ""
    return Press(
        platform="telegram",
        action_id=action_id,
        payload=payload,
        user_id=user_id,
        chat_id=chat_id,
        message_ref=message_ref,
        press_ref=press_ref,
    )


class PressAnswerer(Protocol):
    """What `receive_telegram` answers a press through. `TelegramSink` is one;
    an app with its own Telegram client can be another (raising DeliveryError
    on a failed call)."""

    def answer_press(self, press_ref: str, text: str | None = None) -> None: ...

    def settle_buttons(self, chat_id: str, message_ref: str, label: str) -> None: ...


def receive_telegram(
    update: Mapping[str, Any], dispatcher: Dispatcher, sink: PressAnswerer
) -> Result | None:
    """Handle one Telegram update if it is a button press; None if it is not.

    Then, on Telegram: the press is always answered (the button's spinner
    stops), with the result as a short notice; a DONE press of a settling
    handler also turns the message's buttons into one settled button that
    names the result, so the same action cannot be pressed twice by accident. A refused, unknown or
    failed press leaves the buttons as they were. A failed answer or edit is
    logged and does not undo the handler's work.
    """
    press = telegram_press(update)
    if press is None:
        return None
    result = dispatcher.dispatch(press)
    try:
        sink.answer_press(press.press_ref, result.text)
    except DeliveryError as exc:
        logger.warning("could not answer a Telegram press: %s", exc)
    if result.settle and press.chat_id and press.message_ref:
        try:
            sink.settle_buttons(press.chat_id, press.message_ref, result.text)
        except DeliveryError as exc:
            logger.warning("could not settle a Telegram keyboard: %s", exc)
    return result
