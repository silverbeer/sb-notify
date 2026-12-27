"""The `sb-notify` command: routed alerts from shell scripts, launchd and CI.

    sb-notify send --source jt --level warn --title "Disk 91.5% used"
    sb-notify test slack-alerts
    sb-notify routes --source jt --level warn
    sb-notify check
    sb-notify flush

Exit codes (docs/design.md, "Delivery semantics"):

    0  delivered to at least one sink, or held for quiet hours at any sink
       (`routes`/`check`: no problem found; `flush`: nothing to do, or every
       sink delivered)
    1  every sink failed, and none was held (`flush`: any sink failed, or the
       state store is unusable)
    2  config or usage error: bad config, invalid event, bad --link/--tag
    3  suppressed: a duplicate dedupe key, or the source is over its rate limit
    4  unrouted: no route matched the event

Output names sinks, types and destination env var names, never a
destination, a token or any env value: error text comes from `NotifyResult`,
which already holds only safe messages.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Sequence
from dataclasses import asdict
from typing import TextIO

from sb_notify import __version__
from sb_notify.config import (
    Config,
    ConfigError,
    DestinationError,
    QuietHoursConfig,
    RoutedSink,
    load_config,
)
from sb_notify.event import Action, Event, Level, MessageFormat
from sb_notify.flush import FlushResult, flush
from sb_notify.registry import get_sink
from sb_notify.router import NotifyResult, NotifyStatus, deliver_to, notify
from sb_notify.sinks.base import NotificationConfigError, UnsupportedPlatformError
from sb_notify.state import StateError, StateStore, state_path

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_SUPPRESSED = 3
EXIT_UNROUTED = 4

TEST_SOURCE = "sb-notify"
TEST_KIND = "sb_notify.test"

_LEVELS = [level.value for level in Level]


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI and return its exit code. The console script exits with it."""
    parser = _parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        # Usage errors (2), --help and --version (0): return, don't exit.
        return exc.code if isinstance(exc.code, int) else EXIT_USAGE
    if args.command is None:
        parser.print_help(sys.stderr)
        return EXIT_USAGE
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        return _error(str(exc))
    code: int = args.handler(args, config)
    return code


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sb-notify",
        description="Send routed notifications. Exit codes: 0 delivered or held, 1 all failed,"
        " 2 config or usage error, 3 suppressed (duplicate or rate limited), 4 unrouted.",
    )
    parser.add_argument("--version", action="version", version=f"sb-notify {__version__}")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")

    send = commands.add_parser("send", help="send an event wherever the config routes it")
    _event_arguments(send, title=True)
    send.add_argument("--body", help="message body; '-' reads it from stdin")
    send.add_argument(
        "--dedupe-key", help="repeats of this key within the dedupe window are suppressed"
    )
    send.add_argument(
        "--no-dedupe",
        action="store_true",
        help="skip the dedupe check for this send (rate limits still apply)",
    )
    send.add_argument(
        "--link",
        action="append",
        default=[],
        type=_link,
        metavar="LABEL=URL",
        help="a link to show with the event; repeatable",
    )
    send.add_argument(
        "--message",
        help=(
            "the whole message, already written; sinks send it as-is instead of "
            "laying out title/body/links ('-' reads it from stdin)"
        ),
    )
    send.add_argument(
        "--message-format",
        choices=[f.value for f in MessageFormat],
        default=MessageFormat.TEXT.value,
        help="what --message is written in: text, or Telegram's HTML subset (<hr> = section)",
    )
    send.add_argument(
        "--button",
        action="append",
        default=[],
        type=_link,
        metavar="LABEL=URL",
        help="a link button under the message (Slack, Telegram); repeatable",
    )
    send.add_argument(
        "--ignore-quiet-hours",
        action="store_true",
        help="send now even inside quiet hours (for a deliberate manual send)",
    )
    send.add_argument(
        "--strict",
        action="store_true",
        help="exit 1 unless every routed sink delivered (no failures, no fallback)",
    )
    send.add_argument("--json", action="store_true", help="print the result as JSON")
    _config_argument(send)
    send.set_defaults(handler=_send)

    test = commands.add_parser(
        "test", help="send a test event to one configured sink, ignoring routes"
    )
    test.add_argument("sink", metavar="SINK_NAME", help="a sink name from the config")
    _config_argument(test)
    test.set_defaults(handler=_test)

    routes = commands.add_parser(
        "routes", help="dry run: show where an event would go; sends nothing"
    )
    _event_arguments(routes, title=False)
    _config_argument(routes)
    routes.set_defaults(handler=_routes)

    check = commands.add_parser("check", help="validate the config and each sink's environment")
    _config_argument(check)
    check.set_defaults(handler=_check)

    flush_cmd = commands.add_parser(
        "flush",
        help="send events held during quiet hours (schedule it at the window's end)",
    )
    _config_argument(flush_cmd)
    flush_cmd.set_defaults(handler=_flush)
    return parser


