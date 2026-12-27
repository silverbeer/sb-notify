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
- **Buttons out, presses in elsewhere.** An event can carry follow-up buttons
  (`actions`), drawn per platform. Receiving a press is a separate, resident
  receiver (SB-2323); sending stays a plain function call.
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

A sink may set `format = "compact"` for a feed people read rather than an
alert someone acts on, such as tournament scores in a Discord channel. Events
there are two lines: no level marker, no `source · kind` footer, and the links
on the body's line. The default, `"full"`, is the alert layout. Discord, Slack
and Telegram have a compact layout; email always sends the full one.

```toml
[sinks.discord-scores]
type = "discord"
destination_env = "SB_NOTIFY_DISCORD_SCORES_WEBHOOK"
format = "compact"
```

```
**Queen City Mutiny FC Academy 0–5 IFA Academy**
U17 · Showcase · Group 12 · [Match](https://missingtable.com/?matchId=42)
```

`format = "feed"` is for a channel where posts arrive in bursts. On Discord
the title is plain with the event's `highlight` (a part of the title, such as
the score) in a code box, the body is small grey subtext, and an empty line
follows each post so posts that arrive together stay apart. Other platforms
send the compact layout.

```python
notify(
    source="mt-backend",
    kind="mt.match_final",
    title="⚽ IFA Academy 4–0 OV Toros",
    highlight="4–0",
    body="U17 AD · Showcase · Group 45",
    links=[("Match", url)],
)
```

```
⚽ IFA Academy `4–0` OV Toros
-# U17 AD · Showcase · Group 45 · [Match](https://missingtable.com/?matchId=42)
<zero-width space: the gap>
```

An app that already writes its own messages hands one over whole with
`message`. Every sink then sends those words, and the sink's `format` does
not apply; `title` still names the event (email subject, digest line, logs).
`message_format="html"` takes Telegram's HTML subset (b, i, u, s, code, pre,
a, blockquote): Telegram sends it as written, Slack and Discord get it
converted to their markup, and email gets an HTML part rebuilt from those
tags only. A formatted message past a platform's limit, or HTML Telegram
refuses to parse, goes as its plain text instead, cut with an ellipsis.

Two additions to that subset. `<hr>` on its own line marks a section break:
Telegram (which has no such tag) shows a blank line, Slack draws each section
as its own block with a divider between them and turns a first line that is
bold and nothing else into a header, Discord and plain text show a blank line,
and email keeps the rule. `<blockquote expandable>` is Telegram's collapsed
quote; elsewhere it is an ordinary quote.

```python
notify(
    source="trd",
    kind="trd.fill",
    title="Filled BUY NFLX",
    message="<b>FILLED</b> BUY NFLX 0.44 @ 64.98",
    message_format="html",
)
```

