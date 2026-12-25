from __future__ import annotations

import weakref
from collections.abc import Callable, Hashable
from functools import partial
from logging import getLogger
from threading import Lock
from typing import Any

from PySide6.QtCore import QObject
from vsengine.loops import Cancelled

from ..utils import connect_destroyed, disconnect_destroyed

logger = getLogger(__name__)


class CallbackHandle:
    """Removes one registered callback."""

    __slots__ = ("_remove",)

    def __init__(self, remove: Callable[[], bool]) -> None:
        self._remove = remove

    def remove(self) -> bool:
        """
        Remove the callback.

        Returns:
            True when the callback was still registered.
            False when it was already removed or has already run.
        """
        return self._remove()


class CallbackRegistry:
    def __init__(self) -> None:
        self._lock = Lock()
        self._callbacks = dict[Hashable, Callable[[], Any]]()
        self._cleanups = dict[Hashable, tuple[weakref.ReferenceType[QObject], Callable[..., Any]]]()

    def add[**P](self, cb: Callable[P, Any], /, *args: P.args, **kwargs: P.kwargs) -> CallbackHandle:
        key = _make_key(cb, args, kwargs)
        remove = partial(self._discard, key)
        owner = getattr(cb, "__self__", None)
        owner_qobj = owner if isinstance(owner, QObject) else None
        owner_ref = weakref.ref(owner_qobj) if owner_qobj is not None else None

        with self._lock:
            if key in self._callbacks:
                return CallbackHandle(remove)
            self._callbacks[key] = partial(cb, *args, **kwargs) if args or kwargs else cb  # pyrefly: ignore[unsupported-operation]
            if owner_ref is not None:
                self._cleanups[key] = (owner_ref, remove)

        if owner_qobj is not None:

            def is_active() -> bool:
                with self._lock:
                    return key in self._callbacks

            connect_destroyed(owner_qobj, remove, is_active=is_active)

        return CallbackHandle(remove)

    def remove[**P](self, cb: Callable[P, Any], /, *args: P.args, **kwargs: P.kwargs) -> bool:
        return self._discard(_make_key(cb, args, kwargs))

    def snapshot(self) -> list[Callable[[], Any]]:
        with self._lock:
            return list(self._callbacks.values())

    def take_all(self) -> list[Callable[[], Any]]:
        with self._lock:
            callbacks = list(self._callbacks.values())
            cleanups = list(self._cleanups.values())
            self._callbacks.clear()
            self._cleanups.clear()

        for owner_ref, remove in cleanups:
            if (owner := owner_ref()) is not None:
                disconnect_destroyed(owner, remove)

        return callbacks

    def run_callbacks(self, owner: object, *, take_all: bool = True, reverse: bool = True) -> None:
        cbs = self.take_all() if take_all else self.snapshot()
        if reverse:
            cbs.reverse()

        for cb in cbs:
            try:
                cb()
            except Cancelled as e:
                logger.debug("Callback %r of %r was cancelled: %s", cb, owner, e)
            except Exception:
                logger.exception("Error running callback %r of %r", cb, owner)

    def _discard(self, key: Hashable) -> bool:
        with self._lock:
            removed = self._callbacks.pop(key, None) is not None
            cleanup_entry = self._cleanups.pop(key, None)

        if cleanup_entry is not None and (owner := cleanup_entry[0]()) is not None:
            disconnect_destroyed(owner, cleanup_entry[1])

        return removed


def _make_key(cb: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]) -> Hashable:
    key = (cb, args, tuple(kwargs.items()))
    try:
        hash(key)
    except TypeError:
        return object()
    return key
