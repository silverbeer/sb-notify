from __future__ import annotations

from sb_notify import Event, Level
from sb_notify.formatting import (
    ELLIPSIS,
    FOOTER_SEPARATOR,
    LEVEL_MARKERS,
    TITLE_MAX,
    Style,
    compose,
    defang_mentions,
    footer_text,
    truncate,
    utf16_len,
)

INFO = LEVEL_MARKERS[Level.INFO]
PLAIN = Style(
    escape=lambda s: s, bold=lambda s: f"*{s}*", link=lambda label, url: f"{label} {url}"
)
# Doubles every character, the way escaping can: truncation must still fit.
DOUBLING = Style(
    escape=lambda s: "".join(c * 2 for c in s), bold=lambda s: s, link=lambda label, url: url
)


def test_utf16_len_counts_surrogate_pairs() -> None:
    assert utf16_len("abc") == 3
    assert utf16_len("🚨") == 2
    assert utf16_len("⚠️") == 2


def test_defang_mentions() -> None:
    assert defang_mentions("@everyone @here") == "@​everyone @​here"
    assert defang_mentions("no mentions") == "no mentions"


def test_truncate() -> None:
    assert truncate("short", 10) == "short"
    assert truncate("0123456789abc", 10) == "012345678" + ELLIPSIS
    assert truncate("abc   def", 7) == "abc" + ELLIPSIS


def test_layout() -> None:
    event = Event(source="s", title="Title", body="Body", links=(("a", "u1"), ("b", "u2")))
    assert compose(event, PLAIN, 1000) == f"{INFO} *Title*\n\nBody\n\na u1\nb u2\n\ns"


def test_blank_body_is_left_out() -> None:
    assert compose(Event(source="s", title="T", body="  \n "), PLAIN, 100) == f"{INFO} *T*\n\ns"


def test_title_is_capped() -> None:
    text = compose(Event(source="s", title="x" * 1000), PLAIN, 10_000)
    assert text == f"{INFO} *{'x' * (TITLE_MAX - 1)}{ELLIPSIS}*\n\ns"


def test_links_that_do_not_fit_are_dropped_whole() -> None:
    event = Event(source="s", title="T", links=(("a", "u" * 50), ("b", "u")))
    assert compose(event, PLAIN, 20) == f"{INFO} *T*\n\nb u\n\ns"


def test_body_gets_what_the_links_leave() -> None:
    event = Event(source="s", title="T", body="y" * 100, links=(("a", "u"),))
    text = compose(event, PLAIN, 30)
    assert utf16_len(text) == 30
    assert text.endswith(f"{ELLIPSIS}\n\na u\n\ns")


def test_no_room_for_a_body_leaves_it_out() -> None:
    event = Event(source="s", title="T", body="y" * 100)
    assert compose(event, PLAIN, 9) == f"{INFO} *T*\n\ns"


def test_truncation_accounts_for_escaping() -> None:
    event = Event(source="s", title="T", body="z" * 500)
    text = compose(event, DOUBLING, 101)
    assert utf16_len(text) <= 101
    assert text.endswith(f"zz{ELLIPSIS}\n\nss")


def test_tiny_budget_falls_back_to_an_ellipsis() -> None:
    # Only the (lowercase) body expands, so the header still fits.
    wide = Style(
        escape=lambda s: "".join(c * 50 if c.islower() else c for c in s),
        bold=lambda s: s,
        link=lambda label, url: url,
    )
    text = compose(Event(source="S", title="T", body="abc"), wide, 20)
    assert text == f"{INFO} T\n\n{ELLIPSIS}\n\nS"


def test_footer_shows_source_and_kind() -> None:
    assert footer_text(Event(source="jt", title="T")) == "jt"
    assert footer_text(Event(source="jt", kind="jt.disk", title="T")) == "jt · jt.disk"
    assert FOOTER_SEPARATOR == " · "
    assert compose(Event(source="jt", kind="jt.disk", title="T"), PLAIN, 100) == (
        f"{INFO} *T*\n\njt · jt.disk"
    )


def test_footer_is_escaped() -> None:
    text = compose(Event(source="jt", kind="jt.disk", title="T"), DOUBLING, 100)
    assert text.endswith("\n\njjtt  ··  jjtt..ddiisskk")


def test_footer_is_never_cut() -> None:
    """The footer is reserved first; the body and links give way."""
    event = Event(
        source="cycle-runner",
        kind="cycle.failed",
        title="T",
        body="y" * 1000,
        links=tuple((f"l{i}", "u" * 20) for i in range(50)),
    )
    for limit in (40, 60, 200):
        text = compose(event, PLAIN, limit)
        assert utf16_len(text) <= limit
        assert text.endswith("\n\ncycle-runner · cycle.failed")


def test_footer_parts_are_capped() -> None:
    footer = footer_text(Event(source="s" * 1000, title="T"))
    assert utf16_len(footer) == TITLE_MAX
