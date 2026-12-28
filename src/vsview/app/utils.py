"""Utility functions for vsview."""

import errno
import gc
import hashlib
import io
import os
import shutil
import sys
import threading
import weakref
from collections import OrderedDict, UserDict
from collections.abc import (
    Callable,
    Container,
    Generator,
    ItemsView,
    Iterator,
    KeysView,
    Mapping,
    MutableSet,
    Sized,
    ValuesView,
)
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import dataclass
from inspect import ismethod
from logging import DEBUG, getLogger
from operator import attrgetter
from pathlib import Path
from random import random
from types import get_original_bases
from typing import TYPE_CHECKING, Any, BinaryIO, Final, Literal, Self, get_origin, overload, override
from uuid import uuid4

import vapoursynth as vs
from jetpytools import inject_self
from PySide6.QtCore import QMetaObject, QObject, Qt, QThread, QTimer, SignalInstance
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication
from shiboken6 import Shiboken
from vsengine.loops import Cancelled

from ..vsenv.loop import get_qt_loop
from .garbage import collect_garbage

type AnyPath = str | os.PathLike[str]

# Apparently missing from PySide6
QWIDGETSIZE_MAX = 16777215

logger = getLogger(__name__)


@dataclass(slots=True)
class ProcessMemorySnapshot:
    rss: int
    """Resident Set Size / Working Set (physical memory currently paged in)."""
    vms: int
    """Virtual Memory Size."""
    private: int
    """Private Bytes / Commit Size (dedicated virtual memory, unavailable to other processes)."""
    uss: int | None
    """Unique Set Size (physical memory unique to this process, excluding shared pages)."""
    python_traced: int | None
    """Python heap memory tracked by tracemalloc if enabled, in bytes."""

    def __init__(self) -> None:
        self.rss = 0
        self.vms = 0
        self.private = 0
        self.uss = None
        self.python_traced = None

        try:
            import tracemalloc

            import psutil
        except ImportError:
            logger.exception("")
            return

        proc = psutil.Process()
        mem_info = proc.memory_info()

        self.rss = mem_info.rss
        self.vms = mem_info.vms
        # On Windows, mem_info.private holds Commit Size / Private Bytes.
        # Fall back to RSS on platforms without private bytes.
        self.private = getattr(mem_info, "private", mem_info.rss)

        try:
            full_info = proc.memory_full_info()
            self.uss = getattr(full_info, "uss", None)
        except (psutil.AccessDenied, psutil.NoSuchProcess, AttributeError):
            self.uss = None

        self.python_traced = tracemalloc.get_traced_memory()[0] if tracemalloc.is_tracing() else None

    @override
    def __str__(self) -> str:
        return self.format()

    @property
    def rss_mb(self) -> float:
        """Working set / RSS in MiB."""
        return self.rss / (1024 * 1024)

    @property
    def vms_mb(self) -> float:
        """Virtual size in MiB."""
        return self.vms / (1024 * 1024)

    @property
    def private_mb(self) -> float:
        """Commit size / Private bytes in MiB."""
        return self.private / (1024 * 1024)

    @property
    def uss_mb(self) -> float | None:
        """Unique set size in MiB."""
        return self.uss / (1024 * 1024) if self.uss is not None else None

    @property
    def python_traced_mb(self) -> float | None:
        """Python traced heap in MiB."""
        return self.python_traced / (1024 * 1024) if self.python_traced is not None else None

    @inject_self
    def format(self, before: Self | None = None) -> str:
        """
        Format memory usage, optionally comparing against a previous snapshot.

        Args:
            before: Previous snapshot to compute and display deltas against.
        """

        def fmt(label: str, curr: float | None, prev: float | None) -> str | None:
            if curr is None:
                return None

            return (
                f"{label}: {curr:.2f} MiB ({curr - prev:+0.2f} MiB)" if prev is not None else f"{label}: {curr:.2f} MiB"
            )

        parts = [
            fmt("Commit/Private", self.private_mb, before.private_mb if before else None),
            fmt("WorkingSet/RSS", self.rss_mb, before.rss_mb if before else None),
            fmt("USS", self.uss_mb, before.uss_mb if before else None),
            fmt("PyHeap", self.python_traced_mb, before.python_traced_mb if before else None),
        ]

        return ", ".join(p for p in parts if p is not None)


