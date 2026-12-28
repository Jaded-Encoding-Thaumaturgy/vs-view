import pytest

from vsview.app.settings._search import (
    FilterToken,
    SearchQuery,
    build_haystack,
    strip_whats_this_html,
    toggle_filter_token,
    values_equal,
)
from vsview.app.whats_this import format_whats_this

pytestmark = [pytest.mark.unit]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", SearchQuery()),
        ("   \t  ", SearchQuery()),
        ("Audio Buffer", SearchQuery(terms=("audio", "buffer"))),
        ("@desc", SearchQuery(filters=frozenset({FilterToken.DESC}))),
        ("@DESCRIPTIONS zoom", SearchQuery(terms=("zoom",), filters=frozenset({FilterToken.DESC}))),
        ("@modified timeline", SearchQuery(terms=("timeline",), filters=frozenset({FilterToken.MODIFIED}))),
        (
            "@conflict @unbound",
            SearchQuery(filters=frozenset({FilterToken.CONFLICT, FilterToken.UNBOUND})),
        ),
        (
            "reload @CONFLICTS @modified @desc",
            SearchQuery(
                terms=("reload",),
                filters=frozenset({FilterToken.DESC, FilterToken.MODIFIED, FilterToken.CONFLICT}),
            ),
        ),
    ],
)
def test_search_query_parse(raw: str, expected: SearchQuery) -> None:
    assert SearchQuery.parse(raw) == expected


@pytest.mark.parametrize(
    ("raw", "is_active", "narrows", "shortcut_only", "filter_count"),
    [
        ("", False, False, False, 0),
        ("audio", True, True, False, 0),
        ("@desc", True, False, False, 1),
        ("@modified", True, True, False, 1),
        ("@conflict @unbound", True, True, True, 2),
    ],
)
def test_search_query_state_flags(
    raw: str,
    is_active: bool,
    narrows: bool,
    shortcut_only: bool,
    filter_count: int,
) -> None:
    query = SearchQuery.parse(raw)
    assert query.is_active is is_active
    assert query.narrows_results is narrows
    assert query.is_shortcut_only is shortcut_only
    assert query.active_filter_count == filter_count


@pytest.mark.parametrize(
    ("text", "token", "enabled", "expected"),
    [
        ("", FilterToken.MODIFIED, True, "@modified"),
        ("audio buffer", FilterToken.MODIFIED, True, "audio buffer @modified"),
        ("audio @modified", FilterToken.MODIFIED, True, "audio @modified"),
        ("audio @descriptions", FilterToken.DESC, True, "audio @descriptions"),
        ("audio @modified buffer", FilterToken.MODIFIED, False, "audio buffer"),
        ("@conflicts play", FilterToken.CONFLICT, False, "play"),
        ("@unbound", FilterToken.UNBOUND, False, ""),
        ("play", FilterToken.UNBOUND, False, "play"),
    ],
)
def test_toggle_filter_token(text: str, token: FilterToken, enabled: bool, expected: str) -> None:
    assert toggle_filter_token(text, token, enabled) == expected


def test_strip_whats_this_html_removes_doc_link_and_unescapes_entities() -> None:
    raw = format_whats_this(
        "Controls <b>RGB</b> &amp; <code>10-bit</code> output.",
        title="Display Bit Depth",
        doc_path="usage/color-management/",
    )

    assert strip_whats_this_html(raw) == "display bit depth controls rgb & 10-bit output."


@pytest.mark.parametrize(
    ("current", "default", "expected"),
    [
        (1.0, 1.0, True),
        (0.1 + 0.2, 0.3, True),
        (1.0, 1, True),
        (1.25, 1.5, False),
        (True, 1, True),
        (True, 1.0, True),
        (True, 1.0 + 1e-12, False),
        (False, True, False),
        (float("nan"), float("nan"), True),
        ("a", "a", True),
        ("a", "b", False),
    ],
)
def test_values_equal(current: object, default: object, expected: bool) -> None:
    assert values_equal(current, default) is expected


def test_search_query_matches_multi_term_and_description_opt_in() -> None:
    primary = build_haystack("Playback", "Audio Delay", "playback.audio_delay")
    desc = "shifts audio playback relative to video in milliseconds"

    assert SearchQuery.parse("playback delay").matches(primary, description_haystack=desc) is True
    assert SearchQuery.parse("milliseconds").matches(primary, description_haystack=desc) is False
    assert SearchQuery.parse("milliseconds @desc").matches(primary, description_haystack=desc) is True


def test_search_query_matches_shortcut_only_filters_reject_non_shortcuts() -> None:
    primary = build_haystack("General", "Option")

    assert SearchQuery.parse("@conflict").matches(primary, is_shortcut=False, is_conflict=True) is False
    assert SearchQuery.parse("@conflict").matches(primary, is_shortcut=True, is_conflict=True) is True
    assert SearchQuery.parse("@unbound").matches(primary, is_shortcut=False, is_unbound=lambda: True) is False
