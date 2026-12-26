# sb-notify: shared outbound notifications for SB services

**Status:** Reviewed 2026-11-28, open questions resolved (see "Decisions") · **Date:** 2026-11-28 · **Repo:** `silverbeer/sb-notify` (to be created) · **Label:** `NOTIFY`

## Problem

Every SB service that needs to tell a human something has built its own way of doing it. Telegram alone is sent from trd (13 files), cycle-runner, todo, gatekeeper (`tg.py`), po-agent (`po_chat.py`) and missing-table. Slack, Discord and email each have one-off code paths. Tooling that should alert has no path at all: `jt doctor` found disk at 91.5% and a failed k3s maintain run, and nobody was told.

Result: each new alert means new credentials plumbing, new escaping bugs, new retry logic, and destinations hard-coded per service.

## Goal

One call, from any SB service, script or scheduled job:

```python
from sb_notify import notify

notify(source="jt", level="warn", title="Disk 91.5% used", body="39 GB free", dedupe_key="jt:disk")
```

```bash
sb-notify send --source jt --level warn --title "Disk 91.5% used" --dedupe-key jt:disk
```

**Routing config decides where it goes**, not the caller: Slack, Discord, Telegram or email, chosen by level and source. Callers never name a platform, a chat id or a token.

**The library has two layers, and every SB service uses one of them:**
1. **Routed alerts:** `notify(Event)`. Ops and alerting traffic; config picks the sinks. Used by jt, cycle-runner, trd, agents and backends.
2. **Direct send:** `get_sink("discord").send(destination, message)`. For product notifications where the *app* owns the destination, such as an MT club's Discord webhook or a match-scraper result post. Same adapters, escaping, retry and secret-safe errors, but with no routing, dedupe or quiet hours. missing-table's dispatcher and match-scraper move onto this layer.

**Neutral by design:** the core has no SB-specific names, destinations or assumptions, so the same library and config model can be reused outside SB (for example at work, on Slack). SB specifics live only in config and secrets.

## Non-goals

- **Interactive bots, inbound.** Slack MOTW approval buttons, the gatekeeper approve/reject flow, po-chat and todo's Telegram bot read replies. Their *inbound* handling stays as it is. The *outbound* half is here: an event's `actions` are drawn as buttons per platform (SB-2322), and a callback button carries `action_id|payload` so whatever receives the press needs no sb-notify state to read it. The inbound half for Telegram is a library, not a process (SB-2323): Telegram allows one `getUpdates` poller per bot, so the app that owns the bot keeps polling and hands each update to `receive_telegram`, which checks the user allowlist, runs the app's handler for the `action_id`, answers the press and settles the buttons. Slack inbound (a Slack app with interactivity) is not built.
- **Per-tenant product routing.** Which club gets which message stays in missing-table's dispatcher, and so does push (FCM, APNs, web push). MT delivers its chat messages through sb-notify's direct-send layer.
- **Replacing Grafana alerting.** Metric and log alerts stay in Grafana (`sb-observability`). sb-notify is for events code already knows about.
- **Guaranteed delivery or a message queue.** v1 is best effort with retries. No broker. The only queue is the quiet-hours outbox, which holds events for one night (see "Quiet hours").

## What exists to build on

| Asset | Where | Use |
|---|---|---|
| `ChannelAdapter` contract: destination validation, `DeliveryResult`, `DeliveryError(retryable, retry_after)`, `classify_failure`, secret-safe errors | `missing-table/backend/notifications/adapters/base.py` | **Extract** as the sink contract. Already has no ties to the app (imports only httpx, os and the client libs). |
| Telegram, Slack and Discord adapters, plus a contract test suite | `missing-table/backend/notifications/adapters/*.py`, `tests/unit/test_notification_adapters.py` | **Port** as the first three sinks |
| `telegram-notify`, `discord-notify` | own repos | **Not used as dependencies** (decided in SB-1835): neither ships `py.typed`, both call module-level `httpx.post` (no injectable transport, so no URL redaction or mock transport), and `DiscordError` drops the HTTP status. The sinks call the APIs directly with httpx; the code they replaced was ~10 lines per platform. Telegram escaping matches `telegram_notify.escape` and a test pins it. |
| Resend email | `missing-table/backend/services/email_outbound.py` | Pattern for the **email sink** |