@contextmanager
def measure_memory(
    label: str = "Memory", force_gc: bool = True, log_level: int = DEBUG
) -> Generator[ProcessMemorySnapshot | None, None, None]:
    """
    Context manager to measure and log process memory before and after an operation.

    Args:
        label: Label to prepend to log messages.
        force_gc: Whether to run a full garbage collection on the main thread before taking each snapshot.
        log_level: Logging level (defaults to logging.DEBUG / 10).
    """
    if force_gc:
        collect_garbage()

    before = ProcessMemorySnapshot()
    logger.log(log_level, "[%s] Memory (before) -> %s", label, before.format())

    try:
        yield before
    finally:
        if force_gc:
            collect_garbage()

        after = ProcessMemorySnapshot()
        logger.log(log_level, "[%s] Memory (after) -> %s", label, after.format(before))


def path_to_hash(path: AnyPath) -> str:
    """
    Generate a stable hash from an absolute file path.

    Used to create unique filenames for per-script local settings.

    Args:
        path: The file path to hash.

    Returns:
        A 16-character hexadecimal hash string.
    """
    return hashlib.md5(str(Path(path).resolve()).encode(), usedforsecurity=False).hexdigest()[:16]


@contextmanager
def atomic_open(path: AnyPath) -> Generator[BinaryIO]:
    """
    Open a file for atomic binary writing via a temporary file.
    Leaves the target untouched on error.

    Args:
        path: Target file path.

    Raises:
        IsADirectoryError: If `path` is a directory.
        PermissionError: If `path` exists and is read-only.

    Yields:
        A binary file object for writing.
    """
    target = Path(path).resolve()

    if target.is_dir():
        raise IsADirectoryError(errno.EISDIR, "Is a directory", str(path))

    # os.replace would silently swap out a read-only file on POSIX, where a plain write fails.
    if target.exists() and not os.access(target, os.W_OK):
        raise PermissionError(errno.EACCES, "File is read-only", str(path))

    # A unique name opened with "x" keeps the umask-based permissions that a plain write would give
    tmp_path = target.with_name(f".{target.name}.{uuid4().hex[:8]}.tmp")

    try:
        with tmp_path.open("xb") as f:
            yield f
            f.flush()
            os.fsync(f.fileno())
        if target.exists():
            shutil.copymode(target, tmp_path)
        os.replace(tmp_path, target)
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink()
        raise


@overload
def atomic_write(path: AnyPath, data: bytes) -> None: ...
@overload
def atomic_write(path: AnyPath, data: str, encoding: str = "utf-8", newline: str | None = None) -> None: ...
def atomic_write(path: AnyPath, data: str | bytes, encoding: str = "utf-8", newline: str | None = None) -> None:
    """Atomically write bytes or text to `path`."""
    if isinstance(data, bytes):
        raw = data
    else:
        if newline is None:
            data = data.replace("\n", os.linesep)
        elif newline not in ("", "\n"):
            data = data.replace("\n", newline)
        raw = data.encode(encoding)

    with atomic_open(path) as f:
        f.write(raw)