def _event_arguments(parser: argparse.ArgumentParser, *, title: bool) -> None:
    parser.add_argument("--source", required=True, help="who is sending, e.g. jt")
    if title:
        parser.add_argument("--title", required=True, help="one-line summary")
    parser.add_argument("--kind", help="dotted event kind, e.g. jt.disk")
    parser.add_argument("--level", choices=_LEVELS, default=Level.INFO.value)
    parser.add_argument(
        "--tag",
        action="append",
        default=[],
        type=_tag,
        metavar="K=V",
        help="a tag routes can match on; repeatable",
    )


def _config_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--config",
        metavar="PATH",
        help="routing config (default: $SB_NOTIFY_CONFIG, else ~/.config/sb-notify/config.toml)",
    )


def _pair(value: str, form: str) -> tuple[str, str]:
    key, sep, rest = value.partition("=")
    if not sep or not key.strip() or not rest.strip():
        raise argparse.ArgumentTypeError(f"must look like {form}, got {value!r}")
    return key.strip(), rest.strip()


def _link(value: str) -> tuple[str, str]:
    return _pair(value, "LABEL=URL")


def _tag(value: str) -> tuple[str, str]:
    return _pair(value, "KEY=VALUE")


def _tags(pairs: list[tuple[str, str]]) -> dict[str, str]:
    tags: dict[str, str] = {}
    for key, value in pairs:
        if key in tags:
            raise ValueError(f"--tag {key} given more than once")
        tags[key] = value
    return tags


def _body(value: str | None, stdin: TextIO) -> str | None:
    if value != "-":
        return value
    text = stdin.read().rstrip("\n")
    return text or None


def _send(args: argparse.Namespace, config: Config) -> int:
    try:
        event = Event(
            source=args.source,
            title=args.title,
            level=args.level,
            kind=args.kind,
            body=_body(args.body, sys.stdin),
            dedupe_key=args.dedupe_key,
            links=tuple(args.link),
            tags=_tags(args.tag),
            message=_body(args.message, sys.stdin) if args.message else None,
            message_format=MessageFormat(args.message_format),
            actions=tuple(Action(label=label, url=url) for label, url in args.button),
        )
    except (TypeError, ValueError) as exc:
        return _error(f"invalid event: {exc}")
    result = notify(
        event,
        config=config,
        dedupe=not args.no_dedupe,
        ignore_quiet_hours=args.ignore_quiet_hours,
    )
    _report(result, as_json=args.json)
    if result.status is NotifyStatus.HELD:
        return EXIT_OK
    if result.status is NotifyStatus.UNROUTED:
        return EXIT_UNROUTED
    if result.status is NotifyStatus.SUPPRESSED:
        return EXIT_SUPPRESSED
    # Sinks held for quiet hours count as handled, like a fully held event.
    held = any(o.held for o in result.outcomes)
    if not result.delivered and not held:
        return EXIT_FAILED
    failed = [o for o in result.outcomes if (not o.delivered and not o.held) or o.used_fallback]
    if args.strict and failed:
        return EXIT_FAILED
    return EXIT_OK


def _test(args: argparse.Namespace, config: Config) -> int:
    event = Event(
        source=TEST_SOURCE,
        kind=TEST_KIND,
        level=Level.INFO,
        title="sb-notify test",
        body=f"Test message for sink {args.sink}. If you can read this, the sink works.",
    )
    try:
        result = deliver_to(args.sink, event, config=config)
    except ConfigError as exc:
        return _error(str(exc))
    _report(result, as_json=False)
    return EXIT_OK if result.delivered else EXIT_FAILED


def _routes(args: argparse.Namespace, config: Config) -> int:
    try:
        event = Event(
            source=args.source,
            title="sb-notify routes (dry run)",
            level=args.level,
            kind=args.kind,
            tags=_tags(args.tag),
        )
    except (TypeError, ValueError) as exc:
        return _error(f"invalid event: {exc}")
    targets = config.routed_sinks(event)
    if not targets:
        print("unrouted: no route matches this event")
        return EXIT_UNROUTED
    at = time.time()
    quiet = config.quiet_hours
    for target in targets:
        line = _describe(config, target.name)
        if target.exempt:
            line += "  quiet_hours=false"
        # Inside the window, say what this sink would do right now.
        if quiet is not None and quiet.active(at):
            held = quiet.holds(event.level, at) and not target.exempt
            line += f"  held until {quiet.until}" if held else "  now"
        print(line)
    fallback = config.fallback_sink
    if fallback and fallback not in {target.name for target in targets}:
        print(f"fallback: {_describe(config, fallback)}")
    if quiet is not None:
        print(f"quiet hours: {_would_hold(quiet, event.level, at, targets)}")
    return EXIT_OK


