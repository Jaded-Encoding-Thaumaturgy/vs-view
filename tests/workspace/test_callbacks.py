from __future__ import annotations

import gc
import weakref
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import pytest
import shiboken6
from PySide6.QtCore import QObject, QTimer
from PySide6.QtWidgets import QApplication
from shiboken6 import Shiboken

from vsview.app.workspace.callbacks import CallbackRegistry
from vsview.vsenv import QtEventLoop

pytestmark = [pytest.mark.unit]


if TYPE_CHECKING:

    class QObjectMethod:
        __self__: Shiboken.Object  # pyrefly: ignore[uninitialized-instance-variable]

        def __call__(self, *args: Any, **kwargs: Any) -> Any: ...


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [pytest.param("a", "a", ["a"], id="same-arguments"), pytest.param("a", "b", ["a", "b"], id="other-arguments")],
)
def test_adding_the_same_callable_with_the_same_arguments_keeps_one_entry(
    first: str, second: str, expected: list[str]
) -> None:
    calls = list[str]()
    registry = CallbackRegistry()

    registry.add(calls.append, first)
    registry.add(calls.append, second)
    for cb in registry.take_all():
        cb()

    assert calls == expected


def test_arguments_that_cannot_be_hashed_are_kept_each_time_and_only_their_handle_removes_them() -> None:
    calls = list[list[int]]()
    registry = CallbackRegistry()

    handle = registry.add(calls.append, [1])
    registry.add(calls.append, [1])
    removed_by_arguments = registry.remove(calls.append, [1])
    removed_by_handle = handle.remove()
    for cb in registry.take_all():
        cb()

    assert removed_by_arguments is False
    assert removed_by_handle is True
    assert calls == [[1]]


def test_handle_remove_unregisters_the_callback() -> None:
    calls = list[str]()
    registry = CallbackRegistry()
    handle = registry.add(calls.append, "removed")
    registry.add(calls.append, "kept")

    first = handle.remove()
    second = handle.remove()
    for cb in registry.take_all():
        cb()

    assert first is True
    assert second is False
    assert calls == ["kept"]


def test_remove_unregisters_the_entry_with_the_same_callable_and_arguments() -> None:
    calls = list[str]()

    def record(name: str, *, suffix: str = "") -> None:
        calls.append(name + suffix)

    registry = CallbackRegistry()
    registry.add(record, "a", suffix="!")
    registry.add(record, "b")

    removed = registry.remove(record, "a", suffix="!")
    removed_again = registry.remove(record, "a", suffix="!")
    for cb in registry.take_all():
        cb()

    assert removed is True
    assert removed_again is False
    assert calls == ["b"]


def test_snapshot_keeps_the_callbacks_and_take_all_removes_them() -> None:
    calls = list[str]()
    registry = CallbackRegistry()
    registry.add(calls.append, "a")
    registry.add(calls.append, "b")

    snapshot = registry.snapshot()
    taken = registry.take_all()
    left = registry.snapshot()

    assert len(snapshot) == 2
    for cb in taken:
        cb()
    assert calls == ["a", "b"]
    assert left == []


class _Owner(QObject):
    def cleanup(self) -> None: ...


@pytest.mark.qt
@pytest.mark.parametrize(
    "make_callback",
    [pytest.param(lambda: _Owner().cleanup, id="python-method"), pytest.param(lambda: QTimer().stop, id="qt-method")],
)
def test_a_method_of_a_destroyed_qobject_is_removed(
    qapp: QApplication, vsview_event_loop: QtEventLoop, make_callback: Callable[[], QObjectMethod]
) -> None:
    registry = CallbackRegistry()
    cb = make_callback()
    registry.add(cb)
    owner = cb.__self__
    del cb

    shiboken6.delete(owner)

    assert registry.snapshot() == []


@pytest.mark.qt
@pytest.mark.parametrize("clear_via", ["remove", "take_all"])
def test_removed_qobject_callback_releases_registry_reference(
    qapp: QApplication, vsview_event_loop: QtEventLoop, clear_via: str
) -> None:
    owner = _Owner()
    registry = CallbackRegistry()
    reg_ref = weakref.ref(registry)
    handle = registry.add(owner.cleanup)

    if clear_via == "remove":
        assert handle.remove() is True
    else:
        assert len(registry.take_all()) == 1

    del handle, registry
    gc.collect()

    assert reg_ref() is None