class _CheckLeaks:
    def __init__(self, func: Callable[..., Any]) -> None:
        self.func = func
        self._snapshot_before: ProcessMemorySnapshot | None = None

    def __call__(self, stage: Literal["before", "after"]) -> None:
        before = self._snapshot_before if stage == "after" else None
        if stage == "before":
            self._snapshot_before = ProcessMemorySnapshot()
        elif stage == "after":
            self._snapshot_before = None
        return self.func(stage, before=before)

    @contextmanager
    def ctx(self) -> Generator[None]:
        from ..env import getenv_bool

        if not getenv_bool("VSVIEW_DEBUG"):
            yield
            return

        is_gui_thread = (app := QApplication.instance()) and QThread.currentThread() == app.thread()

        if is_gui_thread:
            QTimer.singleShot(0, lambda: self("before"))
        else:
            self("before")

        try:
            yield
        finally:
            if is_gui_thread:
                QTimer.singleShot(0, lambda: self("after"))
            else:
                self("after")


@_CheckLeaks
def check_leaks(stage: Literal["before", "after"], *, before: ProcessMemorySnapshot | None = None) -> None:
    collect_garbage()

    mem = ProcessMemorySnapshot()
    logger.debug("--- Memory Snapshot (%s) --- %s", stage, mem.format(before if stage == "after" else None))

    try:
        import objgraph  # pyrefly: ignore[untyped-import]
    except ImportError:
        logger.exception("")
        return

    # Capture show_growth output
    with io.StringIO() as buf:
        original_stdout = sys.stdout
        sys.stdout = buf
        try:
            objgraph.show_growth(limit=15)
        finally:
            sys.stdout = original_stdout
        growth_info = buf.getvalue().strip()

    if growth_info:
        logger.debug("--- Leaks Check (%s) ---\n%s", stage, growth_info)

    vs_types = ["Core", "VideoNode", "AudioNode", "VideoFrame", "AudioFrame"]

    for type_name in vs_types:
        objs = objgraph.by_type(type_name)
        if not objs:
            continue

        logger.debug("Lingering %s objects: %d", type_name, len(objs))

        if stage == "after" and type_name in ["Core", "VideoNode"]:
            try:
                filename = f"leak_{type_name.lower()}_{stage.replace(' ', '_').lower()}.dot"
                objgraph.show_backrefs(
                    objs[:1],
                    max_depth=10,
                    filename=filename,
                    highlight=lambda x, this_objs=objs: x in this_objs,
                )
                logger.warning("Potential %s leak! Backref graph saved to %s", type_name, filename)
            except Exception as e:  # ruff: ignore[catch-exception-or-base-exception]
                logger.debug("Could not generate leak graph for %s: %s", type_name, e)

    # Check for QObject leaks
    qobjects = [obj for obj in gc.get_objects() if isinstance(obj, QObject)]
    lingering_qobjects = []

    for obj in qobjects:
        class_name = obj.__class__.__name__
        if (
            class_name.endswith("Workspace")
            or "Plugin" in class_name
            or class_name in ("TabViewWidget", "Timeline", "PlaybackContainer", "GraphicsView")
        ):
            lingering_qobjects.append(obj)

    if lingering_qobjects:
        logger.debug("--- Lingering QObjects Check (%s) ---", stage)
        for obj in lingering_qobjects:
            if is_valid := Shiboken.isValid(obj):
                logger.warning("Lingering QObject: %s at %#x (C++ Valid: True)", obj.__class__.__name__, id(obj))
            else:
                logger.debug(
                    "Reclaimed QObject wrapper in GC heap: %s at %#x (C++ Valid: False)",
                    obj.__class__.__name__,
                    id(obj),
                )

            # If running the check after deletion, generate backref graph for lingering instances
            if stage == "after" and is_valid:
                try:
                    filename = f"leak_qobject_{obj.__class__.__name__.lower()}_{stage.replace(' ', '_').lower()}.dot"
                    objgraph.show_backrefs(
                        [obj],
                        max_depth=10,
                        filename=filename,
                        highlight=lambda x, target=obj: x is target,
                    )
                    logger.warning("Potential QObject leak! Backref graph saved to %s", filename)
                except Exception as e:  # ruff: ignore[catch-exception-or-base-exception]
                    logger.debug("Could not generate QObject leak graph for %s: %s", obj.__class__.__name__, e)


