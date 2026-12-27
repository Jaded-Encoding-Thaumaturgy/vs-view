from __future__ import annotations

import asyncio
import threading
import time
from collections import Counter
from collections.abc import Callable, Coroutine, Generator, Sequence
from concurrent.futures import CancelledError, Future, wait
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from enum import Enum
from functools import wraps
from inspect import iscoroutinefunction
from logging import DEBUG, getLogger
from types import NoneType
from typing import Any, Literal, NamedTuple, Protocol, overload, override

import vsengine
from jetpytools import MISSING, CustomTypeError, CustomValueError, clamp
from PySide6.QtCore import QEventLoop, QObject, Qt, QThread, QThreadPool, Signal, Slot
from PySide6.QtWidgets import QApplication
from shiboken6 import Shiboken
from vsengine.futures import UnifiedFuture
from vsengine.loops import Cancelled, EventLoop, get_loop

type _CoroFunc[**P, R] = Callable[P, Coroutine[Any, Any, R]]
type _Func[**P, R] = Callable[P, R]
type LifetimeOwner = QObject | Sequence[QObject]


class QtFuture[T](UnifiedFuture[T]):
    """`UnifiedFuture` subclass with Qt `QObject` lifetime-guarded callbacks."""

    @overload
    def then[S](
        self,
        success_cb: Callable[[T], S],
        err_cb: None = None,
        cancel_cb: Callable[[], None] | None = None,
        *,
        on_loop: bool = False,
        owner: None = None,
        when: Callable[[], bool] | None = None,
        ignore_cancelled: bool = False,
    ) -> QtFuture[S]: ...
    @overload
    def then[S](
        self,
        success_cb: Callable[[T], S],
        err_cb: None = None,
        cancel_cb: Callable[[], None] | None = None,
        *,
        on_loop: Literal[True],
        owner: LifetimeOwner,
        when: Callable[[], bool] | None = None,
        ignore_cancelled: bool = False,
    ) -> QtFuture[S]: ...
    @overload
    def then[V](
        self,
        success_cb: None,
        err_cb: Callable[[BaseException], V],
        cancel_cb: Callable[[], None] | None = None,
        *,
        on_loop: bool = False,
        owner: None = None,
        when: Callable[[], bool] | None = None,
        ignore_cancelled: bool = False,
    ) -> QtFuture[T | V]: ...
    @overload
    def then[V](
        self,
        success_cb: None,
        err_cb: Callable[[BaseException], V],
        cancel_cb: Callable[[], None] | None = None,
        *,
        on_loop: Literal[True],
        owner: LifetimeOwner,
        when: Callable[[], bool] | None = None,
        ignore_cancelled: bool = False,
    ) -> QtFuture[T | V]: ...
    @overload
    def then[V](
        self,
        *,
        err_cb: Callable[[BaseException], V],
        cancel_cb: Callable[[], None] | None = None,
        on_loop: bool = False,
        owner: None = None,
        when: Callable[[], bool] | None = None,
        ignore_cancelled: bool = False,
    ) -> QtFuture[T | V]: ...
    @overload
    def then[V](
        self,
        *,
        err_cb: Callable[[BaseException], V],
        cancel_cb: Callable[[], None] | None = None,
        on_loop: Literal[True],
        owner: LifetimeOwner,
        when: Callable[[], bool] | None = None,
        ignore_cancelled: bool = False,
    ) -> QtFuture[T | V]: ...
    @overload
    def then[S, V](
        self,
        success_cb: Callable[[T], S],
        err_cb: Callable[[BaseException], V],
        cancel_cb: Callable[[], None] | None = None,
        *,
        on_loop: bool = False,
        owner: None = None,
        when: Callable[[], bool] | None = None,
        ignore_cancelled: bool = False,
    ) -> QtFuture[S | V]: ...
    @overload
    def then[S, V](
        self,
        success_cb: Callable[[T], S],
        err_cb: Callable[[BaseException], V],
        cancel_cb: Callable[[], None] | None = None,
        *,
        on_loop: Literal[True],
        owner: LifetimeOwner,
        when: Callable[[], bool] | None = None,
        ignore_cancelled: bool = False,
    ) -> QtFuture[S | V]: ...
    @overload
    def then[S, V](
        self,
        success_cb: Callable[[T], S] | None = None,
        err_cb: Callable[[BaseException], V] | None = None,
        cancel_cb: Callable[[], None] | None = None,
        *,
        on_loop: bool = False,
        owner: None = None,
        when: Callable[[], bool] | None = None,
        ignore_cancelled: bool = False,
    ) -> QtFuture[T | S | V]: ...
    @overload
    def then[S, V](
        self,
        success_cb: Callable[[T], S] | None = None,
        err_cb: Callable[[BaseException], V] | None = None,
        cancel_cb: Callable[[], None] | None = None,
        *,
        on_loop: Literal[True],
        owner: LifetimeOwner,
        when: Callable[[], bool] | None = None,
        ignore_cancelled: bool = False,
    ) -> QtFuture[T | S | V]: ...
    @override
    def then[S, V](
        self,
        success_cb: Callable[[T], S] | None = None,
        err_cb: Callable[[BaseException], V] | None = None,
        cancel_cb: Callable[[], None] | None = None,
        *,
        on_loop: bool = False,
        owner: LifetimeOwner | None = None,
        when: Callable[[], bool] | None = None,
        ignore_cancelled: bool = False,
    ) -> UnifiedFuture[Any]:
        """
        Attach fulfilment and/or rejection handlers, returning a new `QtFuture`.

        Args:
            success_cb: Called with the resolved value, or `None` to pass through.
            err_cb: Called with the exception, or `None` to pass through.
            cancel_cb: Optional callback invoked when the returned future is cancelled.
            on_loop: If True, execute callbacks on the Qt main loop. Required (`on_loop=True`)
                whenever `owner` is provided.
            owner: Optional `QObject` or sequence of `QObject`s whose C++ lifetime must remain valid
                (`Shiboken.isValid`) for the callbacks to run.
            when: Optional predicate evaluated on the callback thread; if it returns False, the
                callback is skipped and raises `Cancelled`.
            ignore_cancelled: If True, `Cancelled` / `CancelledError` exceptions are not passed to
                `err_cb` and are re-raised on the returned future.

        Raises:
            CustomValueError: If `owner` is provided without `on_loop=True`.
        """
        if owner is not None and not on_loop:
            raise CustomValueError("on_loop=True is required when owner is provided", self.then)

        if owner is None and when is None and not ignore_cancelled:
            return super().then(success_cb, err_cb, cancel_cb, on_loop=on_loop)

        targets = owner if isinstance(owner, tuple) else ((owner,) if owner is not None else ())

        def is_alive() -> bool:
            return all(Shiboken.isValid(obj) for obj in targets) and (when is None or when())

        if success_cb is not None:
            orig_success = success_cb

            def guarded_success(val: T) -> S:
                if not is_alive():
                    raise Cancelled("Callback owner is no longer valid")
                return orig_success(val)

            success_cb = guarded_success

        if err_cb is not None:
            orig_err = err_cb

            def guarded_err(exc: BaseException) -> V:
                if not is_alive():
                    raise Cancelled("Callback owner is no longer valid")
                if ignore_cancelled and isinstance(exc, (Cancelled, CancelledError, asyncio.CancelledError)):
                    raise exc
                return orig_err(exc)

            err_cb = guarded_err

        if cancel_cb is not None and (owner is not None or when is not None):
            orig_cancel = cancel_cb

            def guarded_cancel() -> None:
                if is_alive():
                    orig_cancel()

            cancel_cb = guarded_cancel

        return super().then(success_cb, err_cb, cancel_cb, on_loop=on_loop)

    @overload
    def map[V](
        self,
        cb: Callable[[T], V],
        cancel_cb: Callable[[], None] | None = None,
        *,
        on_loop: bool = False,
        owner: None = None,
        when: Callable[[], bool] | None = None,
    ) -> QtFuture[V]: ...
    @overload
    def map[V](
        self,
        cb: Callable[[T], V],
        cancel_cb: Callable[[], None] | None = None,
        *,
        on_loop: Literal[True],
        owner: LifetimeOwner,
        when: Callable[[], bool] | None = None,
    ) -> QtFuture[V]: ...
    @override
    def map[V](
        self,
        cb: Callable[[T], V],
        cancel_cb: Callable[[], None] | None = None,
        *,
        on_loop: bool = False,
        owner: LifetimeOwner | None = None,
        when: Callable[[], bool] | None = None,
    ) -> QtFuture[V]:
        """
        Transform the resolved value with `cb`, returning a new `QtFuture`.

        Args:
            cb: Called with the resolved value.
            cancel_cb: Optional callback invoked when the returned future is cancelled.
            on_loop: If True, execute `cb` on the Qt main loop. Required (`on_loop=True`)
                whenever `owner` is provided.
            owner: Optional `QObject` or tuple of `QObject`s whose C++ lifetime must remain valid
                (`Shiboken.isValid`) for `cb` and `cancel_cb` to run.
            when: Optional predicate evaluated on the callback thread; if it returns False, `cb`
                is skipped and raises `Cancelled`.

        Raises:
            CustomValueError: If `owner` is provided without `on_loop=True`.
        """
        if owner is None:
            return self.then(cb, None, cancel_cb, on_loop=on_loop, when=when)
        if not on_loop:
            raise CustomValueError("on_loop=True is required when owner is provided", self.map)
        return self.then(cb, None, cancel_cb, on_loop=True, owner=owner, when=when)

    @overload
    def catch[V](
        self,
        cb: Callable[[BaseException], V],
        cancel_cb: Callable[[], None] | None = None,
        *,
        on_loop: bool = False,
        owner: None = None,
        when: Callable[[], bool] | None = None,
        ignore_cancelled: bool = False,
    ) -> QtFuture[T | V]: ...
    @overload
    def catch[V](
        self,
        cb: Callable[[BaseException], V],
        cancel_cb: Callable[[], None] | None = None,
        *,
        on_loop: Literal[True],
        owner: LifetimeOwner,
        when: Callable[[], bool] | None = None,
        ignore_cancelled: bool = False,
    ) -> QtFuture[T | V]: ...
    @override
    def catch[V](
        self,
        cb: Callable[[BaseException], V],
        cancel_cb: Callable[[], None] | None = None,
        *,
        on_loop: bool = False,
        owner: LifetimeOwner | None = None,
        when: Callable[[], bool] | None = None,
        ignore_cancelled: bool = False,
    ) -> QtFuture[T | V]:
        """
        Recover from a rejection by handling the exception with `cb`, returning a new `QtFuture`.

        Args:
            cb: Called with the exception to produce a recovery value.
            cancel_cb: Optional callback invoked when the returned future is cancelled.
            on_loop: If True, execute `cb` on the Qt main loop. Required (`on_loop=True`)
                whenever `owner` is provided.
            owner: Optional `QObject` or tuple of `QObject`s whose C++ lifetime must remain valid
                (`Shiboken.isValid`) for `cb` and `cancel_cb` to run.
            when: Optional predicate evaluated on the callback thread; if it returns False, `cb`
                is skipped and raises `Cancelled`.
            ignore_cancelled: If True, `Cancelled` / `CancelledError` exceptions are not passed to
                `cb` and are re-raised on the returned future.

        Raises:
            CustomValueError: If `owner` is provided without `on_loop=True`.
        """
        if owner is None:
            return self.then(None, cb, cancel_cb, on_loop=on_loop, when=when, ignore_cancelled=ignore_cancelled)
        if not on_loop:
            raise CustomValueError("on_loop=True is required when owner is provided", self.catch)
        return self.then(None, cb, cancel_cb, on_loop=True, owner=owner, when=when, ignore_cancelled=ignore_cancelled)

    @override
    def add_loop_callback(
        self,
        func: Callable[[Future[T]], Any],
        cancel_cb: Callable[[], None] | None = None,
        *,
        owner: LifetimeOwner | None = None,
        when: Callable[[], bool] | None = None,
    ) -> QtFuture[T]:
        """
        Register a completion callback guaranteed to run on the Qt main loop.

        Args:
            func: Callback receiving the completed future.
            cancel_cb: Optional callback invoked when the returned future is cancelled.
            owner: Optional `QObject` or tuple of `QObject`s whose C++ lifetime must remain valid
                (`Shiboken.isValid`) for `func` and `cancel_cb` to run.
            when: Optional predicate evaluated on the Qt main loop; if it returns False, the
                callback is skipped while still forwarding the parent future's outcome.
        """
        if owner is None and when is None:
            return super().add_loop_callback(func, cancel_cb)

        targets = owner if isinstance(owner, tuple) else ((owner,) if owner is not None else ())

        def is_alive() -> bool:
            return all(Shiboken.isValid(obj) for obj in targets) and (when is None or when())

        orig_func = func

        def guarded_func(f: Future[T]) -> Any:
            if is_alive():
                return orig_func(f)
            return None

        func = guarded_func

        if cancel_cb is not None:
            orig_cancel = cancel_cb

            def guarded_cancel() -> None:
                if is_alive():
                    orig_cancel()

            cancel_cb = guarded_cancel

        return super().add_loop_callback(func, cancel_cb)