## Design

### Shape: a library plus a CLI, with no server

Every SB service is Python, so a library is the cheapest thing everyone can use. The CLI covers shell scripts, launchd and GitHub Actions. **No central HTTP gateway in v1:** a notifier running in the cluster can't report that the cluster is down. Each caller sends directly, so alerts keep working when other things break. A gateway can come later if a non-Python consumer appears.

```
caller ──notify(Event)──▶ Router ──(rules)──▶ [Sink: telegram:me]  ──▶ Telegram API
                                      ├──▶ [Sink: slack:alerts] ──▶ Slack
                                      └──▶ [Sink: email:me]     ──▶ Resend
                            ▲ dedupe / rate-limit (state file, optional)
```

### Event

| Field | Type | Notes |
|---|---|---|
| `source` | str, required | Service or job id: `jt`, `trd`, `cycle-runner`, `mt-backend` |
| `kind` | str, optional | What happened, dotted: `mt.invite_request`, `jt.disk`, `trd.order_failed`. Lets routes target one event type without the caller choosing a channel. |
| `level` | `info` \| `warn` \| `error` \| `critical` | Drives routing |
| `title` | str, required | One line. Sinks escape it per platform. |
| `body` | str, optional | Plain text. Sinks format and truncate it to platform limits. |
| `dedupe_key` | str, optional | Same key within the window means suppressed |
| `links` | list[(label, url)] | Run URLs, dashboards, tickets |
| `tags` | dict[str, str] | Free-form, e.g. `{"env": "prod"}`. Rules can match on them. |

### Sinks

A sink is one adapter plus one destination: `telegram:me`, `slack:alerts`, `discord:ops`, `email:me`. The contract is lifted from MT's `ChannelAdapter`, with `validate_destination`, `check_config` and `send` returning a `DeliveryResult`. v1 adapters are telegram, slack (incoming webhook), discord (webhook) and email (Resend). Adding a platform means writing a module and adding one registry line, as MT does today.

### Routing config

TOML, loaded from `$SB_NOTIFY_CONFIG` or else `~/.config/sb-notify/config.toml`. In k8s it comes from a ConfigMap.

**Slack is the primary alert channel** (decision 1). Discord carries product and community messaging (MT, match-scraper). Telegram stays available but isn't routed by default. Email is the fallback.

```toml
[sinks.slack-alerts]
type = "slack"
destination_env = "SB_NOTIFY_SLACK_ALERTS_WEBHOOK"   # destinations are secrets too

[sinks.slack-reports]
type = "slack"
destination_env = "SB_NOTIFY_SLACK_REPORTS_WEBHOOK"

[sinks.email-me]
type = "email"
destination_env = "SB_NOTIFY_EMAIL_TO"

[sinks.slack-mt-invites]
type = "slack"
destination_env = "SB_NOTIFY_SLACK_MT_INVITES_WEBHOOK"

[[routes]]                     # first match wins unless `continue = true`
match = { kind = ["mt.invite_request"] }   # business events: route by kind
sinks = ["slack-mt-invites"]

[[routes]]
match = { level = ["error", "critical", "warn"] }
sinks = ["slack-alerts"]

[[routes]]
match = { level = ["info"] }
sinks = ["slack-reports"]

[defaults]
fallback_sink = "email-me"     # used when every routed sink fails

[quiet_hours]                  # decision 3: nothing wakes anyone
start = "22:00"
end = "07:00"
timezone = "America/New_York"
levels = ["info", "warn", "error", "critical"]   # all levels held
digest = true                  # held events go out as one summary per sink at `end`
```

