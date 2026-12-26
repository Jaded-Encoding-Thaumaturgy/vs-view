from __future__ import annotations

import threading
from collections.abc import Sequence
from concurrent.futures import CancelledError, Future
from dataclasses import dataclass
from logging import getLogger
from pathlib import Path
from typing import Any, ClassVar, override

from PySide6.QtCore import QTimer, Slot
from PySide6.QtGui import QDropEvent
from PySide6.QtWidgets import QDialog, QWidget
from shiboken6 import Shiboken
from vsengine.loops import Cancelled
from vsremote import (
    RemoteAuthenticationError,
    RemoteClient,
    RemoteError,
    RemoteExecutionError,
    RemotePermissionError,
    TransportError,
    UnsupportedFormatError,
    VSRemoteError,
)

from vsview.api import ActionDefinition, IconName, NotificationSeverity, TaskLane, assert_main_thread, to_thread_in_lane
from vsview.api.workspace import PluginWorkspace
from vsview.app.error import StackFrame
from vsview.app.outputs import VideoMetadata
from vsview.app.workspace import Phase, PythonScriptWorkspace, ScriptLoadError

from ._metadata import AUTH_CONTEXT, AUTH_KEY, CURVE_CONTEXT, CURVE_KEY, WORKSPACE_ID
from ._secrets import SessionSecrets
from .dialog import ConnectionConfig, RemoteConnectionDialog
from .exceptions import ConnectionNotConfiguredError
from .settings import GlobalSettings

logger = getLogger(__name__)


class VSViewRemoteClient(RemoteClient):
    @override
    def close(self, *, background: bool = False) -> None:
        if background:
            to_thread_in_lane(TaskLane.CLEANUP, None, "CloseRemoteClient", super().close)
        else:
            super().close()


