from __future__ import annotations

import threading
import zlib
from collections.abc import Generator
from contextlib import contextmanager
from random import random
from types import MethodType
from typing import TYPE_CHECKING, Any, override

from PySide6.QtGui import QColor

if TYPE_CHECKING:
    from .api import Parser


class ColorGenerator(Generator[QColor, QColor | None]):
    def __init__(self, hue: float | None = None) -> None:
        self._hue = hue if hue is not None else random()
        self._lock = threading.Lock()
        self._golden_ratio_conjugate = 0.618033988749895

    @override
    def send(self, value: QColor | None) -> QColor:
        with self._lock:
            if value is not None:
                self._hue = value.hueF()

            res = QColor.fromHsvF(self._hue, 0.5, 0.55)
            self._hue = (self._hue + self._golden_ratio_conjugate) % 1.0
            return res

    @override
    def throw(self, exc: BaseException, /, *_: Any) -> QColor:  # pyrefly: ignore[bad-override]
        raise exc


def color_from_name(name: str) -> QColor:
    return QColor.fromHsvF(zlib.crc32(name.encode()) / 0xFFFFFFFF, 0.5, 0.55)


@contextmanager
def monkey_patch_parser(parser: Parser, color_gen: Generator[QColor, QColor | None]) -> Generator[None]:
    setattr(parser, "get_color", MethodType(lambda _: next(color_gen), parser))

    try:
        yield
    finally:
        delattr(parser, "get_color")
