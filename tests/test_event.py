from __future__ import annotations

import dataclasses

import pytest

from sb_notify import Event, Level


class TestLevel:
    def test_orders_by_severity_not_alphabet(self) -> None:
        assert Level.INFO < Level.WARN < Level.ERROR < Level.CRITICAL
        assert sorted([Level.CRITICAL, Level.INFO, Level.ERROR, Level.WARN]) == list(Level)
        assert max(Level) is Level.CRITICAL

    def test_all_comparisons(self) -> None:
        assert Level.ERROR > Level.WARN
        assert Level.ERROR >= Level.ERROR
        assert Level.WARN <= Level.WARN
        assert not Level.CRITICAL < Level.INFO

    def test_compares_with_its_string_values(self) -> None:
        assert Level.ERROR >= "warn"
        assert Level.INFO < "critical"

    def test_comparing_with_other_values_is_a_type_error(self) -> None:
        with pytest.raises(TypeError):
            assert Level.INFO < 3  # type: ignore[operator]
        with pytest.raises(TypeError, match="cannot compare"):
            assert Level.INFO < "nonsense"
        with pytest.raises(TypeError):
            assert Level.INFO <= "nonsense"
        with pytest.raises(TypeError):
            assert Level.INFO > "nonsense"
        with pytest.raises(TypeError):
            assert Level.INFO >= "nonsense"

    def test_is_its_string_value(self) -> None:
        assert Level.WARN == "warn"
        assert Level.WARN.severity == 1


class TestEvent:
    def test_minimal(self) -> None:
        event = Event(source="jt", title="Disk full")
        assert event.level is Level.INFO
        assert (event.kind, event.body, event.dedupe_key) == (None, None, None)
        assert event.links == ()
        assert dict(event.tags) == {}

    def test_level_accepts_its_string(self) -> None:
        assert Event(source="jt", title="t", level="warn").level is Level.WARN  # type: ignore[arg-type]

    def test_unknown_level(self) -> None:
        with pytest.raises(ValueError):
            Event(source="jt", title="t", level="loud")  # type: ignore[arg-type]

    @pytest.mark.parametrize("field", ["source", "title"])
    @pytest.mark.parametrize("value", ["", "   ", None])
    def test_requires_source_and_title(self, field: str, value: object) -> None:
        kwargs: dict[str, object] = {"source": "jt", "title": "t", field: value}
        with pytest.raises(ValueError, match=field):
            Event(**kwargs)  # type: ignore[arg-type]

    @pytest.mark.parametrize("kind", ["jt.disk", "mt.invite_request", "deploy", "trd.order.v2"])
    def test_accepts_dotted_kinds(self, kind: str) -> None:
        assert Event(source="s", title="t", kind=kind).kind == kind

    @pytest.mark.parametrize(
        "kind", ["", ".jt", "jt.", "jt..disk", "jt disk", "jt-disk", "1jt", "jt.é", "jt.disk\n"]
    )
    def test_rejects_other_kinds(self, kind: str) -> None:
        with pytest.raises(ValueError, match="kind"):
            Event(source="s", title="t", kind=kind)

    def test_is_frozen_and_copies_its_collections(self) -> None:
        tags = {"env": "prod"}
        links = [("Run", "https://ci.test/1")]
        event = Event(source="s", title="t", tags=tags, links=links)  # type: ignore[arg-type]
        tags["env"] = "dev"
        links.append(("x", "y"))
        assert event.tags == {"env": "prod"}
        assert event.links == (("Run", "https://ci.test/1"),)
        with pytest.raises(dataclasses.FrozenInstanceError):
            event.title = "other"  # type: ignore[misc]
        with pytest.raises(TypeError):
            event.tags["env"] = "dev"  # type: ignore[index]

    def test_equal_events_hash_equal(self) -> None:
        a = Event(source="s", title="t", tags={"a": "1"})
        b = Event(source="s", title="t", tags={"a": "1"})
        assert a == b and hash(a) == hash(b)
        assert a != Event(source="s", title="t", tags={"a": "2"})

    @pytest.mark.parametrize("links", [[("only-label",)], [("label", 3)], [(None, "u")]])
    def test_rejects_bad_links(self, links: object) -> None:
        with pytest.raises(ValueError):
            Event(source="s", title="t", links=links)  # type: ignore[arg-type]


class TestHighlight:
    def test_a_part_of_the_title(self) -> None:
        event = Event(source="s", title="IFA 4\u20130 NEFC", highlight="4\u20130")
        assert event.highlight == "4\u20130"

    def test_whitespace_is_normalized_like_the_title(self) -> None:
        event = Event(source="s", title="a  1 - 0   b", highlight=" 1  -  0 ")
        assert event.highlight == "1 - 0"

    @pytest.mark.parametrize("highlight", ["", "  ", "9-9"])
    def test_not_in_the_title_is_refused(self, highlight: str) -> None:
        with pytest.raises(ValueError, match="highlight"):
            Event(source="s", title="IFA 4-0 NEFC", highlight=highlight)

    def test_defaults_to_none(self) -> None:
        assert Event(source="s", title="t").highlight is None