If no route matches, the event is dropped and a log line says so. An unknown sink name is a config error and fails at load time, not at send time.

### Secrets

The library reads **environment variables only**, following 12-factor. Each runtime fills them its own way:

| Runtime | How the env gets populated |
|---|---|
| Workstation, agents, launchd | `op run --env-file` against `op://agents/sb-notify/<field>` (the agents vault, read-only service account) |
| k8s (LKE, local k3s) | ExternalSecret from AWS Secrets Manager `sb-notify` |
| GitHub Actions | repo or org secrets |
| Lambda | env from Secrets Manager |

Tokens, webhook URLs and chat ids never appear in logs or exception text. This rule is inherited from MT `DeliveryError`.

### Delivery semantics

- **Fan-out** to every routed sink, independently. One failing sink doesn't block the others.
- **Retry** per sink when the error is retryable, using `classify_failure`: up to 3 attempts, honouring `retry_after`, then exponential backoff capped at about 30 s total, so a CLI call stays bounded.
- **Fallback:** if all routed sinks fail, try `fallback_sink` once.
- **Never raise into the caller by default.** `notify()` returns a `NotifyResult` with per-sink outcomes. A broken alert path must never crash the job it reports on. Use `strict=True` to raise instead, which is useful in tests and in the CLI's `--strict` mode.
- **CLI exit codes:** `0` delivered to at least one sink, or held for quiet hours · `1` all failed · `2` config or usage error · `3` suppressed (duplicate or rate-limited) · `4` unrouted (no route matched).

### Dedupe and rate limiting

```toml
[dedupe]
window = "1h"                  # default 1h; durations are <n>s, <n>m, <n>h or <n>d
# enabled = true

[rate_limit]
per_source_per_minute = 20     # default 20
# enabled = true

[state]
path = "~/.local/state/sb-notify/state.db"   # optional; relative paths are next to the config

[[routes]]
match = { source = ["jt"] }
sinks = ["slack-alerts"]
dedupe_window = "6h"           # overrides [dedupe] window for events this route takes
```

