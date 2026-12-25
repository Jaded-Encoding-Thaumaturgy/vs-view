"""
Property formatter system for frame properties.
"""

from __future__ import annotations

from collections.abc import Callable, Hashable, Iterable
from dataclasses import dataclass, replace
from logging import DEBUG, getLogger
from typing import Any, override

from jetpytools import CustomTypeError, Singleton, flatten, inject_self
from vapoursynth import RawFrame

from vsview.api import is_callable

logger = getLogger(__name__)


@dataclass(slots=True, kw_only=True)
class FormatterProperty:
    """Defines how to format a property for display."""

    prop_key: str
    """The property key this formatter applies to."""

    value_formatter: Callable[[Any], str] | dict[Hashable, str] | None = None
    """
    Optional value formatter:

       - Callable: Transform the value to a string
       - dict: Map values to strings (for enums/lookups)
       - None: Use default str() conversion
    """

    description: str | None = None
    """Optional rich-text explanation of this frame property for What's This help."""

    doc_path: str | None = None
    """Optional documentation path or URL linked from What's This help."""

    def format_value(self, value: Any) -> str:
        try:
            if is_callable(self.value_formatter, Callable[[Any], str]):
                if not isinstance(res := self.value_formatter(value), str):
                    raise CustomTypeError(f"The formatter returned {type(res).__name__}, expected str")
                return res

            # Dictionary lookup (for enums)
            if isinstance(self.value_formatter, dict):
                return self.value_formatter.get(value, self.default_format(value))
        except Exception:
            logger.exception("There was an error when trying to format %r:", self.prop_key)

        return self.default_format(value)

    @staticmethod
    def default_format(value: Any, repr_frame: bool = False) -> str:
        max_len = 128

        match value:
            case bytes() | bytearray():
                if len(value) > max_len:
                    truncated = value[:max_len].decode("utf-8", errors="ignore")
                    return f"{truncated}..."
                try:
                    return value.decode("utf-8")
                except UnicodeDecodeError as e:
                    logger.log(DEBUG - 1, "Can't decode value %r, with the error %r", value, str(e))
                    res = repr(value)
                    return f"{res[:max_len]}..." if len(res) > max_len else res
            case float():
                return f"{value:.6g}"
            case RawFrame():
                return repr(value) if repr_frame else str(value).replace("\t", "    ").rstrip()
            case list():
                return str(
                    [*value[: max_len // 2], CustomEllipsis(), *value[-max_len // 2 :]]
                    if len(value) > max_len
                    else value
                )
            case _:
                value_str = str(value)
                return value_str if len(value_str) < max_len * 2 else value_str[: max_len * 2] + "..."


type IterFormatter = Iterable[FormatterProperty | IterFormatter]


class FormatterRegistry(Singleton):
    """Registry for property formatters."""

    def __init__(self) -> None:
        self._formatters = dict[str, FormatterProperty]()
        self._order = dict[str, int]()  # Track registration order
        self._next_order = 0

    @inject_self
    def has_formatter(self, key: str) -> bool:
        """Check if a key has a configurable formatter."""

        return key in self._formatters and self._formatters[key].value_formatter is not None

    @inject_self
    def register(self, *formatter: FormatterProperty | IterFormatter) -> None:
        """Register a property formatter."""

        for f in flatten(formatter):
            if existing := self._formatters.get(f.prop_key):
                f = replace(
                    f,
                    description=f.description if f.description is not None else existing.description,
                    doc_path=f.doc_path if f.doc_path is not None else existing.doc_path,
                )

            self._formatters[f.prop_key] = f

            if f.prop_key not in self._order:
                self._order[f.prop_key] = self._next_order
                self._next_order -= 1

    @inject_self
    def get_description(self, key: str) -> tuple[str, str | None] | None:
        """Return `(description, doc_path)` for a registered property, if available."""
        if (formatter := self._formatters.get(key)) and formatter.description:
            return formatter.description, formatter.doc_path
        return None

    @inject_self
    def get_property_order(self, prop_key: str) -> int:
        """Get the display order for a property. Returns low value for unregistered properties."""
        return self._order.get(prop_key, -1000)

    @inject_self
    def format_value(self, key: str, value: Any) -> str:
        """Format a property value for display."""
        if key in self._formatters:
            return self._formatters[key].format_value(value)

        return FormatterProperty.default_format(value)


FormatterRegistry()


class CustomEllipsis:
    @override
    def __repr__(self) -> str:
        return "..."

    @override
    def __str__(self) -> str:
        return "..."
