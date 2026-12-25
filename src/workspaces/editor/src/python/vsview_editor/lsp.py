from __future__ import annotations

import itertools
import re
import secrets
import sys
import urllib.parse
import weakref
from collections import deque
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from logging import DEBUG, getLogger
from pathlib import Path
from typing import TYPE_CHECKING

from jetpytools import CustomValueError
from PySide6.QtCore import QCoreApplication, QObject, QProcess, QTimer, QUrl, Signal, Slot
from PySide6.QtNetwork import QHostAddress
from PySide6.QtWebSockets import QWebSocket, QWebSocketProtocol, QWebSocketServer
from shiboken6 import Shiboken

from vsview.api import PluginAPI, QObjectSet, assert_main_thread
from vsview.env import getenv_bool

from .utils import find_executable

if TYPE_CHECKING:
    from .web import LspConnectPayload

logger = getLogger(__name__)


@dataclass(frozen=True)
class LSPConfig:
    id: str
    name: str
    command: Sequence[str]
    language: str
    configuration_section: str | Sequence[str] | None = None
    progress_notifications: Sequence[Mapping[str, str]] | None = None

    def __post_init__(self) -> None:
        if not self.command:
            raise CustomValueError("LSP config %r has an empty command list.", self.id)

    def to_payload(self, port: int, path: str) -> LspConnectPayload:
        payload: LspConnectPayload = {
            "id": self.id,
            "name": self.name,
            "port": port,
            "path": path,
            "language": self.language,
        }
        if self.configuration_section is not None:
            payload["configurationSection"] = self.configuration_section
        if self.progress_notifications is not None:
            payload["progressNotifications"] = [dict(pair) for pair in self.progress_notifications]
        return payload


LSP_PYREFLY_CONFIG = LSPConfig(
    id="pyrefly",
    name="Pyrefly Language Server",
    command=["pyrefly", "lsp"],
    language="python",
    configuration_section=["pyrefly", "python"],
    progress_notifications=None,
)

LSP_START_TIMEOUT_MS = 5000

# Virtual tabs live in a folder that does not exist on disk, so a real `script.py` in the root never aliases one.
VIRTUAL_DIR = ".vsview-virtual"
EDITOR_ORIGINS = frozenset({"", "null", "file://"})
DEV_SERVER_ORIGIN = "http://localhost:5173"

CLIENT_VIRTUAL_PATTERN = re.compile(
    r"file:///workspace(?:/(script\.py|untitled_[a-zA-Z0-9_-]+\.py|workspace\.code-workspace)|(?=[\"']))"
)