- `dedupe_key` + window (default 1 h, per route overridable) → suppress repeats. Only events with a `dedupe_key` are deduped, and the key alone identifies a repeat. When several routes match (`continue = true`), the first matched route with a `dedupe_window` sets it; `[dedupe] enabled = false` turns dedupe off everywhere. A suppressed repeat sends nothing, comes back `SUPPRESSED` with reason `duplicate` (CLI exit `3`), and is counted against the key so a later digest can say "repeated N times". Repeats don't extend the window: it runs from the last delivery.
- **A key is recorded only when the event reached at least one sink.** A send that failed everywhere must not suppress its own retry.
- A per-source rate cap (default 20 a minute) stops an alert storm from a loop. Over the cap the result is `SUPPRESSED` with reason `rate_limited`. Windows are fixed 60 s windows aligned to the epoch minute, which is atomic and cheap but lets up to twice the cap through across a window boundary. Only routed events that pass dedupe count towards the cap.
- `sb-notify test` / `deliver_to` bypass both; `sb-notify send --no-dedupe` / `notify(dedupe=False)` skips dedupe for one call.
- **State** lives in one SQLite file. Its path is `$SB_NOTIFY_STATE`, else `[state] path`, else `~/.local/state/sb-notify/state.db` (env > config > default, so a pod's mount wins over a shared ConfigMap). The file uses WAL mode, a busy timeout and one short `BEGIN IMMEDIATE` transaction per check, so concurrent CLI runs and services share it safely. The schema is versioned with SQLite's `user_version`; later tables are added as new migration steps (v2 added the quiet-hours outbox).
- **Fail open.** If the state file can't be opened or written (bad path, full disk, locked past the busy timeout), the event is sent without dedupe or rate limiting, and one warning is logged per state path per process. A broken state store must never silence an alert.
- Two processes sending the same new key at the same instant can both deliver: the check and the record are separate, because recording before the send would let a failed send suppress its retry.
- In stateless pods, dedupe works per process only unless a PVC-backed path is mounted. That's acceptable for v1, and the limit is documented.
- **Pruning.** Nothing else deletes dedupe or rate rows, so every flush (see "Quiet hours") deletes dedupe keys last sent more than twice the longest configured dedupe window ago (`[dedupe] window` or any route's `dedupe_window`), with a floor of 7 days, and rate-limit windows older than one hour. A key that old can never suppress anything again. Schedule `sb-notify flush` even without quiet hours if you want the file kept small.

### Quiet hours (v1, decision 3)

MT has no 24x7 support yet, so **no routed event of any level is delivered during quiet hours**, `critical` included.

```toml
[quiet_hours]
start = "22:00"                 # "HH:MM", 24-hour; end before start crosses midnight
end = "07:00"
timezone = "America/New_York"   # IANA name, the default; checked at load time
levels = ["info", "warn", "error", "critical"]   # the default: every level
digest = true                   # the default; false sends held events one by one
# enabled = true                # false keeps the table but holds nothing
```

Bad times, `start == end`, an unknown time zone or level, and unknown keys are config errors at load time.

- **The window is wall-clock time in `timezone`.** An instant is inside when its local time is in `[start, end)`. This is DST-correct by construction: the window always opens and closes at the configured local times, so it is 8 hours on the spring-forward night and 10 hours on the fall-back night (for 22:00 to 07:00 in New York). An `end` inside the spring-forward gap ends the window at the first instant after the gap.
- **Hold.** `notify()` runs its usual checks first (unrouted, dedupe, rate limit). If the event passes them, the clock is inside the window and its level is in `levels`, nothing is sent to its held (non-exempt) sinks. Instead one outbox row per held sink is written in one transaction. The row holds the event as JSON, the sink name, `held_at`, and copies of source, level, kind and dedupe key. It never holds a destination, because destinations are read from the environment at send time. When every routed sink is held, the result is `HELD` with `held_until` (`07:00 America/New_York`), and the CLI prints `held until 07:00 America/New_York` and exits `0`. When some sinks are exempt, those are sent now and the result is mixed: `DELIVERED` if any sink sent now (or the fallback) delivered, else `FAILED`, with `held_until` set and a `held = true` outcome for each held sink; the CLI prints held sinks on their own line and exits `0` because something was delivered or held (`--strict` still fails on a failed or fallback send). The fallback sink isn't involved in holding: it only gets a turn when every sink sent now fails, never because of held sinks. One log line per call still, with `held=<sinks>` added.
- **Per-route opt-out (0.2.0).** A route may set `quiet_hours = false` (default `true`; anything but a boolean is a config error), for community feeds that are meant to be live, such as tournament scores in a Discord channel. The hold decision is made **per sink**: inside the window, a sink reached *only* through matched routes with `quiet_hours = false` is sent now, and a sink reached through *any* matched route that keeps quiet hours is held. A sink named by both kinds of route is therefore held: the no-waking rule wins. `Config.routed_sinks(event)` returns each sink with its `exempt` flag; `resolve()` still returns just the names.
- **Dedupe while held.** A held event's `dedupe_key` is recorded when the event is held, as if it had been delivered (so a mixed event's key is recorded even if every sink sent now failed: it reached the outbox). Its repeats overnight are therefore `SUPPRESSED` (`duplicate`), not queued again, so an alert firing every five minutes all night leaves one outbox row per sink per dedupe window (about nine with the 1 h default), not a hundred, and the digest shows them as one line. Each suppressed repeat also increments a `repeats` counter on the newest held row for that key, and the digest shows it as `×N`. The count comes from the outbox, not from `dedupe.suppressed`, because that counter resets whenever a new dedupe window starts: an alert that keeps firing past its 1 h window is held again, and the digest merges those rows and their repeats into one line. One consequence is that a key held at 06:55 still suppresses a repeat at 07:10 (1 h window), because the morning digest already reported it.
- **Flush.** `sb_notify.flush()` / `sb-notify flush` does nothing while the window is active. Outside it, a flush:
  1. claims every unclaimed row in one `BEGIN IMMEDIATE` transaction (`UPDATE outbox SET claimed_by = <token>, claimed_at = now WHERE claimed_by IS NULL OR claimed_at <= now − 10 min`). Concurrent flushers, whether processes or threads, get disjoint sets, so no row is sent twice. A claim older than 10 minutes belongs to a flusher that died, and anyone may take it.
  2. groups the claimed rows by sink and sends each sink **one digest**. The digest is an `Event` (source `sb-notify`, kind `sb_notify.digest`, level = worst held level, title `Overnight digest: N events (22:00–07:00 America/New_York)`), so the sink formats and escapes it like any other event. Its body is grouped by source, with sources ordered by worst level and events within a source worst level first, one line each: level marker, title, `(kind)` and `×N` for merged repeats. If the formatted digest would exceed the sink's `message_limit`, trailing lines are replaced by `+M more`.
  3. sends with the router's retry rules (3 attempts, `retry_after`, backoff, one 30 s budget per flush). No fallback.
  4. **on success deletes the rows; on failure releases the claim** and keeps them, so a later flush retries. A sink removed from the config since the hold keeps its rows and fails the flush loudly. Nothing is dropped silently.
  5. prunes old dedupe and rate rows (see "Dedupe and rate limiting").

  With `digest = false` each held event is sent on its own, in the order held. A sink's first failure stops that sink, and its remaining rows wait for the next flush.
- **Triggers.** Both triggers are safe to run together because claims are atomic:
  - `sb-notify flush`, scheduled at `end` (launchd on workstations, a CronJob in k8s). Exit `0` when there was nothing to do (or the window is still active), or when every sink delivered. Exit `1` if any sink failed or the state store is unusable. Exit `2` for a config error.
  - any `notify()` made outside the window (when `[quiet_hours]` is configured) first checks the outbox, a cheap `COUNT(*)`, and flushes if it holds anything. That flush has its own retry budget. Its failure, or an exception inside it, is logged and never changes the caller's result.
- **Delivery is at least once per digest.** If a digest is sent but the rows can't then be deleted (the store broke mid-flush), the claim goes stale and the digest is sent again 10 minutes later. Sending a duplicate is preferred to losing the digest.
- **Escape hatch:** `notify(..., ignore_quiet_hours=True)` / `sb-notify send --ignore-quiet-hours` sends now. It is never the default. `deliver_to` / `sb-notify test` always send now: testing a sink is a deliberate act. The direct-send layer (`get_sink(...).send`) is not affected by design, because an app's product messages are the app's own business.
- **Store unavailable: send anyway (the one exception to "nothing wakes anyone").** If the outbox can't be written (the state file can't be opened, the disk is full, the lock is held past the busy timeout), a held event can't be kept. That leaves two choices: drop it silently, or send it now and risk waking someone. **sb-notify sends it**, to the routed sinks with the usual fallback, and logs a `WARNING` per event: `quiet hours could not be honoured (state store unavailable)`. The reasoning is the same as for failing open on dedupe: a broken state store must never silence an alert, and a lost alert is worse than an alert at 03:00. `sb-notify check` reports this state and exits `2` when quiet hours are on, so it shows up before the night does.
- **Durability:** the outbox must survive restarts, so quiet hours need a persistent state path. Workstations use the default SQLite file. In k8s, mount a small PVC at `$SB_NOTIFY_STATE`, shared by the CronJob that flushes, or held events die with the pod. A memory store (`StateStore.memory()`) still holds events, but they are lost when the process exits, and a warning is logged once per process on first use. sb-notify can't tell an ephemeral pod disk from a real one, so that case is caught only by documentation and `check`.