class LRUCache[K, V](UserDict[K, V]):
    data: OrderedDict[K, V]  # type: ignore[pyrefly:bad-override-mutable-attribute,ty:incompatible-mutable-override]

    def __init__(self, cache_size: int = 10) -> None:
        super().__init__()
        self.data = OrderedDict[K, V]()
        self.cache_size = cache_size
        self.lock = threading.RLock()

    @override
    def __getitem__(self, key: K) -> V:
        with self.lock:
            val = self.data[key]
            self.data.move_to_end(key)
            return val

    @override
    def __setitem__(self, key: K, item: V) -> None:
        with self.lock:
            self.data[key] = item
            self.data.move_to_end(key)
            while len(self.data) > self.cache_size:
                self.data.popitem(last=False)

    @override
    def __delitem__(self, key: K) -> None:
        with self.lock:
            del self.data[key]

    @overload
    def get(self, key: K, default: None = None) -> V | None: ...
    @overload
    def get(self, key: K, default: V) -> V: ...
    @overload
    def get[T](self, key: K, default: T) -> V | T: ...
    @override
    def get(self, key: K, default: object = None) -> object:
        with self.lock:
            try:
                return self[key]
            except KeyError:
                return default

    @override
    def __iter__(self) -> Iterator[K]:
        with self.lock:
            return iter(self.data.copy())

    def __reversed__(self) -> Iterator[K]:
        with self.lock:
            return reversed(self.data.copy())

    @override
    def keys(self) -> KeysView[K]:
        with self.lock:
            return self.data.copy().keys()

    @override
    def values(self) -> ValuesView[V]:
        with self.lock:
            return self.data.copy().values()

    @override
    def items(self) -> ItemsView[K, V]:
        with self.lock:
            return self.data.copy().items()

    @override
    def clear(self) -> None:
        with self.lock:
            self.data.clear()


class VideoFramesCache(LRUCache[int, vs.VideoFrame]):
    """Ported back from vstools"""

    def __init__(self, clip: vs.VideoNode, cache_size: int) -> None:
        super().__init__(cache_size)

        self.clip: vs.VideoNode | None = clip

        self_ref = weakref.ref(self)
        vs.register_on_destroy(lambda: cache.clear() if (cache := self_ref()) is not None else None)

    @override
    def __setitem__(self, key: int, item: vs.VideoFrame) -> None:
        with self.lock:
            if (replaced := self.data.get(key)) is not None and replaced is not item:
                replaced.close()

            self.data[key] = item
            self.data.move_to_end(key)
            while len(self.data) > self.cache_size:
                _, frame = self.data.popitem(last=False)
                frame.close()

    @override
    def __getitem__(self, key: int) -> vs.VideoFrame:
        with self.lock:
            if key in self.data:
                return super().__getitem__(key)

            clip = self.clip

        if clip is None:
            raise KeyError(key)

        with clip.get_frame(key) as frame:
            return self.add_frame(key, frame)

    @override
    def __delitem__(self, key: int) -> None:
        with self.lock:
            self.data.pop(key).close()

    @override
    def __contains__(self, key: object) -> bool:
        with self.lock:
            return key in self.data

    def add_frame(self, n: int, f: vs.VideoFrame) -> vs.VideoFrame:
        f = f.copy()

        with self.lock:
            if self.clip is not None:
                self[n] = f

        return f

    def get_frame(self, n: int, f: vs.VideoFrame) -> vs.VideoFrame:
        return self[n]

    @override
    def clear(self) -> None:
        with self.lock:
            for frame in self.data.values():
                frame.close()
            super().clear()
            self.clip = None


def cache_clip(clip: vs.VideoNode, cache_size: int) -> vs.VideoNode:
    """Ported back from vstools"""

    cache = VideoFramesCache(clip, cache_size)

    blank = clip.std.BlankClip(keep=True)

    to_cache_node = vs.core.std.ModifyFrame(blank, clip, cache.add_frame)
    from_cache_node = vs.core.std.ModifyFrame(blank, blank, cache.get_frame)

    return vs.core.std.FrameEval(blank, lambda n: from_cache_node if n in cache else to_cache_node)


