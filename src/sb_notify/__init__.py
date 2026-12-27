"""sb-notify: shared outbound notifications.

One call from any service, script or job; routing config decides whether it
goes to Slack, Discord, Telegram or email. Design: ``docs/design.md``.

Routed alerts, where the config picks the sinks::

    from sb_notify import notify
    notify(source="jt", kind="jt.disk", level="warn", title="Disk 91.5% used")

Events held during quiet hours go out with ``flush()`` (or the next
``notify()`` after the window).

Direct send, for destinations the application owns::

    from sb_notify import Event, get_sink
    get_sink("discord").send_event(webhook_url, Event(source="mt", title="Kick-off"))
"""

from __future__ import annotations

import logging

from sb_notify.config import Config, ConfigError, load_config
from sb_notify.event import Action, ActionStyle, Event, Level, MessageFormat, parse_callback_data
from sb_notify.flush import FlushResult, SinkFlush, flush
from sb_notify.presses import Dispatcher, Press, receive_telegram
from sb_notify.registry import get_sink
from sb_notify.router import (
    NotifyError,
    NotifyResult,
    NotifyStatus,
    SinkOutcome,
    SuppressReason,
    notify,
)
from sb_notify.sinks.base import (
    DeliveryError,
    DeliveryResult,
    InvalidDestinationError,
    NotificationConfigError,
    UnsupportedPlatformError,
)
from sb_notify.state import StateError, StateStore

__all__ = [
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
]

__version__ = "0.8.0"

# Library convention: the host app decides where logs go. Without this, a
# failed send with no logging configured hits Python's last-resort handler
# and prints to stderr on top of whatever the caller (e.g. the CLI) shows.
logging.getLogger("sb_notify").addHandler(logging.NullHandler())