Follow-up buttons go in `actions`. A callback button carries its
`action_id` and `payload` back when pressed (`trd.run|NFLX`, 64 bytes at most,
Telegram's limit; `parse_callback_data` splits it again); a `url` button opens
a link. Telegram draws an inline keyboard, Slack a Block Kit actions block.
Discord and email have no buttons: a url action becomes a link there and a
callback action is left out, with a log line.

```python
from sb_notify import Action

notify(
    source="trd",
    kind="trd.target",
    title="NFLX hit its target",
    actions=[
        Action("Let it run", action_id="trd.run", payload="NFLX", style="primary"),
        Action("Sell", action_id="trd.sell", payload="NFLX", style="danger"),
        Action("Chart", url="https://example.com/chart/NFLX"),
    ],
)
```

Pressing a button needs something listening. Telegram allows one `getUpdates`
poller per bot, so sb-notify does not poll: the app that already polls its bot
(asking for `callback_query` updates) hands each update to `receive_telegram`.
It reads the press, refuses a user the handler does not allow, runs the
handler registered for the `action_id`, answers the press, and turns the
message's buttons into one that names what was done:

```python
from sb_notify import Dispatcher, receive_telegram
from sb_notify.sinks.telegram import TelegramSink

dispatcher = Dispatcher()
dispatcher.on("trd.run", lambda press: f"✅ let {press.payload} run", allowed_users={"123456789"})
receive_telegram(update, dispatcher, TelegramSink(token=bot_token))
```

`TelegramSink.react(chat_id, message_id, "👀")` marks a message as being
worked on (👍 when done; ✅ is not a reaction Telegram allows). Slack presses
need a Slack app with interactivity, which is not built yet.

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

result.status  # NotifyStatus.DELIVERED, FAILED, UNROUTED, SUPPRESSED or HELD
result.reason  # SuppressReason.DUPLICATE or RATE_LIMITED when suppressed
result.held_until  # "07:00 America/New_York" when held for quiet hours
result.outcomes  # per sink: delivered, held, attempts, safe error text
```

### Quiet hours

Nothing routed is delivered at night, `critical` included. Inside the window,
events are held in the state file's outbox and sent as **one digest per sink**
when it ends:

```toml
[quiet_hours]
start = "22:00"                 # 24-hour "HH:MM"; may cross midnight
end = "07:00"
timezone = "America/New_York"   # IANA name (default); DST handled
levels = ["info", "warn", "error", "critical"]   # default: all
digest = true                   # default; false sends held events one by one
# enabled = false               # keep the table, hold nothing
```

- A held event comes back `HELD` (CLI: `held until 07:00 America/New_York`,
  exit 0). Its `dedupe_key` is recorded right away, so repeats overnight are
  suppressed and show up in the digest as a repeat count instead of being
  queued.
- The digest is grouped by source, worst level first, one line per event, and
  cut to the platform's message limit with a `+M more` line.
- Held events go out at the first `sb-notify flush` or `notify()` call after
  the window, whichever comes first. Claims are atomic, so the two never
  double-send. A sink that fails keeps its events for the next flush.
- `notify(..., ignore_quiet_hours=True)` / `send --ignore-quiet-hours` sends
  now; `sb-notify test` always does.
- A route with `quiet_hours = false` opts out, for feeds meant to be live
  (see below).
- **If the state file is unusable, held events are sent anyway**, with a
  warning per event: a lost alert is worse than a woken human. `sb-notify
  check` flags this (exit 2).
- The window is checked against the time zone database. sb-notify depends on
  the `tzdata` package, which `zoneinfo` falls back to when the system has no
  `/usr/share/zoneinfo` (slim containers), so the config loads everywhere.

#### Real-time routes: `quiet_hours = false`

A community feed, such as tournament scores posted to a Discord channel,
should go out as it happens while ops alerts stay held overnight. Set
`quiet_hours = false` on its route (the default is `true`):

```toml
[sinks.discord-scores]
type = "discord"
destination_env = "SB_NOTIFY_DISCORD_SCORES_WEBHOOK"

[[routes]]
match = { kind = ["mt.tournament_score"] }
sinks = ["discord-scores"]
quiet_hours = false            # post scores live, even at 23:00
continue = true                # and let the ops routes below see the event too

[[routes]]
match = { level = ["warn", "error", "critical"] }
sinks = ["slack-alerts"]       # still held until 07:00
```

The decision is per sink. Inside the window, a sink reached **only** through
routes with `quiet_hours = false` is sent now; a sink reached through any route
that keeps quiet hours is held, even if an opted-out route also names it
(nothing wakes anyone unless every route to that sink says so). When an event
is sent to some sinks and held at others, the result is `DELIVERED` (or
`FAILED` if every sink sent now failed), `held_until` is set, and the held
sinks' outcomes have `held = true`. The fallback sink covers only the sinks
sent now. `sb-notify routes` marks each sink `now` or `held until 07:00
America/New_York` while the window is active, and `send` prints held sinks
on their own line and exits 0.

Schedule `sb-notify flush` at `end`, so the digest arrives even if nothing
else calls `notify()` that morning. It also prunes old dedupe and rate-limit
rows. On a workstation, with launchd (local time):

```xml
<!-- ~/Library/LaunchAgents/com.example.sb-notify-flush.plist -->
<plist version="1.0"><dict>
  <key>Label</key><string>com.example.sb-notify-flush</string>
  <key>ProgramArguments</key><array>
    <string>/opt/homebrew/bin/op</string><string>run</string>
    <string>--env-file=/Users/me/.config/sb-notify/op.env</string><string>--</string>
    <string>/Users/me/.local/bin/sb-notify</string><string>flush</string>
  </array>
  <key>StartCalendarInterval</key><dict>
    <key>Hour</key><integer>7</integer><key>Minute</key><integer>0</integer>
  </dict>
</dict></plist>
```

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.sb-notify-flush.plist
```

In Kubernetes, a CronJob in the window's time zone, sharing a PVC-backed state
file with the services that send:

```yaml
apiVersion: batch/v1
kind: CronJob
metadata:
  name: sb-notify-flush
spec:
  schedule: "0 7 * * *"
  timeZone: America/New_York
  concurrencyPolicy: Forbid
  jobTemplate:
    spec:
      template:
        spec:
          restartPolicy: OnFailure
          containers:
            - name: flush
              image: <an image with sb-notify installed>
              args: ["sb-notify", "flush"]
              env:
                - { name: SB_NOTIFY_CONFIG, value: /etc/sb-notify/config.toml }
                - { name: SB_NOTIFY_STATE, value: /var/lib/sb-notify/state.db }
              envFrom:
                - secretRef: { name: sb-notify }    # destinations, from ExternalSecret
              volumeMounts:
                - { name: config, mountPath: /etc/sb-notify }
                - { name: state, mountPath: /var/lib/sb-notify }
          volumes:
            - name: config
              configMap: { name: sb-notify }
            - name: state
              persistentVolumeClaim: { claimName: sb-notify-state }
```

**Quiet hours need a persistent state file.** In a pod without a PVC at
`$SB_NOTIFY_STATE`, the outbox lives on the container's disk and held events
are lost when the pod restarts. The CronJob must mount the *same* volume as
the senders. On a single-node cluster a `ReadWriteOnce` PVC is enough. SQLite
over a network filesystem is not supported.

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
sb-notify send ... --message '<b>Disk 83%</b><hr>78 GB free' --message-format html \
  --button 'Create ticket=https://linear.app/team/SB/new?title=Disk'   # pre-rendered + a link button
sb-notify send ... --dedupe-key jt:disk --no-dedupe   # skip dedupe for this one send

sb-notify test slack-alerts      # a fixed test event to that one sink, ignoring routes,
                                 # dedupe and rate limits
sb-notify routes --source jt --level warn   # dry run: which sinks, and their env var names
sb-notify check                  # config valid? env vars set? sink config ok? quiet hours?
                                 # state file usable?
sb-notify send ... --ignore-quiet-hours   # send now, even inside quiet hours
sb-notify flush                  # send what quiet hours held (schedule it at `end`)
```

Every command takes `--config PATH`; the default is the same as `notify()`'s.
Output names sinks, types and environment variable *names*, never a
destination, token or env value. `routes` never sends and never reads a
destination; with `[quiet_hours]` it also says whether the event would be held
right now.

| Exit | Meaning |
|---|---|
| 0 | delivered to at least one sink, or held for quiet hours (`routes`, `check`: no problem found; `flush`: nothing to do, or every sink delivered) |
| 1 | every sink failed (`test`: the sink failed; `flush`: any sink failed, or the state file is unusable) |
| 2 | config or usage error: bad config, invalid event, bad `--link`/`--tag`, unknown sink for `test`; for `check`, a missing env var or sink config, or quiet hours on with an unusable state file |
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

## Changelog

- **0.2.0**: per-route quiet-hours opt-out (`quiet_hours = false` on a route).
- **0.3.0**: `format = "compact"` on a sink: a two-line feed item for community channels.
- **0.4.0**: `format = "feed"` and `Event.highlight`: a compact item for a busy feed, with the highlight boxed, the body small and a gap after each post (Discord; other platforms send compact).
- **0.9.0**: `send --message`, `--message-format html` and `--button LABEL=URL` on the CLI: the pre-rendered message and link buttons the Python API already had (SB-2331).
- **0.1.0**: initial release: routed alerts, direct send, CLI, dedupe and rate
  limits, quiet hours with digest.

## Development

```bash
uv sync --extra dev
uv run pytest            # coverage gate: 90%
uv run ruff check src tests && uv run ruff format --check src tests
uv run mypy              # strict
```

Requires Python 3.12+.
