from enum import StrEnum
from typing import Self

from PySide6.QtGui import QPainter

SELECTION_WIDTH_MIN = 0
SELECTION_WIDTH_MAX = 20
DEFAULT_SELECTION_WIDTH = 2


class BlendMode(StrEnum):
    NORMAL = "normal", "Normal", QPainter.CompositionMode.CompositionMode_SourceOver
    DIFFERENCE = "difference", "Difference", QPainter.CompositionMode.CompositionMode_Difference
    ADD = "add", "Add", QPainter.CompositionMode.CompositionMode_Plus
    MULTIPLY = "multiply", "Multiply", QPainter.CompositionMode.CompositionMode_Multiply
    SCREEN = "screen", "Screen", QPainter.CompositionMode.CompositionMode_Screen
    OVERLAY = "overlay", "Overlay", QPainter.CompositionMode.CompositionMode_Overlay
    DARKEN = "darken", "Darken", QPainter.CompositionMode.CompositionMode_Darken
    LIGHTEN = "lighten", "Lighten", QPainter.CompositionMode.CompositionMode_Lighten

    label: str
    composition_mode: QPainter.CompositionMode

    def __new__(cls, value: str, label: str, composition_mode: QPainter.CompositionMode) -> Self:
        obj = str.__new__(cls, value)
        obj._value_ = value
        obj.label = label
        obj.composition_mode = composition_mode
        return obj
