from __future__ import annotations

import os
import sys
import threading
import warnings
from collections.abc import Callable, Generator, Sequence
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from types import BuiltinMethodType, CodeType, MethodDescriptorType, SimpleNamespace
from typing import NamedTuple

from PySide6.QtCore import QAbstractAnimation, QAbstractItemModel, QItemSelectionModel, QObject, QThread, QTimer
from PySide6.QtGui import QAction, QPixmap, QShortcut, QTextDocument, QWindow
from PySide6.QtWidgets import (
    QAbstractItemDelegate,
    QApplication,
    QButtonGroup,
    QCompleter,
    QGraphicsEffect,
    QGraphicsItem,
    QGraphicsScene,
    QLayout,
    QWidget,
)
from shiboken6 import Shiboken

from vsview.app.settings.manager import SettingsManager, SettingsSignals
from vsview.app.settings.secrets import SecretsManager
from vsview.app.settings.shortcuts import ShortcutManager
from vsview.vsenv.loop import QtEventLoop


class QtThreadAffinityWarning(RuntimeWarning):
    """Warning emitted when a Qt UI object is accessed or instantiated from a non-affinity background thread."""


class InMemoryKeyring:
    """In-memory keyring fake that prevents test pollution of the host OS credential store."""

    class _KeyringError(Exception): ...

    class _PasswordDeleteError(_KeyringError): ...

    errors = SimpleNamespace(KeyringError=_KeyringError, PasswordDeleteError=_PasswordDeleteError)

    def __init__(self) -> None:
        self._storage = dict[tuple[str, str], str]()

    @property
    def stored(self) -> dict[tuple[str, str], str]:
        """Snapshot of every stored secret, keyed by `(service, username)`."""
        return dict(self._storage)

    def get_password(self, service: str, username: str) -> str | None:
        """Return the stored password for `(service, username)`, or `None` if absent."""
        return self._storage.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        """Store `password` under `(service, username)` in memory."""
        self._storage[service, username] = password

    def delete_password(self, service: str, username: str) -> None:
        """Delete `(service, username)` from memory, raising `PasswordDeleteError` if absent."""
        if (service, username) in self._storage:
            del self._storage[service, username]
        else:
            raise self.errors.PasswordDeleteError(f"No password found for {service}:{username}")

    def get_credential(self, service: str, username: str | None = None) -> _Credential | None:
        """Return the first matching credential for `service` (optionally filtered by `username`)."""
        for (svc, user), pwd in self._storage.items():
            if svc == service and (username is None or user == username):
                return _Credential(username=user, password=pwd)
        return None


class _Credential(NamedTuple):
    username: str
    password: str


def reset_settings_manager() -> None:
    if SettingsManager in type(SettingsManager)._instances:
        sm = SettingsManager()
        old_signals = sm._signals
        sm._global_settings = sm.default_global_settings
        sm._local_settings.clear()
        sm._files.clear()
        sm._noop = False
        sm._signals = SettingsSignals(QApplication.instance())
        if Shiboken.isValid(old_signals):
            Shiboken.delete(old_signals)
        if ShortcutManager in type(ShortcutManager)._instances:
            sm._signals.globalChanged.connect(ShortcutManager()._on_settings_changed)


@contextmanager
def sandbox_secrets() -> Generator[InMemoryKeyring]:
    fake = InMemoryKeyring()
    orig_keyring = SecretsManager.__dict__.get("_keyring")
    orig_delete_err = SecretsManager.__dict__.get("_PasswordDeleteError")
    setattr(SecretsManager, "_keyring", property(lambda self: fake))
    setattr(SecretsManager, "_PasswordDeleteError", property(lambda self: self._keyring.errors.PasswordDeleteError))
    try:
        yield fake
    finally:
        if orig_keyring is None:
            del SecretsManager._keyring
        else:
            setattr(SecretsManager, "_keyring", orig_keyring)
        if orig_delete_err is None:
            del SecretsManager._PasswordDeleteError
        else:
            setattr(SecretsManager, "_PasswordDeleteError", orig_delete_err)


@contextmanager
def isolate_formatter_registry() -> Generator[None]:
    from vsview.app.tools.frameprops.formatters import FormatterRegistry

    registry = FormatterRegistry()
    orig_formatters = registry._formatters.copy()
    orig_order = registry._order.copy()
    orig_next_order = registry._next_order
    registry._formatters.clear()
    registry._order.clear()
    registry._next_order = 0
    try:
        yield
    finally:
        registry._formatters.clear()
        registry._formatters.update(orig_formatters)
        registry._order.clear()
        registry._order.update(orig_order)
        registry._next_order = orig_next_order


@contextmanager
def isolate_category_registry() -> Generator[None]:
    from vsview.app.tools.frameprops.categories import CategoryRegistry

    registry = CategoryRegistry()
    orig_matchers = registry._matchers.copy()
    registry._matchers.clear()
    try:
        yield
    finally:
        registry._matchers.clear()
        registry._matchers.extend(orig_matchers)


