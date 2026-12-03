from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from jetpytools import CustomValueError

from vsview.api import Context, ScriptRange, ScriptScene, set_scening

pytestmark = [pytest.mark.unit]


@pytest.fixture
def declared(vsview_context: Callable[..., Context]) -> list[ScriptScene]:
    """Run the test inside a fake VSView script whose context records the declared scenes."""
    scenes = list[ScriptScene]()
    vsview_context(add_script_scene=scenes.append)
    return scenes


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param(42, ScriptRange(42, 42), id="single-frame"),
        pytest.param((10, 20), ScriptRange(10, 20), id="frame-pair"),
        pytest.param([10, 20], ScriptRange(10, 20), id="frame-list"),
        pytest.param((20, 10, "op"), ScriptRange(10, 20, "op"), id="reversed-frames-with-label"),
        pytest.param((0, 0), ScriptRange(0, 0), id="frame-zero"),
        pytest.param(
            timedelta(seconds=3), ScriptRange(timedelta(seconds=3), timedelta(seconds=3)), id="single-timedelta"
        ),
        pytest.param(
            ("0:01:02.500", "1:00:00"),
            ScriptRange(timedelta(minutes=1, seconds=2.5), timedelta(hours=1)),
            id="timestamp-strings",
        ),
        pytest.param(
            (timedelta(seconds=5), "0:00:01.000", "ed"),
            ScriptRange(timedelta(seconds=1), timedelta(seconds=5), "ed"),
            id="mixed-time-forms-reversed",
        ),
    ],
)
def test_set_scening_normalizes_ranges(declared: list[ScriptScene], value: Any, expected: ScriptRange) -> None:
    set_scening("Scene", [value])

    assert declared == [ScriptScene("Scene", (expected,))]


def test_set_scening_passes_color_and_outputs(declared: list[ScriptScene]) -> None:
    set_scening("  OP  ", [(0, 10)], color="#e67e22", outputs=[0, 2])

    assert declared == [ScriptScene("OP", (ScriptRange(0, 10),), "#e67e22", frozenset({0, 2}))]


@pytest.mark.parametrize("outputs", [pytest.param(None, id="all"), pytest.param(1, id="single-index")])
def test_set_scening_output_forms(declared: list[ScriptScene], outputs: int | None) -> None:
    set_scening("OP", [], outputs=outputs)

    assert declared[0].outputs == (frozenset() if outputs is None else frozenset({outputs}))


@pytest.mark.parametrize(
    ("name", "ranges", "color", "match"),
    [
        pytest.param("   ", [0], None, r"name", id="empty-name"),
        pytest.param("S", [-1], None, r"-1", id="negative-frame"),
        pytest.param("S", [timedelta(seconds=-1)], None, r"Negative time", id="negative-time"),
        pytest.param("S", [(0, "0:00:01")], None, r"mixes", id="frame-and-time"),
        pytest.param("S", ["1:2"], None, r"'1:2'", id="bad-timestamp"),
        pytest.param("S", [True], None, r"True", id="bool-point"),
        pytest.param("S", [(1, 2, 3, 4)], None, r"\(1, 2, 3, 4\)", id="too-many-items"),
        pytest.param("S", [(1, 2, 3)], None, r"\(1, 2, 3\)", id="non-string-label"),
        pytest.param("S", [0], "not-a-color", r"not-a-color", id="bad-color"),
    ],
)
def test_set_scening_rejects_invalid_arguments(
    declared: list[ScriptScene], name: str, ranges: list[Any], color: str | None, match: str
) -> None:
    with pytest.raises(CustomValueError, match=match):
        set_scening(name, ranges, color=color)

    assert declared == []


def test_set_scening_validates_outside_vsview() -> None:
    with pytest.raises(CustomValueError, match=r"-5"):
        set_scening("S", [-5])