class RemoteWorkspace(PythonScriptWorkspace, PluginWorkspace[GlobalSettings, None]):
    title = "Remote"
    icon = IconName.MONITOR_UP
    caption = "Open VapourSynth Script (Remote)"

    content_type = "script"

    identifier = WORKSPACE_ID
    display_name = "Remote"

    CONFIGURE_CONNECTION: ClassVar[ActionDefinition] = ActionDefinition(
        "jet_vsview_remote.configure_connection",
        "Configure Remote Connection...",
        default_key="Ctrl+Alt+R",
    )

    shortcuts = (CONFIGURE_CONNECTION,)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._client: VSViewRemoteClient | None = None
        self._client_config: ConnectionConfig | None = None
        self._client_lock = threading.Lock()
        self._config: ConnectionConfig | None = None
        self._active_load_future: Future[Any] | None = None
        self._load_timeout: float | None = None
        self._session_secrets = SessionSecrets(self.secrets, self._show_secrets_error)
        self.dialog = RemoteConnectionDialog(self, self.settings, self._session_secrets)
        self.dialog.secretsError.connect(self._show_secrets_error)

        self.api.register_shortcut(self.CONFIGURE_CONNECTION, self._on_configure_connection, self)

    @property
    def auth_token(self) -> str | None:
        return self._session_secrets.get(AUTH_CONTEXT, AUTH_KEY)

    @auth_token.setter
    def auth_token(self, value: str | None) -> None:
        self._session_secrets.set(AUTH_CONTEXT, AUTH_KEY, value)

    @property
    def curve_secret_key(self) -> str | None:
        return self._session_secrets.get(CURVE_CONTEXT, CURVE_KEY)

    @curve_secret_key.setter
    def curve_secret_key(self, value: str | None) -> None:
        self._session_secrets.set(CURVE_CONTEXT, CURVE_KEY, value)

    @property
    def client(self) -> VSViewRemoteClient:
        with self._client_lock:
            if self.lifecycle.closing:
                raise Cancelled("Workspace is closing")
            if (config := self._config) is None:
                raise RuntimeError("This shouldn't happen")
        return self._get_client(config)

    @override
    def dropEvent(self, event: QDropEvent) -> None:
        if self._config is not None or (dropped_file := self._get_supported_drop_file(event)) is None:
            super().dropEvent(event)
            return

        event.acceptProposedAction()
        QTimer.singleShot(0, self, lambda: self._connect_and_load(dropped_file))

    @override
    def on_teardown_started(self) -> None:
        with self._client_lock:
            active_load, self._active_load_future = self._active_load_future, None
            client, self._client = self._client, None
            self._client_config = None

        if active_load is not None:
            active_load.cancel()
        if client is not None:
            client.close(background=True)
        super().on_teardown_started()

    @override
    def _release_content(self) -> Sequence[Future[Any]]:
        self._output_metadata = {}
        return super()._release_content()

    @override
    def init_load(self, frame: int | None = None, time: float | None = None, tab_index: int | None = None) -> None:
        super().init_load(frame, time, tab_index)
        self._snapshot_load_timeout()

    @override
    def on_before_reload(self) -> None:
        super().on_before_reload()
        self._snapshot_load_timeout()

    @override
    def loader(self) -> None:
        if not self.content.exists():
            msg = f"File not found: {self.content}"
            self.api.notify(msg, NotificationSeverity.ERROR, title="Remote")
            raise FileNotFoundError(msg)

        try:
            with self._client_lock:
                if self.lifecycle.closing:
                    raise Cancelled("Workspace is closing")
                config = self._config
                timeout = self._load_timeout

            if config is None:
                raise ConnectionNotConfiguredError("Remote connection not configured")

            code = self.content.read_text(encoding="utf-8")
            client = self._get_client(config)
            load_fut = client.load_code(code, filename=str(self.content))
            with self._client_lock:
                if not (closing := self.lifecycle.closing):
                    self._active_load_future = load_fut
            if closing:
                load_fut.cancel()
                raise Cancelled("Workspace is closing")

            try:
                output_items = load_fut.result(timeout=timeout)
            except TimeoutError:
                load_fut.cancel()
                raise
            finally:
                with self._client_lock:
                    if self._active_load_future is load_fut:
                        self._active_load_future = None

            logger.info("Remote script execution completed successfully (%d outputs)", len(output_items))

            for idx, clip in client.get_outputs(
                config.prefetch,
                config.backlog,
                frame_timeout=config.frame_timeout,
            ).items():
                clip.set_output(idx)

            self._output_metadata = {item.index: VideoMetadata(item.name) for item in output_items if item.name}
        except (Cancelled, CancelledError):
            raise Cancelled("Workspace is closing") from None
        except Exception as err:
            if self.lifecycle.closing:
                raise Cancelled("Workspace is closing") from None
            err.__traceback__ = None
            if isinstance(err, (RemoteExecutionError, UnsupportedFormatError)):
                raise ScriptLoadError(
                    _strip_local_paths(err, str(self.content)) if isinstance(err, RemoteError) else err,
                    str(self.content),
                    "Script error",
                    header_suffix=" on the remote server",
                    phase="running",
                ) from None
            if isinstance(err, (ConnectionNotConfiguredError, UnicodeDecodeError, VSRemoteError, TimeoutError)):
                logger.debug("Full traceback:", exc_info=True)
                raise ScriptLoadError(
                    _strip_local_paths(err, str(self.content)) if isinstance(err, RemoteError) else err,
                    str(self.content),
                    _failure_status(err),
                    phase="loading",
                ) from None
            self.api.notify(f"Remote error: {err}", NotificationSeverity.ERROR, title="Remote", exc_info=True)
            raise err from None

    def prompt_connection_dialog(self) -> ConnectionConfig | None:
        assert_main_thread("RemoteWorkspace.prompt_connection_dialog")
        if self.dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        if not Shiboken.isValid(self) or self.lifecycle.closing:
            return None

        res = self.dialog.config
        # Persist non-sensitive configuration to global plugin settings
        self.settings.global_.address = res.address
        self.settings.global_.compression = res.compression
        self.settings.global_.prefetch = res.prefetch
        self.settings.global_.backlog = res.backlog
        self.settings.global_.frame_timeout = res.frame_timeout
        self.settings.global_.hwm = res.hwm
        self.settings.global_.tcp_keepalive = res.tcp_keepalive
        self.settings.global_.forward_logs = res.forward_logs
        self.settings.global_.subscribe_streams = res.subscribe_streams
        self.settings.global_.use_curve = res.use_curve
        self.settings.global_.curve_server_key = res.curve_server_key
        self.settings.global_.curve_public_key = res.curve_public_key
        # Persist sensitive secrets
        self.auth_token = res.auth_token
        self.curve_secret_key = res.curve_secret_key

        return res

    def _get_client(self, config: ConnectionConfig) -> VSViewRemoteClient:
        old_client: VSViewRemoteClient | None = None
        was_stopped = False

        with self._client_lock:
            if self.lifecycle.closing:
                raise Cancelled("Workspace is closing")

            if self._client and not self._client.is_running:
                old_client, self._client = self._client, None
                self._client_config = None
                was_stopped = True
            elif self._client and self._client_config != config:
                old_client, self._client = self._client, None
                self._client_config = None
            elif self._client:
                return self._client

        if was_stopped:
            self.api.notify(
                "Remote client transport is not running; reconnecting.",
                NotificationSeverity.WARNING,
                title="Remote",
                key="vsview_remote.transport",
            )
        if old_client is not None:
            old_client.close(background=True)

        logger.info("Connecting to vsremote server at %s...", config.address)
        curve_server_key, curve_public_key, curve_secret_key = config.active_curve_keys
        new_client = VSViewRemoteClient(
            config.address,
            compression=config.compression,
            auth_token=config.auth_token,
            curve_server_key=curve_server_key,
            curve_public_key=curve_public_key,
            curve_secret_key=curve_secret_key,
            forward_logs=config.forward_logs,
            subscribe_streams=config.subscribe_streams,
            replay_history=False,
            hwm=config.effective_hwm,
            tcp_keepalive=config.tcp_keepalive,
        )
        try:
            started = new_client.start()
        except BaseException:
            new_client.close(background=True)
            raise

        with self._client_lock:
            if not self.lifecycle.closing and self._client is None and self._config == config:
                self._client = new_client
                self._client_config = config
                return started
            closing = self.lifecycle.closing
            existing = self._client if self._client is not None and self._client_config == config else None

        new_client.close(background=True)
        if closing:
            raise Cancelled("Workspace is closing")
        if existing is not None:
            return existing
        raise RuntimeError("Remote connection configuration changed while connecting")

    def _snapshot_load_timeout(self) -> None:
        with self._client_lock:
            self._load_timeout = self.settings.global_.load_timeout

    def _prompt_and_set_config(self) -> bool:
        if (config := self.prompt_connection_dialog()) is None:
            return False
        with self._client_lock:
            self._config = config
        return True

    @Slot(str)
    def _show_secrets_error(self, message: str) -> None:
        if not Shiboken.isValid(self):
            return
        self.api.statusMessage.emit(message)
        if Shiboken.isValid(self.dialog):
            self.dialog.set_status(message, "#e74c3c")

    def _connect_and_load(self, path: Path) -> None:
        if not Shiboken.isValid(self) or self.lifecycle.closing:
            return
        if not self._prompt_and_set_config():
            return
        self.load_content(path)

    @Slot()
    @override
    def _on_open_file_button_clicked(self) -> None:
        if not self._prompt_and_set_config():
            return
        super()._on_open_file_button_clicked()

    @Slot()
    def _on_configure_connection(self) -> None:
        if self.lifecycle.phase in (Phase.LOADING, Phase.REPLACING, Phase.CLOSING, Phase.CLOSED):
            self._warn_refused("configure connection")
            return

        if not self._prompt_and_set_config():
            return
        if not getattr(self, "content", None):
            return

        if self.lifecycle.phase is Phase.FAILED or self.stack.currentWidget() is self.error_page:
            self.load_content(self.content)
        else:
            self.reload_content()


