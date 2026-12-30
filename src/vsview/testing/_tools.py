from __future__ import annotations

from collections.abc import Iterable
from contextlib import ExitStack
from datetime import timedelta
from fractions import Fraction
from io import BytesIO
from types import TracebackType
from typing import Any, BinaryIO, Self

from jetpytools import cround

from vsview.api import ColorGenerator, Frame, Time
from vsview.app.tools.frameprops.builtins.field import FIELD_CATEGORY, FIELD_FORMATTERS
from vsview.app.tools.frameprops.builtins.metrics import METRICS_CATEGORY, METRICS_FORMATTERS
from vsview.app.tools.frameprops.builtins.video import VIDEO_CATEGORY, VIDEO_FORMATTERS
from vsview.app.tools.frameprops.categories import CategoryMatcher, CategoryRegistry, IterCategoryMatcher
from vsview.app.tools.frameprops.formatters import FormatterProperty, FormatterRegistry, IterFormatter
from vsview.app.tools.scening.api import Parser, RangeFrame, RangeTime, SceneRow, Serializer, UnifiedRange
from vsview.app.tools.scening.utils import monkey_patch_parser

from ._isolation import isolate_category_registry, isolate_formatter_registry
from ._validation import assert_valid_frameprops_module


class FramePropsTestHarness:
    """
    Isolated test harness for Frame Properties (`vsview.frameprops`) extensions.

    Snapshots and restores the global `CategoryRegistry` and `FormatterRegistry` singletons
    on context entry/exit so extensions can be tested without polluting other tests.
    """

    def __init__(self) -> None:
        self._stack: ExitStack | None = None

    def __enter__(self) -> Self:
        if self._stack is not None:
            raise RuntimeError("FramePropsTestHarness cannot be re-entered while active.")

        stack = ExitStack()
        stack.enter_context(isolate_formatter_registry())
        stack.enter_context(isolate_category_registry())
        self._stack = stack
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        if self._stack is not None:
            stack, self._stack = self._stack, None
            stack.__exit__(exc_type, exc_val, exc_tb)

    def load_builtins(self) -> Self:
        """Register VSView's built-in Video, Metrics, and Field categories and formatters in production order."""
        CategoryRegistry.register(VIDEO_CATEGORY, METRICS_CATEGORY, FIELD_CATEGORY)
        FormatterRegistry.register(VIDEO_FORMATTERS, METRICS_FORMATTERS, FIELD_FORMATTERS)
        return self

    def register_module(self, plugin_or_module: object) -> tuple[list[CategoryMatcher], list[FormatterProperty]]:
        """Validate and register a `vsview.frameprops` extension module into the isolated registries."""
        categories, formatters = assert_valid_frameprops_module(plugin_or_module)
        if categories:
            CategoryRegistry.register(*categories)
        if formatters:
            FormatterRegistry.register(*formatters)
        return categories, formatters

    def register_categories(self, *matchers: CategoryMatcher | IterCategoryMatcher) -> None:
        """Register one or more `CategoryMatcher` instances into the isolated category registry."""
        CategoryRegistry.register(*matchers)

    def register_formatters(self, *formatters: FormatterProperty | IterFormatter) -> None:
        """Register one or more `FormatterProperty` instances into the isolated formatter registry."""
        FormatterRegistry.register(*formatters)

    def get_category(self, prop_key: str) -> str:
        """Return the category name assigned to `prop_key` (or `"Other"` when unmatched)."""
        return CategoryRegistry.get_category(prop_key)

    def get_category_order(self, category_name: str) -> int:
        """Return the display sort order for `category_name` (`999` when unregistered)."""
        return CategoryRegistry.get_category_order(category_name)

    def get_category_description(self, category_name: str) -> str | None:
        """Return the What's This description registered for `category_name`, if any."""
        return CategoryRegistry.get_category_description(category_name)

    def has_formatter(self, prop_key: str) -> bool:
        """Return whether `prop_key` has a registered non-`None` value formatter."""
        return FormatterRegistry.has_formatter(prop_key)

    def format_value(self, prop_key: str, value: Any) -> str:
        """Format `value` for `prop_key` using the isolated formatter registry."""
        return FormatterRegistry.format_value(prop_key, value)

    def get_property_order(self, prop_key: str) -> int:
        """Return the display sort order for `prop_key` (`-1000` when unregistered)."""
        return FormatterRegistry.get_property_order(prop_key)

    def get_description(self, prop_key: str) -> tuple[str, str | None] | None:
        """Return `(description, doc_path)` registered for `prop_key`, if available."""
        return FormatterRegistry.get_description(prop_key)


def run_scening_parser(
    parser: Parser,
    data: bytes | str | BinaryIO,
    *,
    name: str = "test",
    fps: Fraction = Fraction(24, 1),
    color_gen: ColorGenerator | None = None,
) -> list[SceneRow]:
    """
    Execute a Scening `Parser` with `parser.get_color()` bound just like the Scening tool at import time.

    Accepts `bytes`, UTF-8 `str`, or a binary stream and always returns a normalized `list[SceneRow]`.
    """
    if isinstance(data, str):
        stream = BytesIO(data.encode("utf-8"))
    elif isinstance(data, bytes):
        stream = BytesIO(data)
    else:
        stream = data

    with monkey_patch_parser(parser, color_gen or ColorGenerator()):
        result = parser.parse(stream, name, fps)

    return [result] if isinstance(result, SceneRow) else list(result)


def run_scening_serializer(
    serializer: Serializer,
    ranges: Iterable[UnifiedRange | RangeFrame | RangeTime],
    *,
    fps: Fraction = Fraction(24, 1),
) -> bytes:
    """
    Execute a Scening `Serializer` into an in-memory binary buffer and return the serialized bytes.

    Plain `RangeFrame` and `RangeTime` inputs are automatically wrapped in `UnifiedRange` using
    constant frame rate conversions matching `VideoOutput.frame_to_time` / `VideoOutput.time_to_frame`.
    """

    def frame_to_time(frame: int) -> Time:
        return Time(seconds=frame * fps.denominator / fps.numerator if fps > 0 else 0)

    def time_to_frame(time: timedelta) -> Frame:
        return Frame(cround(time.total_seconds() * fps) if fps > 0 else 0)

    unified = [
        item if isinstance(item, UnifiedRange) else UnifiedRange(item, frame_to_time, time_to_frame) for item in ranges
    ]
    buf = BytesIO()
    serializer.serialize(buf, iter(unified))
    return buf.getvalue()
