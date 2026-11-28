# sb-notify

Shared outbound notifications. One call from any service, script or job; a
routing config decides whether it goes to Slack, Discord, Telegram or email.

```python
from sb_notify import notify
notify(source="jt", kind="jt.disk", level="warn", title="Disk 91.5% used")
```

```bash
sb-notify send --source jt --kind jt.disk --level warn --title "Disk 91.5% used"
```

> Status: under construction. The API above is the target from
> [docs/design.md](docs/design.md); it lands over the tickets in the
> NOTIFY epic.

## What it is

- **Routed alerts** (`notify`): callers say *what happened*; config picks the
  channel, applies dedupe, rate limits and quiet hours.
- **Direct send**: the same channel adapters for app-owned destinations (a
  club's Discord webhook), with no routing.
- **Send-only.** Interactive bots (buttons, replies) are out of scope.
- **Org-neutral.** No destinations or org names in code: everything specific
  lives in config and environment variables.

## Development

```bash
uv sync --extra dev
uv run pytest            # coverage gate: 90%
uv run ruff check src tests && uv run ruff format --check src tests
uv run mypy              # strict
```

Requires Python 3.12+.
