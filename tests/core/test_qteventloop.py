from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import CancelledError as ConcurrentCancelledError
from contextvars import ContextVar

import pytest
from PySide6.QtCore import QRunnable, QThread, QThreadPool
from PySide6.QtWidgets import QApplication
from pytestqt.qtbot import QtBot
from shiboken6 import Shiboken
from vsengine.futures import UnifiedFuture
from vsengine.loops import Cancelled, set_loop

from vsview.vsenv.loop import QtEventLoop, TaskLane, run_in_background, run_in_loop

pytestmark = [pytest.mark.integration, pytest.mark.qt, pytest.mark.vpy("no-core")]


@pytest.fixture
def qt_loop(qapp: QApplication) -> QtEventLoop:
    loop = QtEventLoop(qapp)
    set_loop(loop)
    return loop


def test_qteventloop_lifecycle(qapp: QApplication) -> None:
    loop = QtEventLoop(qapp)
    loop.attach()

    def is_cancelled() -> bool:
        return loop.is_cancelled

    assert is_cancelled() is False

    loop.cancel()
    assert is_cancelled() is True

    loop.reset_cancel()
    assert is_cancelled() is False

    loop.detach()


def test_from_thread_execution_main_and_bg(qt_loop: QtEventLoop, qapp: QApplication, qtbot: QtBot) -> None:
    # Schedule from main thread
    executed_thread: QThread | None = None

    def main_func(val: int) -> int:
        nonlocal executed_thread
        executed_thread = QThread.currentThread()
        return val * 2

    fut1 = qt_loop.from_thread(main_func, 21)
    qtbot.waitUntil(fut1.done, timeout=2000)
    assert fut1.result() == 42
    assert executed_thread == qapp.thread()

    # Schedule from background thread
    bg_result: int | None = None

    def bg_worker() -> None:
        nonlocal bg_result
        fut2 = qt_loop.from_thread(main_func, 50)
        bg_result = fut2.result()

    t = threading.Thread(target=bg_worker)
    t.start()
    qtbot.waitUntil(lambda: bg_result is not None, timeout=2000)
    t.join()
    assert bg_result == 100


def test_from_thread_exception_handling(qt_loop: QtEventLoop, qtbot: QtBot) -> None:
    def error_func() -> None:
        raise ValueError("standard error")

    fut1 = qt_loop.from_thread(error_func)
    qtbot.waitUntil(fut1.done, timeout=2000)
    assert isinstance(fut1.exception(), ValueError)
    with pytest.raises(ValueError, match="standard error"):
        fut1.result()

    # Cancelled exception (vsengine Cancelled)
    def cancel_func() -> None:
        raise Cancelled("cancelled task")

    fut2 = qt_loop.from_thread(cancel_func)
    qtbot.waitUntil(fut2.done, timeout=2000)
    assert isinstance(fut2.exception(), Cancelled)
    assert str(fut2.exception()) == "cancelled task"

    # asyncio CancelledError
    def asyncio_cancel_func() -> None:
        raise asyncio.CancelledError("asyncio cancelled")

    fut3 = qt_loop.from_thread(asyncio_cancel_func)
    qtbot.waitUntil(fut3.done, timeout=2000)
    assert isinstance(fut3.exception(), asyncio.CancelledError)
    assert str(fut3.exception()) == "asyncio cancelled"


def test_to_thread_execution_and_naming(qt_loop: QtEventLoop) -> None:
    # Default name via to_thread
    default_thread_name = ""

    def default_named_func(a: int, b: int) -> int:
        nonlocal default_thread_name
        default_thread_name = threading.current_thread().name
        return a + b

    fut1 = qt_loop.to_thread(default_named_func, 10, 20)
    assert fut1.result(timeout=2.0) == 30
    assert default_thread_name == "default_named_func"

    # Custom name via to_thread_named
    named_func_name = ""

    def named_func() -> str:
        nonlocal named_func_name
        named_func_name = threading.current_thread().name
        return "ok"

    fut2 = qt_loop.to_thread_named("CustomWorkerThread", named_func)
    assert fut2.result(timeout=2.0) == "ok"
    assert named_func_name == "CustomWorkerThread"


def test_to_thread_exception_handling(qt_loop: QtEventLoop) -> None:
    def fail_func() -> None:
        raise RuntimeError("bg thread failure")

    fut1 = qt_loop.to_thread(fail_func)
    with pytest.raises(RuntimeError, match="bg thread failure"):
        fut1.result(timeout=2.0)

    def cancel_func() -> None:
        raise Cancelled("bg task cancelled")

    fut2 = qt_loop.to_thread(cancel_func)
    assert isinstance(fut2.exception(timeout=2.0), Cancelled)
    assert str(fut2.exception(timeout=2.0)) == "bg task cancelled"

    def concurrent_cancel_func() -> None:
        raise ConcurrentCancelledError("bg task concurrent cancelled")

    fut3 = qt_loop.to_thread_named("ConcurrentCancelWorker", concurrent_cancel_func)
    assert isinstance(fut3.exception(timeout=2.0), ConcurrentCancelledError)
    assert str(fut3.exception(timeout=2.0)) == "bg task concurrent cancelled"