def _would_hold(
    quiet: QuietHoursConfig, level: Level, at: float, targets: tuple[RoutedSink, ...]
) -> str:
    if not quiet.enabled:
        return "off (enabled = false)"
    if not quiet.contains(at):
        return f"not held: outside {quiet.window} right now"
    if level not in quiet.levels:
        return f"not held: level {level} is not in quiet_hours.levels"
    held = sum(1 for target in targets if not target.exempt)
    if not held:
        return "not held: every route to these sinks has quiet_hours = false"
    if held < len(targets):
        return f"held right now at {held} of {len(targets)} sinks, until {quiet.until}"
    return f"held right now, until {quiet.until}"


def _check(args: argparse.Namespace, config: Config) -> int:
    where = config.path or "config"
    print(f"{where}: ok ({len(config.sinks)} sinks, {len(config.routes)} routes)")
    healthy = True
    for name, sink_config in config.sinks.items():
        # Only whether the variable is set: its value is a secret.
        try:
            sink_config.destination()
            env_state = "set"
        except DestinationError:
            env_state = "missing"
            healthy = False
        try:
            get_sink(sink_config.type).check_config()
            sink_state = "ok"
        except (NotificationConfigError, UnsupportedPlatformError) as exc:
            sink_state = f"error: {exc}"
            healthy = False
        print(
            f"{name}  {sink_config.type}  {sink_config.destination_env}={env_state}"
            f"  sink config {sink_state}"
        )
    quiet = config.quiet_hours
    if quiet is None:
        print("quiet hours: not configured")
    else:
        levels = ",".join(level.value for level in Level if level in quiet.levels)
        mode = "digest" if quiet.digest else "one by one"
        state = (
            "off (enabled = false)"
            if not quiet.enabled
            else ("now inside" if quiet.contains(time.time()) else "now outside")
        )
        print(f"quiet hours: {quiet.window}, levels {levels}, flush {mode}; {state}")
    if not _check_state(config):
        healthy = False
    return EXIT_OK if healthy else EXIT_USAGE


def _check_state(config: Config) -> bool:
    """Print the state store's health; False if quiet hours can't be honoured."""
    path = state_path(config.state_path)
    quiet_on = config.quiet_hours is not None and config.quiet_hours.enabled
    try:
        store = StateStore(path)
    except StateError as exc:
        print(f"state: {path} unavailable ({exc})")
        if quiet_on:
            print("state: quiet hours can't hold events; they would be sent at once")
        return not quiet_on
    try:
        held = store.outbox_size()
        print(f"state: {path} (persistent, schema v{store.version}, {held} held)")
    except StateError as exc:
        print(f"state: {path} unreadable ({exc})")
        return not quiet_on
    finally:
        store.close()
    return True


def _flush(args: argparse.Namespace, config: Config) -> int:
    result = flush(config=config)
    _report_flush(result)
    return EXIT_OK if result.ok else EXIT_FAILED


def _report_flush(result: FlushResult) -> None:
    if result.error:
        print(f"error: {result.error}")
        return
    if result.held_until:
        print(f"inside quiet hours until {result.held_until}: nothing flushed")
        return
    if not result.sinks:
        print("nothing to flush")
    for s in result.sinks:
        state = "ok" if s.delivered else "failed"
        line = (
            f"{s.sink}  {s.type}  {state}  events={s.events} sent={s.sent} attempts={s.attempts}"
        )
        if s.error:
            line += f"  {s.error}"
        print(line)


def _describe(config: Config, name: str) -> str:
    sink = config.sinks[name]
    return f"{name} -> {sink.type} (destination_env {sink.destination_env})"


def _report(result: NotifyResult, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(_as_json(result), indent=2))
        return
    if result.status is NotifyStatus.UNROUTED:
        print("unrouted: no route matches this event")
    if result.status is NotifyStatus.SUPPRESSED:
        print(f"suppressed: {result.reason}")
    if result.status is NotifyStatus.HELD:
        print(f"held until {result.held_until}")
    if result.error:
        print(f"error: {result.error}")
    for o in result.outcomes:
        if o.held:
            print(f"{o.sink}  {o.type}  held until {result.held_until}")
            continue
        state = "ok" if o.delivered else "failed"
        line = f"{o.sink}  {o.type}  {state}  attempts={o.attempts}"
        if o.used_fallback:
            line += "  (fallback)"
        if o.error:
            line += f"  {o.error}"
        print(line)


def _as_json(result: NotifyResult) -> dict[str, object]:
    return {
        "status": str(result.status),
        "delivered": result.delivered,
        "error": result.error,
        "reason": None if result.reason is None else str(result.reason),
        "held_until": result.held_until,
        "outcomes": [asdict(o) for o in result.outcomes],
    }


def _error(message: str) -> int:
    print(f"sb-notify: error: {message}", file=sys.stderr)
    return EXIT_USAGE


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
