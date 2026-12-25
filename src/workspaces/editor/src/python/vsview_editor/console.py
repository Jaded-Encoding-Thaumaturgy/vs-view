from __future__ import annotations

import sys
import threading
import weakref
from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from io import StringIO
from itertools import groupby
from logging import Handler, Logger, LogRecord, getLogger
from queue import Empty, SimpleQueue
from typing import Literal, TextIO, override

from jetpytools import CustomRuntimeError, Singleton, inject_self
from PySide6.QtCore import QCoreApplication, QTimer
from rich.console import Console
from rich.logging import RichHandler
from rich.text import Text
from shiboken6 import Shiboken

from vsview.api import QObjectSet, get_console_level, is_main_thread
from vsview.app.utils import connect_destroyed, disconnect_destroyed

from .web import ConsoleAppendPayload, MonacoBridge, PyToJsCommand

logger = getLogger(__name__)

IN_LOGGING = threading.local()
EXECUTION_BRIDGE = ContextVar[MonacoBridge | None]("EXECUTION_BRIDGE", default=None)
FLUSH_INTERVAL_MS = 16


class EditorConsoleHandler(RichHandler):
    def __init__(self, dispatch: Callable[[Literal["stderr", "stdout"], str], None]) -> None:
        self.dispatch = dispatch
        super().__init__(
            console=Console(file=StringIO(), record=True),
            rich_tracebacks=True,
            log_time_format=lambda dt: Text("[{}.{:03d}]".format(dt.strftime("%H:%M:%S"), dt.microsecond // 1000)),
        )

    @override
    def emit(self, record: LogRecord) -> None:
        IN_LOGGING.depth = getattr(IN_LOGGING, "depth", 0) + 1
        try:
            self.console.width = GlobalConsoleHub.target_width
            super().emit(record)
            self.dispatch("stderr", self.console.export_text(clear=True, styles=True))
        except Exception:  # ruff: ignore[catch-exception-or-base-exception]
            self.handleError(record)
        finally:
            IN_LOGGING.depth -= 1


class ConsoleStreamRedirector:
    def __init__(self, name: Literal["stdout", "stderr"]) -> None:
        self.name = name
        self._original_stream: TextIO | None = getattr(sys, self.name, None)
        self._installed = False

    def __getattr__(self, name: str) -> object:
        if self._original_stream is None:
            raise AttributeError(f"Original stream {self.name} is None, cannot access attribute {name!r}")
        return getattr(self._original_stream, name)

    def install(self) -> None:
        if self._installed:
            raise CustomRuntimeError("This ConsoleStreamRedirector is already installed", self.install)

        self._original_stream = getattr(sys, self.name, None)
        setattr(sys, self.name, self)
        self._installed = True

    def uninstall(self) -> None:
        if not self._installed:
            raise CustomRuntimeError("This ConsoleStreamRedirector is already uninstalled", self.uninstall)

        setattr(sys, self.name, self._original_stream)
        self._installed = False

    def write(self, text: str) -> int:
        res = self._original_stream.write(text) if self._original_stream is not None else len(text)
        # Suppress dispatching when text comes from an active logging emit() call
        if text and getattr(IN_LOGGING, "depth", 0) == 0:
            GlobalConsoleHub.dispatch({"stream": self.name, "text": text})
        return res

    def flush(self) -> None:
        if self._original_stream is not None and hasattr(self._original_stream, "flush"):
            self._original_stream.flush()

    def writable(self) -> bool:
        return True

    def isatty(self) -> bool:
        if self._original_stream is not None and hasattr(self._original_stream, "isatty"):
            return self._original_stream.isatty()
        return False


class GlobalConsoleHub(Singleton):
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._bridges = QObjectSet[MonacoBridge]()
        self._bridge_widths = weakref.WeakKeyDictionary[MonacoBridge, int]()
        self._destroy_hooks = weakref.WeakKeyDictionary[MonacoBridge, Callable[[], None]]()
        self._pending_chunks = SimpleQueue[tuple[weakref.ReferenceType[MonacoBridge] | None, ConsoleAppendPayload]]()
        self._flush_timer: QTimer | None = None
        self._stdout_redirector = ConsoleStreamRedirector("stdout")
        self._stderr_redirector = ConsoleStreamRedirector("stderr")
        self._log_handler: EditorConsoleHandler | None = None
        self._orig_handler_handle: Callable[[Handler, LogRecord], int | None] | None = None
        self._installed = False

    @inject_self.property
    def target_width(self) -> int:
        with self._lock:
            bridge = EXECUTION_BRIDGE.get()
            if bridge is not None and (width := self._bridge_widths.get(bridge)) is not None:
                return width

            for bridge in self._bridges:
                if bridge in self._bridge_widths:
                    return self._bridge_widths[bridge]

            if self._log_handler:
                return self._log_handler.console.width

            return 80

    @inject_self
    def register(self, bridge: MonacoBridge) -> None:
        self._bridges.add(bridge)
        bridge_ref = weakref.ref(bridge)

        def on_destroyed() -> None:
            if (alive := bridge_ref()) is not None:
                self.unregister(alive)
            else:
                uninstalled_now = False
                with self._lock:
                    if not self._bridges and self._installed:
                        self._uninstall_global_hooks()
                        uninstalled_now = True
                if uninstalled_now:
                    self._stop_flush_timer()

        hook_to_connect: Callable[[], None] | None = None
        installed_now = False
        with self._lock:
            if bridge not in self._destroy_hooks:
                self._destroy_hooks[bridge] = hook_to_connect = on_destroyed
            if not self._installed:
                self._install_global_hooks()
                installed_now = True

        if installed_now:
            self._start_flush_timer()
        if hook_to_connect is not None:
            connect_destroyed(bridge, hook_to_connect)

    @inject_self
    def unregister(self, bridge: MonacoBridge) -> None:
        self._bridges.discard(bridge)
        uninstalled_now = False
        with self._lock:
            self._bridge_widths.pop(bridge, None)
            hook = self._destroy_hooks.pop(bridge, None)
            if not self._bridges and self._installed:
                self._uninstall_global_hooks()
                uninstalled_now = True

        if uninstalled_now:
            self._stop_flush_timer()
        if hook is not None:
            disconnect_destroyed(bridge, hook)

    @inject_self
    def set_width(self, bridge: MonacoBridge, width: int) -> None:
        with self._lock:
            if bridge in self._bridges:
                self._bridge_widths[bridge] = width

    @inject_self
    @contextmanager
    def bind_execution(self, bridge: MonacoBridge) -> Generator[None]:
        token = EXECUTION_BRIDGE.set(bridge)
        try:
            yield
        finally:
            EXECUTION_BRIDGE.reset(token)

    @inject_self
    def dispatch(self, payload: ConsoleAppendPayload, target_bridge: MonacoBridge | None = None) -> None:
        dest_bridge = target_bridge or EXECUTION_BRIDGE.get()
        bridge_ref = weakref.ref(dest_bridge) if dest_bridge is not None else None
        self._pending_chunks.put((bridge_ref, payload))
        if is_main_thread():
            self._flush()

    def _start_flush_timer(self) -> None:
        if self._flush_timer is not None or (app := QCoreApplication.instance()) is None:
            return
        timer = QTimer(app, interval=FLUSH_INTERVAL_MS)
        timer.timeout.connect(self._flush)
        timer.start()
        self._flush_timer = timer

    def _stop_flush_timer(self) -> None:
        if (timer := self._flush_timer) is not None:
            self._flush_timer = None
            if Shiboken.isValid(timer):
                timer.stop()
                timer.deleteLater()
        with suppress(Empty):
            while True:
                self._pending_chunks.get_nowait()

    def _flush(self) -> None:
        batch = list[tuple[weakref.ReferenceType[MonacoBridge] | None, ConsoleAppendPayload]]()
        with suppress(Empty):
            while True:
                batch.append(self._pending_chunks.get_nowait())
        if not batch:
            return

        # Coalesce consecutive chunks targeting the same bridge and stream to prevent IPC floods.
        resolved = list[tuple[MonacoBridge | None, str | None, str]]()
        for bridge_ref, payload in batch:
            target = None if bridge_ref is None else bridge_ref()
            if bridge_ref is not None and target is None:
                continue
            resolved.append((target, payload.get("stream"), payload["text"]))

        for _, group in groupby(resolved, key=lambda item: (id(item[0]), item[1])):
            items = list(group)
            target, stream = items[0][0], items[0][1]
            merged: ConsoleAppendPayload = {"text": "".join(text for _, _, text in items)}
            if stream is not None:
                merged["stream"] = stream

            if target is not None:
                if target in self._bridges and Shiboken.isValid(target):
                    target.dispatch(PyToJsCommand.CONSOLE_APPEND, merged)
                return

            for bridge in list(self._bridges):
                if Shiboken.isValid(bridge):
                    bridge.dispatch(PyToJsCommand.CONSOLE_APPEND, merged)

    def _install_global_hooks(self) -> None:
        self._stdout_redirector.install()
        self._stderr_redirector.install()

        self._orig_handler_handle = orig_handler_handle = Handler.handle

        def _protected_handle(handler_self: Handler, record: LogRecord) -> bool:
            nonlocal orig_handler_handle
            IN_LOGGING.depth = getattr(IN_LOGGING, "depth", 0) + 1
            try:
                return orig_handler_handle(handler_self, record)
            finally:
                IN_LOGGING.depth -= 1

        setattr(Handler, "handle", _protected_handle)

        self._log_handler = EditorConsoleHandler(dispatch=lambda s, t: self.dispatch({"stream": s, "text": t}))
        self._log_handler.setLevel(get_console_level())
        Logger.root.addHandler(self._log_handler)
        self._installed = True

    def _uninstall_global_hooks(self) -> None:
        self._stdout_redirector.uninstall()
        self._stderr_redirector.uninstall()

        if self._orig_handler_handle is not None:
            setattr(Handler, "handle", self._orig_handler_handle)
            self._orig_handler_handle = None

        if self._log_handler is not None:
            Logger.root.removeHandler(self._log_handler)
            self._log_handler = None
        self._installed = False