def test_from_thread_pre_cancelled_future(qt_loop: QtEventLoop, qtbot: QtBot) -> None:
    called = False

    def is_called() -> bool:
        return called

    def inner_task() -> None:
        nonlocal called
        called = True

    def bg_worker() -> None:
        fut1 = qt_loop.from_thread(inner_task)
        assert fut1.cancel()

    t = threading.Thread(target=bg_worker)
    t.start()
    t.join()

    qtbot.wait(100)
    assert is_called() is False


def test_to_thread_pre_cancelled_future(qt_loop: QtEventLoop, qtbot: QtBot) -> None:
    called = False

    def is_called() -> bool:
        return called

    def task() -> None:
        nonlocal called
        called = True

    fut_real = qt_loop.to_thread(task)
    assert fut_real.cancel()
    qtbot.wait(100)
    assert is_called() is False


def test_next_cycle(qt_loop: QtEventLoop, qtbot: QtBot) -> None:
    # Normal cycle defers to the next event-loop turn even from the main thread
    fut1 = qt_loop.next_cycle()
    assert not fut1.done()
    qtbot.waitUntil(fut1.done, timeout=2000)
    assert fut1.result() is None

    # Cancelled cycle
    qt_loop.cancel()
    fut2 = qt_loop.next_cycle()
    assert isinstance(fut2.exception(), Cancelled)


def test_from_thread_from_a_worker_fails_at_once_after_cancel(qt_loop: QtEventLoop, qapp: QApplication) -> None:
    called = False

    def is_called() -> bool:
        return called

    def task() -> None:
        nonlocal called
        called = True

    qt_loop.cancel()
    errors = list[BaseException | None]()

    # The main thread pumps no events here, so a queued call would leave the worker waiting until its timeout.
    worker = threading.Thread(target=lambda: errors.append(qt_loop.from_thread(task).exception(timeout=2.0)))
    worker.start()
    worker.join()
    qapp.processEvents()

    assert len(errors) == 1
    assert isinstance(errors[0], Cancelled)
    assert is_called() is False


def test_cancel_fails_the_main_thread_calls_that_are_still_queued(qt_loop: QtEventLoop, qapp: QApplication) -> None:
    called = False

    def is_called() -> bool:
        return called

    def task() -> None:
        nonlocal called
        called = True

    queued = threading.Event()
    errors = list[BaseException | None]()

    def bg_worker() -> None:
        fut = qt_loop.from_thread(task)
        queued.set()
        errors.append(fut.exception(timeout=2.0))

    worker = threading.Thread(target=bg_worker)
    worker.start()
    assert queued.wait(2.0)

    qt_loop.cancel()
    worker.join()
    qapp.processEvents()

    assert len(errors) == 1
    assert isinstance(errors[0], Cancelled)
    assert is_called() is False


def test_wait_for_threads_main_thread(qt_loop: QtEventLoop) -> None:
    start_evt = threading.Event()
    finish_evt = threading.Event()

    def long_task() -> None:
        start_evt.set()
        finish_evt.wait(0.5)

    qt_loop.to_thread_named("LongTaskThread", long_task)
    assert start_evt.wait(2.0), "Task did not start in time"
    assert QThreadPool.globalInstance().activeThreadCount() > 0

    finish_evt.set()
    qt_loop.wait_for_threads(timeout_ms=1000)
    assert QThreadPool.globalInstance().activeThreadCount() == 0


def test_wait_for_threads_from_background_thread(qt_loop: QtEventLoop) -> None:
    called = False

    def is_called() -> bool:
        return called

    def bg_task_calling_wait() -> bool:
        nonlocal called
        qt_loop.wait_for_threads(timeout_ms=500)
        called = True
        return True

    fut = qt_loop.to_thread_named("SelfWaitWorker", bg_task_calling_wait)
    assert fut.result(timeout=2.0) is True
    assert is_called() is True


def test_wait_for_threads_returns_after_the_timeout_while_a_task_still_runs(qt_loop: QtEventLoop) -> None:
    start_evt = threading.Event()
    block_evt = threading.Event()

    def blocking_task() -> None:
        start_evt.set()
        block_evt.wait(5.0)

    try:
        fut = qt_loop.to_thread_named("BlockingTask", blocking_task)
        assert start_evt.wait(2.0), "Task did not start in time"

        start = time.perf_counter()
        qt_loop.wait_for_threads(timeout_ms=50)
        elapsed = time.perf_counter() - start

        assert elapsed < 2.0
        assert fut.done() is False
    finally:
        block_evt.set()
        qt_loop.wait_for_threads(timeout_ms=1000)


