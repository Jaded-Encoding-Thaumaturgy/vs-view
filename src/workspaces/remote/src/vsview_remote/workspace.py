from __future__ import annotations

import threading
from collections.abc import Sequence
from concurrent.futures import Future
from dataclasses import dataclass
from logging import getLogger
from pathlib import Path
from typing import Any, ClassVar, override

from PySide6.QtCore import QTimer, Slot
from PySide6.QtGui import QDropEvent
from PySide6.QtWidgets import QDialog, QWidget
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

from vsview.api import ActionDefinition, IconName, NotificationSeverity, TaskLane, run_in_loop, to_thread_in_lane
from vsview.api.workspace import PluginWorkspace
from vsview.app.error import StackFrame, show_error
from vsview.app.outputs import VideoMetadata
from vsview.app.workspace import PythonScriptWorkspace

from ._metadata import AUTH_CONTEXT, AUTH_KEY, CURVE_CONTEXT, CURVE_KEY, WORKSPACE_ID
from ._secrets import SessionSecrets
from .dialog import ConnectionConfig, RemoteConnectionDialog
from .exceptions import ConnectionNotConfiguredError
from .settings import GlobalSettings

logger = getLogger(__name__)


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
        self._client: RemoteClient | None = None
        self._client_config: ConnectionConfig | None = None
        self._client_lock = threading.Lock()
        self._config: ConnectionConfig | None = None
        self._session_secrets = SessionSecrets(self.secrets, self._on_secrets_error)
        self.dialog = RemoteConnectionDialog(self, self.settings, self._session_secrets)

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
    def client(self) -> RemoteClient:
        old_client: RemoteClient | None = None
        was_stopped = False

        with self._client_lock:
            if (config := self._config) is None:
                raise RuntimeError("This shouldn't happen")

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
            self._close_client_async(old_client)

        logger.info("Connecting to vsremote server at %s...", config.address)
        curve_server_key, curve_public_key, curve_secret_key = config.active_curve_keys
        new_client = RemoteClient(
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
        started = new_client.start()

        with self._client_lock:
            if self._client is None and self._config == config:
                self._client = new_client
                self._client_config = config
                return started
            existing = self._client if self._client is not None and self._client_config == config else None

        self._close_client_async(new_client)
        if existing is not None:
            return existing
        raise RuntimeError("Remote connection configuration changed while connecting")

    @override
    def dropEvent(self, event: QDropEvent) -> None:
        if self._config is not None or (dropped_file := self._get_supported_drop_file(event)) is None:
            super().dropEvent(event)
            return

        event.acceptProposedAction()
        QTimer.singleShot(0, self, lambda: self._connect_and_load(dropped_file))

    @override
    def on_teardown_started(self) -> None:
        self._discard_client()
        super().on_teardown_started()

    @override
    def _release_content(self) -> Sequence[Future[Any]]:
        self._output_metadata.clear()
        return super()._release_content()

    @override
    def loader(self) -> None:
        if not self.content.exists():
            msg = f"File not found: {self.content}"
            self.api.notify(msg, NotificationSeverity.ERROR, title="Remote")
            raise FileNotFoundError(msg)

        try:
            if (config := self._config) is None:
                raise ConnectionNotConfiguredError("Remote connection not configured")

            code = self.content.read_text(encoding="utf-8")
            client = self.client
            output_items = client.load_code(code, filename=str(self.content)).result(
                timeout=self.settings.global_.load_timeout
            )
            logger.info("Remote script execution completed successfully (%d outputs)", len(output_items))

            for idx, clip in client.get_outputs(
                config.prefetch,
                config.backlog,
                frame_timeout=config.frame_timeout,
            ).items():
                clip.set_output(idx)

            self._output_metadata.clear()
            self._output_metadata.update({item.index: VideoMetadata(item.name) for item in output_items if item.name})
        except (RemoteExecutionError, UnsupportedFormatError) as err:
            self.statusLoadingErrored.emit("Script error")
            show_error(
                _strip_local_paths(err, str(self.content)) if isinstance(err, RemoteError) else err,
                self,
                user_script_path=str(self.content),
                header_suffix=" on the remote server",
            )
            err.__traceback__ = None
            raise RuntimeError(err) from None
        except (ConnectionNotConfiguredError, UnicodeDecodeError, VSRemoteError, TimeoutError) as err:
            logger.debug("Full traceback:", exc_info=True)
            self.statusLoadingErrored.emit(_failure_status(err))

            err.__traceback__ = None
            show_error(
                _strip_local_paths(err, str(self.content)) if isinstance(err, RemoteError) else err,
                self,
                user_script_path=str(self.content),
                phase="loading",
            )
            raise err from None
        except Exception as err:
            self.api.notify(f"Remote error: {err}", NotificationSeverity.ERROR, title="Remote", exc_info=True)
            err.__traceback__ = None
            raise err from None

    def prompt_connection_dialog(self) -> ConnectionConfig | None:
        if self.dialog.exec() != QDialog.DialogCode.Accepted:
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

    @run_in_loop
    def _on_secrets_error(self, message: str) -> None:
        self.api.statusMessage.emit(message)
        self.dialog.set_status(message, "#e74c3c")

    def _connect_and_load(self, path: Path) -> None:
        if (config := self.prompt_connection_dialog()) is None:
            return

        self._config = config
        self.load_content(path)

    def _discard_client(self) -> None:
        with self._client_lock:
            client, self._client = self._client, None
            self._client_config = None

        if client is not None:
            self._close_client_async(client)

    def _close_client_async(self, client: RemoteClient) -> None:
        # Closes the client off the GUI thread on the CLEANUP lane so teardown does not block UI or DEFAULT workers.
        to_thread_in_lane(TaskLane.CLEANUP, self, "CloseRemoteClient", client.close)

    @Slot()
    @override
    def _on_open_file_button_clicked(self) -> None:
        if (config := self.prompt_connection_dialog()) is None:
            return

        self._config = config
        super()._on_open_file_button_clicked()

    @Slot()
    def _on_configure_connection(self) -> None:
        if (config := self.prompt_connection_dialog()) is None:
            return

        self._config = config
        if not getattr(self, "content", None):
            return

        if self.stack.currentWidget() is self.error_page:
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