@contextmanager
def isolate_shortcut_definitions() -> Generator[None]:
    existed = ShortcutManager in type(ShortcutManager)._instances
    orig = ShortcutManager.definitions.copy() if existed else None
    try:
        yield
    finally:
        if orig is not None:
            ShortcutManager.definitions.clear()
            ShortcutManager.definitions.update(orig)
        elif (
            mgr := type(ShortcutManager)._instances.pop(ShortcutManager, None)
        ) is not None and SettingsManager in type(SettingsManager)._instances:
            with suppress(RuntimeError, TypeError):
                SettingsManager.signals.globalChanged.disconnect(mgr._on_settings_changed)


@contextmanager
def qt_thread_affinity_guard(watch_roots: Sequence[Path]) -> Generator[None]:
    """
    Warn whenever a Qt UI method or constructor is invoked from a background thread
    by code located under any directory in `watch_roots`.
    """
    normalized_roots = tuple(dict.fromkeys(_norm_dir(root) for root in watch_roots))
    if not normalized_roots or not _push_guard_root(normalized_roots):
        yield
        return

    try:
        yield
    finally:
        _pop_guard_root()


_BASE_UI_TYPES: tuple[type[object], ...] = (
    QWidget,
    QGraphicsItem,
    QGraphicsScene,
    QLayout,
    QAbstractItemModel,
    QItemSelectionModel,
    QAction,
    QShortcut,
    QTimer,
    QPixmap,
    QWindow,
    QAbstractAnimation,
    QAbstractItemDelegate,
    QGraphicsEffect,
    QTextDocument,
    QButtonGroup,
    QCompleter,
)

# Qt C++ methods documented as thread-safe to call from any thread.
_SAFE_CROSS_THREAD_METHODS = frozenset({"deleteLater", "thread"})
_QT_STATIC_MODULES = (
    "PySide6.QtWidgets",
    "PySide6.QtGui",
    "PySide6.QtCore",
    "PySide6.QtCharts",
    "PySide6.QtWebEngineCore",
)
_EXCLUDED_SEGMENTS = (
    f"{os.sep}.venv{os.sep}",
    f"{os.sep}site-packages{os.sep}",
    f"{os.sep}dist-packages{os.sep}",
)

_guard_lock = threading.Lock()
_guard_root_stack = list[tuple[str, ...]]()
_guard_active_roots: tuple[str, ...] = ()
_guard_tool_id: int | None = None
_guard_watched_cache = dict[str, bool]()


def _push_guard_root(normalized_roots: tuple[str, ...]) -> bool:
    global _guard_tool_id

    with _guard_lock:
        if _guard_tool_id is not None:
            _guard_root_stack.append(normalized_roots)
            _rebuild_active_roots()
            try:
                sys.monitoring.restart_events()
            except Exception:
                _guard_root_stack.pop()
                _rebuild_active_roots()
                raise
            return True

        claimed = _claim_tool_id()
        if claimed is None:
            return False

        _guard_root_stack.append(normalized_roots)
        _rebuild_active_roots()
        try:
            sys.monitoring.register_callback(claimed, sys.monitoring.events.CALL, _make_thread_guard_callback())
            sys.monitoring.set_events(claimed, sys.monitoring.events.CALL)
            if sys.version_info < (3, 14):
                sys.monitoring.restart_events()
        except Exception:
            _guard_root_stack.pop()
            _rebuild_active_roots()
            with suppress(Exception):
                _release_tool_id(claimed, restart_events=False)
            raise

        _guard_tool_id = claimed
        return True


def _rebuild_active_roots() -> None:
    global _guard_active_roots
    _guard_active_roots = tuple(dict.fromkeys(root for entry in _guard_root_stack for root in entry))
    _guard_watched_cache.clear()


def _claim_tool_id() -> int | None:
    for candidate in (3, 4):
        try:
            sys.monitoring.use_tool_id(candidate, "vsview_qt_thread_guard")
            return candidate
        except ValueError:
            continue
    return None


def _release_tool_id(tool_id: int, *, restart_events: bool = True) -> None:
    with ExitStack() as stack:
        stack.callback(sys.monitoring.free_tool_id, tool_id)
        if restart_events and sys.version_info < (3, 14):
            stack.callback(sys.monitoring.restart_events)
        stack.callback(sys.monitoring.register_callback, tool_id, sys.monitoring.events.CALL, None)
        sys.monitoring.set_events(tool_id, 0)