def test_wait_for_threads_owner_isolation(qt_loop: QtEventLoop) -> None:
    wk_a = object()
    wk_b = object()

    a_started = threading.Event()
    a_finish = threading.Event()

    def long_task_a() -> None:
        a_started.set()
        a_finish.wait(1.0)

    qt_loop.to_thread_scoped(wk_a, "WorkspaceATask", long_task_a)
    assert a_started.wait(2.0), "Task A did not start"

    # Task in workspace B calling wait_for_threads with owner=wk_b should return immediately
    t0 = time.perf_counter()
    qt_loop.wait_for_threads(timeout_ms=1000, owner=wk_b)
    elapsed = time.perf_counter() - t0

    assert elapsed < 0.2, f"Expected instant return, took {elapsed:.3f}s"

    a_finish.set()
    qt_loop.wait_for_threads(timeout_ms=1000, owner=wk_a)


def test_wait_for_threads_names_filter(qt_loop: QtEventLoop) -> None:
    started = threading.Event()
    finish = threading.Event()

    def blocked_task() -> None:
        started.set()
        finish.wait(1.0)

    qt_loop.to_thread_named("UnrelatedTask", blocked_task)
    assert started.wait(2.0), "Task did not start"

    # Waiting for "OtherTask" should return immediately
    t0 = time.perf_counter()
    qt_loop.wait_for_threads(timeout_ms=1000, names=["OtherTask"])
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.2, f"Expected instant return, took {elapsed:.3f}s"

    finish.set()
    qt_loop.wait_for_threads(timeout_ms=1000)


def test_wait_for_threads_same_name_concurrent(qt_loop: QtEventLoop) -> None:
    wk_1 = object()
    wk_2 = object()

    r1_called = False
    r2_called = False

    def is_r1_called() -> bool:
        return r1_called

    def is_r2_called() -> bool:
        return r2_called

    def reload_worker_1() -> bool:
        nonlocal r1_called
        qt_loop.wait_for_threads(timeout_ms=500, owner=wk_1)
        r1_called = True
        return True

    def reload_worker_2() -> bool:
        nonlocal r2_called
        qt_loop.wait_for_threads(timeout_ms=500, owner=wk_2)
        r2_called = True
        return True

    fut1 = qt_loop.to_thread_scoped(wk_1, "ReloadContent", reload_worker_1)
    fut2 = qt_loop.to_thread_scoped(wk_2, "ReloadContent", reload_worker_2)

    assert fut1.result(timeout=2.0) is True
    assert fut2.result(timeout=2.0) is True
    assert is_r1_called() is True
    assert is_r2_called() is True


@pytest.mark.usefixtures("isolate_windows_asyncio")
def test_run_in_loop_decorator(qt_loop: QtEventLoop, qtbot: QtBot) -> None:
    # Sync function with return_future=True (default)
    @run_in_loop
    def add_sync(a: int, b: int) -> int:
        return a + b

    fut1 = add_sync(3, 4)
    assert isinstance(fut1, UnifiedFuture)
    qtbot.waitUntil(fut1.done, timeout=2000)
    assert fut1.result() == 7

    # Sync function with return_future=False
    @run_in_loop(return_future=False)
    def add_sync_direct(a: int, b: int) -> int:
        return a + b

    assert add_sync_direct(10, 20) == 30

    # Async function with return_future=True
    @run_in_loop
    async def add_async(a: int, b: int) -> int:
        await asyncio.sleep(0.01)
        return a + b

    fut2 = add_async(5, 6)
    assert isinstance(fut2, UnifiedFuture)
    qtbot.waitUntil(fut2.done, timeout=2000)
    assert fut2.result() == 11

    # Async function with return_future=False
    @run_in_loop(return_future=False)
    async def add_async_direct(a: int, b: int) -> int:
        await asyncio.sleep(0.01)
        return a + b

    assert add_async_direct(100, 200) == 300


@pytest.mark.usefixtures("isolate_windows_asyncio")
def test_run_in_background_decorator(qt_loop: QtEventLoop) -> None:
    # Sync function default
    @run_in_background
    def sync_bg(x: int) -> int:
        return x * 3

    fut1 = sync_bg(10)
    assert fut1.result(timeout=2.0) == 30

    # Sync function with custom thread name
    thread_name = ""

    @run_in_background(name="NamedBgWorker")
    def sync_named_bg() -> str:
        nonlocal thread_name
        thread_name = threading.current_thread().name
        return "bg_done"

    fut2 = sync_named_bg()
    assert fut2.result(timeout=2.0) == "bg_done"
    assert thread_name == "NamedBgWorker"

    # Async function in background
    @run_in_background
    async def async_bg(val: str) -> str:
        await asyncio.sleep(0.01)
        return f"hello {val}"

    fut3 = async_bg("world")
    assert fut3.result(timeout=2.0) == "hello world"


