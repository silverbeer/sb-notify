"""sb-notify: shared outbound notifications.

One call from any service, script or job; routing config decides whether it
goes to Slack, Discord, Telegram or email. Design: ``docs/design.md``.

Direct send, for destinations the application owns::

    from sb_notify import Event, get_sink
    get_sink("discord").send_event(webhook_url, Event(source="mt", title="Kick-off"))
"""

from __future__ import annotations

from sb_notify.event import Event, Level
from sb_notify.registry import get_sink
from sb_notify.sinks.base import (
    DeliveryError,
    DeliveryResult,
    InvalidDestinationError,
    NotificationConfigError,
    UnsupportedPlatformError,
)

__all__ = [
    "DeliveryError",
    "DeliveryResult",
    "Event",
    "InvalidDestinationError",
    "Level",
    "NotificationConfigError",
    "UnsupportedPlatformError",
    "__version__",
    "get_sink",
]

__version__ = "0.1.0"
