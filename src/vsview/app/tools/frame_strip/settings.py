from __future__ import annotations

from typing import Annotated

from jetpytools import clamp
from pydantic import AfterValidator, BaseModel

from vsview.api import Checkbox, LocalSettingsModel, Spin, format_whats_this

from .constants import MAX_NEIGHBOR_COUNT, MAX_STEP


def limit_neighbor_count(value: int | None) -> int | None:
    return None if value is None else clamp(value, 1, MAX_NEIGHBOR_COUNT)


def limit_step(value: int | None) -> int | None:
    return None if value is None else clamp(value, 1, MAX_STEP)


class GlobalSettings(BaseModel):
    __section_whats_this__ = format_whats_this(
        "", title="Frame Strip Settings", doc_path="plugins/first-party/#frame-strip"
    )

    neighbor_count: Annotated[
        int,
        AfterValidator(limit_neighbor_count),
        Spin(
            label="Neighbor count",
            min=1,
            max=MAX_NEIGHBOR_COUNT,
            tooltip="Number of previous and next frames shown on each side",
            whats_this=format_whats_this(
                "Number of preceding and following neighbor thumbnails displayed on each side of the current frame.",
                title="Neighbor Count",
                doc_path="plugins/first-party/#frame-strip",
            ),
        ),
    ] = 2

    step: Annotated[
        int,
        AfterValidator(limit_step),
        Spin(
            label="Frame step",
            min=1,
            max=MAX_STEP,
            tooltip="Frame stride between adjacent thumbnail slots",
            whats_this=format_whats_this(
                "Number of frames skipped between consecutive slots in the strip "
                "(for example, <code>5</code> shows -10, -5, +5, +10).",
                title="Frame Step",
                doc_path="plugins/first-party/#frame-strip",
            ),
        ),
    ] = 1

    show_current_frame: Annotated[
        bool,
        Checkbox(
            label="Show current frame",
            text="Include current frame in the center",
            tooltip="Display the active frame in the center of the strip",
            whats_this=format_whats_this(
                "Includes a highlighted center thumbnail for the current frame (offset <code>0</code>) "
                "between the previous and next neighbors.",
                title="Show Current Frame",
                doc_path="plugins/first-party/#frame-strip",
            ),
        ),
    ] = False


class LocalSettings(LocalSettingsModel):
    neighbor_count: Annotated[int | None, AfterValidator(limit_neighbor_count)] = None
    step: Annotated[int | None, AfterValidator(limit_step)] = None
    show_current_frame: bool | None = None