_logger = getLogger(__name__)
_current_task_future: ContextVar[UnifiedFuture[Any] | None] = ContextVar("_current_task_future", default=None)
_current_task_scope: ContextVar[TaskScope | None] = ContextVar("_current_task_scope", default=None)


class TaskLane(Enum):
    """Thread-pool lane separating leaf work, cleanup, and waiter tasks to avoid pool starvation."""

    DEFAULT = "default"
    CLEANUP = "cleanup"
    WAITER = "waiter"


class TaskScope:
    """Hierarchical, thread-safe ownership token for background tasks."""

    __slots__ = ("_name", "_parent")

    def __init__(self, name: str = "", *, parent: TaskScope | None = None) -> None:
        self._name = name
        self._parent = parent

    def __contains__(self, other: object) -> bool:
        return self.contains(other) if isinstance(other, (TaskScope, NoneType)) else False

    def __repr__(self) -> str:
        parts = list[str]()
        curr: TaskScope | None = self
        while curr is not None:
            if curr._name:
                parts.append(curr._name)
            curr = curr._parent
        label = "/".join(reversed(parts)) if parts else hex(id(self))
        return f"TaskScope({label!r})"

    @property
    def name(self) -> str:
        return self._name

    @property
    def parent(self) -> TaskScope | None:
        return self._parent

    def child(self, name: str = "") -> TaskScope:
        """Create a child scope whose tasks are included when querying or waiting on this scope."""
        return TaskScope(name, parent=self)

    def contains(self, other: TaskScope | None) -> bool:
        """Return True if `other` is this scope or a descendant of it."""
        curr = other
        while curr is not None:
            if curr is self:
                return True
            curr = curr._parent
        return False

    @contextmanager
    def activate(self) -> Generator[None]:
        """Bind this scope as the ambient task scope for the current execution context."""
        token = _current_task_scope.set(self)
        try:
            yield
        finally:
            _current_task_scope.reset(token)

    @overload
    def to_thread[**P, R](self, func: _CoroFunc[P, R], *args: P.args, **kwargs: P.kwargs) -> QtFuture[R]: ...
    @overload
    def to_thread[**P, R](self, func: _Func[P, R], *args: P.args, **kwargs: P.kwargs) -> QtFuture[R]: ...
    def to_thread[**P](self, func: Callable[P, Any], *args: P.args, **kwargs: P.kwargs) -> QtFuture[Any]:
        """Run `func` in the default pool under this scope (preserving any active VS environment)."""
        with self.activate():
            return to_thread(func, *args, **kwargs)

    @overload
    def to_thread_named[**P, R](
        self,
        name: str,
        func: _CoroFunc[P, R],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> QtFuture[R]: ...
    @overload
    def to_thread_named[**P, R](
        self,
        name: str,
        func: _Func[P, R],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> QtFuture[R]: ...
    def to_thread_named[**P](
        self,
        name: str,
        func: Callable[P, Any],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> QtFuture[Any]:
        """Run `func` in the default pool under this scope (preserving any active VS environment)."""
        with self.activate():
            return to_thread_named(name, func, *args, **kwargs)

    @overload
    def to_thread_in_lane[**P, R](
        self,
        lane: TaskLane,
        name: str,
        func: _CoroFunc[P, R],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> QtFuture[R]: ...
    @overload
    def to_thread_in_lane[**P, R](
        self,
        lane: TaskLane,
        name: str,
        func: _Func[P, R],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> QtFuture[R]: ...
    def to_thread_in_lane[**P](
        self,
        lane: TaskLane,
        name: str,
        func: Callable[P, Any],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> QtFuture[Any]:
        """Run `func` in the given `TaskLane` under this scope (preserving any active VS environment)."""
        return to_thread_in_lane(lane, self, name, func, *args, **kwargs)

    def pending_tasks(self, *, names: Sequence[str] | None = None) -> list[TaskInfo]:
        """Return running tasks belonging to this scope or any descendant scope."""
        return get_qt_loop().pending_tasks(owner=self, names=names)

    def wait(self, timeout_ms: int = 500, *, names: Sequence[str] | None = None) -> int:
        """Wait for tasks belonging to this scope or any descendant scope to finish."""
        return get_qt_loop().wait_for_threads(timeout_ms, owner=self, names=names)


def current_task_scope() -> TaskScope | None:
    """Return the ambient `TaskScope` for the current execution context, if any."""
    return _current_task_scope.get()


class TaskInfo(NamedTuple):
    future: UnifiedFuture[Any]
    name: str
    owner: object


class QtEventLoop(QObject, EventLoop):
    """Qt event loop adapter for vsview."""

    _invoke = Signal(int)

    @property
    def is_cancelled(self) -> bool:
        """Check if the event loop has been cancelled."""
        with self._lock:
            return self._cancelled

    @override
    def attach(self) -> None:
        self._lock = threading.Lock()
        self._counter = 0
        self._tasks_lock = threading.Lock()
        self._active_tasks = Counter[str]()
        self._tracked_tasks = dict[UnifiedFuture[Any], TaskInfo]()
        self._thread_futures = dict[int, UnifiedFuture[Any]]()
        self._pending = dict[int, tuple[Callable[[], None], UnifiedFuture[Any]]]()
        self._cancelled = False
        default_threads = max(4, QThreadPool.globalInstance().maxThreadCount())
        self._cleanup_pool = QThreadPool(self, maxThreadCount=default_threads)
        self._waiter_pool = QThreadPool(self, maxThreadCount=default_threads)
        self._invoke.connect(self._on_invoke, Qt.ConnectionType.QueuedConnection)

    @override
    def detach(self) -> None:
        from ..app.main import Application

        if isinstance(QApplication.instance(), Application):
            _logger.warning("Attempt to detach QtEventLoop within VSView context")

        self.cancel()
        self.wait_for_threads(5000)
        self._invoke.disconnect(self._on_invoke)

    @Slot(int)
    def _on_invoke(self, task_id: int) -> None:
        with self._lock:
            pending = self._pending.pop(task_id, None)
        if pending:
            pending[0]()

    @override
    def from_thread[**P, R](self, func: Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> QtFuture[R]:
        """Schedule func to run on the main Qt thread."""
        fut = QtFuture[R]()

        def wrapper() -> None:
            if not fut.set_running_or_notify_cancel():
                return
            try:
                result = func(*args, **kwargs)
            except BaseException as e:
                if isinstance(e, (Cancelled, CancelledError, asyncio.CancelledError)):
                    _logger.debug("Task cancelled: %s", e)
                else:
                    _logger.warning(
                        "Main-thread call %s failed: %s",
                        getattr(func, "__qualname__", repr(func)),
                        e,
                        exc_info=e,
                    )
                fut.set_exception(e)
            else:
                fut.set_result(result)

        if QThread.currentThread() == self.thread():
            wrapper()
            return fut

        with self._lock:
            if self._cancelled:
                fut.set_exception(Cancelled())
                return fut

            task_id = self._counter
            self._counter += 1
            self._pending[task_id] = wrapper, fut

        self._invoke.emit(task_id)

        return fut

    @overload
    def to_thread[**P, R](self, func: _CoroFunc[P, R], *args: P.args, **kwargs: P.kwargs) -> QtFuture[R]: ...
    @overload
    def to_thread[**P, R](self, func: _Func[P, R], *args: P.args, **kwargs: P.kwargs) -> QtFuture[R]: ...
    @override
    def to_thread[**P](self, func: Callable[P, Any], *args: P.args, **kwargs: P.kwargs) -> QtFuture[Any]:
        """Run func in Qt's global thread pool."""
        if (name := getattr(func, "__name__", MISSING)) is MISSING:
            name = str(func)
        return self.to_thread_named(name, func, *args, **kwargs)

    @overload
    def to_thread_named[**P, R](
        self,
        name: str,
        func: _CoroFunc[P, R],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> QtFuture[R]: ...
    @overload
    def to_thread_named[**P, R](
        self,
        name: str,
        func: _Func[P, R],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> QtFuture[R]: ...
    def to_thread_named[**P](
        self,
        name: str,
        func: Callable[P, Any],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> QtFuture[Any]:
        """Run func in Qt's global thread pool with a custom thread name."""
        return self.to_thread_scoped(_current_task_scope.get(), name, func, *args, **kwargs)

    @overload
    def to_thread_scoped[**P, R](
        self,
        owner: object,
        name: str,
        func: _CoroFunc[P, R],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> QtFuture[R]: ...
    @overload
    def to_thread_scoped[**P, R](
        self,
        owner: object,
        name: str,
        func: _Func[P, R],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> QtFuture[R]: ...
    def to_thread_scoped[**P](
        self,
        owner: object,
        name: str,
        func: Callable[P, Any],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> QtFuture[Any]:
        """Run func in Qt's global thread pool with a custom thread name and owner for scoped waits."""
        return self.to_thread_in_lane(TaskLane.DEFAULT, owner, name, func, *args, **kwargs)

    @overload
    def to_thread_in_lane[**P, R](
        self,
        lane: TaskLane,
        owner: object,
        name: str,
        func: _CoroFunc[P, R],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> QtFuture[R]: ...
    @overload
    def to_thread_in_lane[**P, R](
        self,
        lane: TaskLane,
        owner: object,
        name: str,
        func: _Func[P, R],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> QtFuture[R]: ...
    def to_thread_in_lane[**P](
        self,
        lane: TaskLane,
        owner: object,
        name: str,
        func: Callable[P, Any],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> QtFuture[Any]:
        """Run func on the given thread-pool lane with a custom thread name and owner for scoped waits."""
        fut = QtFuture[Any]()
        info = TaskInfo(fut, name, owner)

        with self._tasks_lock:
            self._active_tasks[name] += 1
            self._tracked_tasks[fut] = info

        ctx = copy_context()

        def wrapper() -> None:
            thread_id = threading.get_ident()
            with self._tasks_lock:
                self._thread_futures[thread_id] = fut

            try:
                threading.current_thread().name = name
                if not fut.set_running_or_notify_cancel():
                    return

                def fn_wrapped() -> Any:
                    _current_task_future.set(fut)
                    if isinstance(owner, TaskScope):
                        _current_task_scope.set(owner)
                    elif owner is None:
                        _current_task_scope.set(None)
                    if iscoroutinefunction(func):
                        return asyncio.run(func(*args, **kwargs))
                    return func(*args, **kwargs)

                try:
                    result = ctx.run(fn_wrapped)
                except BaseException as e:
                    if isinstance(e, (Cancelled, CancelledError, asyncio.CancelledError)):
                        _logger.debug("Task %r cancelled: %s", name, e)
                    else:
                        _logger.warning("Task %r failed: %s", name, e, exc_info=e)
                    fut.set_exception(e)
                else:
                    fut.set_result(result)
            finally:
                with self._tasks_lock:
                    self._thread_futures.pop(thread_id, None)
                    self._active_tasks[name] -= 1
                    self._tracked_tasks.pop(fut, None)

        _logger.log(
            DEBUG - 1,
            "QtEventLoop: Running task %r; owner %r; lane %s; func %r",
            info.name,
            info.owner,
            lane.value,
            func,
        )
        match lane:
            case TaskLane.DEFAULT:
                pool = QThreadPool.globalInstance()
            case TaskLane.CLEANUP:
                pool = self._cleanup_pool
            case TaskLane.WAITER:
                pool = self._waiter_pool
        # Pass `wrapper` directly rather than `QRunnable.create(wrapper)`:
        # `QRunnable.create` registers a Shiboken wrapper whose C++ object is auto-deleted off-thread
        # without invalidating Shiboken's pointer map, causing pointer-reuse type corruption.
        pool.start(wrapper)
        return fut

    @override
    def next_cycle(self) -> QtFuture[None]:
        """
        Pass control back to the event loop.

        If the loop is marked as cancelled, the returned future raises `Cancelled`.
        """
        fut = QtFuture[None]()

        def complete() -> None:
            if fut.set_running_or_notify_cancel():
                fut.set_result(None)

        with self._lock:
            if self._cancelled:
                fut.set_exception(Cancelled())
                return fut

            task_id = self._counter
            self._counter += 1
            self._pending[task_id] = complete, fut

        self._invoke.emit(task_id)
        return fut

    @override
    async def await_future[T](self, future: Future[T]) -> T:
        with self.wrap_cancelled():
            return await asyncio.wrap_future(future)

    @contextmanager
    @override
    def wrap_cancelled(self) -> Generator[None]:
        try:
            yield
        except (Cancelled, CancelledError, asyncio.CancelledError):
            raise Cancelled from None

    def cancel(self) -> None:
        """Mark the event loop as cancelled."""
        with self._lock:
            self._cancelled = True
            pending = list(self._pending.values())
            self._pending.clear()

        for _, fut in pending:
            if fut.set_running_or_notify_cancel():
                fut.set_exception(Cancelled())

    def reset_cancel(self) -> None:
        """Reset cancellation state."""
        with self._lock:
            self._cancelled = False

    def wait_for_threads(self, timeout_ms: int = 500, *, owner: Any = None, names: Sequence[str] | None = None) -> int:
        """
        Wait for background threads to finish.

        When called from the main thread, Qt events (excluding user input) are processed while waiting.

        Args:
            timeout_ms: Maximum duration in milliseconds to wait.
            owner: Optional owner object (e.g. workspace) to restrict wait targets.
            names: Optional task names to restrict wait targets.

        Returns:
            The number of target tasks still running. 0 means every target finished.
        """
        _logger.debug("Calling wait_for_threads (owner=%r, names=%r)...", owner, names)

        current_fut = self._current_task_future()

        if not (app := QApplication.instance()):
            _logger.warning("No QApplication instance found")
            return len(self._find_tasks(owner, names, current_fut))

        is_main_thread = QThread.currentThread() == app.thread()
        deadline = time.perf_counter() + (timeout_ms / 1000.0)

        while True:
            targets = self._find_tasks(owner, names, current_fut)

            if not targets:
                _logger.debug("Target thread count reached (0 remaining), breaking loop.")
                break

            if (remaining := deadline - time.perf_counter()) <= 0:
                with self._tasks_lock:
                    remaining_names = [self._tracked_tasks[f].name for f in targets if f in self._tracked_tasks]
                _logger.warning(
                    "Timeout of %dms reached while waiting for threads. "  # No fmt
                    "Proceeding while %d thread(s) are still active.",
                    timeout_ms,
                    len(targets),
                )
                _logger.debug("Remaining timed-out tasks: %r", remaining_names)
                break

            wait(targets, timeout=clamp(remaining, 0.0, 0.01))

            if is_main_thread:
                QApplication.processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)

        if is_main_thread:
            # Final flush to process any signals from threads that just finished
            QApplication.processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)

            if owner is None:
                QThreadPool.globalInstance().waitForDone(10)
                self._cleanup_pool.waitForDone(10)
                self._waiter_pool.waitForDone(10)

        if _logger.isEnabledFor(DEBUG):
            with self._tasks_lock:
                _logger.debug("Final active threads count: %s", len(self._tracked_tasks))
                _logger.debug("Remaining thread(s): %s", [k for k, v in self._active_tasks.items() if v > 0])

        return sum(not fut.done() for fut in targets)

    def pending_tasks(self, *, owner: Any = None, names: Sequence[str] | None = None) -> list[TaskInfo]:
        """
        Return the background tasks that are still running.

        The task calling this method is never included.

        Args:
            owner: Optional owner object (e.g. workspace) to restrict the result.
            names: Optional task names to restrict the result.
        """
        current_fut = self._current_task_future()
        targets = self._find_tasks(owner, names, current_fut)

        with self._tasks_lock:
            return [info for fut in targets if not fut.done() and (info := self._tracked_tasks.get(fut)) is not None]

    def _current_task_future(self) -> UnifiedFuture[Any] | None:
        if (fut := _current_task_future.get()) is not None:
            return fut
        with self._tasks_lock:
            return self._thread_futures.get(threading.get_ident())

    def _find_tasks(
        self,
        owner: Any,
        names: Sequence[str] | None,
        exclude: UnifiedFuture[Any] | None,
    ) -> list[UnifiedFuture[Any]]:

        def matches_owner(task_owner: object, query_owner: object) -> bool:
            if query_owner is None:
                return True
            if isinstance(query_owner, TaskScope):
                return isinstance(task_owner, TaskScope) and task_owner in query_owner
            return task_owner is query_owner

        with self._tasks_lock:
            return [
                fut
                for fut, info in self._tracked_tasks.items()
                if fut is not exclude and matches_owner(info.owner, owner) and (names is None or info.name in names)
            ]


def get_qt_loop() -> QtEventLoop:
    if not isinstance(loop := get_loop(), QtEventLoop):
        raise CustomTypeError("The current running loop isn't QtEventLoop")
    return loop


def is_main_thread() -> bool:
    """Return True when called on the Qt main GUI thread (or when no QApplication exists)."""
    return True if (app := QApplication.instance()) is None else QThread.currentThread() == app.thread()


def assert_main_thread(context: str = "") -> None:
    """Raise RuntimeError if called off the Qt main GUI thread."""
    if not is_main_thread():
        detail = f" ({context})" if context else ""
        raise RuntimeError(f"Expected Qt main thread{detail}, got thread {threading.current_thread().name!r}")


def assert_not_main_thread(context: str = "") -> None:
    """Raise RuntimeError if called on the Qt main GUI thread."""
    if is_main_thread() and QApplication.instance() is not None:
        detail = f" ({context})" if context else ""
        raise RuntimeError(f"Expected background thread{detail}, got Qt main thread")


def from_thread[**P, R](func: Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> QtFuture[R]:
    """
    Schedule func to run on the main Qt thread.

    Same as `vsengine.from_thread`, but requires the `QtEventLoop` and returns a `QtFuture`.
    This preserves the currently running VapourSynth environment (if any).
    """

    @wraps(func)
    @vsengine.keep_environment
    def wrapper() -> R:
        return func(*args, **kwargs)

    return get_qt_loop().from_thread(wrapper)


@overload
def to_thread[**P, R](func: _CoroFunc[P, R], *args: P.args, **kwargs: P.kwargs) -> QtFuture[R]: ...
@overload
def to_thread[**P, R](func: _Func[P, R], *args: P.args, **kwargs: P.kwargs) -> QtFuture[R]: ...
def to_thread[**P](func: Callable[P, Any], *args: P.args, **kwargs: P.kwargs) -> QtFuture[Any]:
    """
    Run func in Qt's global thread pool.

    Same as `vsengine.to_thread`, but requires the `QtEventLoop` and returns a `QtFuture`.
    This preserves the currently running VapourSynth environment (if any).
    """
    if (name := getattr(func, "__name__", MISSING)) is MISSING:
        name = str(func)

    return to_thread_named(name, func, *args, **kwargs)


@overload
def to_thread_named[**P, R](name: str, func: _CoroFunc[P, R], *args: P.args, **kwargs: P.kwargs) -> QtFuture[R]: ...
@overload
def to_thread_named[**P, R](name: str, func: _Func[P, R], *args: P.args, **kwargs: P.kwargs) -> QtFuture[R]: ...
def to_thread_named[**P](name: str, func: Callable[P, Any], *args: P.args, **kwargs: P.kwargs) -> QtFuture[Any]:
    """
    Run func in Qt's global thread pool with a custom thread name.

    Inherits the ambient `TaskScope` (if any) and preserves the currently running VapourSynth environment (if any).
    """
    return to_thread_scoped(_current_task_scope.get(), name, func, *args, **kwargs)


@overload
def to_thread_scoped[**P, R](
    owner: object,
    name: str,
    func: _CoroFunc[P, R],
    *args: P.args,
    **kwargs: P.kwargs,
) -> QtFuture[R]: ...
@overload
def to_thread_scoped[**P, R](
    owner: object,
    name: str,
    func: _Func[P, R],
    *args: P.args,
    **kwargs: P.kwargs,
) -> QtFuture[R]: ...
def to_thread_scoped[**P](
    owner: object,
    name: str,
    func: Callable[P, Any],
    *args: P.args,
    **kwargs: P.kwargs,
) -> QtFuture[Any]:
    """
    Run func in Qt's global thread pool with a custom thread name and owner for scoped waits.

    This preserves the currently running VapourSynth environment (if any).
    """
    return to_thread_in_lane(TaskLane.DEFAULT, owner, name, func, *args, **kwargs)


@overload
def to_thread_in_lane[**P, R](
    lane: TaskLane,
    owner: object,
    name: str,
    func: _CoroFunc[P, R],
    *args: P.args,
    **kwargs: P.kwargs,
) -> QtFuture[R]: ...
@overload
def to_thread_in_lane[**P, R](
    lane: TaskLane,
    owner: object,
    name: str,
    func: _Func[P, R],
    *args: P.args,
    **kwargs: P.kwargs,
) -> QtFuture[R]: ...
def to_thread_in_lane[**P](
    lane: TaskLane,
    owner: object,
    name: str,
    func: Callable[P, Any],
    *args: P.args,
    **kwargs: P.kwargs,
) -> QtFuture[Any]:
    """
    Run func in a specific `TaskLane` pool with a custom thread name and owner for scoped waits.

    This preserves the currently running VapourSynth environment (if any).
    """
    return get_qt_loop().to_thread_in_lane(lane, owner, name, vsengine.keep_environment(func), *args, **kwargs)


def wait_for_threads(owner: object, timeout_ms: int = 500, *, names: Sequence[str] | None = None) -> int:
    """
    Wait for the background tasks started with `owner` to finish.

    When called from the main thread, Qt events (excluding user input) are processed while waiting,
    so the caller's own slots and queued callbacks may run before this returns.

    Args:
        owner: The owner passed to `to_thread_scoped` or `run_in_background`.
        timeout_ms: Maximum duration in milliseconds to wait.
        names: Optional task names to restrict wait targets.

    Returns:
        The number of target tasks still running. 0 means every target finished.
    """
    if owner is None:
        raise CustomValueError("An owner is required to scope the wait", wait_for_threads)

    return get_qt_loop().wait_for_threads(timeout_ms, owner=owner, names=names)


class _DecoratorFuture(Protocol):
    """Protocol for decorators that wrap a function and return a Future."""

    @overload
    def __call__[**P, R](self, func: _CoroFunc[P, R]) -> Callable[P, QtFuture[R]]: ...
    @overload
    def __call__[**P, R](self, func: _Func[P, R]) -> Callable[P, QtFuture[R]]: ...


class _DecoratorDirect(Protocol):
    """Protocol for decorators that wrap a function and return the result directly."""

    @overload
    def __call__[**P, R](self, func: _CoroFunc[P, R]) -> Callable[P, R]: ...
    @overload
    def __call__[**P, R](self, func: _Func[P, R]) -> Callable[P, R]: ...


@overload
def run_in_loop[**P, R](func: _CoroFunc[P, R]) -> Callable[P, QtFuture[R]]: ...
@overload
def run_in_loop[**P, R](func: _Func[P, R]) -> Callable[P, QtFuture[R]]: ...
@overload
def run_in_loop(*, return_future: Literal[True]) -> _DecoratorFuture: ...
@overload
def run_in_loop(*, return_future: Literal[False]) -> _DecoratorDirect: ...
@overload
def run_in_loop(*, return_future: bool) -> _DecoratorFuture | _DecoratorDirect: ...
def run_in_loop(func: Any = None, *, return_future: bool = True) -> Any:
    """
    Decorator. Executes the decorated function within the `QtEventLoop` (Main Thread).

    Args:
        func: The function to wrap (when used as `@run_in_loop` without parens)
        return_future: If False, blocks and returns R directly.

    Returns:
        A future object or the result directly, depending on return_future.

    Usage:
    ```python
    @run_in_loop
    def my_func(): ...


    @run_in_loop(return_future=False)
    def my_blocking_func(): ...
    ```
    """

    def log_task(f: UnifiedFuture[Any]) -> None:
        if (e := f.exception()) is None:
            return

        if isinstance(e, (Cancelled, CancelledError, asyncio.CancelledError)):
            _logger.debug("Task cancelled: %s", e)
        else:
            _logger.debug(e, exc_info=e)

    def decorator(fn: Any) -> Any:
        @wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            loop = get_qt_loop()

            if iscoroutinefunction(fn):
                if QThread.currentThread() == loop.thread() and (async_loop := _get_asyncio_running_loop()):
                    # The task can only run on this thread's asyncio loop, so waiting for it here would deadlock.
                    if not return_future:
                        raise CustomTypeError(
                            "A coroutine function decorated with run_in_loop(return_future=False) can't be called "
                            "from a coroutine running on the main thread. Use return_future=True and await it."
                        )
                    task = async_loop.create_task(fn(*args, **kwargs))
                    fut = QtFuture[Any].from_future(task)
                    fut.add_done_callback(log_task)
                else:
                    fut = loop.from_thread(asyncio.run, fn(*args, **kwargs))
            else:
                # Delegate to from_thread to marshal execution to the main loop
                fut = loop.from_thread(fn, *args, **kwargs)

            return fut if return_future else fut.result()

        return wrapper

    return decorator if func is None else decorator(func)


@overload
def run_in_background[**P, R](func: _CoroFunc[P, R]) -> Callable[P, QtFuture[R]]: ...
@overload
def run_in_background[**P, R](func: _Func[P, R]) -> Callable[P, QtFuture[R]]: ...
@overload
def run_in_background(
    *, name: str | None = None, owner: object = MISSING, lane: TaskLane = TaskLane.DEFAULT
) -> _DecoratorFuture: ...
def run_in_background(
    func: Any = None,
    *,
    name: str | None = None,
    owner: object = MISSING,
    lane: TaskLane = TaskLane.DEFAULT,
) -> Any:
    """
    Executes the decorated function in a background thread (via Qt thread pools)
    using the `QtEventLoop`'s `to_thread` logic.

    Args:
        func: The function to wrap (when used as `@run_in_background` without parens)
        name: Optional thread name for logging (when used as `@run_in_background(name="...")`)
        owner: Optional `TaskScope` or owner object for scoped wait operations. Pass `None` to opt out of
            ambient `TaskScope` inheritance.
        lane: Thread-pool lane (`TaskLane.DEFAULT`, `TaskLane.CLEANUP`, or `TaskLane.WAITER`).

    Returns:
        A future object representing the result of the execution.

    Usage:
    ```python
    @run_in_background
    def my_func(): ...


    @run_in_background(name="MyWorker")
    def my_named_func(): ...
    ```
    """

    def decorator(fn: Any) -> Any:
        @wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            loop = get_qt_loop()

            func_name = name or fn.__name__
            if owner is not MISSING:
                task_owner = owner
            elif (ambient := _current_task_scope.get()) is not None:
                task_owner = ambient
            else:
                task_owner = _detect_owner(args[0]) if args else None

            return loop.to_thread_in_lane(lane, task_owner, func_name, fn, *args, **kwargs)

        return wrapper

    return decorator if func is None else decorator(func)


def _get_asyncio_running_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _detect_owner(obj: Any) -> object:
    from ..app.workspace import BaseWorkspace

    def workspace_owner(wk: Any) -> object:
        return scope if isinstance(scope := getattr(wk, "task_scope", None), TaskScope) else wk

    if isinstance(obj, TaskScope):
        return obj

    if hasattr(obj, "workspace") and isinstance(obj.workspace, BaseWorkspace):
        return workspace_owner(obj.workspace)

    if isinstance(obj, QObject) and is_main_thread():
        p: QObject | None = obj
        while p is not None:
            if isinstance(p, BaseWorkspace):
                return workspace_owner(p)
            p = p.parent()
    return obj