class LSPProcessServer(QObject):
    """Manages a single LSP subprocess and its associated WebSocket bridge server."""

    exited = Signal(str)

    def __init__(self, config: LSPConfig, api: PluginAPI, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.config = config
        self.api = api
        self.server: QWebSocketServer | None = None
        self.clients = QObjectSet[QWebSocket]()
        self.process: QProcess | None = None
        self.url_path = f"/{secrets.token_urlsafe(16)}"
        self._stdout_buffer = bytearray()
        self._pending_stdin = deque[bytes]()
        self._startup_timer: QTimer | None = None
        self._stopping = False
        self.real_uri: str | None = None
        self.uri_variations = list[str]()
        self._virtual_tab_pattern: re.Pattern[str] | None = None

    def start(self, port: int = 0, workspace_dir: Path | None = None) -> int:
        assert_main_thread("LSPProcessServer.start")
        self._stopping = False
        self._pending_stdin.clear()

        if not workspace_dir:
            workspace_dir = Path.cwd()

        self.real_uri = workspace_dir.as_uri()

        # Build URI variations to replace in JSON-RPC messages from server -> client
        self.uri_variations = self._build_uri_variations(workspace_dir)
        escaped_vars = "|".join(re.escape(v.rstrip("/")) for v in self.uri_variations)
        self._virtual_tab_pattern = re.compile(
            rf"(?:{escaped_vars})/{re.escape(VIRTUAL_DIR)}/"
            r"(script\.py|untitled_[a-zA-Z0-9_-]+\.py|workspace\.code-workspace)",
            re.IGNORECASE if sys.platform == "win32" else 0,
        )
        logger.log(DEBUG - 1, "URI Variations: %s", self.uri_variations)

        executable_name = Path(self.config.command[0])
        if executable_name.is_file():
            binary = executable_name.resolve()
        elif not (binary := find_executable(str(executable_name))):
            self.api.notify(
                f"LSP executable {str(executable_name)!r} for {self.config.name!r} not found.",
                "error",
                "LSP",
            )
            return -1

        self.server = QWebSocketServer(f"LSP Bridge ({self.config.name})", QWebSocketServer.SslMode.NonSecureMode, self)
        if not self.server.listen(QHostAddress.SpecialAddress.LocalHost, port):
            self.api.notify(
                f"Failed to start the LSP WebSocket server for {self.config.name!r}: {self.server.errorString()}",
                "error",
                "LSP",
            )
            self.stop()
            return -1

        actual_port = self.server.serverPort()
        logger.debug("LSP WebSocket server for %r listening on 127.0.0.1:%d", self.config.id, actual_port)

        self.server.newConnection.connect(self._on_new_connection)

        self.process = QProcess(self)
        self.process.started.connect(self._on_process_started)
        self.process.readyReadStandardOutput.connect(self._on_stdout_ready)
        self.process.readyReadStandardError.connect(self._on_stderr_ready)
        self.process.errorOccurred.connect(self._on_process_error)
        self.process.finished.connect(self._on_process_finished)

        timer = QTimer(self, singleShot=True)
        timer.timeout.connect(self._on_startup_timeout)
        self._startup_timer = timer

        try:
            self.process.start(str(binary), self.config.command[1:])
        except Exception as e:  # ruff: ignore[catch-exception-or-base-exception]
            self.api.notify(
                f"Failed to launch the LSP subprocess for {self.config.name!r}: {e}",
                "error",
                "LSP",
                exc_info=True,
            )
            self.stop()
            return -1

        if self._stopping or self.process is None:
            return -1

        if self._startup_timer is timer and self.process.state() != QProcess.ProcessState.Running:
            timer.start(LSP_START_TIMEOUT_MS)

        return actual_port

    def stop(self) -> None:
        assert_main_thread("LSPProcessServer.stop")
        self._stopping = True
        self._stop_startup_timer()
        self._pending_stdin.clear()
        self._close_clients()
        self._close_server()

        if (proc := self.process) is not None:
            self.process = None
            logger.debug("Stopping LSP QProcess for %r (current state: %s)", self.config.id, proc.state())
            for sig, slot in (
                (proc.started, self._on_process_started),
                (proc.readyReadStandardOutput, self._on_stdout_ready),
                (proc.readyReadStandardError, self._on_stderr_ready),
                (proc.errorOccurred, self._on_process_error),
                (proc.finished, self._on_process_finished),
            ):
                with suppress(RuntimeError, TypeError):
                    sig.disconnect(slot)

            if proc.state() == QProcess.ProcessState.NotRunning:
                proc.deleteLater()
            elif QCoreApplication.closingDown():
                proc.kill()
                proc.waitForFinished(1000)
                proc.deleteLater()
            else:
                # Reparent to QCoreApplication so closing a workspace doesn't destroy `proc` while it exits;
                # reap synchronously on app quit so ~QProcess() never runs while the child is still alive.
                app = QCoreApplication.instance()
                proc.setParent(app)

                def reap_on_quit() -> None:
                    if Shiboken.isValid(proc) and proc.state() != QProcess.ProcessState.NotRunning:
                        proc.kill()
                        proc.waitForFinished(1000)

                quit_conn = app.aboutToQuit.connect(reap_on_quit) if app is not None else None

                def on_dying_finished() -> None:
                    if quit_conn is not None:
                        with suppress(RuntimeError, TypeError):
                            QObject.disconnect(quit_conn)
                    if Shiboken.isValid(proc):
                        proc.deleteLater()

                proc.finished.connect(on_dying_finished)
                if sys.platform == "win32":
                    proc.kill()
                else:
                    proc.terminate()

                    def reap() -> None:
                        if Shiboken.isValid(proc) and proc.state() != QProcess.ProcessState.NotRunning:
                            proc.kill()

                    QTimer.singleShot(1000, proc, reap)

    def _close_clients(self) -> None:
        for client in list(self.clients):
            if Shiboken.isValid(client):
                if client.isValid():
                    client.close()
                client.deleteLater()
        self.clients.clear()

    def _close_server(self) -> None:
        if (server := self.server) is not None:
            self.server = None
            server.close()
            server.deleteLater()

    def _stop_startup_timer(self) -> None:
        if (timer := self._startup_timer) is not None:
            self._startup_timer = None
            if Shiboken.isValid(timer):
                timer.stop()
                timer.deleteLater()

    @Slot()
    def _on_process_started(self) -> None:
        self._stop_startup_timer()
        if not self.process or self.process.state() != QProcess.ProcessState.Running:
            return
        while self._pending_stdin:
            self.process.write(self._pending_stdin.popleft())

    @Slot()
    def _on_startup_timeout(self) -> None:
        self._stop_startup_timer()
        if self._stopping or not self.process or self.process.state() == QProcess.ProcessState.Running:
            return
        self.api.notify(f"The LSP subprocess for {self.config.name!r} did not start.", "error", "LSP")
        self.stop()
        self.exited.emit(self.config.id)

    @Slot()
    def _on_new_connection(self) -> None:
        if not self.server:
            return
        client = self.server.nextPendingConnection()
        if client is None:
            return

        if client.requestUrl().path() != self.url_path:
            rejection_reason = "wrong path"
        elif client.origin() not in EDITOR_ORIGINS | (
            {DEV_SERVER_ORIGIN} if getenv_bool("VSVIEW_EDITOR_DEV") else EDITOR_ORIGINS
        ):
            rejection_reason = f"origin {client.origin()!r} is not allowed"
        elif any(c.isValid() for c in self.clients):
            rejection_reason = "a client is already connected"
        else:
            rejection_reason = None

        if rejection_reason:
            logger.warning("Rejected LSP WebSocket connection for %r: %s", self.config.id, rejection_reason)
            client.close(QWebSocketProtocol.CloseCode.CloseCodePolicyViolated, rejection_reason)
            client.deleteLater()
            return

        self.clients.add(client)
        logger.debug("New LSP WebSocket connection established for %r", self.config.id)

        client.textMessageReceived.connect(self._on_ws_message)
        client_weak = weakref.ref(client)

        @Slot()
        def _on_client_disconnected() -> None:
            if c := client_weak():
                self.clients.discard(c)
                if Shiboken.isValid(c):
                    c.deleteLater()
            logger.debug("LSP WebSocket connection closed for %r (Python)", self.config.id)

        client.disconnected.connect(_on_client_disconnected)

    @Slot(str)
    def _on_ws_message(self, message: str) -> None:
        """
        Receive JSON-RPC from frontend WebSocket, translate virtual URI to real URI and forward to LSP stdin.
        """
        if not self.process or self.process.state() == QProcess.ProcessState.NotRunning:
            logger.warning("Cannot write to LSP stdin for %r: process is not running.", self.config.id)
            return

        if self.real_uri and "file:///workspace" in message:
            real_uri = self.real_uri
            message = CLIENT_VIRTUAL_PATTERN.sub(
                lambda m: f"{real_uri}/{VIRTUAL_DIR}/{m.group(1)}" if m.group(1) else real_uri,
                message,
            )

        body = message.encode("utf-8")
        header = f"Content-Length: {len(body)}\r\n\r\n".encode()
        frame = header + body

        if self.process.state() == QProcess.ProcessState.Starting:
            self._pending_stdin.append(frame)
            return

        self.process.write(frame)

    @Slot()
    def _on_stdout_ready(self) -> None:
        if not self.process:
            return

        self._stdout_buffer.extend(self.process.readAllStandardOutput().data())

        while True:
            header_end = self._stdout_buffer.find(b"\r\n\r\n")
            if header_end == -1:
                break

            header_bytes = self._stdout_buffer[:header_end]
            content_length = None
            for line in header_bytes.split(b"\r\n"):
                if line.lower().startswith(b"content-length:"):
                    with suppress(ValueError):
                        if (parsed := int(line.split(b":", 1)[1].strip())) >= 0:
                            content_length = parsed
                    break

            if content_length is None:
                del self._stdout_buffer[: header_end + 4]
                continue

            total_needed = header_end + 4 + content_length
            if len(self._stdout_buffer) < total_needed:
                break  # Incomplete message body; await next read event

            body_bytes = self._stdout_buffer[header_end + 4 : total_needed]
            del self._stdout_buffer[:total_needed]

            msg_str = body_bytes.decode("utf-8", errors="replace")
            if self._virtual_tab_pattern is not None:
                msg_str = self._virtual_tab_pattern.sub(r"file:///workspace/\1", msg_str)

            for client in self.clients:
                if client.isValid():
                    client.sendTextMessage(msg_str)

    @Slot()
    def _on_stderr_ready(self) -> None:
        if not self.process:
            return
        # Always drain stderr to prevent filling the OS pipe buffer and deadlocking the subprocess.
        raw = bytes(self.process.readAllStandardError().data())
        if not logger.isEnabledFor(DEBUG):
            return
        output = raw.decode("utf-8", errors="replace").strip()
        if output:
            for line in output.splitlines():
                logger.debug("[LSP %s stderr] %s", self.config.id, line)

    @Slot(QProcess.ProcessError)
    def _on_process_error(self, error: QProcess.ProcessError) -> None:
        if self._stopping or not self.process:
            return
        self.api.notify(
            f"LSP process error for {self.config.name!r} ({error}): {self.process.errorString()}",
            "error",
            title="LSP",
            key=f"vsview_editor.lsp.error.{self.config.id}",
        )
        if error == QProcess.ProcessError.FailedToStart:
            self.stop()
            self.exited.emit(self.config.id)

    @Slot(int, QProcess.ExitStatus)
    def _on_process_finished(self, exit_code: int, exit_status: QProcess.ExitStatus) -> None:
        self._stop_startup_timer()
        logger.debug(
            "LSP QProcess for %r finished (exit_code=%d, exit_status=%s)",
            self.config.id,
            exit_code,
            exit_status,
        )
        self._close_clients()

        if self._stopping:
            return

        if exit_status == QProcess.ExitStatus.CrashExit or exit_code != 0:
            self.api.notify(
                f"LSP process for {self.config.name!r} exited unexpectedly (code {exit_code}).",
                "warning",
                title="LSP",
                key=f"vsview_editor.lsp.exited.{self.config.id}",
            )

        self._close_server()
        self.exited.emit(self.config.id)

    @staticmethod
    def _build_uri_variations(workspace_dir: Path | str) -> list[str]:
        if isinstance(workspace_dir, str) and workspace_dir.startswith("file:"):
            raw_uri = workspace_dir
        elif isinstance(workspace_dir, Path) and workspace_dir.is_absolute():
            raw_uri = workspace_dir.as_uri()
        else:
            raw_uri = QUrl.fromLocalFile(str(workspace_dir)).toString()

        variations = set[str]()

        # Get path part after scheme
        if raw_uri.startswith("file:///"):
            path_part = raw_uri[8:]
        elif raw_uri.startswith("file://"):
            path_part = raw_uri[7:]
        elif raw_uri.startswith("file:/"):
            path_part = raw_uri[6:]
        else:
            path_part = raw_uri

        # Identify drive letter if present
        if len(path_part) >= 2 and path_part[1] == ":":
            drive = path_part[0]
            rest = path_part[2:]
            drives = [drive.lower(), drive.upper()]
            colons = [":", "%3A", "%3a"]
            has_drive = True
        elif len(path_part) >= 4 and path_part[1:4].upper() == "%3A":
            drive = path_part[0]
            rest = path_part[4:]
            drives = [drive.lower(), drive.upper()]
            colons = [":", "%3A", "%3a"]
            has_drive = True
        else:
            drives = [""]
            colons = [""]
            rest = "/" + path_part.lstrip("/")
            has_drive = False

        rest_unquoted = urllib.parse.unquote(rest)
        rest_quoted = urllib.parse.quote(rest_unquoted, safe="/")
        rest_options = {rest, rest_unquoted, rest_quoted}

        if has_drive:
            for prefix, d, c, r in itertools.product(["file:///", "file://", "file:/"], drives, colons, rest_options):
                base = f"{prefix}{d}{c}{r}"
                variations.add(base)
                variations.add(urllib.parse.quote(base, safe=":/%"))
                variations.add(urllib.parse.unquote(base))
        else:
            for prefix, r in itertools.product(["file://", "file:"], rest_options):
                base = f"{prefix}{r}"
                variations.add(base)
                variations.add(urllib.parse.quote(base, safe=":/%"))
                variations.add(urllib.parse.unquote(base))

        return sorted(variations, key=len, reverse=True)


class LSPProcessManager(QObject):
    def __init__(self, parent: QObject, api: PluginAPI) -> None:
        super().__init__(parent)
        self.servers = dict[str, LSPProcessServer]()
        self.api = api

    def start_server(self, config: LSPConfig, port: int = 0, workspace_dir: Path | None = None) -> int:
        if config.id in self.servers:
            logger.debug("LSP server %r is already running. Stopping existing server first.", config.id)
            self.stop_server(config.id)

        server = LSPProcessServer(config, self.api, self)
        actual_port = server.start(port=port, workspace_dir=workspace_dir)
        if actual_port > 0:
            server.exited.connect(self._on_server_exited)
            self.servers[config.id] = server
            return actual_port
        server.deleteLater()
        return -1

    def stop_server(self, server_id: str) -> None:
        if server := self.servers.pop(server_id, None):
            server.stop()
            server.deleteLater()

    def restart_server(self, config: LSPConfig, port: int = 0, workspace_dir: Path | None = None) -> int:
        self.stop_server(config.id)
        return self.start_server(config, port=port, workspace_dir=workspace_dir)

    def stop(self, server_id: str | None = None) -> None:
        for sid in [server_id] if server_id is not None else list(self.servers):
            self.stop_server(sid)

    @Slot(str)
    def _on_server_exited(self, server_id: str) -> None:
        sender = self.sender()
        if (current := self.servers.get(server_id)) is sender and current is not None:
            self.servers.pop(server_id, None)
            current.deleteLater()