### Observability

Every send logs one structured line: source, level, sink names, outcome and latency, with no payload secrets. The library gets an optional `on_result` hook so services can emit their own metrics.

### Packaging

- Python ≥3.12, `uv`, ships `py.typed`. Installed as a git dependency, `sb-notify @ git+https://github.com/silverbeer/sb-notify`.
- `uv tool install` for the CLI on workstations.
- CI: pytest (≥90% coverage), ruff, mypy strict, plus an adapter contract test suite every sink must pass.

## Rollout

1. Repo, CI and branch protection. Commit this doc to `docs/design.md`.
2. Core: Event model, sink contract and the Slack, Discord and Telegram adapters ported from MT, with contract tests and the direct-send layer.
3. Router, config loading, secrets from env, fan-out, retry, fallback and `NotifyResult`.
4. CLI: `send`, `test <sink>`, `routes` (dry-run: "where would this event go?").
5. Email sink (Resend, `missingtable.com` sender).
6. Dedupe and rate limit (SQLite state).
7. Quiet hours: outbox, digest, `sb-notify flush`.
8. **First consumer:** a daily `jt doctor --notify` launchd job that sends only on warn or error.
9. **Refactor every service onto sb-notify as soon as the core ships** (decision 4): missing-table (dispatcher onto direct send, ops alerts onto `notify`), match-scraper (Discord onto direct send), cycle-runner, trd. One ticket per repo.