@dataclass
class RemoteStackFrame:
    filename: str
    lineno: int | None
    func_name: str | None = None
    code: str | None = None


@dataclass
class RemoteErrorView:
    exc_type: str
    exc_msg: str
    filename: str | None
    lineno: int | None
    code_line: str | None = None
    formatted_traceback: str | None = None
    frames: Sequence[StackFrame] | None = None


def _strip_local_paths(err: RemoteError, script_path: str) -> RemoteErrorView:
    def rename(filename: str) -> str:
        return filename if filename == script_path else f"<remote:{filename}>"

    return RemoteErrorView(
        exc_type=err.exc_type,
        exc_msg=err.exc_msg,
        filename=rename(err.filename) if err.filename is not None else None,
        lineno=err.lineno,
        code_line=err.code_line,
        formatted_traceback=err.formatted_traceback,
        frames=[RemoteStackFrame(rename(f.filename), f.lineno, f.func_name, f.code) for f in err.frames],
    )


def _failure_status(err: BaseException) -> str:
    match err:
        case ConnectionNotConfiguredError():
            return "Remote connection not configured"
        case UnicodeDecodeError():
            return "Script is not valid UTF-8"
        case RemoteAuthenticationError():
            return "Authentication failed"
        case RemotePermissionError():
            return "Permission denied by the server"
        case TimeoutError():
            return "Remote server timed out"
        case TransportError():
            return "Connection error"
        case _:
            return "Remote error"