def download_clip(clip: vs.VideoNode) -> vs.VideoNode:
    """Return `clip` with its frames in CPU memory."""
    return clip.std.GPUDownload() if vs.__version__.release_major >= 80 and clip.gpu_resident else clip


if TYPE_CHECKING:

    class ObjectType(type):
        """Metaclass type of any Shiboken.Object."""
else:
    ObjectType = type(Shiboken.Object)
    """Metaclass type of any Shiboken.Object."""


class Disposable:
    """Mixin for widgets whose resources the workspace teardown must release."""

    def dispose(self) -> None:
        """Release the resources. It may be called more than once."""


class _WeakConnection:
    __slots__ = ("__weakref__", "_connected", "_signal", "_slot_weak")

    def __init__(
        self,
        owner: QObject,
        signal: SignalInstance,
        slot: Callable[..., Any],
        connection_type: Qt.ConnectionType = Qt.ConnectionType.AutoConnection,
    ) -> None:
        self._signal = signal
        self._slot_weak = weakref.WeakMethod(slot) if ismethod(slot) else weakref.ref(slot)
        self._connected = True

        # Connect `self` (callable via __call__), not a bound method:
        # PySide6 retains callable objects strongly until disconnected,
        # whereas bound methods on non-QObjects are held weakly.
        signal.connect(self, connection_type)
        self._watch_receiver(owner, slot)

    def __call__(self, *args: Any) -> None:
        if (slot := self._resolve_live_slot()) is None:
            self.disconnect()
            return

        try:
            slot(*args)
        except Exception:
            logger.exception("")

    def disconnect(self) -> None:
        if not self._connected:
            return
        self._connected = False
        with suppress(RuntimeError):
            self._signal.disconnect(self)

    def _resolve_live_slot(self) -> Callable[..., Any] | None:
        if (slot := self._slot_weak()) is None:
            return None
        receiver = getattr(slot, "__self__", None)
        if isinstance(receiver, QObject) and not Shiboken.isValid(receiver):
            return None
        return slot

    def _watch_receiver(self, owner: QObject, slot: Callable[..., Any]) -> None:
        if not isinstance(receiver := getattr(slot, "__self__", None), QObject):
            return

        if Shiboken.isValid(receiver):
            self._attach_destroyed(receiver)
            return

        # Cooperative __init__ chains (e.g. IconReloadMixin) connect before the C++ object exists.
        receiver_weak = weakref.ref(receiver)
        QTimer.singleShot(0, owner, lambda: self._attach_destroyed(receiver_weak()))

    def _attach_destroyed(self, receiver: QObject | None) -> None:
        if receiver is not None and Shiboken.isValid(receiver):
            # Bound method on a non-QObject is held weakly by PySide6, avoiding a ref cycle.
            receiver.destroyed.connect(self.disconnect)
        else:
            self.disconnect()


class WeakableSignals(QObject):
    def _wrap_method_signal(
        self,
        signal: SignalInstance,
        slot: Callable[..., Any],
        type: Qt.ConnectionType = Qt.ConnectionType.AutoConnection,
    ) -> None:
        _WeakConnection(self, signal, slot, type)


def safe_delete_later(obj: QObject | None) -> None:
    """Schedule `obj.deleteLater()` if `obj` is not None and its C++ object is still valid."""
    if obj is not None and Shiboken.isValid(obj):
        obj.deleteLater()


def stop_and_delete_timer(timer: QTimer | None) -> None:
    """Stop and schedule deletion of `timer` if it is not None and still valid."""
    if timer is not None and Shiboken.isValid(timer):
        timer.stop()
        timer.deleteLater()


_destroyed_connections = weakref.WeakKeyDictionary[QObject, dict[Callable[..., Any], QMetaObject.Connection]]()


