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

Repeats and storms are suppressed before anything is sent:

```toml
[dedupe]
window = "1h"                  # repeats of a dedupe_key within 1h are dropped (30s, 15m, 1h, 1d)

[rate_limit]
per_source_per_minute = 20     # per event source

[state]                        # optional; $SB_NOTIFY_STATE wins over it
path = "~/.local/state/sb-notify/state.db"

[[routes]]
match = { source = ["jt"] }
sinks = ["slack-alerts"]
dedupe_window = "6h"           # per-route override
```

Only events with a `dedupe_key` are deduped, and a key is recorded only once
the event reached a sink, so a failed send never blocks its retry. Both
checks keep their state in one SQLite file (`$SB_NOTIFY_STATE`, else
`[state] path`, else `~/.local/state/sb-notify/state.db`), safe to share
between processes. If that file can't be opened or written, events are sent
anyway and one warning is logged.

```python
from sb_notify import notify

result = notify(source="jt", kind="jt.disk", level="warn", title="Disk 91.5% used")
notify(source="mt-backend", kind="mt.invite_request", level="info", title="New invite request")

result.status    # NotifyStatus.DELIVERED, FAILED, UNROUTED or SUPPRESSED
result.reason    # SuppressReason.DUPLICATE or RATE_LIMITED when suppressed
result.outcomes  # per sink: delivered, attempts, safe error text
```

`notify` also takes an `Event`. It never raises by default: a bad config or a
dead webhook comes back as a `failed` result plus one log line on the
`sb_notify` logger. Pass `strict=True` to raise instead, and
`on_result=callback` to feed your own metrics.

## CLI

For shell scripts, launchd jobs and CI. Install it on a workstation with:

```bash
uv tool install git+https://github.com/silverbeer/sb-notify
```

```bash
sb-notify send --source jt --kind jt.disk --level warn --title "Disk 91.5% used" \
  --body "39 GB free" --link "Runbook=https://example.com/disk" --tag host=mini
df -h | sb-notify send --source jt --title "Disk report" --body -   # body from stdin
sb-notify send ... --json        # the NotifyResult as JSON
sb-notify send ... --strict      # exit 1 unless every routed sink delivered
sb-notify send ... --dedupe-key jt:disk --no-dedupe   # skip dedupe for this one send

sb-notify test slack-alerts      # a fixed test event to that one sink, ignoring routes,
                                 # dedupe and rate limits
sb-notify routes --source jt --level warn   # dry run: which sinks, and their env var names
sb-notify check                  # config valid? each destination env var set? sink config ok?
```

Every command takes `--config PATH`; the default is the same as `notify()`'s.
Output names sinks, types and environment variable *names*, never a
destination, token or env value. `routes` never sends and never reads a
destination.

| Exit | Meaning |
|---|---|
| 0 | delivered to at least one sink (`routes`, `check`: no problem found) |
| 1 | every sink failed (`test`: the sink failed) |
| 2 | config or usage error: bad config, invalid event, bad `--link`/`--tag`, unknown sink for `test`; for `check`, a missing env var or sink config |
| 3 | suppressed: a duplicate `--dedupe-key`, or the source is over its rate limit (the reason is printed, and in `--json`) |
| 4 | unrouted: no route matches the event |

### Secrets on a workstation (1Password)

Destinations and tokens live in the `agents` vault. Map each variable the
config names to its 1Password field in an env file that holds references,
not values:

```bash
# ~/.config/sb-notify/op.env
SB_NOTIFY_SLACK_ALERTS_WEBHOOK=op://agents/sb-notify/slack-alerts-webhook
TELEGRAM_BOT_TOKEN=op://agents/sb-notify/telegram-bot-token
```

`op run` resolves them into the environment of the one command it starts:

```bash
op run --env-file=$HOME/.config/sb-notify/op.env -- \
  sb-notify send --source jt --level warn --title "Disk 91.5% used"
op run --env-file=$HOME/.config/sb-notify/op.env -- sb-notify check
```

## Development

```bash
uv sync --extra dev
uv run pytest            # coverage gate: 90%
uv run ruff check src tests && uv run ruff format --check src tests
uv run mypy              # strict
```

Requires Python 3.12+.