## Decisions (2026-11-28 review)

1. **Slack is the alert channel.** It's also used at work, and the same pattern should carry over there, so the core stays SB-neutral and Slack is a first-class sink. Telegram is supported but not routed by default.
2. **Email goes through one Resend account, free plan, one domain.** That domain is `missingtable.com` (already verified for MT), and alerts are sent from an address on it, e.g. `alerts@missingtable.com`. Free-plan quota (checked against Resend's docs when the sink was built, SB-1838): 100 emails a day (UTC) and 3,000 a month, each recipient counting as one email and inbound mail counting too. Over quota Resend answers HTTP 429 named `daily_quota_exceeded` or `monthly_quota_exceeded` and does not queue the message, so the sink treats those as **final**, not retryable: no retry can succeed before the window resets. Other 429s (rate limiting) and 5xx stay retryable. The per-source rate cap and email-as-fallback-only routing keep volume low.
3. **Quiet hours are in v1 and hold every level**, `critical` included. Nothing wakes anyone until MT has 24x7 support. Held events are delivered as a digest when the window ends.
4. **Every service moves to the shared model as soon as possible**, including missing-table's dispatcher (via the direct-send layer). MT's adapter copies get deleted once it's migrated.
5. **Discord is set up** and is used for messaging and for MT and match-scraper notifications (direct send), not for ops alerts.
6. **Business events are first-class (added 2026-11-28).** A new MT invite request must reach a Slack channel. Events carry a `kind` (`mt.invite_request`) and routes can match on it. MT's existing operator ping (`notifications/invite_request_alerts.py`, SB-1313, currently Discord/Telegram from env) becomes `notify(source="mt-backend", kind="mt.invite_request", level="info", ...)`. Quiet hours apply, so an overnight request shows up in the morning digest. Requester-typed fields keep their `@` defanging.

## Security notes

- **httpx logs request URLs at INFO**, and those URLs contain the Telegram bot token and webhook secret paths. sb-notify adds a filter to the `httpx` logger that cuts the URL down to `scheme://host/[redacted]`. It applies only while one of its own sinks is sending (tracked with a ContextVar), so host apps' own httpx logs are untouched. Contract tests capture DEBUG logs and assert that no secret appears.
- Webhook destinations are validated against anchored patterns (the SSRF guard), and redirects are never followed.
- Discord payloads set `allowed_mentions: {"parse": []}` in addition to defanging `@`.
