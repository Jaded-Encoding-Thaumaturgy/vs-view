"""
Scening API for vsview.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from datetime import timedelta
from typing import NamedTuple

from jetpytools import CustomValueError, to_arr
from PySide6.QtGui import QColor

from .info import Context

type RangePoint = int | timedelta | str
type RangeInput = RangePoint | Sequence[RangePoint]

_TIMESTAMP_RE = re.compile(r"^(\d+):([0-5]?\d):([0-5]?\d(?:\.\d+)?)$")


class ScriptRange(NamedTuple):
    """A range of a scene declared by a script with `set_scening`."""

    start: int | timedelta
    """The first frame, or the start time of the first frame."""
    end: int | timedelta
    """The inclusive end: the last frame, or the start time of the last frame."""
    label: str = ""
    """An optional description for this range."""


class ScriptScene(NamedTuple):
    """A read-only scene declared by a script with `set_scening`."""

    name: str
    """The name of the scene. It identifies the scene across script reloads."""
    ranges: tuple[ScriptRange, ...]
    """The ranges of the scene."""
    color: str | None = None
    """The color of the scene, as a name Qt understands (for example `#e67e22` or `orange`)."""
    outputs: frozenset[int] = frozenset()
    """The output indices the scene is shown for. Empty means all outputs."""


def set_scening(
    name: str,
    ranges: Iterable[RangeInput],
    *,
    color: str | None = None,
    outputs: int | Sequence[int] | None = None,
) -> None:
    """
    Declare a read-only scene that the scening tool shows when the script runs in vsview.

    The scene is replaced each time the script reloads, and it is never saved with the other scenes.
    In vsview, the scene can be duplicated into an editable scene.
    Outside vsview, the arguments are still checked but nothing else happens.

    Calling this function twice with the same name in one run replaces the first scene.

    Examples:
        ```python
        set_scening("OP", [(0, 2157, "opening"), 2158])
        set_scening("ED", [("0:21:30.000", "0:23:00.000")], color="#e67e22", outputs=0)
        ```

    Args:
        name: The name of the scene. It identifies the scene across script reloads.
        ranges: The ranges of the scene. Each range is one of:

               - A single point: a frame number, a `timedelta` or a `"H:MM:SS.sss"` timestamp
               - A `(start, end)` pair of points, where `end` is inclusive (the last frame)
               - A `(start, end, label)` triple

            The two points of one range must both be frames or both be times.
        color: The color of the scene, as a name Qt understands (for example `#e67e22` or `orange`).
            If None, a color is derived from the name.
        outputs: The output index or indices the scene is shown for. If None, the scene is shown for all outputs.

    Raises:
        CustomValueError: An argument is not valid.
    """
    if not (name := name.strip()):
        raise CustomValueError("The scene name must not be empty", set_scening)

    if color is not None and not QColor(color).isValid():
        raise CustomValueError(f"Invalid color {color!r} for the scene {name!r}", set_scening)

    scene = ScriptScene(
        name,
        tuple(_to_range(r, name) for r in ranges),
        color,
        frozenset(to_arr(outputs)) if outputs is not None else frozenset(),
    )

    if (ctx := Context.get()) is not None:
        ctx.add_script_scene(scene)


def _to_range(value: RangeInput, scene_name: str) -> ScriptRange:
    label = ""

    match value:
        case int() | timedelta() | str():
            start = end = value
        case (start, end):
            pass
        case (start, end, str() as label):
            pass
        case _:
            raise CustomValueError(
                f"Invalid range {value!r} in the scene {scene_name!r}; "
                "expected a point, a (start, end) pair or a (start, end, label) triple",
                set_scening,
            )

    s, e = _to_point(start, scene_name), _to_point(end, scene_name)

    if isinstance(s, int) != isinstance(e, int):
        raise CustomValueError(f"The range {value!r} in the scene {scene_name!r} mixes a frame and a time", set_scening)

    s, e = sorted((s, e))

    return ScriptRange(s, e, label)


def _to_point(value: object, scene_name: str) -> int | timedelta:
    match value:
        # bool is an int subclass, but True or False is never a meant frame number
        case bool():
            pass
        case int():
            if value < 0:
                raise CustomValueError(f"Negative frame {value} in the scene {scene_name!r}", set_scening)
            return value
        case timedelta():
            if value < timedelta():
                raise CustomValueError(f"Negative time {value} in the scene {scene_name!r}", set_scening)
            return value
        case str():
            if m := _TIMESTAMP_RE.match(value.strip()):
                h, mi, s = m.groups()
                return timedelta(hours=int(h), minutes=int(mi), seconds=float(s))

    raise CustomValueError(
        f"Invalid point {value!r} in the scene {scene_name!r}; "
        'expected a frame number, a timedelta or a "H:MM:SS.sss" timestamp',
        set_scening,
    )