def _make_thread_guard_callback() -> Callable[[CodeType, int, object, object], object]:
    loop_file = _norm_path(QtEventLoop.to_thread_scoped.__code__.co_filename)
    main_thread = threading.main_thread()
    excluded_prefixes = tuple(dict.fromkeys(_norm_dir(Path(p)) for p in (sys.prefix, sys.base_prefix) if p))
    static_owner_cache = dict[object, type[object] | None]()

    def is_watched(filename: str) -> bool:
        if (cached := _guard_watched_cache.get(filename)) is not None:
            return cached
        norm = _norm_path(filename)
        if (
            norm == loop_file
            or any(norm.startswith(prefix) for prefix in excluded_prefixes)
            or any(seg in norm for seg in _EXCLUDED_SEGMENTS)
        ):
            watched = False
        else:
            watched = any(norm.startswith(root) for root in _guard_active_roots)
        _guard_watched_cache[filename] = watched
        return watched

    def warn_violation(code: CodeType, offset: int, detail: str) -> None:
        warnings.warn_explicit(
            f"Qt UI thread affinity violation: {detail} from background thread {threading.current_thread().name!r}",
            QtThreadAffinityWarning,
            code.co_filename,
            _code_lineno(code, offset),
        )

    def on_call(code: CodeType, offset: int, call_obj: object, arg0: object) -> object | None:
        if not is_watched(code.co_filename):
            return sys.monitoring.DISABLE

        if threading.current_thread() is main_thread:
            return None

        if (app := QApplication.instance()) is None:
            return None

        if (current_qt_thread := QThread.currentThread()) == app.thread():
            return None

        if (func_name := getattr(call_obj, "__name__", "")) in _SAFE_CROSS_THREAD_METHODS:
            return None

        ui_types = _active_ui_types()

        # Bound C++ Qt methods have __self__ set and are BuiltinMethodType (not Python MethodType),
        # so pure-Python helper methods on QWidget subclasses do not trigger false positives.
        target = getattr(call_obj, "__self__", None)
        receiver = (
            target
            if isinstance(call_obj, BuiltinMethodType)
            else arg0
            if isinstance(call_obj, MethodDescriptorType)
            else None
        )
        if isinstance(receiver, ui_types):
            if isinstance(receiver, QObject):
                if not Shiboken.isValid(receiver):
                    return None
                expected_thread = receiver.thread()
            else:
                expected_thread = app.thread()
            if current_qt_thread != expected_thread:
                name = func_name or repr(call_obj)
                warn_violation(code, offset, f"{type(receiver).__name__}.{name}() called")
        elif (
            isinstance(call_obj, BuiltinMethodType)
            and target is None
            and (owner := _resolve_static_ui_owner(call_obj, ui_types, static_owner_cache)) is not None
        ):
            name = func_name or repr(call_obj)
            warn_violation(code, offset, f"{owner.__name__}.{name}() called")
        elif isinstance(call_obj, type) and issubclass(call_obj, ui_types) and not issubclass(call_obj, QTimer):
            warn_violation(code, offset, f"{call_obj.__name__}() instantiated")

        return None

    return on_call


def _pop_guard_root() -> None:
    global _guard_tool_id
    with _guard_lock:
        _guard_root_stack.pop()
        _rebuild_active_roots()

        if _guard_tool_id is None:
            return

        if not _guard_root_stack:
            tool_id, _guard_tool_id = _guard_tool_id, None
            _release_tool_id(tool_id)
        elif sys.version_info < (3, 14):
            sys.monitoring.restart_events()


def _active_ui_types() -> tuple[type[object], ...]:
    extra = list[type[object]]()
    # Check if QtCharts and QtWebEngineCore are already imported
    # to avoid long import times
    if (charts := sys.modules.get("PySide6.QtCharts")) is not None:
        for name in ("QAbstractAxis", "QAbstractSeries"):
            if isinstance(cls := getattr(charts, name, None), type):
                extra.append(cls)
    if (web := sys.modules.get("PySide6.QtWebEngineCore")) is not None and isinstance(
        page := getattr(web, "QWebEnginePage", None), type
    ):
        extra.append(page)
    return (*_BASE_UI_TYPES, *extra) if extra else _BASE_UI_TYPES


def _resolve_static_ui_owner(
    call_obj: object, ui_types: tuple[type[object], ...], cache: dict[object, type[object] | None]
) -> type[object] | None:
    if call_obj in cache:
        return cache[call_obj]

    owner: type[object] | None = None
    qualname = getattr(call_obj, "__qualname__", "")
    if isinstance(qualname, str) and qualname.startswith("Q") and "." in qualname:
        cls_name, _, method_name = qualname.partition(".")
        for mod_name in _QT_STATIC_MODULES:
            if (mod := sys.modules.get(mod_name)) is None:
                continue
            cls = getattr(mod, cls_name, None)
            if (
                isinstance(cls, type)
                and issubclass(cls, ui_types)
                and not issubclass(cls, QTimer)
                and getattr(cls, method_name, None) is call_obj
            ):
                owner = cls
                break

    cache[call_obj] = owner
    return owner


def _code_lineno(code: CodeType, offset: int) -> int:
    return next(
        (line for start, end, line in code.co_lines() if line is not None and start <= offset < end),
        code.co_firstlineno,
    )


def _norm_dir(path: Path) -> str:
    resolved = _norm_path(path.resolve())
    return resolved if resolved.endswith(os.sep) else f"{resolved}{os.sep}"


def _norm_path(path: Path | str) -> str:
    return os.path.normcase(os.path.abspath(str(path)))
