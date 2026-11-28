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

## Usage

Routing lives in a TOML file: an explicit path, else `$SB_NOTIFY_CONFIG`, else
`~/.config/sb-notify/config.toml`. Destinations are secrets, so the config
names only the environment variable that holds each one; it is read at send
time and never logged.

```toml
[sinks.slack-alerts]
type = "slack"
destination_env = "SB_NOTIFY_SLACK_ALERTS_WEBHOOK"

[sinks.slack-mt-invites]
type = "slack"
destination_env = "SB_NOTIFY_SLACK_MT_INVITES_WEBHOOK"

[[routes]]                                 # first match wins...
match = { kind = ["mt.invite_request"] }   # business events: route by kind
sinks = ["slack-mt-invites"]

[[routes]]
match = { level = ["warn", "error", "critical"] }
sinks = ["slack-alerts"]
# continue = true                          # ...unless a route says continue
```

Sink types and the environment each needs (besides its destination):

| `type` | Destination | Environment |
|---|---|---|
| `slack` | incoming webhook URL | none |
| `discord` | webhook URL | none |
| `telegram` | chat id or `@channel` | `TELEGRAM_BOT_TOKEN` |
| `email` | address(es), comma-separated | `RESEND_API_KEY`, `SB_NOTIFY_EMAIL_FROM` (sender on a Resend-verified domain) |

Email goes through Resend. On the free plan (100 a day, 3,000 a month, one
per recipient) a quota-exceeded answer is final and is not retried.

A route's `match` can test `kind`, `level` and `source` (lists) and `tags`
(every pair must match); an empty `match` takes everything. An event no route
matches is dropped, with a log line. `[defaults] fallback_sink = "<name>"`
gets one try when every routed sink failed.

```python
from sb_notify import notify

result = notify(source="jt", kind="jt.disk", level="warn", title="Disk 91.5% used")
notify(source="mt-backend", kind="mt.invite_request", level="info", title="New invite request")

result.status    # NotifyStatus.DELIVERED, FAILED or UNROUTED
result.outcomes  # per sink: delivered, attempts, safe error text
```

`notify` also takes an `Event`. It never raises by default: a bad config or a
dead webhook comes back as a `failed` result plus one log line on the
`sb_notify` logger. Pass `strict=True` to raise instead, and
`on_result=callback` to feed your own metrics.

## Development

```bash
uv sync --extra dev
uv run pytest            # coverage gate: 90%
uv run ruff check src tests && uv run ruff format --check src tests
uv run mypy              # strict
```

Requires Python 3.12+.