def connect_destroyed(obj: QObject, cb: Callable[..., Any], is_active: Callable[[], bool] | None = None) -> None:
    """Attach a `destroyed` cleanup callback to `obj` on the Qt main thread, or invoke `cb` if already invalid."""

    def attach() -> None:
        if is_active is not None and not is_active():
            return
        if Shiboken.isValid(obj):
            _destroyed_connections.setdefault(obj, {})[cb] = obj.destroyed.connect(cb)
        else:
            cb()

    fut = get_qt_loop().from_thread(attach)
    if fut.done() and isinstance(fut.exception(), Cancelled):
        cb()


def disconnect_destroyed(obj: QObject, cb: Callable[..., Any]) -> None:
    """Detach a `destroyed` cleanup callback from `obj` on the Qt main thread."""

    def detach() -> None:
        conns = _destroyed_connections.get(obj)
        conn = conns.pop(cb, None) if conns is not None else None
        if conn is not None and Shiboken.isValid(obj):
            with suppress(RuntimeError, TypeError):
                QObject.disconnect(conn)

    get_qt_loop().from_thread(detach)


class QObjectSet[T: QObject](MutableSet[T]):
    """
    A thread-safe `WeakSet` for QObjects that also hooks the `destroyed` signal for C++ deletion.

    Entries are removed both when the Python wrapper is garbage-collected (via `WeakSet`)
    and when the C++ object is destroyed by Qt (via `destroyed`).
    """

    __slots__ = ("_cleanup", "_data", "_lock")

    def __init__(self) -> None:
        self._data = weakref.WeakSet[T]()
        self._cleanup = weakref.WeakKeyDictionary[T, Callable[..., None]]()
        self._lock = threading.Lock()

    @override
    def __contains__(self, value: object) -> bool:
        with self._lock:
            return value in self._data

    @override
    def __iter__(self) -> Iterator[T]:
        with self._lock:
            return iter(list(self._data))

    @override
    def __len__(self) -> int:
        with self._lock:
            return len(self._data)

    def __bool__(self) -> bool:
        with self._lock:
            return bool(self._data)

    @override
    def __repr__(self) -> str:
        with self._lock:
            return f"{type(self).__name__}({self._data!r})"

    @override
    def add(self, value: T) -> None:
        with self._lock:
            if value in self._data:
                return

            ref = weakref.ref(value)

            def cleanup(*_: object) -> None:
                with self._lock:
                    if (obj := ref()) is not None and self._cleanup.get(obj) is cleanup:
                        self._data.discard(obj)
                        self._cleanup.pop(obj, None)

            self._data.add(value)
            self._cleanup[value] = cleanup

        def is_active() -> bool:
            with self._lock:
                return (obj := ref()) is not None and self._cleanup.get(obj) is cleanup

        connect_destroyed(value, cleanup, is_active=is_active)

    @override
    def discard(self, value: T) -> None:
        with self._lock:
            self._data.discard(value)
            cleanup = self._cleanup.pop(value, None)

        if cleanup is not None:
            disconnect_destroyed(value, cleanup)

    @override
    def clear(self) -> None:
        with self._lock:
            cleanups = list(self._cleanup.items())
            self._data.clear()
            self._cleanup.clear()

        for value, cleanup in cleanups:
            disconnect_destroyed(value, cleanup)


