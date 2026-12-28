from __future__ import annotations

import html
import math
import re
from collections.abc import Callable, Sequence
from enum import StrEnum
from typing import Any, Final, NamedTuple, Self


class FilterToken(StrEnum):
    DESC = "@desc", "@descriptions"
    MODIFIED = "@modified"
    CONFLICT = "@conflict", "@conflicts"
    UNBOUND = "@unbound"

    aliases: Sequence[str]

    def __new__(cls, value: str, *aliases: str) -> Self:
        obj = str.__new__(cls, value)
        obj._value_ = value
        obj.aliases = (obj, *aliases)
        return obj

    @classmethod
    def from_text(cls, alias: str) -> Self | None:
        return next((token for token in cls if alias in token.aliases or token == alias), None)


_SHORTCUT_FILTERS: Final[frozenset[FilterToken]] = frozenset({FilterToken.CONFLICT, FilterToken.UNBOUND})
_HTML_RE: Final = re.compile(r"<a\b[^>]*>.*?</a>|<[^>]+>", re.IGNORECASE | re.DOTALL)


class SearchQuery(NamedTuple):
    terms: tuple[str, ...] = ()
    filters: frozenset[FilterToken] = frozenset()

    @property
    def is_active(self) -> bool:
        return bool(self.terms or self.filters)

    @property
    def narrows_results(self) -> bool:
        # @desc alone only widens which fields are searched once terms are entered
        return bool(self.terms or (self.filters - {FilterToken.DESC}))

    @property
    def is_shortcut_only(self) -> bool:
        return bool(self.filters & _SHORTCUT_FILTERS)

    @property
    def active_filter_count(self) -> int:
        return len(self.filters)

    def matches(
        self,
        primary_haystack: str,
        *,
        description_haystack: str = "",
        extra_haystack: str = "",
        is_shortcut: bool = False,
        is_modified: bool | Callable[[], bool] = False,
        is_conflict: bool | Callable[[], bool] = False,
        is_unbound: bool | Callable[[], bool] = False,
    ) -> bool:
        def eval_flag(flag: bool | Callable[[], bool]) -> bool:
            return flag() if callable(flag) else flag

        if self.is_shortcut_only and not is_shortcut:
            return False
        if FilterToken.CONFLICT in self.filters and not eval_flag(is_conflict):
            return False
        if FilterToken.UNBOUND in self.filters and not eval_flag(is_unbound):
            return False
        if FilterToken.MODIFIED in self.filters and not eval_flag(is_modified):
            return False
        if not self.terms:
            return True

        haystack = primary_haystack
        if extra_haystack:
            haystack = f"{haystack} {extra_haystack}"
        if FilterToken.DESC in self.filters and description_haystack:
            haystack = f"{haystack} {description_haystack}"

        return all(term in haystack for term in self.terms)

    @classmethod
    def parse(cls, text: str) -> Self:
        terms = list[str]()
        filters = set[FilterToken]()

        for raw_token in text.split():
            token = raw_token.casefold()
            if (filter_token := FilterToken.from_text(token)) is not None:
                filters.add(filter_token)
            else:
                terms.append(token)

        return cls(tuple(terms), frozenset(filters))


def toggle_filter_token(text: str, token: FilterToken, enabled: bool) -> str:
    aliases = token.aliases
    tokens = text.split()

    if enabled:
        return " ".join(tokens) if any(t.casefold() in aliases for t in tokens) else " ".join((*tokens, token))

    return " ".join(t for t in tokens if t.casefold() not in aliases)


def strip_whats_this_html(raw: str | None) -> str:
    if not raw:
        return ""
    # Drop documentation link anchors added by format_whats_this so boilerplate text does not pollute matches
    return " ".join(html.unescape(_HTML_RE.sub(" ", raw)).split()).casefold()


def build_haystack(*parts: str | None) -> str:
    return " ".join(" ".join(part for part in parts if part).split()).casefold()


def values_equal(current: Any, default: Any) -> bool:
    # Exclude bool (an int subclass) from float tolerance while letting int-backed checkboxes compare equal to bool
    if (
        type(current) in (int, float)
        and type(default) in (int, float)
        and (isinstance(current, float) or isinstance(default, float))
    ):
        return (
            True
            if math.isnan(current) and math.isnan(default)
            else math.isclose(current, default, rel_tol=1e-6, abs_tol=1e-9)
        )

    return bool(current == default)
