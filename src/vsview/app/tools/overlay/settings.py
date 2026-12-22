from __future__ import annotations

from typing import Annotated, NamedTuple, Self

from jetpytools import clamp
from pydantic import AfterValidator, BaseModel, Field, NonNegativeInt, PositiveInt
from PySide6.QtCore import QRect

from vsview.api import Checkbox, LocalSettingsModel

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
    enabled: Annotated[
        bool,
        Checkbox(
            label="Enabled",
            text="Show overlays when a workspace loads",
            tooltip="Re-apply the saved layers automatically after a workspace load or reload",
        ),
    ] = False
    sync_playback: Annotated[
        bool,
        Checkbox(
            label="Sync playback",
            text="Synchronize overlay rendering with video playback",
            tooltip="Prefetch overlay frames alongside video playback for frame-accurate sync (may slow down playback)",
        ),
    ] = False
    layers: list[LayerSettings] = Field(default_factory=list)


class LocalSettings(LocalSettingsModel):
    enabled: bool | None = None
    sync_playback: bool | None = None
    layers: list[LayerSettings] | None = None
