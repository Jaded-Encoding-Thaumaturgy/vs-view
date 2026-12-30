from __future__ import annotations

import asyncio
from concurrent.futures import CancelledError

import pytest
from PySide6.QtCore import QObject, QThread, QTimer
from PySide6.QtWidgets import QApplication
from pytestqt.qtbot import QtBot
from shiboken6 import Shiboken
from vsengine.futures import UnifiedFuture
from vsengine.loops import Cancelled

from vsview.api import QtFuture, safe_delete_later, stop_and_delete_timer
from vsview.vsenv.loop import QtEventLoop

pytestmark = [pytest.mark.unit, pytest.mark.qt]


def test_qtfuture_then_runs_on_main_thread_for_valid_owner(
    vsview_event_loop: QtEventLoop, qapp: QApplication, qtbot: QtBot
) -> None:
    owner = QObject()
    seen: list[tuple[int, QThread | None]] = []

    fut = vsview_event_loop.to_thread(lambda: 21)
    assert isinstance(fut, QtFuture)

    chained = fut.then(lambda v: seen.append((v * 2, QThread.currentThread())), on_loop=True, owner=owner)
    assert isinstance(chained, QtFuture)

    qtbot.waitUntil(chained.done, timeout=2000)
    assert seen == [(42, qapp.thread())]


def test_qtfuture_then_skips_when_owner_deleted_and_raises_cancelled(
    vsview_event_loop: QtEventLoop, qtbot: QtBot
) -> None:
    owner = QObject()
    called: list[int] = []
    downstream_called: list[object] = []
    done_exceptions: list[BaseException | None] = []

    fut = QtFuture[int]()
    chained = fut.then(called.append, on_loop=True, owner=owner)
    chained.then(downstream_called.append)
    done_fut = chained.add_loop_callback(lambda f: done_exceptions.append(f.exception()))

    Shiboken.delete(owner)
    fut.set_result(99)

    qtbot.waitUntil(done_fut.done, timeout=2000)
    assert called == []
    assert downstream_called == []
    assert isinstance(chained.exception(), Cancelled)
    assert len(done_exceptions) == 1
    assert isinstance(done_exceptions[0], Cancelled)


def test_qtfuture_then_tuple_owner_checks_all_targets(vsview_event_loop: QtEventLoop, qtbot: QtBot) -> None:
    parent = QObject()
    child = QObject()
    called: list[str] = []

    fut = QtFuture[str]()
    chained = fut.then(called.append, on_loop=True, owner=(parent, child))

    Shiboken.delete(child)
    fut.set_result("hello")

    qtbot.waitUntil(chained.done, timeout=2000)
    assert called == []
    assert isinstance(chained.exception(), Cancelled)


def test_qtfuture_then_when_predicate_and_downstream_done_callback(
    vsview_event_loop: QtEventLoop, qtbot: QtBot
) -> None:
    owner = QObject()
    active = False
    success_calls: list[int] = []
    done_calls: list[bool] = []

    fut = QtFuture[int]()
    chained = fut.then(
        success_calls.append,
        on_loop=True,
        owner=owner,
        when=lambda: active,
    ).add_loop_callback(lambda _: done_calls.append(True), owner=owner)

    fut.set_result(7)
    qtbot.waitUntil(chained.done, timeout=2000)

    assert success_calls == []
    assert done_calls == [True]


@pytest.mark.parametrize(
    ("exc", "ignore_cancelled", "expected_calls"),
    [
        (Cancelled("stop"), True, 0),
        (CancelledError(), True, 0),
        (asyncio.CancelledError(), True, 0),
        (Cancelled("stop"), False, 1),
        (ValueError("boom"), True, 1),
    ],
)
def test_qtfuture_then_ignore_cancelled(
    vsview_event_loop: QtEventLoop,
    qtbot: QtBot,
    exc: BaseException,
    ignore_cancelled: bool,
    expected_calls: int,
) -> None:
    owner = QObject()
    errors: list[BaseException] = []

    fut = QtFuture[int]()
    chained = fut.then(err_cb=errors.append, on_loop=True, owner=owner, ignore_cancelled=ignore_cancelled)
    fut.set_exception(exc)

    qtbot.waitUntil(chained.done, timeout=2000)
    assert len(errors) == expected_calls
    if expected_calls == 0:
        assert chained.exception() is exc