@pytest.mark.usefixtures("isolate_windows_asyncio")
def test_run_coro_existing_event_loop(qt_loop: QtEventLoop) -> None:
    main_thread = threading.current_thread()

    @run_in_loop
    async def coro1() -> str:
        @run_in_loop
        async def innercoro() -> str:
            assert threading.current_thread() == main_thread
            await asyncio.sleep(0)
            return "simple"

        return await innercoro()

    assert coro1().result(timeout=2.0) == "simple"


@pytest.mark.usefixtures("isolate_windows_asyncio")
def test_run_coro_existing_event_loop_exception(qt_loop: QtEventLoop) -> None:
    main_thread = threading.current_thread()

    @run_in_loop
    async def coro1() -> str:
        @run_in_loop
        async def innercoro() -> str:
            assert threading.current_thread() == main_thread
            await asyncio.sleep(0)
            raise ValueError("inner failure")

        return await innercoro()

    fut = coro1()
    with pytest.raises(ValueError, match="inner failure"):
        fut.result(timeout=2.0)

    @run_in_loop
    async def coro2() -> str:
        @run_in_loop
        async def innercoro() -> str:
            assert threading.current_thread() == main_thread
            await asyncio.sleep(0)
            raise asyncio.CancelledError

        return await innercoro()

    fut = coro2()
    with pytest.raises(Cancelled, match=r"^$"):
        fut.result(timeout=2.0)


@pytest.mark.usefixtures("isolate_windows_asyncio")
def test_run_coro_existing_event_loop_nested(qt_loop: QtEventLoop) -> None:
    main_thread = threading.current_thread()

    @run_in_loop
    async def level1() -> str:
        assert threading.current_thread() == main_thread

        @run_in_loop
        async def level2() -> str:
            assert threading.current_thread() == main_thread

            @run_in_loop
            async def level3() -> str:
                assert threading.current_thread() == main_thread
                await asyncio.sleep(0)
                return "deep"

            return await level3()

        return await level2()

    assert level1().result(timeout=2.0) == "deep"


def test_to_thread_contextvars_propagation(qt_loop: QtEventLoop) -> None:
    test_var = ContextVar("test_var", default="default")
    test_var.set("custom_value")

    def worker() -> str:
        return test_var.get()

    fut = qt_loop.to_thread(worker)
    assert fut.result(timeout=2.0) == "custom_value"


def test_run_in_background_owner_detection(qt_loop: QtEventLoop) -> None:
    from vsview.app.workspace import BaseWorkspace

    class FakeWorkspace(BaseWorkspace):
        @run_in_background(name="FakeTask")
        def do_work(self) -> str:
            return "done"

    wk = FakeWorkspace.__new__(FakeWorkspace)
    fut = wk.do_work()
    assert fut in qt_loop._tracked_tasks
    assert qt_loop._tracked_tasks[fut].owner is wk
    assert fut.result(timeout=2.0) == "done"


def test_task_lanes_isolate_cleanup_and_waiter_from_saturated_default_pool(qt_loop: QtEventLoop) -> None:
    pool = QThreadPool.globalInstance()
    original_max = pool.maxThreadCount()
    started = threading.Event()
    release = threading.Event()

    def occupy_default() -> None:
        started.set()
        release.wait(5.0)

    blocker: UnifiedFuture[None] | None = None
    try:
        pool.setMaxThreadCount(1)
        blocker = qt_loop.to_thread_in_lane(TaskLane.DEFAULT, None, "DefaultBlocker", occupy_default)
        assert started.wait(2.0), "Default blocker did not start"

        cleanup_fut = qt_loop.to_thread_in_lane(TaskLane.CLEANUP, None, "CleanupTask", lambda: "cleanup")
        waiter_fut = qt_loop.to_thread_in_lane(TaskLane.WAITER, None, "WaiterTask", lambda: "waiter")

        assert cleanup_fut.result(timeout=2.0) == "cleanup"
        assert waiter_fut.result(timeout=2.0) == "waiter"
    finally:
        release.set()
        pool.setMaxThreadCount(original_max)
        if blocker is not None:
            blocker.result(timeout=2.0)


def test_to_thread_leaves_no_stale_qrunnable_shiboken_wrappers(qt_loop: QtEventLoop) -> None:
    before = sum(isinstance(w, QRunnable) for w in Shiboken.getAllValidWrappers())
    fut = qt_loop.to_thread(lambda: 42)
    assert fut.result(timeout=2.0) == 42
    qt_loop.wait_for_threads(timeout_ms=1000)
    after = sum(isinstance(w, QRunnable) for w in Shiboken.getAllValidWrappers())

    assert after == before
