from __future__ import annotations

from typing import Annotated, NamedTuple, Self

from jetpytools import clamp
from pydantic import AfterValidator, BaseModel, Field, NonNegativeInt, PositiveInt
from PySide6.QtCore import QRect

from vsview.api import Checkbox, LocalSettingsModel, format_whats_this

from .constants import DEFAULT_SELECTION_WIDTH, SELECTION_WIDTH_MAX, SELECTION_WIDTH_MIN, BlendMode


def limit_opacity(value: float | None) -> float | None:
    return None if value is None else clamp(value, 0.0, 1.0)


def limit_width(value: int) -> int:
    return clamp(value, SELECTION_WIDTH_MIN, SELECTION_WIDTH_MAX)


class Rect(NamedTuple):
    x: NonNegativeInt
    y: NonNegativeInt
    width: PositiveInt
    height: PositiveInt

    @classmethod
    def from_qrect(cls, r: QRect) -> Self:
        return cls(r.x(), r.y(), r.width(), r.height())


class LayerSettings(BaseModel):
    vs_index: int = 0
    opacity: Annotated[float, AfterValidator(limit_opacity)] = 1.0
    rect: Rect | None = None
    color: str = ""
    width: Annotated[int, AfterValidator(limit_width)] = DEFAULT_SELECTION_WIDTH
    blend_mode: BlendMode = BlendMode.NORMAL
    drawn: bool = True


class GlobalSettings(BaseModel):
    __section_whats_this__ = format_whats_this("", title="Overlay Settings", doc_path="plugins/first-party/#overlay")

    enabled: Annotated[
        bool,
        Checkbox(
            label="Enabled",
            text="Show overlays when a workspace loads",
            tooltip="Automatically show saved overlay layers on load",
            whats_this=format_whats_this(
                "Automatically enables saved overlay layers whenever a workspace loads or reloads.",
                title="Enable Overlays on Load",
                doc_path="plugins/first-party/#overlay",
            ),
        ),
    ] = False
    sync_playback: Annotated[
        bool,
        Checkbox(
            label="Sync playback",
            text="Synchronize overlay rendering with video playback",
            tooltip="Prefetch overlay frames during playback (may reduce FPS)",
            whats_this=format_whats_this(
                "Prefetches overlay frames alongside main playback for frame-accurate compositing during playback. "
                "May slow down playback on heavy filter chains.",
                title="Sync Playback",
                doc_path="plugins/first-party/#overlay",
            ),
        ),
    ] = False
    layers: list[LayerSettings] = Field(default_factory=list)


class LocalSettings(LocalSettingsModel):
    enabled: bool | None = None
    sync_playback: bool | None = None
    layers: list[LayerSettings] | None = None
