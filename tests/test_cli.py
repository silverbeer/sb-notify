"""The sb-notify CLI: every subcommand, exit codes, parsing and secret safety.

Configs are real TOML files; sinks are stubs registered for the test, or a
real sink on a MockTransport, so nothing touches the network or the clock.
"""

from __future__ import annotations

import io
import json
import time
from collections.abc import Iterator
from pathlib import Path
from typing import ClassVar

import httpx
import pytest
from conftest import TELEGRAM_CHAT, TELEGRAM_TOKEN, answer

from sb_notify import Event, __version__, cli, registry, router
from sb_notify.sinks.base import DeliveryError, DeliveryResult, NotificationConfigError, Sink
from sb_notify.sinks.telegram import TelegramSink

SECRET_A = "dest-secret-a"
SECRET_B = "dest-secret-b"
SECRET_FB = "dest-secret-fb"
SECRETS = (SECRET_A, SECRET_B, SECRET_FB, "secret-a", "secret-b", "secret-fb")


class StubSink(Sink):
    """Records sends; each send pops the next scripted failure, if any."""

    id: ClassVar[str] = "stub"
    label: ClassVar[str] = "Stub"
    destination_pattern: ClassVar[str] = r"^dest-[a-z-]+$"
    destination_error: ClassVar[str] = "Stub destination must look like dest-x"
    message_limit: ClassVar[int] = 100

    def __init__(self, *failures: BaseException, config_error: str | None = None) -> None:
        super().__init__()
        self.failures = list(failures)
        self.config_error = config_error
        self.sent: list[tuple[str, Event]] = []

    def check_config(self) -> None:
        if self.config_error:
            raise NotificationConfigError(self.config_error)

    def format_event(self, event: Event) -> str:
        return event.title

    def send_event(self, destination: str, event: Event) -> DeliveryResult:
        self.sent.append((destination, event))
        if self.failures:
            raise self.failures.pop(0)
        return DeliveryResult()

    def _deliver(self, destination: str, content: str) -> DeliveryResult:  # pragma: no cover
        raise NotImplementedError

    def _deliver_formatted(
        self, destination: str, text: str
    ) -> DeliveryResult:  # pragma: no cover
        raise NotImplementedError


FINAL = DeliveryError("stub send failed: HTTP 404")

CONFIG = """
[sinks.a]
type = "stub-a"
destination_env = "SB_A"

[sinks.b]
type = "stub-b"
destination_env = "SB_B"

[sinks.fb]
type = "stub-fb"
destination_env = "SB_FB"

[[routes]]
match = { source = ["jt"], tags = { team = "ops" } }
sinks = ["a"]
continue = true

[[routes]]
match = { source = ["jt"] }
sinks = ["b"]

[defaults]
fallback_sink = "fb"
"""


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    router.clear_config_cache()
    monkeypatch.setenv("SB_A", SECRET_A)
    monkeypatch.setenv("SB_B", SECRET_B)
    monkeypatch.setenv("SB_FB", SECRET_FB)
    monkeypatch.delenv("SB_NOTIFY_CONFIG", raising=False)
    yield
    router.clear_config_cache()


@pytest.fixture
def cfg(tmp_path: Path) -> str:
    path = tmp_path / "config.toml"
    path.write_text(CONFIG)
    return str(path)


@pytest.fixture
def sinks(monkeypatch: pytest.MonkeyPatch) -> dict[str, StubSink]:
    made = {"a": StubSink(), "b": StubSink(), "fb": StubSink()}
    for name, sink in made.items():
        monkeypatch.setitem(registry._sinks, f"stub-{name}", sink)
    return made


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = cli.main(list(argv))
    out, err = capsys.readouterr()
    for secret in SECRETS:
        assert secret not in out + err
    return code, out, err


def send(capsys: pytest.CaptureFixture[str], cfg: str, *extra: str) -> tuple[int, str, str]:
    return run(capsys, "send", "--source", "jt", "--title", "Disk full", "--config", cfg, *extra)


