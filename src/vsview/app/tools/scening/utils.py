from __future__ import annotations

import threading
import zlib
from collections.abc import Generator
from contextlib import contextmanager
from random import random
from types import MethodType
from typing import TYPE_CHECKING

from PySide6.QtGui import QColor

if TYPE_CHECKING:
    from .api import Parser


GOLDEN_RATIO_CONJUGATE = 0.618033988749895


class ColorGenerator:
    def __init__(self, hue: float | None = None) -> None:
        self._hue = random() if hue is None else hue
        # Shared by the GUI thread and the background import worker.
        self._lock = threading.Lock()

    def next_color(self) -> QColor:
        with self._lock:
            hue = self._hue
            self._hue = (hue + GOLDEN_RATIO_CONJUGATE) % 1.0
        return QColor.fromHsvF(hue, 0.5, 0.55)

    def continue_from(self, color: QColor) -> None:
        with self._lock:
            self._hue = (color.hueF() + GOLDEN_RATIO_CONJUGATE) % 1.0


def color_from_name(name: str) -> QColor:
    return QColor.fromHsvF(zlib.crc32(name.encode()) / 0xFFFFFFFF, 0.5, 0.55)


@contextmanager
def monkey_patch_parser(parser: Parser, color_gen: ColorGenerator) -> Generator[None]:
    setattr(parser, "get_color", MethodType(lambda _: color_gen.next_color(), parser))

    try:
        yield
    finally:
        delattr(parser, "get_color")