class QObjectCounter[T: QObject](Container[T], Sized):
    """
    Refcount QObjects while cleaning up entries when Qt destroys the object.
    """

    __slots__ = ("_cleanup", "_counts", "_lock")

    def __init__(self) -> None:
        self._counts = weakref.WeakKeyDictionary[T, int]()
        self._cleanup = weakref.WeakKeyDictionary[T, Callable[..., None]]()
        self._lock = threading.Lock()

    @override
    def __contains__(self, value: object) -> bool:
        with self._lock:
            return value in self._counts

    @override
    def __len__(self) -> int:
        with self._lock:
            return len(self._counts)

    def __bool__(self) -> bool:
        with self._lock:
            return bool(self._counts)

    def count(self, value: T) -> int:
        with self._lock:
            return self._counts.get(value, 0)

    def add(self, value: T) -> int:
        with self._lock:
            if value in self._counts:
                self._counts[value] += 1
                return self._counts[value]

            ref = weakref.ref(value)

            def cleanup(*_: object) -> None:
                with self._lock:
                    if (obj := ref()) is not None and self._cleanup.get(obj) is cleanup:
                        self._counts.pop(obj, None)
                        self._cleanup.pop(obj, None)

            self._counts[value] = 1
            self._cleanup[value] = cleanup

        def is_active() -> bool:
            with self._lock:
                return (obj := ref()) is not None and self._cleanup.get(obj) is cleanup

        connect_destroyed(value, cleanup, is_active=is_active)

        return 1

    def discard(self, value: T) -> int:
        cleanup: Callable[..., None] | None = None

        with self._lock:
            count = self._counts.get(value)

            if count is None:
                return 0

            if count <= 1:
                self._counts.pop(value, None)
                cleanup = self._cleanup.pop(value, None)
                remaining = 0
            else:
                remaining = count - 1
                self._counts[value] = remaining

        if cleanup is not None:
            disconnect_destroyed(value, cleanup)

        return remaining


class WorkTracker(AbstractContextManager[None]):
    """Tracks work that is running, across threads."""

    __slots__ = ("_count", "_lock")

    def __init__(self) -> None:
        self._count = 0
        self._lock = threading.Lock()

    @override
    def __enter__(self) -> None:
        self.increment()

    @override
    def __exit__(self, *_: object) -> None:
        self.decrement()

    @property
    def is_idle(self) -> bool:
        with self._lock:
            return self._count == 0

    def increment(self) -> None:
        with self._lock:
            self._count += 1

    def decrement(self) -> None:
        with self._lock:
            self._count -= 1


class ColorGenerator:
    """Thread-safe generator yielding visually distinct QColors via golden-ratio hue steps."""

    GOLDEN_RATIO_CONJUGATE: Final = 0.618033988749895

    __slots__ = ("_alpha", "_hue", "_lock", "_saturation", "_value")

    def __init__(
        self,
        hue: float | None = None,
        saturation: float = 0.5,
        value: float = 0.55,
        alpha: float = 1.0,
    ) -> None:
        self._hue = random() if hue is None else hue
        self._saturation = saturation
        self._value = value
        self._alpha = alpha
        self._lock = threading.Lock()

    def next_color(self) -> QColor:
        with self._lock:
            hue = self._hue
            self._hue = (hue + self.GOLDEN_RATIO_CONJUGATE) % 1.0
        return QColor.fromHsvF(hue, self._saturation, self._value, self._alpha)

    def continue_from(self, color: QColor) -> None:
        with self._lock:
            self._hue = (color.hueF() + self.GOLDEN_RATIO_CONJUGATE) % 1.0


def deepmerge(source: Mapping[Any, Any], destination: dict[Any, Any]) -> dict[Any, Any]:
    for key, value in source.items():
        if isinstance(value, dict):
            # Ensure destination[key] is actually a dict before recursing
            node = destination.get(key)
            if not isinstance(node, dict):
                node = destination[key] = dict[Any, Any]()
            deepmerge(value, node)
        else:
            destination[key] = value

    return destination


def get_all_original_bases(cls: type) -> list[Any]:
    seen = set[Any]()
    result = list[Any]()

    def walk(current: Any) -> None:
        target_cls = get_origin(current) or current

        if not isinstance(target_cls, type) or target_cls is object:
            return

        for base in get_original_bases(target_cls):
            if base not in seen and base is not object:
                seen.add(base)
                result.append(base)
                walk(base)

    walk(cls)
    return result


def has_overriding_method(base_class: type[Any], obj: object, method: str) -> bool:
    return attrgetter(f"{method}.__func__")(obj) is not getattr(base_class, method)