def test_qtfuture_then_guards_cancel_cb(vsview_event_loop: QtEventLoop, qtbot: QtBot) -> None:
    owner = QObject()
    cancelled: list[bool] = []

    fut = QtFuture[int]()
    chained = fut.then(lambda v: v, cancel_cb=lambda: cancelled.append(True), on_loop=True, owner=owner)

    Shiboken.delete(owner)
    chained.cancel()
    qtbot.wait(20)

    assert cancelled == []


def test_qtfuture_add_loop_callback_guards_owner_and_when(vsview_event_loop: QtEventLoop, qtbot: QtBot) -> None:
    owner = QObject()
    seen: list[int] = []

    fut = QtFuture[int]()
    done_fut = fut.add_loop_callback(lambda f: seen.append(f.result()), owner=owner, when=lambda: False)
    assert isinstance(done_fut, QtFuture)

    fut.set_result(123)
    qtbot.waitUntil(done_fut.done, timeout=2000)

    assert seen == []
    assert done_fut.result() == 123


def test_qtfuture_from_future_wraps_unified_future(vsview_event_loop: QtEventLoop, qtbot: QtBot) -> None:
    owner = QObject()
    seen: list[str] = []

    raw = UnifiedFuture[str]()
    wrapped = QtFuture.from_future(raw)
    assert isinstance(wrapped, QtFuture)

    chained = wrapped.then(seen.append, on_loop=True, owner=owner)
    raw.set_result("ok")

    qtbot.waitUntil(chained.done, timeout=2000)
    assert seen == ["ok"]


def test_qtfuture_map_and_catch_preserve_type_and_guards(vsview_event_loop: QtEventLoop, qtbot: QtBot) -> None:
    owner = QObject()
    seen: list[int] = []

    fut = QtFuture[int]()
    mapped = fut.map(lambda v: v * 2, on_loop=True, owner=owner)
    assert isinstance(mapped, QtFuture)
    done_fut = mapped.add_loop_callback(lambda f: seen.append(f.result()), owner=owner)

    fut.set_result(21)
    qtbot.waitUntil(done_fut.done, timeout=2000)
    assert seen == [42]

    err_fut = QtFuture[int]()
    errors: list[BaseException] = []
    caught = err_fut.catch(errors.append, on_loop=True, owner=owner, ignore_cancelled=True)
    assert isinstance(caught, QtFuture)

    exc = Cancelled("stop")
    err_fut.set_exception(exc)
    qtbot.waitUntil(caught.done, timeout=2000)
    assert errors == []
    assert caught.exception() is exc


def test_safe_delete_later_handles_none_valid_and_deleted(qtbot: QtBot) -> None:
    safe_delete_later(None)

    obj = QObject()
    safe_delete_later(obj)
    qtbot.waitUntil(lambda: not Shiboken.isValid(obj), timeout=2000)
    assert not Shiboken.isValid(obj)

    # Calling again on an already-deleted QObject is a safe no-op.
    safe_delete_later(obj)


def test_stop_and_delete_timer_handles_none_active_and_deleted(qtbot: QtBot) -> None:
    stop_and_delete_timer(None)

    fired: list[bool] = []
    timer = QTimer()
    timer.timeout.connect(lambda: fired.append(True))
    timer.start(10)

    stop_and_delete_timer(timer)
    assert not timer.isActive()
    qtbot.waitUntil(lambda: not Shiboken.isValid(timer), timeout=2000)
    assert fired == []

    # Calling again on an already-deleted QTimer is a safe no-op.
    stop_and_delete_timer(timer)