class TestSend:
    def test_delivered_exits_0_with_a_line_per_sink(
        self, capsys: pytest.CaptureFixture[str], cfg: str, sinks: dict[str, StubSink]
    ) -> None:
        code, out, _ = send(capsys, cfg, "--tag", "team=ops", "--level", "warn")
        assert code == cli.EXIT_OK
        assert out.splitlines() == ["a  stub-a  ok  attempts=1", "b  stub-b  ok  attempts=1"]
        assert sinks["a"].sent[0][0] == SECRET_A
        event = sinks["a"].sent[0][1]
        assert event.level == "warn"
        assert dict(event.tags) == {"team": "ops"}

    def test_event_fields_pass_through(
        self, capsys: pytest.CaptureFixture[str], cfg: str, sinks: dict[str, StubSink]
    ) -> None:
        code, _, _ = send(
            capsys,
            cfg,
            "--kind",
            "jt.disk",
            "--body",
            "39 GB free",
            "--dedupe-key",
            "jt:disk",
            "--link",
            "Runbook=https://example.com/a=b",
            "--link",
            "Grafana=https://example.com/g",
        )
        assert code == cli.EXIT_OK
        event = sinks["b"].sent[0][1]
        assert event.kind == "jt.disk"
        assert event.body == "39 GB free"
        assert event.dedupe_key == "jt:disk"
        assert event.links == (
            ("Runbook", "https://example.com/a=b"),
            ("Grafana", "https://example.com/g"),
        )

    def test_message_and_buttons_pass_through(
        self, capsys: pytest.CaptureFixture[str], cfg: str, sinks: dict[str, StubSink]
    ) -> None:
        code, _, _ = send(
            capsys,
            cfg,
            "--message",
            "<b>Disk 83%</b><hr>78 GB free",
            "--message-format",
            "html",
            "--button",
            "Create ticket=https://linear.app/team/SB/new?title=a+b&labels=adhoc",
            "--button",
            "Runbook=https://example.com/r",
        )
        assert code == cli.EXIT_OK
        event = sinks["b"].sent[0][1]
        assert event.message == "<b>Disk 83%</b><hr>78 GB free"
        assert event.message_format == "html"
        assert [(a.label, a.url) for a in event.actions] == [
            ("Create ticket", "https://linear.app/team/SB/new?title=a+b&labels=adhoc"),
            ("Runbook", "https://example.com/r"),
        ]

    def test_message_defaults_to_text_and_no_buttons(
        self, capsys: pytest.CaptureFixture[str], cfg: str, sinks: dict[str, StubSink]
    ) -> None:
        assert send(capsys, cfg)[0] == cli.EXIT_OK
        event = sinks["b"].sent[0][1]
        assert event.message is None
        assert event.actions == ()

    def test_message_dash_reads_stdin(
        self,
        capsys: pytest.CaptureFixture[str],
        cfg: str,
        sinks: dict[str, StubSink],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr("sys.stdin", io.StringIO("<b>hi</b>\n"))
        assert send(capsys, cfg, "--message", "-", "--message-format", "html")[0] == cli.EXIT_OK
        assert sinks["b"].sent[0][1].message == "<b>hi</b>"

    def test_button_that_is_not_a_url_exits_2(
        self, capsys: pytest.CaptureFixture[str], cfg: str, sinks: dict[str, StubSink]
    ) -> None:
        code, _, err = send(capsys, cfg, "--button", "Open=not-a-url")
        assert code == cli.EXIT_USAGE
        assert "url" in err

    def test_body_dash_reads_stdin(
        self,
        capsys: pytest.CaptureFixture[str],
        cfg: str,
        sinks: dict[str, StubSink],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr("sys.stdin", io.StringIO("line one\nline two\n"))
        assert send(capsys, cfg, "--body", "-")[0] == cli.EXIT_OK
        assert sinks["b"].sent[0][1].body == "line one\nline two"

    def test_empty_stdin_means_no_body(
        self,
        capsys: pytest.CaptureFixture[str],
        cfg: str,
        sinks: dict[str, StubSink],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr("sys.stdin", io.StringIO("\n"))
        assert send(capsys, cfg, "--body", "-")[0] == cli.EXIT_OK
        assert sinks["b"].sent[0][1].body is None

    def test_all_failed_exits_1_with_safe_errors(
        self, capsys: pytest.CaptureFixture[str], cfg: str, sinks: dict[str, StubSink]
    ) -> None:
        sinks["b"].failures = [FINAL]
        sinks["fb"].failures = [FINAL]
        code, out, _ = send(capsys, cfg)
        assert code == cli.EXIT_FAILED
        assert out.splitlines() == [
            "b  stub-b  failed  attempts=1  stub send failed: HTTP 404",
            "fb  stub-fb  failed  attempts=1  (fallback)  stub send failed: HTTP 404",
        ]

    def test_missing_destination_env_names_the_variable_only(
        self,
        capsys: pytest.CaptureFixture[str],
        cfg: str,
        sinks: dict[str, StubSink],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("SB_B")
        sinks["fb"].failures = [FINAL]
        code, out, _ = send(capsys, cfg)
        assert code == cli.EXIT_FAILED
        assert "environment variable SB_B is not set" in out

    def test_fallback_delivery_exits_0_unless_strict(
        self, capsys: pytest.CaptureFixture[str], cfg: str, sinks: dict[str, StubSink]
    ) -> None:
        sinks["b"].failures = [FINAL, FINAL]
        assert send(capsys, cfg)[0] == cli.EXIT_OK
        assert send(capsys, cfg, "--strict")[0] == cli.EXIT_FAILED

    def test_strict_fails_on_a_partial_failure(
        self, capsys: pytest.CaptureFixture[str], cfg: str, sinks: dict[str, StubSink]
    ) -> None:
        sinks["a"].failures = [FINAL]
        assert send(capsys, cfg, "--tag", "team=ops", "--strict")[0] == cli.EXIT_FAILED

    def test_strict_passes_when_everything_delivered(
        self, capsys: pytest.CaptureFixture[str], cfg: str, sinks: dict[str, StubSink]
    ) -> None:
        assert send(capsys, cfg, "--strict")[0] == cli.EXIT_OK

    def test_unrouted_exits_4(
        self, capsys: pytest.CaptureFixture[str], cfg: str, sinks: dict[str, StubSink]
    ) -> None:
        code, out, _ = run(capsys, "send", "--source", "other", "--title", "t", "--config", cfg)
        assert code == cli.EXIT_UNROUTED
        assert "unrouted" in out
        assert not any(sink.sent for sink in sinks.values())

    def test_unexpected_error_in_result_is_printed_and_exits_1(
        self, capsys: pytest.CaptureFixture[str], cfg: str, sinks: dict[str, StubSink]
    ) -> None:
        sinks["b"].failures = [RuntimeError(SECRET_B)]
        sinks["fb"].failures = [FINAL]
        code, out, _ = send(capsys, cfg)
        assert code == cli.EXIT_FAILED
        assert "unexpected RuntimeError" in out

    def test_result_level_error_is_printed(
        self,
        capsys: pytest.CaptureFixture[str],
        cfg: str,
        sinks: dict[str, StubSink],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def boom(*_args: object, **_kwargs: object) -> router.NotifyResult:
            return router.NotifyResult(router.NotifyStatus.FAILED, error="unexpected KeyError")

        monkeypatch.setattr(cli, "notify", boom)
        code, out, _ = send(capsys, cfg)
        assert code == cli.EXIT_FAILED
        assert out.strip() == "error: unexpected KeyError"

    def test_json_prints_the_result(
        self, capsys: pytest.CaptureFixture[str], cfg: str, sinks: dict[str, StubSink]
    ) -> None:
        sinks["b"].failures = [FINAL]
        code, out, _ = send(capsys, cfg, "--json")
        assert code == cli.EXIT_OK
        assert json.loads(out) == {
            "status": "delivered",
            "delivered": True,
            "error": None,
            "reason": None,
            "held_until": None,
            "outcomes": [
                {
                    "sink": "b",
                    "type": "stub-b",
                    "delivered": False,
                    "attempts": 1,
                    "error": "stub send failed: HTTP 404",
                    "used_fallback": False,
                    "held": False,
                },
                {
                    "sink": "fb",
                    "type": "stub-fb",
                    "delivered": True,
                    "attempts": 1,
                    "error": None,
                    "used_fallback": True,
                    "held": False,
                },
            ],
        }

    def test_json_unrouted(
        self, capsys: pytest.CaptureFixture[str], cfg: str, sinks: dict[str, StubSink]
    ) -> None:
        code, out, _ = run(
            capsys, "send", "--source", "x", "--title", "t", "--json", "--config", cfg
        )
        assert code == cli.EXIT_UNROUTED
        assert json.loads(out)["status"] == "unrouted"


class TestUsageErrors:
    @pytest.mark.parametrize("flag", ["--link", "--tag", "--button"])
    @pytest.mark.parametrize("value", ["noequals", "=value", "key=", " = "])
    def test_bad_pair_exits_2(
        self,
        capsys: pytest.CaptureFixture[str],
        cfg: str,
        sinks: dict[str, StubSink],
        flag: str,
        value: str,
    ) -> None:
        code, _, err = send(capsys, cfg, flag, value)
        assert code == cli.EXIT_USAGE
        assert f"argument {flag}" in err

    def test_duplicate_tag_exits_2(
        self, capsys: pytest.CaptureFixture[str], cfg: str, sinks: dict[str, StubSink]
    ) -> None:
        code, _, err = send(capsys, cfg, "--tag", "a=1", "--tag", "a=2")
        assert code == cli.EXIT_USAGE
        assert "--tag a given more than once" in err

    def test_invalid_event_exits_2(
        self, capsys: pytest.CaptureFixture[str], cfg: str, sinks: dict[str, StubSink]
    ) -> None:
        code, _, err = send(capsys, cfg, "--kind", "not a kind")
        assert code == cli.EXIT_USAGE
        assert "invalid event" in err
        assert not any(sink.sent for sink in sinks.values())

    def test_bad_level_exits_2(self, capsys: pytest.CaptureFixture[str], cfg: str) -> None:
        assert send(capsys, cfg, "--level", "loud")[0] == cli.EXIT_USAGE

    def test_missing_required_argument_exits_2(self, capsys: pytest.CaptureFixture[str]) -> None:
        code, _, err = run(capsys, "send", "--source", "jt")
        assert code == cli.EXIT_USAGE
        assert "--title" in err

    def test_no_command_prints_help_and_exits_2(self, capsys: pytest.CaptureFixture[str]) -> None:
        code, _, err = run(capsys)
        assert code == cli.EXIT_USAGE
        assert "usage: sb-notify" in err

    def test_missing_config_exits_2(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        missing = str(tmp_path / "nope.toml")
        code, _, err = run(capsys, "send", "--source", "jt", "--title", "t", "--config", missing)
        assert code == cli.EXIT_USAGE
        assert "config file not found" in err

    def test_invalid_config_exits_2(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        bad = tmp_path / "bad.toml"
        bad.write_text('[sinks.x]\ntype = "nosuch"\ndestination_env = "X"\n')
        code, _, err = run(capsys, "check", "--config", str(bad))
        assert code == cli.EXIT_USAGE
        assert "not a known sink type" in err

    def test_config_from_env_var(
        self,
        capsys: pytest.CaptureFixture[str],
        cfg: str,
        sinks: dict[str, StubSink],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("SB_NOTIFY_CONFIG", cfg)
        assert run(capsys, "send", "--source", "jt", "--title", "t")[0] == cli.EXIT_OK

    def test_version(self, capsys: pytest.CaptureFixture[str]) -> None:
        code, out, _ = run(capsys, "--version")
        assert code == cli.EXIT_OK
        assert out.strip() == f"sb-notify {__version__}"

    def test_help_exits_0(self, capsys: pytest.CaptureFixture[str]) -> None:
        code, out, _ = run(capsys, "routes", "--help")
        assert code == cli.EXIT_OK
        assert "--source" in out

    def test_suppressed_code(self) -> None:
        assert cli.EXIT_SUPPRESSED == 3


class TestTest:
    def test_sends_the_test_event_to_that_sink_only(
        self, capsys: pytest.CaptureFixture[str], cfg: str, sinks: dict[str, StubSink]
    ) -> None:
        code, out, _ = run(capsys, "test", "a", "--config", cfg)
        assert code == cli.EXIT_OK
        assert out.strip() == "a  stub-a  ok  attempts=1"
        assert not sinks["b"].sent
        assert not sinks["fb"].sent
        destination, event = sinks["a"].sent[0]
        assert destination == SECRET_A
        assert (event.source, event.kind, event.level) == ("sb-notify", "sb_notify.test", "info")

    def test_failure_exits_1_without_fallback(
        self, capsys: pytest.CaptureFixture[str], cfg: str, sinks: dict[str, StubSink]
    ) -> None:
        sinks["a"].failures = [FINAL]
        code, out, _ = run(capsys, "test", "a", "--config", cfg)
        assert code == cli.EXIT_FAILED
        assert "failed" in out
        assert not sinks["fb"].sent

    def test_unknown_sink_exits_2(
        self, capsys: pytest.CaptureFixture[str], cfg: str, sinks: dict[str, StubSink]
    ) -> None:
        code, _, err = run(capsys, "test", "nosuch", "--config", cfg)
        assert code == cli.EXIT_USAGE
        assert "no sink named 'nosuch'" in err


class TestRoutes:
    def test_lists_routed_sinks_and_fallback(
        self, capsys: pytest.CaptureFixture[str], cfg: str, sinks: dict[str, StubSink]
    ) -> None:
        code, out, _ = run(
            capsys, "routes", "--source", "jt", "--tag", "team=ops", "--config", cfg
        )
        assert code == cli.EXIT_OK
        assert out.splitlines() == [
            "a -> stub-a (destination_env SB_A)",
            "b -> stub-b (destination_env SB_B)",
            "fallback: fb -> stub-fb (destination_env SB_FB)",
        ]
        assert not any(sink.sent for sink in sinks.values())

    def test_never_reads_destinations(
        self,
        capsys: pytest.CaptureFixture[str],
        cfg: str,
        sinks: dict[str, StubSink],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        for env in ("SB_A", "SB_B", "SB_FB"):
            monkeypatch.delenv(env)
        assert run(capsys, "routes", "--source", "jt", "--config", cfg)[0] == cli.EXIT_OK

    def test_fallback_already_routed_is_not_repeated(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path, sinks: dict[str, StubSink]
    ) -> None:
        path = tmp_path / "c.toml"
        path.write_text(
            '[sinks.a]\ntype = "stub-a"\ndestination_env = "SB_A"\n'
            '[[routes]]\nsinks = ["a"]\n[defaults]\nfallback_sink = "a"\n'
        )
        code, out, _ = run(capsys, "routes", "--source", "x", "--config", str(path))
        assert code == cli.EXIT_OK
        assert out.splitlines() == ["a -> stub-a (destination_env SB_A)"]

    def test_unrouted_exits_4(
        self, capsys: pytest.CaptureFixture[str], cfg: str, sinks: dict[str, StubSink]
    ) -> None:
        code, out, _ = run(capsys, "routes", "--source", "other", "--config", cfg)
        assert code == cli.EXIT_UNROUTED
        assert "unrouted" in out

    def test_invalid_event_exits_2(
        self, capsys: pytest.CaptureFixture[str], cfg: str, sinks: dict[str, StubSink]
    ) -> None:
        code, _, err = run(capsys, "routes", "--source", "jt", "--kind", "1bad", "--config", cfg)
        assert code == cli.EXIT_USAGE
        assert "invalid event" in err


class TestCheck:
    def test_all_good_exits_0(
        self, capsys: pytest.CaptureFixture[str], cfg: str, sinks: dict[str, StubSink]
    ) -> None:
        code, out, _ = run(capsys, "check", "--config", cfg)
        assert code == cli.EXIT_OK
        lines = out.splitlines()
        assert lines[0].endswith(": ok (3 sinks, 2 routes)")
        assert lines[1:4] == [
            "a  stub-a  SB_A=set  sink config ok",
            "b  stub-b  SB_B=set  sink config ok",
            "fb  stub-fb  SB_FB=set  sink config ok",
        ]
        assert lines[4] == "quiet hours: not configured"
        assert lines[5].startswith("state: ")
        assert lines[5].endswith(" (persistent, schema v2, 0 held)")

    def test_missing_env_and_sink_config_exit_2(
        self,
        capsys: pytest.CaptureFixture[str],
        cfg: str,
        sinks: dict[str, StubSink],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("SB_B")
        sinks["fb"].config_error = "STUB_TOKEN is not set"
        code, out, _ = run(capsys, "check", "--config", cfg)
        assert code == cli.EXIT_USAGE
        assert "b  stub-b  SB_B=missing  sink config ok" in out
        assert "fb  stub-fb  SB_FB=set  sink config error: STUB_TOKEN is not set" in out

    def test_telegram_token_is_checked_never_printed(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        path = tmp_path / "tg.toml"
        path.write_text('[sinks.tg]\ntype = "telegram"\ndestination_env = "SB_TG"\n')
        monkeypatch.setenv("SB_TG", TELEGRAM_CHAT)
        monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
        code, out, _ = run(capsys, "check", "--config", str(path))
        assert code == cli.EXIT_USAGE
        assert "TELEGRAM_BOT_TOKEN is not set" in out

        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TELEGRAM_TOKEN)
        code, out, err = run(capsys, "check", "--config", str(path))
        assert code == cli.EXIT_OK
        assert TELEGRAM_TOKEN not in out + err
        assert TELEGRAM_CHAT not in out + err


class TestSecretSafety:
    """A real sink on a MockTransport: nothing printed holds the token or chat id."""

    @pytest.fixture
    def tg_cfg(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, telegram_token: str) -> str:
        path = tmp_path / "tg.toml"
        path.write_text(
            '[sinks.tg]\ntype = "telegram"\ndestination_env = "SB_TG"\n'
            '[[routes]]\nsinks = ["tg"]\n'
        )
        monkeypatch.setenv("SB_TG", TELEGRAM_CHAT)
        return str(path)

    def use(self, monkeypatch: pytest.MonkeyPatch, response: httpx.Response) -> None:
        sink = TelegramSink(transport=answer(response).transport)
        monkeypatch.setitem(registry._sinks, "telegram", sink)

    @pytest.mark.parametrize(
        ("response", "code"),
        [
            (httpx.Response(200, json={"ok": True, "result": {"message_id": 1}}), 0),
            (httpx.Response(400, json={"ok": False, "description": "chat not found"}), 1),
        ],
    )
    @pytest.mark.parametrize("command", ["send", "test", "routes", "check"])
    def test_no_secret_in_output(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tg_cfg: str,
        response: httpx.Response,
        code: int,
        command: str,
    ) -> None:
        self.use(monkeypatch, response)
        argv = {
            "send": ["send", "--source", "jt", "--title", "t", "--json"],
            "test": ["test", "tg"],
            "routes": ["routes", "--source", "jt"],
            "check": ["check"],
        }[command]
        result = cli.main([*argv, "--config", tg_cfg])
        out, err = capsys.readouterr()
        assert TELEGRAM_TOKEN not in out + err
        assert "tg-secret-token" not in out + err
        assert TELEGRAM_CHAT not in out + err
        if command in ("send", "test"):
            assert result == code


class TestSuppressed:
    def test_duplicate_exits_3_with_the_reason(
        self, capsys: pytest.CaptureFixture[str], cfg: str, sinks: dict[str, StubSink]
    ) -> None:
        assert send(capsys, cfg, "--dedupe-key", "jt:disk")[0] == cli.EXIT_OK
        code, out, _ = send(capsys, cfg, "--dedupe-key", "jt:disk")
        assert code == cli.EXIT_SUPPRESSED
        assert out.strip() == "suppressed: duplicate"
        assert len(sinks["a"].sent) == 0  # route a needs the team=ops tag
        assert len(sinks["b"].sent) == 1

    def test_json_includes_the_reason(
        self, capsys: pytest.CaptureFixture[str], cfg: str, sinks: dict[str, StubSink]
    ) -> None:
        send(capsys, cfg, "--dedupe-key", "jt:disk")
        code, out, _ = send(capsys, cfg, "--dedupe-key", "jt:disk", "--json")
        assert code == cli.EXIT_SUPPRESSED
        assert json.loads(out) == {
            "status": "suppressed",
            "delivered": False,
            "error": None,
            "reason": "duplicate",
            "held_until": None,
            "outcomes": [],
        }

    def test_no_dedupe_sends_again(
        self, capsys: pytest.CaptureFixture[str], cfg: str, sinks: dict[str, StubSink]
    ) -> None:
        send(capsys, cfg, "--dedupe-key", "jt:disk")
        code, _, _ = send(capsys, cfg, "--dedupe-key", "jt:disk", "--no-dedupe")
        assert code == cli.EXIT_OK
        assert len(sinks["b"].sent) == 2

    def test_rate_limited_exits_3(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
        sinks: dict[str, StubSink],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(time, "time", lambda: 1_000_020.0)  # no minute boundary mid-test
        path = tmp_path / "limited.toml"
        path.write_text(CONFIG + "\n[rate_limit]\nper_source_per_minute = 1\n")
        assert send(capsys, str(path))[0] == cli.EXIT_OK
        code, out, _ = send(capsys, str(path))
        assert code == cli.EXIT_SUPPRESSED
        assert out.strip() == "suppressed: rate_limited"

    def test_test_command_ignores_dedupe_and_rate_limit(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path, sinks: dict[str, StubSink]
    ) -> None:
        path = tmp_path / "limited.toml"
        path.write_text(CONFIG + "\n[rate_limit]\nper_source_per_minute = 1\n")
        for _ in range(3):
            assert run(capsys, "test", "a", "--config", str(path))[0] == cli.EXIT_OK
        assert len(sinks["a"].sent) == 3


NIGHT = 1_795_924_800.0  # 2026-11-28 23:00 America/New_York
MORNING = NIGHT + 8.5 * 3600  # 07:30 the next morning

QUIET = '\n[quiet_hours]\nstart = "22:00"\nend = "07:00"\n'


class TestQuietHours:
    @pytest.fixture
    def quiet_cfg(self, tmp_path: Path) -> str:
        path = tmp_path / "quiet.toml"
        path.write_text(CONFIG + QUIET)
        return str(path)

    def at(self, monkeypatch: pytest.MonkeyPatch, when: float) -> None:
        monkeypatch.setattr(time, "time", lambda: when)

    def test_clock_constants_are_new_york_times(self) -> None:
        import datetime as dt
        from zoneinfo import ZoneInfo

        ny = ZoneInfo("America/New_York")
        assert dt.datetime.fromtimestamp(NIGHT, ny).strftime("%H:%M") == "23:00"
        assert dt.datetime.fromtimestamp(MORNING, ny).strftime("%H:%M") == "07:30"

    def test_send_at_night_is_held_and_exits_0(
        self,
        capsys: pytest.CaptureFixture[str],
        quiet_cfg: str,
        sinks: dict[str, StubSink],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self.at(monkeypatch, NIGHT)
        code, out, _ = send(capsys, quiet_cfg, "--level", "critical")
        assert code == cli.EXIT_OK
        assert out.strip() == "held until 07:00 America/New_York"
        assert not any(sink.sent for sink in sinks.values())

    def test_json_shows_held(
        self,
        capsys: pytest.CaptureFixture[str],
        quiet_cfg: str,
        sinks: dict[str, StubSink],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self.at(monkeypatch, NIGHT)
        code, out, _ = send(capsys, quiet_cfg, "--json")
        assert code == cli.EXIT_OK
        assert json.loads(out) == {
            "status": "held",
            "delivered": False,
            "error": None,
            "reason": None,
            "held_until": "07:00 America/New_York",
            "outcomes": [],
        }

    def test_ignore_quiet_hours_sends_now(
        self,
        capsys: pytest.CaptureFixture[str],
        quiet_cfg: str,
        sinks: dict[str, StubSink],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self.at(monkeypatch, NIGHT)
        code, out, _ = send(capsys, quiet_cfg, "--ignore-quiet-hours")
        assert code == cli.EXIT_OK
        assert out.strip() == "b  stub-b  ok  attempts=1"

    def test_test_command_ignores_quiet_hours(
        self,
        capsys: pytest.CaptureFixture[str],
        quiet_cfg: str,
        sinks: dict[str, StubSink],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self.at(monkeypatch, NIGHT)
        assert run(capsys, "test", "a", "--config", quiet_cfg)[0] == cli.EXIT_OK
        assert len(sinks["a"].sent) == 1

    def test_flush_sends_the_digest(
        self,
        capsys: pytest.CaptureFixture[str],
        quiet_cfg: str,
        sinks: dict[str, StubSink],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self.at(monkeypatch, NIGHT)
        send(capsys, quiet_cfg, "--title", "one")
        send(capsys, quiet_cfg, "--title", "two")
        code, out, _ = run(capsys, "flush", "--config", quiet_cfg)
        assert code == cli.EXIT_OK
        assert out.strip() == "inside quiet hours until 07:00 America/New_York: nothing flushed"
        assert not sinks["b"].sent

        self.at(monkeypatch, MORNING)
        code, out, _ = run(capsys, "flush", "--config", quiet_cfg)
        assert code == cli.EXIT_OK
        assert out.strip() == "b  stub-b  ok  events=2 sent=2 attempts=1"
        ((_destination, digest),) = sinks["b"].sent
        assert digest.kind == "sb_notify.digest"
        assert digest.title.startswith("Overnight digest: 2 events")

        code, out, _ = run(capsys, "flush", "--config", quiet_cfg)
        assert code == cli.EXIT_OK
        assert out.strip() == "nothing to flush"

    def test_flush_failure_exits_1(
        self,
        capsys: pytest.CaptureFixture[str],
        quiet_cfg: str,
        sinks: dict[str, StubSink],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self.at(monkeypatch, NIGHT)
        send(capsys, quiet_cfg)
        self.at(monkeypatch, MORNING)
        sinks["b"].failures = [FINAL]
        code, out, _ = run(capsys, "flush", "--config", quiet_cfg)
        assert code == cli.EXIT_FAILED
        assert out.strip() == (
            "b  stub-b  failed  events=1 sent=0 attempts=1  stub send failed: HTTP 404"
        )

    def test_flush_with_broken_state_exits_1(
        self,
        capsys: pytest.CaptureFixture[str],
        quiet_cfg: str,
        sinks: dict[str, StubSink],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        blocker = tmp_path / "blocker"
        blocker.write_text("")
        monkeypatch.setenv("SB_NOTIFY_STATE", str(blocker / "state.db"))
        code, out, _ = run(capsys, "flush", "--config", quiet_cfg)
        assert code == cli.EXIT_FAILED
        assert out.startswith("error: cannot create state dir")

    def test_flush_with_bad_config_exits_2(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        code, _, err = run(capsys, "flush", "--config", str(tmp_path / "none.toml"))
        assert code == cli.EXIT_USAGE
        assert "config file not found" in err

    @pytest.mark.parametrize(
        ("when", "extra", "line"),
        [
            (NIGHT, [], "quiet hours: held right now, until 07:00 America/New_York"),
            (MORNING, [], "quiet hours: not held: outside 22:00\u201307:00 America/New_York"
             " right now"),
        ],
    )  # fmt: skip
    def test_routes_says_whether_it_would_be_held(
        self,
        capsys: pytest.CaptureFixture[str],
        quiet_cfg: str,
        sinks: dict[str, StubSink],
        monkeypatch: pytest.MonkeyPatch,
        when: float,
        extra: list[str],
        line: str,
    ) -> None:
        self.at(monkeypatch, when)
        code, out, _ = run(capsys, "routes", "--source", "jt", "--config", quiet_cfg, *extra)
        assert code == cli.EXIT_OK
        assert out.splitlines()[-1] == line
        assert not any(sink.sent for sink in sinks.values())

    def test_routes_level_filter_and_disabled(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
        sinks: dict[str, StubSink],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self.at(monkeypatch, NIGHT)
        path = tmp_path / "levels.toml"
        path.write_text(CONFIG + QUIET + 'levels = ["info"]\n')
        out = run(capsys, "routes", "--source", "jt", "--level", "warn", "--config", str(path))[1]
        assert out.splitlines()[-1] == (
            "quiet hours: not held: level warn is not in quiet_hours.levels"
        )
        path.write_text(CONFIG + QUIET + "enabled = false\n")
        out = run(capsys, "routes", "--source", "jt", "--config", str(path))[1]
        assert out.splitlines()[-1] == "quiet hours: off (enabled = false)"

    def test_check_reports_quiet_hours_and_state(
        self,
        capsys: pytest.CaptureFixture[str],
        quiet_cfg: str,
        sinks: dict[str, StubSink],
        monkeypatch: pytest.MonkeyPatch,
        _state: Path,
    ) -> None:
        self.at(monkeypatch, NIGHT)
        send(capsys, quiet_cfg)
        code, out, _ = run(capsys, "check", "--config", quiet_cfg)
        assert code == cli.EXIT_OK
        assert out.splitlines()[-2:] == [
            "quiet hours: 22:00\u201307:00 America/New_York, levels info,warn,error,critical,"
            " flush digest; now inside",
            f"state: {_state} (persistent, schema v2, 1 held)",
        ]
        self.at(monkeypatch, MORNING)
        assert "; now outside" in run(capsys, "check", "--config", quiet_cfg)[1]

    def test_check_one_by_one_and_disabled(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path, sinks: dict[str, StubSink]
    ) -> None:
        path = tmp_path / "off.toml"
        path.write_text(CONFIG + QUIET + 'digest = false\nenabled = false\nlevels = ["info"]\n')
        out = run(capsys, "check", "--config", str(path))[1]
        assert (
            "quiet hours: 22:00\u201307:00 America/New_York, levels info,"
            " flush one by one; off (enabled = false)"
        ) in out

    def test_check_unusable_state_with_quiet_hours_exits_2(
        self,
        capsys: pytest.CaptureFixture[str],
        quiet_cfg: str,
        cfg: str,
        sinks: dict[str, StubSink],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        blocker = tmp_path / "blocker"
        blocker.write_text("")
        bad = blocker / "state.db"
        monkeypatch.setenv("SB_NOTIFY_STATE", str(bad))
        code, out, _ = run(capsys, "check", "--config", quiet_cfg)
        assert code == cli.EXIT_USAGE
        assert f"state: {bad} unavailable (cannot create state dir" in out
        assert "quiet hours can't hold events; they would be sent at once" in out
        # Without quiet hours the store only fails open: reported, not fatal.
        code, out, _ = run(capsys, "check", "--config", cfg)
        assert code == cli.EXIT_OK
        assert f"state: {bad} unavailable" in out

    def test_check_unreadable_state(
        self,
        capsys: pytest.CaptureFixture[str],
        quiet_cfg: str,
        sinks: dict[str, StubSink],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from sb_notify.state import StateError, StateStore

        def unreadable(self: StateStore) -> int:
            raise StateError("state read failed (OperationalError)")

        monkeypatch.setattr(StateStore, "outbox_size", unreadable)
        code, out, _ = run(capsys, "check", "--config", quiet_cfg)
        assert code == cli.EXIT_USAGE
        assert "unreadable (state read failed (OperationalError))" in out

    def test_flush_never_prints_secrets(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        telegram_token: str,
    ) -> None:
        path = tmp_path / "tg.toml"
        path.write_text(
            '[sinks.tg]\ntype = "telegram"\ndestination_env = "SB_TG"\n'
            '[[routes]]\nsinks = ["tg"]\n' + QUIET
        )
        monkeypatch.setenv("SB_TG", TELEGRAM_CHAT)
        failing = httpx.Response(400, json={"ok": False, "description": "chat not found"})
        sink = TelegramSink(transport=answer(failing).transport)
        monkeypatch.setitem(registry._sinks, "telegram", sink)
        self.at(monkeypatch, NIGHT)
        assert cli.main(["send", "--source", "jt", "--title", "t", "--config", str(path)]) == 0
        self.at(monkeypatch, MORNING)
        code = cli.main(["flush", "--config", str(path)])
        out, err = capsys.readouterr()
        assert code == cli.EXIT_FAILED
        assert "tg  telegram  failed" in out
        for secret in (TELEGRAM_TOKEN, "tg-secret-token", TELEGRAM_CHAT):
            assert secret not in out + err


# Route 1 (team=ops -> a) opts out of quiet hours; route 2 (-> b) keeps them.
MIXED = CONFIG.replace("continue = true\n", "continue = true\nquiet_hours = false\n") + QUIET
HELD_B = "b  stub-b  held until 07:00 America/New_York"


class TestPerRouteQuietHours:
    @pytest.fixture
    def mixed_cfg(self, tmp_path: Path) -> str:
        path = tmp_path / "mixed.toml"
        path.write_text(MIXED)
        return str(path)

    @pytest.fixture(autouse=True)
    def night(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(time, "time", lambda: NIGHT)

    def ops(self, capsys: pytest.CaptureFixture[str], cfg: str, *extra: str) -> tuple[int, str]:
        code, out, _ = send(capsys, cfg, "--tag", "team=ops", *extra)
        return code, out

    def test_routes_marks_each_sink_now_or_held(
        self, capsys: pytest.CaptureFixture[str], mixed_cfg: str, sinks: dict[str, StubSink]
    ) -> None:
        code, out, _ = run(
            capsys, "routes", "--source", "jt", "--tag", "team=ops", "--config", mixed_cfg
        )
        assert code == cli.EXIT_OK
        assert out.splitlines() == [
            "a -> stub-a (destination_env SB_A)  quiet_hours=false  now",
            "b -> stub-b (destination_env SB_B)  held until 07:00 America/New_York",
            "fallback: fb -> stub-fb (destination_env SB_FB)",
            "quiet hours: held right now at 1 of 2 sinks, until 07:00 America/New_York",
        ]
        assert not any(sink.sent for sink in sinks.values())

    def test_routes_outside_the_window_shows_only_the_opt_out(
        self,
        capsys: pytest.CaptureFixture[str],
        mixed_cfg: str,
        sinks: dict[str, StubSink],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(time, "time", lambda: MORNING)
        out = run(capsys, "routes", "--source", "jt", "--tag", "team=ops", "--config", mixed_cfg)
        assert out[1].splitlines()[:2] == [
            "a -> stub-a (destination_env SB_A)  quiet_hours=false",
            "b -> stub-b (destination_env SB_B)",
        ]

    def test_routes_level_not_held_is_now_everywhere(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path, sinks: dict[str, StubSink]
    ) -> None:
        path = tmp_path / "levels.toml"
        path.write_text(MIXED + 'levels = ["critical"]\n')
        out = run(capsys, "routes", "--source", "jt", "--config", str(path))[1].splitlines()
        assert out[0] == "b -> stub-b (destination_env SB_B)  now"
        assert out[-1] == "quiet hours: not held: level info is not in quiet_hours.levels"

    def test_routes_all_exempt(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path, sinks: dict[str, StubSink]
    ) -> None:
        path = tmp_path / "all.toml"
        path.write_text(
            '[sinks.a]\ntype = "stub-a"\ndestination_env = "SB_A"\n'
            '[[routes]]\nsinks = ["a"]\nquiet_hours = false\n' + QUIET
        )
        out = run(capsys, "routes", "--source", "x", "--config", str(path))[1].splitlines()
        assert out == [
            "a -> stub-a (destination_env SB_A)  quiet_hours=false  now",
            "quiet hours: not held: every route to these sinks has quiet_hours = false",
        ]

    def test_send_prints_held_sinks_distinctly_and_exits_0(
        self, capsys: pytest.CaptureFixture[str], mixed_cfg: str, sinks: dict[str, StubSink]
    ) -> None:
        code, out = self.ops(capsys, mixed_cfg)
        assert code == cli.EXIT_OK
        assert out.splitlines() == ["a  stub-a  ok  attempts=1", HELD_B]
        assert len(sinks["a"].sent) == 1 and not sinks["b"].sent

    def test_strict_passes_with_held_sinks(
        self, capsys: pytest.CaptureFixture[str], mixed_cfg: str, sinks: dict[str, StubSink]
    ) -> None:
        assert self.ops(capsys, mixed_cfg, "--strict")[0] == cli.EXIT_OK

    def test_failed_now_but_held_exits_0_unless_strict(
        self, capsys: pytest.CaptureFixture[str], mixed_cfg: str, sinks: dict[str, StubSink]
    ) -> None:
        sinks["a"].failures = [FINAL]
        sinks["fb"].failures = [FINAL]
        code, out = self.ops(capsys, mixed_cfg)
        assert code == cli.EXIT_OK
        assert out.splitlines() == [
            "a  stub-a  failed  attempts=1  stub send failed: HTTP 404",
            HELD_B,
            "fb  stub-fb  failed  attempts=1  (fallback)  stub send failed: HTTP 404",
        ]
        sinks["a"].failures = [FINAL]
        assert self.ops(capsys, mixed_cfg, "--strict")[0] == cli.EXIT_FAILED

    def test_json_includes_the_held_flag(
        self, capsys: pytest.CaptureFixture[str], mixed_cfg: str, sinks: dict[str, StubSink]
    ) -> None:
        code, out = self.ops(capsys, mixed_cfg, "--json")
        assert code == cli.EXIT_OK
        result = json.loads(out)
        assert (result["status"], result["delivered"], result["held_until"]) == (
            "delivered",
            True,
            "07:00 America/New_York",
        )
        assert [(o["sink"], o["delivered"], o["held"]) for o in result["outcomes"]] == [
            ("a", True, False),
            ("b", False, True),
        ]
