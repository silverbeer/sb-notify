"""Convert a pre-rendered HTML message (SB-2325) to each platform's markup.

An app that already writes its messages in Telegram's HTML subset hands them
over whole (`Event.message`, `MessageFormat.HTML`). Telegram sends that as-is;
every other sink converts it here, so the app never learns Slack's mrkdwn or
Discord's markdown.

The subset is Telegram's: b/strong, i/em, u/ins, s/strike/del, code, pre,
a href, blockquote, and `tg-spoiler` / `span class="tg-spoiler"` (shown as
plain text elsewhere). Newlines are literal, as in Telegram. Any other tag
is dropped and its text kept, so an unexpected tag costs formatting, never
words. Text is unescaped once on parsing, then escaped again by the target's
own `escape`, so `&lt;b&gt;` in a message stays literal on every platform.

One addition to the subset (SB-2328): `<hr>` marks a SECTION BREAK. Telegram
has no such tag, so its sink sends a blank line in its place (`strip_rules`);
Slack draws a divider between sections; other targets use `Target.rule`.
`<blockquote expandable>` is Telegram's collapsed quote; elsewhere a quote.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from html.parser import HTMLParser

BOLD = frozenset({"b", "strong"})
ITALIC = frozenset({"i", "em"})
UNDERLINE = frozenset({"u", "ins"})
STRIKE = frozenset({"s", "strike", "del"})
RULE = "hr"
_RULE_TAG = re.compile(r"<hr\s*/?>", re.IGNORECASE)


def strip_rules(html_text: str) -> str:
    """`html_text` with every section break (`<hr>`) removed: on its own line
    it leaves a blank line, which is how Telegram shows a break."""
    return _RULE_TAG.sub("", html_text)


@dataclass
class Node:
    """A tag and its children; `tag` is None for the root."""

    tag: str | None
    attrs: dict[str, str] = field(default_factory=dict)
    children: list[Node | str] = field(default_factory=list)


class _Parser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Node(None)
        self.stack = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == RULE:  # void: it never holds text
            self.stack[-1].children.append(Node(RULE))
            return
        node = Node(tag, {name: value or "" for name, value in attrs})
        self.stack[-1].children.append(node)
        self.stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # <br/> and the like: Telegram has no void tags; keep a line break.
        if tag == "br":
            self.stack[-1].children.append("\n")
        elif tag == RULE:
            self.stack[-1].children.append(Node(RULE))

    def handle_endtag(self, tag: str) -> None:
        # Close the nearest open tag of this name; a stray end tag is ignored.
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                return

    def handle_data(self, data: str) -> None:
        self.stack[-1].children.append(data)


def parse(html_text: str) -> Node:
    parser = _Parser()
    parser.feed(html_text)
    parser.close()
    return parser.root


@dataclass(frozen=True)
class Target:
    """One platform's markup, for `render`."""

    escape: Callable[[str], str]
    bold: Callable[[str], str]
    italic: Callable[[str], str]
    underline: Callable[[str], str]
    strike: Callable[[str], str]
    code: Callable[[str], str]
    pre: Callable[[str], str]
    link: Callable[[str, str], str]
    quote: Callable[[str], str]
    # How text inside code/pre is made literal (often not at all).
    code_escape: Callable[[str], str] = field(default=lambda text: text)
    # What a section break (<hr>) becomes: nothing by default, so a break on
    # its own line reads as a blank line.
    rule: str = ""


def render(html_text: str, target: Target) -> str:
    """`html_text` in `target`'s markup."""
    return _render(parse(html_text), target, in_code=False)


def _render(node: Node, target: Target, in_code: bool) -> str:
    tag = node.tag
    if tag == RULE:
        return "" if in_code else target.rule
    code = in_code or tag in ("code", "pre")
    inner = "".join(
        _render(child, target, code)
        if isinstance(child, Node)
        else (target.code_escape(child) if code else target.escape(child))
        for child in node.children
    )
    if tag is None or not inner:
        return inner
    if in_code:
        return inner  # no markup inside code: it would show literally
    if tag in BOLD:
        return _wrap(inner, target.bold)
    if tag in ITALIC:
        return _wrap(inner, target.italic)
    if tag in UNDERLINE:
        return _wrap(inner, target.underline)
    if tag in STRIKE:
        return _wrap(inner, target.strike)
    if tag == "pre":
        return target.pre(inner)
    if tag == "code":
        return target.code(inner)
    if tag == "blockquote":
        return target.quote(inner)
    if tag == "a":
        href = node.attrs.get("href", "").strip()
        return target.link(_plain_children(node), href) if href else inner
    return inner


def _wrap(inner: str, mark: Callable[[str], str]) -> str:
    """Mark the text, keeping edge whitespace outside: `*bold *` doesn't render."""
    stripped = inner.strip()
    if not stripped:
        return inner
    start = inner.index(stripped[0])
    end = start + len(stripped)
    return f"{inner[:start]}{mark(stripped)}{inner[end:]}"


def _plain_children(node: Node) -> str:
    return "".join(
        _plain_children(child) if isinstance(child, Node) else child for child in node.children
    )


def _plain_link(label: str, url: str) -> str:
    label = " ".join(label.split())
    return url if not label or label == url else f"{label} ({url})"


def _quote_lines(prefix: str) -> Callable[[str], str]:
    return lambda text: "\n".join(f"{prefix}{line}" for line in text.split("\n"))


TEXT = Target(
    escape=lambda text: text,
    bold=lambda text: text,
    italic=lambda text: text,
    underline=lambda text: text,
    strike=lambda text: text,
    code=lambda text: text,
    pre=lambda text: text,
    link=_plain_link,
    quote=lambda text: text,
)


def to_text(html_text: str) -> str:
    """The message as plain text: tags gone, entities read, links spelled out."""
    return render(html_text, TEXT)
