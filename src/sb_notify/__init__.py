"""sb-notify: shared outbound notifications.

One call from any service, script or job; routing config decides whether it
goes to Slack, Discord, Telegram or email. Design: ``docs/design.md``.
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__ = "0.1.0"
