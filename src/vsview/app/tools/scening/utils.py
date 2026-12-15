from __future__ import annotations

import zlib
from collections.abc import Generator
from contextlib import contextmanager
from types import MethodType
from typing import TYPE_CHECKING

from PySide6.QtGui import QColor

if TYPE_CHECKING:
    from vsview.api import ColorGenerator

    from .api import Parser


def color_from_name(name: str) -> QColor:
    return QColor.fromHsvF(zlib.crc32(name.encode()) / 0xFFFFFFFF, 0.5, 0.55)


@contextmanager
def monkey_patch_parser(parser: Parser, color_gen: ColorGenerator) -> Generator[None]:
    setattr(parser, "get_color", MethodType(lambda _: color_gen.next_color(), parser))

    try:
        yield
    finally:
        del parser.get_color
