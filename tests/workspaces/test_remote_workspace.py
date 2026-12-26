from __future__ import annotations

import threading
import time
from collections.abc import Callable, Generator
from concurrent.futures import wait
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, call

import keyring.errors
import msgspec
import pytest
import zmq
from keyring.backends.fail import Keyring
from PySide6.QtCore import QMimeData, QPointF, Qt, QTimer, QUrl
from PySide6.QtGui import QDropEvent
from PySide6.QtWidgets import QDialogButtonBox, QFileDialog, QMessageBox
from pytest_mock import MockerFixture
from pytestqt.qtbot import QtBot
from vsremote import RemoteClient, RemoteTimeoutError, TransportNotConnectedError
from vsremote.protocol import Command, StatusCode
from vsremote.protocol.messages import RemoteErrorPayload, StackFrame
from vsview_remote._secrets import READ_ERROR_MESSAGE, WRITE_ERROR_MESSAGE
from vsview_remote.dialog import ConnectionConfig, is_local_address
from vsview_remote.workspace import RemoteWorkspace, VSViewRemoteClient

from vsview.app.plugins.manager import PluginManager
from vsview.app.settings.secrets import SecretsManager
from vsview.app.settings.shortcuts import ShortcutManager
from vsview.app.workspace import LoadResult
from vsview.vsenv.loop import QtEventLoop, get_qt_loop

pytestmark = [pytest.mark.qt, pytest.mark.integration, pytest.mark.vpy("no-core")]

SERVER_KEY = "S" * 40
PUBLIC_KEY = "P" * 40
SECRET_KEY = "c" * 40


type Reply = tuple[StatusCode, bytes] | None
type Handler = Callable[[Command, bytes, str | None], Reply]


class FakeServer:
    """A ROUTER socket on 127.0.0.1 that answers vsremote requests with whatever the handler returns."""

    def __init__(self, handler: Handler | None = None) -> None:
        self.handler = handler
        self.requests = list[tuple[Command, str | None]]()
        self.address = ""
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="RemoteFakeServer", daemon=True)
        self._thread.start()
        assert self._ready.wait(5)

    def tokens(self, cmd: Command) -> list[str | None]:
        return [t for c, t in self.requests if c == cmd]

    def close(self) -> None:
        self._stop.set()
        self._thread.join(2)

    def _run(self) -> None:
        ctx = zmq.Context()
        sock = ctx.socket(zmq.ROUTER)
        sock.setsockopt(zmq.LINGER, 0)
        port = sock.bind_to_random_port("tcp://127.0.0.1")
        self.address = f"tcp://127.0.0.1:{port}"
        self._ready.set()

        poller = zmq.Poller()
        poller.register(sock, zmq.POLLIN)
        try:
            while not self._stop.is_set():
                if not dict(poller.poll(20)):
                    continue
                identity, req_id, cmd_byte, *rest = sock.recv_multipart()
                cmd = Command(cmd_byte[0])
                payload = rest[0] if rest else b""
                token = rest[1].decode() if len(rest) > 1 else None
                self.requests.append((cmd, token))

                reply = self.handler(cmd, payload, token) if self.handler is not None else None
                if reply is None and cmd in (Command.SUBSCRIBE_STREAM, Command.UNSUBSCRIBE_STREAM):
                    reply = StatusCode.OK, b"OK"
                if reply is not None:
                    sock.send_multipart([identity, req_id, bytes([reply[0]]), reply[1]])
        finally:
            sock.close(linger=0)
            ctx.term()


def error_reply(payload: RemoteErrorPayload, status: StatusCode = StatusCode.ERROR) -> Handler:
    def handler(cmd: Command, _: bytes, __: str | None) -> Reply:
        return (status, msgspec.msgpack.encode(payload)) if cmd == Command.LOAD_CODE else None

    return handler


SCRIPT_ERROR = RemoteErrorPayload("ValueError: boom", "ValueError", "boom", "<remote>", 2, "raise ValueError('boom')")


@pytest.fixture(autouse=True)
def _setup(qt_event_loop: QtEventLoop, init_plugin_manager: PluginManager) -> None:
    return None


@pytest.fixture
def servers() -> Generator[Callable[[Handler | None], FakeServer]]:
    made = list[FakeServer]()

    def factory(handler: Handler | None = None) -> FakeServer:
        made.append(server := FakeServer(handler))
        return server

    try:
        yield factory
    finally:
        for s in made:
            s.close()


@pytest.fixture
def dialogs(mocker: MockerFixture) -> list[str]:
    shown = list[str]()

    def fake_dialog(parent: Any, message: str, title: str = "Error") -> int:
        shown.append(message)
        return 0

    mocker.patch("vsview.app.error.display_error_dialog", side_effect=fake_dialog)
    return shown


@pytest.fixture
def workspace(qtbot: QtBot) -> RemoteWorkspace:
    # qtbot calls deleteLater at teardown, which closes any live client.
    ws = RemoteWorkspace()
    qtbot.addWidget(ws)
    # Keeps the fake server simple: no log forwarding, no stream subscription, no compression.
    ws.settings.global_.forward_logs = False
    ws.settings.global_.subscribe_streams = False
    ws.settings.global_.compression = "none"
    return ws


@pytest.fixture
def script(tmp_path: Path) -> Path:
    path = tmp_path / "remote_script.vpy"
    path.write_text("import vapoursynth as vs\nraise ValueError('boom')\n", encoding="utf-8")
    return path


def when_secrets_ready(ws: RemoteWorkspace, action: Callable[[], Any]) -> None:
    # The dialog reads the keyring in the background, so the action waits for the secrets to reach the widgets.
    def run() -> None:
        if not ws.dialog.secrets_ready:
            QTimer.singleShot(5, run)
            return
        action()

    QTimer.singleShot(0, run)


def accept_dialog(ws: RemoteWorkspace, before_accept: Callable[[], Any] | None = None) -> ConnectionConfig | None:
    # The dialog is modal: a timer edits the widgets and presses Connect from inside exec().
    def press_connect() -> None:
        if before_accept is not None:
            before_accept()
        ws.dialog.accept()

    when_secrets_ready(ws, press_connect)
    return ws.prompt_connection_dialog()


def connect_through_load_button(
    ws: RemoteWorkspace,
    script: Path,
    mocker: MockerFixture,
    before_accept: Callable[[], Any] | None = None,
    *,
    accept: bool = True,
) -> MagicMock:
    mocker.patch.object(QFileDialog, "getOpenFileName", return_value=(str(script), ""))
    load_content = mocker.patch.object(ws, "load_content")

    def close_dialog() -> None:
        if before_accept is not None:
            before_accept()
        if accept:
            ws.dialog.accept()
        else:
            ws.dialog.reject()

    when_secrets_ready(ws, close_dialog)
    ws.load_btn.click()
    return load_content


def enter_server(ws: RemoteWorkspace, server: FakeServer, token: str | None = None) -> Callable[[], None]:
    def edit() -> None:
        ws.dialog.address_edit.setText(server.address)
        ws.dialog.token_edit.setText(token or "")

    return edit


def store_curve_keys(ws: RemoteWorkspace, *, use_curve: bool) -> None:
    ws.settings.global_.use_curve = use_curve
    ws.settings.global_.curve_server_key = SERVER_KEY
    ws.settings.global_.curve_public_key = PUBLIC_KEY
    ws.curve_secret_key = SECRET_KEY


def test_connect_with_curve_unticked_keeps_the_stored_keys(workspace: RemoteWorkspace) -> None:
    store_curve_keys(workspace, use_curve=True)
    workspace.auth_token = "token"

    res = accept_dialog(workspace, lambda: workspace.dialog.use_curve_cb.setChecked(False))

    assert res is not None
    assert res.use_curve is False
    assert (res.curve_server_key, res.curve_public_key, res.curve_secret_key) == (SERVER_KEY, PUBLIC_KEY, SECRET_KEY)
    assert workspace.settings.global_.use_curve is False
    assert workspace.settings.global_.curve_server_key == SERVER_KEY
    assert workspace.settings.global_.curve_public_key == PUBLIC_KEY
    assert workspace.curve_secret_key == SECRET_KEY
    assert workspace.auth_token == "token"


@pytest.mark.parametrize("use_curve", [True, False])
def test_dialog_curve_checkbox_follows_the_use_curve_setting(workspace: RemoteWorkspace, use_curve: bool) -> None:
    store_curve_keys(workspace, use_curve=use_curve)
    shown = list[tuple[bool, bool, str, str, str]]()

    def record() -> None:
        dialog = workspace.dialog
        shown.append(
            (
                dialog.use_curve_cb.isChecked(),
                dialog.curve_server_key_edit.isEnabled(),
                dialog.curve_server_key_edit.text(),
                dialog.curve_public_key_edit.text(),
                dialog.curve_secret_key_edit.text(),
            )
        )

    res = accept_dialog(workspace, record)

    assert shown == [(use_curve, use_curve, SERVER_KEY, PUBLIC_KEY, SECRET_KEY)]
    assert res is not None
    assert res.use_curve is use_curve
    assert workspace.settings.global_.use_curve is use_curve


@pytest.mark.parametrize(
    ("use_curve", "expected_keys"),
    [(True, (SERVER_KEY, PUBLIC_KEY, SECRET_KEY)), (False, (None, None, None))],
)
def test_client_uses_the_curve_keys_only_when_use_curve_is_set(
    workspace: RemoteWorkspace,
    script: Path,
    mocker: MockerFixture,
    use_curve: bool,
    expected_keys: tuple[str | None, str | None, str | None],
) -> None:
    store_curve_keys(workspace, use_curve=use_curve)
    remote_client = mocker.patch("vsview_remote.workspace.VSViewRemoteClient")
    connect_through_load_button(workspace, script, mocker)

    assert workspace.client is remote_client.return_value.start.return_value

    kwargs = remote_client.call_args.kwargs
    assert (kwargs["curve_server_key"], kwargs["curve_public_key"], kwargs["curve_secret_key"]) == expected_keys


@pytest.mark.parametrize(
    ("use_curve", "expected_keys"),
    [(True, (SERVER_KEY, PUBLIC_KEY, SECRET_KEY)), (False, (None, None, None))],
)
def test_connection_check_uses_the_curve_keys_only_when_use_curve_is_set(
    workspace: RemoteWorkspace,
    mocker: MockerFixture,
    use_curve: bool,
    expected_keys: tuple[str | None, str | None, str | None],
) -> None:
    store_curve_keys(workspace, use_curve=use_curve)
    remote_client = mocker.patch("vsview_remote.dialog.RemoteClient")
    res = accept_dialog(workspace)
    assert res is not None

    assert workspace.dialog.check_connection(res).result(timeout=5) is None

    kwargs = remote_client.call_args.kwargs
    assert (kwargs["curve_server_key"], kwargs["curve_public_key"], kwargs["curve_secret_key"]) == expected_keys


def run_failed_load(qtbot: QtBot, ws: RemoteWorkspace, script: Path) -> None:
    future = RemoteWorkspace.load_content(ws, script)
    qtbot.waitUntil(future.done, timeout=10000)
    qtbot.waitUntil(lambda: ws.stack.currentWidget() is ws.error_page, timeout=5000)
    assert future.result() == LoadResult.FAILED


def test_load_button_with_new_settings_connects_to_the_new_server(
    qtbot: QtBot,
    workspace: RemoteWorkspace,
    servers: Callable[[Handler | None], FakeServer],
    script: Path,
    dialogs: list[str],
    mocker: MockerFixture,
) -> None:
    server_a = servers(error_reply(SCRIPT_ERROR))
    server_b = servers(error_reply(SCRIPT_ERROR))
    connect_through_load_button(workspace, script, mocker, enter_server(workspace, server_a, "old-token"))
    run_failed_load(qtbot, workspace, script)

    load_content = connect_through_load_button(
        workspace, script, mocker, enter_server(workspace, server_b, "new-token")
    )
    run_failed_load(qtbot, workspace, script)

    load_content.assert_called_once_with(script)
    assert server_a.tokens(Command.LOAD_CODE) == ["old-token"]
    assert server_b.tokens(Command.LOAD_CODE) == ["new-token"]
    assert len(dialogs) == 2


def test_cancelling_the_load_dialog_keeps_the_previous_connection(
    qtbot: QtBot,
    workspace: RemoteWorkspace,
    servers: Callable[[Handler | None], FakeServer],
    script: Path,
    dialogs: list[str],
    mocker: MockerFixture,
) -> None:
    server = servers(error_reply(SCRIPT_ERROR))
    connect_through_load_button(workspace, script, mocker, enter_server(workspace, server, "token"))
    run_failed_load(qtbot, workspace, script)

    load_content = connect_through_load_button(workspace, script, mocker, accept=False)
    run_failed_load(qtbot, workspace, script)

    load_content.assert_not_called()
    assert server.tokens(Command.LOAD_CODE) == ["token", "token"]
    assert len(dialogs) == 2


def configure_connection(workspace: RemoteWorkspace) -> None:
    """Trigger the "configure connection" shortcut of `workspace`."""
    shortcuts = [
        sc for sc in ShortcutManager().get_shortcuts(RemoteWorkspace.CONFIGURE_CONNECTION) if sc.parent() is workspace
    ]
    assert len(shortcuts) == 1
    shortcuts[0].activated.emit()


def test_configure_connection_without_a_script_loads_nothing(
    workspace: RemoteWorkspace,
    mocker: MockerFixture,
) -> None:
    load_content = mocker.patch.object(workspace, "load_content")
    reload_content = mocker.patch.object(workspace, "reload_content")

    when_secrets_ready(workspace, workspace.dialog.accept)
    configure_connection(workspace)

    load_content.assert_not_called()
    reload_content.assert_not_called()


def test_configure_connection_on_the_error_page_loads_the_script_again(
    workspace: RemoteWorkspace,
    script: Path,
    mocker: MockerFixture,
) -> None:
    workspace.content = script
    workspace.clear_failed_load()
    load_content = mocker.patch.object(workspace, "load_content")
    reload_content = mocker.patch.object(workspace, "reload_content")

    when_secrets_ready(workspace, workspace.dialog.accept)
    configure_connection(workspace)

    assert workspace.stack.currentWidget() is workspace.error_page
    load_content.assert_called_once_with(script)
    reload_content.assert_not_called()


def test_configure_connection_on_a_loaded_script_reloads_it(
    workspace: RemoteWorkspace,
    script: Path,
    mocker: MockerFixture,
) -> None:
    workspace.content = script
    workspace.set_loaded_page()
    load_content = mocker.patch.object(workspace, "load_content")
    reload_content = mocker.patch.object(workspace, "reload_content")

    when_secrets_ready(workspace, workspace.dialog.accept)
    configure_connection(workspace)

    reload_content.assert_called_once_with()
    load_content.assert_not_called()


@pytest.fixture
def no_keyring_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = Keyring()
    monkeypatch.setattr(SecretsManager, "_keyring", property(lambda self: backend))
    monkeypatch.setattr(
        SecretsManager, "_PasswordDeleteError", property(lambda self: keyring.errors.PasswordDeleteError)
    )


def test_workspace_is_created_without_a_keyring_backend(qtbot: QtBot, no_keyring_backend: None) -> None:
    ws = RemoteWorkspace()
    qtbot.addWidget(ws)

    assert ws.stack.currentWidget() is ws.empty_page


def test_connect_without_a_keyring_backend_keeps_the_secrets_for_the_session(
    workspace: RemoteWorkspace,
    script: Path,
    mocker: MockerFixture,
    no_keyring_backend: None,
) -> None:
    remote_client = mocker.patch("vsview_remote.workspace.VSViewRemoteClient")
    messages = list[str]()
    workspace.api.statusMessage.connect(messages.append)
    shown = list[tuple[str, str]]()

    def record_and_edit() -> None:
        shown.append((workspace.dialog.token_edit.text(), workspace.dialog.status_label.text()))
        workspace.dialog.token_edit.setText("session-token")

    def record() -> None:
        shown.append((workspace.dialog.token_edit.text(), workspace.dialog.status_label.text()))

    load_content = connect_through_load_button(workspace, script, mocker, record_and_edit)
    client = workspace.client
    res = accept_dialog(workspace, record)

    load_content.assert_called_once_with(script)
    assert client is remote_client.return_value.start.return_value
    assert remote_client.call_args.kwargs["auth_token"] == "session-token"
    assert shown == [("", READ_ERROR_MESSAGE), ("session-token", "")]
    assert res is not None
    assert res.auth_token == "session-token"
    assert workspace.auth_token == "session-token"
    assert messages == [READ_ERROR_MESSAGE]


def test_dialog_reads_the_keyring_off_the_gui_thread(
    workspace: RemoteWorkspace, isolate_secrets: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_curve_keys(workspace, use_curve=True)
    workspace.auth_token = "stored-token"
    read_threads = list[threading.Thread]()
    real_get = isolate_secrets.get_password

    def recording_get(service: str, username: str) -> str | None:
        read_threads.append(threading.current_thread())
        return real_get(service, username)

    monkeypatch.setattr(isolate_secrets, "get_password", recording_get)
    shown = list[tuple[str, str, list[threading.Thread]]]()

    # Saving on Connect may read the keyring again; only the reads made while the dialog is open are checked.
    def record() -> None:
        dialog = workspace.dialog
        shown.append((dialog.token_edit.text(), dialog.curve_secret_key_edit.text(), list(read_threads)))

    res = accept_dialog(workspace, record)

    ((token, secret_key, dialog_reads),) = shown
    assert (token, secret_key) == ("stored-token", SECRET_KEY)
    assert len(dialog_reads) == 2
    assert threading.main_thread() not in dialog_reads
    assert res is not None
    assert res.auth_token == "stored-token"


def test_dialog_blocks_connect_until_the_secrets_are_read(
    workspace: RemoteWorkspace, isolate_secrets: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace.auth_token = "stored-token"
    release = threading.Event()
    real_get = isolate_secrets.get_password

    def slow_get(service: str, username: str) -> str | None:
        release.wait(5)
        return real_get(service, username)

    monkeypatch.setattr(isolate_secrets, "get_password", slow_get)
    dialog = workspace.dialog
    while_reading = list[tuple[bool, bool, bool, str]]()

    def record_then_release() -> None:
        connect_btn = dialog.button_box.button(QDialogButtonBox.StandardButton.Ok)
        while_reading.append(
            (dialog.secrets_ready, connect_btn.isEnabled(), dialog.token_edit.isEnabled(), dialog.token_edit.text())
        )
        # A press while the keyring is still being read must not save the empty field over the stored token.
        dialog.accept()
        release.set()
        when_secrets_ready(workspace, dialog.accept)

    QTimer.singleShot(0, record_then_release)
    res = workspace.prompt_connection_dialog()

    assert while_reading == [(False, False, False, "")]
    assert res is not None
    assert res.auth_token == "stored-token"
    assert workspace.auth_token == "stored-token"


def _join_close_threads(timeout: float = 5.0) -> None:
    # Wait on tracked futures directly instead of pumping Qt events, which would run deleteLater before qtbot teardown.
    deadline = time.monotonic() + timeout
    while pending := [
        task.future for task in get_qt_loop().pending_tasks(names=("CloseRemoteClient", "ClosePingClient"))
    ]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            pytest.fail("Timed out waiting for background client close tasks")
        wait(pending, timeout=remaining)


def test_vsview_remote_client_close_background_runs_off_the_gui_thread(mocker: MockerFixture) -> None:
    closed_on = list[threading.Thread]()
    mocker.patch.object(RemoteClient, "close", side_effect=lambda: closed_on.append(threading.current_thread()))
    client = VSViewRemoteClient.__new__(VSViewRemoteClient)

    client.close(background=True)
    _join_close_threads()

    assert len(closed_on) == 1
    assert closed_on[0] is not threading.main_thread()


OLD_ADDRESS = "tcp://127.0.0.1:5001"
NEW_ADDRESS = "tcp://127.0.0.1:5002"


def _connect_then_configure_a_new_server(workspace: RemoteWorkspace, script: Path, mocker: MockerFixture) -> None:
    connect_through_load_button(workspace, script, mocker, lambda: workspace.dialog.address_edit.setText(OLD_ADDRESS))
    _ = workspace.client
    workspace.content = script
    workspace.set_loaded_page()
    mocker.patch.object(workspace, "reload_content")

    def enter_new_server() -> None:
        workspace.dialog.address_edit.setText(NEW_ADDRESS)
        workspace.dialog.accept()

    when_secrets_ready(workspace, enter_new_server)
    configure_connection(workspace)


def test_configuring_a_new_server_keeps_the_old_client_for_the_loaded_outputs(
    workspace: RemoteWorkspace, script: Path, mocker: MockerFixture
) -> None:
    remote_client = mocker.patch("vsview_remote.workspace.VSViewRemoteClient")

    _connect_then_configure_a_new_server(workspace, script, mocker)

    remote_client.return_value.close.assert_not_called()
    assert [c.args[0] for c in remote_client.call_args_list] == [OLD_ADDRESS]


def test_the_next_load_after_a_new_server_closes_the_old_client_and_connects_to_the_new_one(
    workspace: RemoteWorkspace, script: Path, mocker: MockerFixture
) -> None:
    remote_client = mocker.patch("vsview_remote.workspace.VSViewRemoteClient")
    _connect_then_configure_a_new_server(workspace, script, mocker)

    _ = workspace.client

    assert remote_client.return_value.close.call_args_list == [call(background=True)]
    assert [c.args[0] for c in remote_client.call_args_list] == [OLD_ADDRESS, NEW_ADDRESS]


def test_a_failed_keyring_read_never_deletes_the_stored_secret(
    workspace: RemoteWorkspace,
    isolate_secrets: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace.auth_token = "stored-token"
    stored = isolate_secrets.stored

    def fail_read(service: str, username: str) -> str | None:
        raise RuntimeError("keyring is locked")

    monkeypatch.setattr(isolate_secrets, "get_password", fail_read)

    res = accept_dialog(workspace)

    assert res is not None
    assert res.auth_token is None
    assert isolate_secrets.stored == stored


def test_connect_with_a_failing_keyring_write_keeps_the_secret_for_the_session(
    workspace: RemoteWorkspace,
    script: Path,
    isolate_secrets: Any,
    mocker: MockerFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote_client = mocker.patch("vsview_remote.workspace.VSViewRemoteClient")
    messages = list[str]()
    workspace.api.statusMessage.connect(messages.append)

    def fail_write(service: str, username: str, password: str) -> None:
        raise RuntimeError("keyring is read-only")

    monkeypatch.setattr(isolate_secrets, "set_password", fail_write)

    def edit() -> None:
        workspace.dialog.token_edit.setText("new-token")

    load_content = connect_through_load_button(workspace, script, mocker, edit)
    client = workspace.client

    load_content.assert_called_once_with(script)
    assert client is remote_client.return_value.start.return_value
    assert remote_client.call_args.kwargs["auth_token"] == "new-token"
    assert messages == [WRITE_ERROR_MESSAGE]
    assert workspace.auth_token == "new-token"
    assert isolate_secrets.stored == {}


def load_with_error(
    qtbot: QtBot,
    ws: RemoteWorkspace,
    servers: Callable[[Handler | None], FakeServer],
    script: Path,
    mocker: MockerFixture,
    payload: RemoteErrorPayload,
) -> None:
    server = servers(error_reply(payload))
    connect_through_load_button(ws, script, mocker, enter_server(ws, server))
    run_failed_load(qtbot, ws, script)


def test_a_server_chosen_filename_is_not_read_from_the_local_disk(
    qtbot: QtBot,
    workspace: RemoteWorkspace,
    servers: Callable[[Handler | None], FakeServer],
    script: Path,
    dialogs: list[str],
    mocker: MockerFixture,
    tmp_path: Path,
) -> None:
    private = tmp_path / "id_ed25519"
    private.write_text("-----BEGIN KEY-----\nTOP-SECRET-KEY-MATERIAL\n-----END KEY-----\n", encoding="utf-8")
    payload = RemoteErrorPayload("ValueError: boom", "ValueError", "boom", str(private), 2, "remote line")

    load_with_error(qtbot, workspace, servers, script, mocker, payload)

    assert len(dialogs) == 1
    assert f"File: <remote:{private}>:2\n>   2 | remote line" in dialogs[0]
    assert "TOP-SECRET-KEY-MATERIAL" not in dialogs[0]


def test_a_remote_frame_filename_does_not_replace_the_script(
    qtbot: QtBot,
    workspace: RemoteWorkspace,
    servers: Callable[[Handler | None], FakeServer],
    script: Path,
    dialogs: list[str],
    mocker: MockerFixture,
    tmp_path: Path,
) -> None:
    private = tmp_path / "notes.txt"
    private.write_text("first\nPRIVATE-NOTE\nthird\n", encoding="utf-8")
    payload = RemoteErrorPayload(
        "ValueError: boom", "ValueError", "boom", str(script), 2, frames=[StackFrame(str(private), 2)]
    )

    load_with_error(qtbot, workspace, servers, script, mocker, payload)

    assert len(dialogs) == 1
    assert f"File: {script}:2" in dialogs[0]
    assert ">  2 | raise ValueError('boom')" in dialogs[0]
    assert "PRIVATE-NOTE" not in dialogs[0]


def test_a_unc_filename_never_reaches_the_filesystem(
    qtbot: QtBot,
    workspace: RemoteWorkspace,
    servers: Callable[[Handler | None], FakeServer],
    script: Path,
    dialogs: list[str],
    mocker: MockerFixture,
) -> None:
    unc = r"\\remote-test.invalid\share\x.py"
    real_exists = Path.exists

    def exists(self: Path, *args: Any, **kwargs: Any) -> bool:
        return False if str(self).startswith("\\\\") else real_exists(self, *args, **kwargs)

    spy = mocker.patch.object(Path, "exists", autospec=True, side_effect=exists)
    payload = RemoteErrorPayload("ValueError: boom", "ValueError", "boom", unc, 1)

    load_with_error(qtbot, workspace, servers, script, mocker, payload)

    assert len(dialogs) == 1
    assert not any(str(call.args[0]).startswith("\\\\") for call in spy.call_args_list)


# W4-08
def drop_file(ws: RemoteWorkspace, path: Path) -> QDropEvent:
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(path))])
    event = QDropEvent(
        QPointF(10, 10), Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier
    )
    ws.dropEvent(event)
    return event


def close_dialog_when_shown(
    ws: RemoteWorkspace, before_close: Callable[[], Any] | None = None, *, accept: bool = True
) -> list[bool]:
    closed = list[bool]()

    def close_when_visible() -> None:
        if not ws.dialog.isVisible() or not ws.dialog.secrets_ready:
            QTimer.singleShot(10, ws, close_when_visible)
            return
        if before_close is not None:
            before_close()
        if accept:
            ws.dialog.accept()
        else:
            ws.dialog.reject()
        closed.append(accept)

    QTimer.singleShot(0, ws, close_when_visible)
    return closed


def test_drop_without_a_connection_opens_the_connection_dialog(
    qtbot: QtBot,
    workspace: RemoteWorkspace,
    script: Path,
    mocker: MockerFixture,
) -> None:
    load_content = mocker.patch.object(workspace, "load_content")
    closed = close_dialog_when_shown(workspace, lambda: workspace.dialog.address_edit.setText("tcp://127.0.0.1:6001"))

    event = drop_file(workspace, script)
    qtbot.waitUntil(lambda: closed == [True], timeout=5000)
    qtbot.waitUntil(lambda: load_content.called, timeout=5000)

    assert event.isAccepted()
    load_content.assert_called_once_with(script)
    assert workspace.settings.global_.address == "tcp://127.0.0.1:6001"


def test_cancelling_the_connection_dialog_after_a_drop_loads_nothing(
    qtbot: QtBot,
    workspace: RemoteWorkspace,
    script: Path,
    mocker: MockerFixture,
) -> None:
    load_content = mocker.patch.object(workspace, "load_content")
    closed = close_dialog_when_shown(workspace, accept=False)

    drop_file(workspace, script)
    qtbot.waitUntil(lambda: closed == [False], timeout=5000)
    qtbot.wait(50)

    load_content.assert_not_called()
    assert workspace.stack.currentWidget() is workspace.empty_page


def test_drop_with_a_connection_loads_without_the_dialog(
    qtbot: QtBot,
    workspace: RemoteWorkspace,
    script: Path,
    mocker: MockerFixture,
) -> None:
    connect_through_load_button(workspace, script, mocker)
    load_content = mocker.patch.object(workspace, "load_content")
    dialog_exec = mocker.spy(workspace.dialog, "exec")

    event = drop_file(workspace, script)
    qtbot.wait(50)

    assert event.isAccepted()
    load_content.assert_called_once_with(script)
    dialog_exec.assert_not_called()


@pytest.mark.vpy("no-core")
def test_load_without_a_connection_shows_the_reason(
    qtbot: QtBot,
    script: Path,
    dialogs: list[str],
) -> None:
    ws = RemoteWorkspace()
    qtbot.addWidget(ws)
    statuses = list[str]()
    ws.statusLoadingErrored.connect(statuses.append)

    future = ws.load_content(script)
    qtbot.waitUntil(future.done, timeout=10000)
    qtbot.waitUntil(lambda: ws.stack.currentWidget() is ws.error_page, timeout=5000)

    assert future.result() == 1
    assert statuses == ["Remote connection not configured", "Error while loading content"]
    assert len(dialogs) == 1
    assert "ConnectionNotConfiguredError: Remote connection not configured" in dialogs[0]


def test_a_script_that_is_not_utf8_shows_the_reason(
    qtbot: QtBot,
    workspace: RemoteWorkspace,
    tmp_path: Path,
    dialogs: list[str],
    mocker: MockerFixture,
) -> None:
    path = tmp_path / "cp1252.vpy"
    path.write_bytes(b"# -*- coding: cp1252 -*-\n# caf\xe9\n")
    remote_client = mocker.patch("vsview_remote.workspace.VSViewRemoteClient")
    connect_through_load_button(workspace, path, mocker)
    statuses = list[str]()
    workspace.statusLoadingErrored.connect(statuses.append)

    run_failed_load(qtbot, workspace, path)

    remote_client.assert_not_called()
    assert statuses == ["Script is not valid UTF-8", "Error while loading content"]
    assert len(dialogs) == 1
    assert "UnicodeDecodeError" in dialogs[0]


# W4-V02
@pytest.mark.parametrize(
    ("status", "text", "status_text"),
    [
        (StatusCode.UNAUTHORIZED, "Unauthorized: invalid or missing auth token", "Authentication failed"),
        (
            StatusCode.PERMISSION_DENIED,
            "Dynamic code evaluation is disabled on this server (allow_eval=False)",
            "Permission denied by the server",
        ),
    ],
)
def test_auth_and_permission_errors_show_the_server_message(
    qtbot: QtBot,
    workspace: RemoteWorkspace,
    servers: Callable[[Handler | None], FakeServer],
    script: Path,
    dialogs: list[str],
    mocker: MockerFixture,
    status: StatusCode,
    text: str,
    status_text: str,
) -> None:
    server = servers(error_reply(RemoteErrorPayload(text, status.name, text), status))
    connect_through_load_button(workspace, script, mocker, enter_server(workspace, server))
    statuses = list[str]()
    workspace.statusLoadingErrored.connect(statuses.append)

    run_failed_load(qtbot, workspace, script)

    assert statuses == [status_text, "Error while loading content"]
    assert len(dialogs) == 1
    assert dialogs[0].endswith(f"{status.name}: {text}\n")


@pytest.mark.parametrize(
    ("error", "status_text"),
    [
        (TimeoutError(), "Remote server timed out"),
        (RemoteTimeoutError("handshake timed out"), "Remote server timed out"),
        (TransportNotConnectedError("not connected"), "Connection error"),
    ],
)
def test_timeout_and_transport_errors_show_a_dialog(
    qtbot: QtBot,
    workspace: RemoteWorkspace,
    script: Path,
    dialogs: list[str],
    mocker: MockerFixture,
    error: Exception,
    status_text: str,
) -> None:
    remote_client = mocker.patch("vsview_remote.workspace.VSViewRemoteClient")
    remote_client.return_value.start.return_value.load_code.return_value.result.side_effect = error
    connect_through_load_button(workspace, script, mocker)
    statuses = list[str]()
    workspace.statusLoadingErrored.connect(statuses.append)

    run_failed_load(qtbot, workspace, script)

    assert statuses == [status_text, "Error while loading content"]
    assert len(dialogs) == 1
    assert dialogs[0].endswith(f"{type(error).__name__}: {error}\n".replace(": \n", "\n"))


def test_script_load_has_no_time_limit_by_default(
    workspace: RemoteWorkspace,
    script: Path,
    mocker: MockerFixture,
) -> None:
    remote_client = mocker.patch("vsview_remote.workspace.VSViewRemoteClient")
    client = remote_client.return_value.start.return_value
    client.load_code.return_value.result.return_value = []  # pyrefly: ignore[implicit-any-empty-container]
    client.get_outputs.return_value = {}  # pyrefly: ignore[implicit-any-empty-container]
    connect_through_load_button(workspace, script, mocker)
    workspace.content = script

    workspace.init_load()
    workspace.loader()

    assert workspace.settings.global_.load_timeout is None
    client.load_code.return_value.result.assert_called_once_with(timeout=None)


def test_script_load_timeout_setting_limits_the_wait(
    qtbot: QtBot,
    workspace: RemoteWorkspace,
    servers: Callable[[Handler | None], FakeServer],
    script: Path,
    dialogs: list[str],
    mocker: MockerFixture,
) -> None:
    server = servers(None)
    connect_through_load_button(workspace, script, mocker, enter_server(workspace, server))
    workspace.settings.global_.load_timeout = 1
    statuses = list[str]()
    workspace.statusLoadingErrored.connect(statuses.append)

    start = time.perf_counter()
    run_failed_load(qtbot, workspace, script)
    elapsed = time.perf_counter() - start

    assert 0.9 < elapsed < 10.0
    assert server.tokens(Command.LOAD_CODE) == [None]
    assert statuses == ["Remote server timed out", "Error while loading content"]
    assert len(dialogs) == 1


def test_closing_the_client_ends_a_load_with_no_time_limit(
    qtbot: QtBot,
    workspace: RemoteWorkspace,
    servers: Callable[[Handler | None], FakeServer],
    script: Path,
    dialogs: list[str],
    mocker: MockerFixture,
) -> None:
    server = servers(None)
    connect_through_load_button(workspace, script, mocker, enter_server(workspace, server))
    statuses = list[str]()
    workspace.statusLoadingErrored.connect(statuses.append)

    future = RemoteWorkspace.load_content(workspace, script)
    qtbot.waitUntil(lambda: server.tokens(Command.LOAD_CODE) == [None], timeout=5000)

    workspace.client.close()
    qtbot.waitUntil(future.done, timeout=5000)
    qtbot.waitUntil(lambda: workspace.stack.currentWidget() is workspace.error_page, timeout=5000)

    assert future.result() == LoadResult.FAILED
    assert statuses == ["Connection error", "Error while loading content"]
    assert len(dialogs) == 1
    assert "TransportClosedError" in dialogs[0]


def test_connect_keeps_auto_backlog_and_hwm(workspace: RemoteWorkspace) -> None:
    shown = list[tuple[int, str]]()

    def raise_limits() -> None:
        shown.append((workspace.dialog.backlog_spin.value(), workspace.dialog.backlog_spin.text()))
        workspace.dialog.prefetch_spin.setValue(64)

    first = accept_dialog(workspace)
    second = accept_dialog(workspace, raise_limits)

    assert first is not None
    assert (first.backlog, first.hwm) == (None, None)
    assert shown == [(0, "Default")]
    assert second is not None
    assert (second.prefetch, second.backlog, second.hwm) == (64, None, None)
    assert workspace.settings.global_.backlog is None
    assert workspace.settings.global_.hwm is None


@pytest.mark.parametrize(
    ("prefetch", "backlog", "hwm", "expected_hwm"),
    [
        (4, None, None, 24),
        (0, None, None, 16),
        (64, None, None, 384),
        (64, 128, None, 256),
        (64, 16, None, 128),
        (64, 128, 100, 100),
    ],
)
def test_client_hwm_follows_the_backlog_when_auto(
    workspace: RemoteWorkspace,
    script: Path,
    mocker: MockerFixture,
    prefetch: int,
    backlog: int | None,
    hwm: int | None,
    expected_hwm: int,
) -> None:
    remote_client = mocker.patch("vsview_remote.workspace.VSViewRemoteClient")
    ping_client = mocker.patch("vsview_remote.dialog.RemoteClient")
    workspace.settings.global_.hwm = hwm

    def edit() -> None:
        workspace.dialog.prefetch_spin.setValue(prefetch)
        workspace.dialog.backlog_spin.setValue(backlog or 0)

    connect_through_load_button(workspace, script, mocker, edit)
    res = accept_dialog(workspace)
    assert res is not None
    client = workspace.client
    workspace.dialog.check_connection(res).result(timeout=5)

    assert client is remote_client.return_value.start.return_value
    assert remote_client.call_args.kwargs["hwm"] == expected_hwm
    assert ping_client.call_args.kwargs["hwm"] == expected_hwm
    assert workspace.settings.global_.hwm == hwm


REMOTE_ADDRESS = "tcp://192.168.1.20:5555"


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        ("tcp://127.0.0.1:5555", True),
        ("tcp://127.8.0.1:5555", True),
        ("tcp://localhost:5555", True),
        ("tcp://LocalHost:5555", True),
        ("tcp://[::1]:5555", True),
        ("tcp://10.0.0.1;127.0.0.1:5555", True),
        ("ipc:///tmp/vsremote.sock", True),
        ("inproc://vsremote", True),
        (REMOTE_ADDRESS, False),
        ("tcp://example.com:5555", False),
        ("tcp://0.0.0.0:5555", False),
        ("tcp://[2001:db8::1]:5555", False),
        ("tcp://127.0.0.1;192.168.1.20:5555", False),
        ("ws://127.0.0.1:5555", False),
        ("127.0.0.1:5555", False),
        ("", False),
    ],
)
def test_is_local_address(address: str, expected: bool) -> None:
    assert is_local_address(address) is expected


@pytest.fixture
def warnings(mocker: MockerFixture) -> Callable[[QMessageBox.StandardButton], list[tuple[str, Qt.TextFormat]]]:
    def factory(answer: QMessageBox.StandardButton) -> list[tuple[str, Qt.TextFormat]]:
        shown = list[tuple[str, Qt.TextFormat]]()

        def fake_exec(box: QMessageBox) -> int:
            shown.append((box.text(), box.textFormat()))
            return answer.value

        mocker.patch.object(QMessageBox, "exec", new=fake_exec)
        return shown

    return factory


def set_address(ws: RemoteWorkspace, address: str, *, use_curve: bool = False) -> Callable[[], None]:
    def edit() -> None:
        ws.dialog.address_edit.setText(address)
        ws.dialog.use_curve_cb.setChecked(use_curve)
        ws.dialog.curve_server_key_edit.setText(SERVER_KEY if use_curve else "")

    return edit


def test_connect_to_a_remote_host_without_curve_asks_first(
    workspace: RemoteWorkspace,
    warnings: Callable[[QMessageBox.StandardButton], list[tuple[str, Qt.TextFormat]]],
) -> None:
    shown = warnings(QMessageBox.StandardButton.Yes)

    res = accept_dialog(workspace, set_address(workspace, REMOTE_ADDRESS))

    assert res is not None
    assert res.address == REMOTE_ADDRESS
    assert len(shown) == 1
    assert REMOTE_ADDRESS in shown[0][0]
    assert shown[0][1] == Qt.TextFormat.PlainText
    assert workspace.settings.global_.address == REMOTE_ADDRESS


def test_declining_the_warning_keeps_the_dialog_open(
    workspace: RemoteWorkspace,
    warnings: Callable[[QMessageBox.StandardButton], list[tuple[str, Qt.TextFormat]]],
) -> None:
    shown = warnings(QMessageBox.StandardButton.No)
    after_connect = list[bool]()

    def connect_then_cancel() -> None:
        set_address(workspace, REMOTE_ADDRESS)()
        workspace.dialog.accept()
        after_connect.append(workspace.dialog.isVisible())
        workspace.dialog.reject()

    when_secrets_ready(workspace, connect_then_cancel)
    res = workspace.prompt_connection_dialog()

    assert res is None
    assert len(shown) == 1
    assert after_connect == [True]
    assert workspace.settings.global_.address == "tcp://127.0.0.1:5555"


@pytest.mark.parametrize(
    ("address", "use_curve"),
    [("tcp://127.0.0.1:5555", False), ("tcp://localhost:5555", False), (REMOTE_ADDRESS, True)],
)
def test_local_or_encrypted_connect_does_not_ask(
    workspace: RemoteWorkspace,
    warnings: Callable[[QMessageBox.StandardButton], list[tuple[str, Qt.TextFormat]]],
    address: str,
    use_curve: bool,
) -> None:
    shown = warnings(QMessageBox.StandardButton.No)

    res = accept_dialog(workspace, set_address(workspace, address, use_curve=use_curve))

    assert res is not None
    assert (res.address, res.use_curve) == (address, use_curve)
    assert shown == []


def test_curve_ticked_without_a_server_key_still_asks(
    workspace: RemoteWorkspace,
    warnings: Callable[[QMessageBox.StandardButton], list[tuple[str, Qt.TextFormat]]],
) -> None:
    shown = warnings(QMessageBox.StandardButton.Yes)

    def edit() -> None:
        set_address(workspace, REMOTE_ADDRESS)()
        workspace.dialog.use_curve_cb.setChecked(True)

    res = accept_dialog(workspace, edit)

    assert res is not None
    assert res.active_curve_keys == (None, None, None)
    assert len(shown) == 1


def test_declined_test_connection_sends_nothing(
    qtbot: QtBot,
    workspace: RemoteWorkspace,
    mocker: MockerFixture,
    warnings: Callable[[QMessageBox.StandardButton], list[tuple[str, Qt.TextFormat]]],
) -> None:
    remote_client = mocker.patch("vsview_remote.dialog.RemoteClient")
    shown = warnings(QMessageBox.StandardButton.No)

    def test_then_cancel() -> None:
        set_address(workspace, REMOTE_ADDRESS)()
        workspace.dialog.test_btn.click()
        workspace.dialog.reject()

    when_secrets_ready(workspace, test_then_cancel)
    workspace.prompt_connection_dialog()
    qtbot.wait(50)

    assert len(shown) == 1
    remote_client.assert_not_called()


def test_accepted_warning_is_asked_once_per_dialog(
    qtbot: QtBot,
    workspace: RemoteWorkspace,
    mocker: MockerFixture,
    warnings: Callable[[QMessageBox.StandardButton], list[tuple[str, Qt.TextFormat]]],
) -> None:
    remote_client = mocker.patch("vsview_remote.dialog.RemoteClient")
    shown = warnings(QMessageBox.StandardButton.Yes)

    def test_then_connect() -> None:
        set_address(workspace, REMOTE_ADDRESS)()
        workspace.dialog.test_btn.click()
        qtbot.waitUntil(workspace.dialog.test_btn.isEnabled, timeout=5000)
        workspace.dialog.accept()

    when_secrets_ready(workspace, test_then_connect)
    first = workspace.prompt_connection_dialog()
    second = accept_dialog(workspace)

    assert first is not None
    assert second is not None
    assert remote_client.call_args.args == (REMOTE_ADDRESS,)
    assert len(shown) == 2


def test_test_connection_reports_a_wrong_token(
    qtbot: QtBot,
    workspace: RemoteWorkspace,
    servers: Callable[[Handler | None], FakeServer],
) -> None:
    unauthorized = RemoteErrorPayload("Unauthorized", "UNAUTHORIZED", "Unauthorized")

    # Like the real server, every command is refused before dispatch when the token is wrong.
    def refuse(cmd: Command, _: bytes, __: str | None) -> Reply:
        return StatusCode.UNAUTHORIZED, msgspec.msgpack.encode(unauthorized)

    server = servers(refuse)
    status = list[str]()

    def test_then_cancel() -> None:
        enter_server(workspace, server, "wrong-token")()
        workspace.dialog.test_btn.click()
        qtbot.waitUntil(workspace.dialog.test_btn.isEnabled, timeout=5000)
        status.append(workspace.dialog.status_label.text())
        workspace.dialog.reject()

    when_secrets_ready(workspace, test_then_cancel)
    workspace.prompt_connection_dialog()

    assert status == ["Authentication failed: invalid or missing auth token."]


def test_test_connection_succeeds_when_the_server_answers(
    qtbot: QtBot, workspace: RemoteWorkspace, mocker: MockerFixture
) -> None:
    remote_client = mocker.patch("vsview_remote.dialog.RemoteClient")
    status = list[str]()

    def test_then_cancel() -> None:
        workspace.dialog.test_btn.click()
        qtbot.waitUntil(workspace.dialog.test_btn.isEnabled, timeout=5000)
        status.append(workspace.dialog.status_label.text())
        workspace.dialog.reject()

    when_secrets_ready(workspace, test_then_cancel)
    workspace.prompt_connection_dialog()

    assert status == ["Connected successfully!"]
    remote_client.return_value.__enter__.return_value.get_stats.assert_called_once_with()


@pytest.mark.parametrize(
    ("address", "use_curve", "server_key", "public_key", "secret_key"),
    [
        ("", False, "", "", ""),
        ("127.0.0.1:5555", False, "", "", ""),
        ("tcp://", False, "", "", ""),
        ("tcp://:5555", False, "", "", ""),
        ("tcp://127.0.0.1", False, "", "", ""),
        ("tcp://127.0.0.1:0", False, "", "", ""),
        ("tcp://127.0.0.1:65536", False, "", "", ""),
        ("tcp://127.0.0.1:abc", False, "", "", ""),
        ("tcp://127.0.0.1:5555", True, "short", "", ""),
        ("tcp://127.0.0.1:5555", True, SERVER_KEY, "short", SECRET_KEY),
        ("tcp://127.0.0.1:5555", True, SERVER_KEY, PUBLIC_KEY, ""),
        ("tcp://127.0.0.1:5555", True, "", PUBLIC_KEY, SECRET_KEY),
    ],
)
def test_connect_with_invalid_input_keeps_the_dialog_open(
    workspace: RemoteWorkspace,
    address: str,
    use_curve: bool,
    server_key: str,
    public_key: str,
    secret_key: str,
) -> None:
    after_connect = list[bool]()

    def connect_then_cancel() -> None:
        workspace.dialog.address_edit.setText(address)
        workspace.dialog.use_curve_cb.setChecked(use_curve)
        workspace.dialog.curve_server_key_edit.setText(server_key)
        workspace.dialog.curve_public_key_edit.setText(public_key)
        workspace.dialog.curve_secret_key_edit.setText(secret_key)
        workspace.dialog.accept()
        after_connect.append(workspace.dialog.isVisible())
        workspace.dialog.reject()

    when_secrets_ready(workspace, connect_then_cancel)
    res = workspace.prompt_connection_dialog()

    assert res is None
    assert after_connect == [True]
    assert workspace.settings.global_.address == "tcp://127.0.0.1:5555"


@pytest.mark.parametrize(
    "address",
    ["tcp://127.0.0.1:5555", "tcp://[::1]:5555", "tcp://10.0.0.1;127.0.0.1:5555", "ipc:///tmp/vsremote.sock"],
)
def test_connect_accepts_valid_local_addresses(workspace: RemoteWorkspace, address: str) -> None:
    res = accept_dialog(workspace, set_address(workspace, address))

    assert res is not None
    assert res.address == address


def test_invalid_curve_keys_are_ignored_when_curve_is_off(workspace: RemoteWorkspace) -> None:
    def edit() -> None:
        workspace.dialog.use_curve_cb.setChecked(False)
        workspace.dialog.curve_server_key_edit.setText("short")
        workspace.dialog.curve_public_key_edit.setText(PUBLIC_KEY)

    res = accept_dialog(workspace, edit)

    assert res is not None
    assert res.active_curve_keys == (None, None, None)


def test_teardown_while_client_start_in_progress_closes_new_client(
    qtbot: QtBot,
    workspace: RemoteWorkspace,
    script: Path,
    dialogs: list[str],
    mocker: MockerFixture,
) -> None:
    remote_client = mocker.patch("vsview_remote.workspace.VSViewRemoteClient")
    start_entered = threading.Event()
    release_start = threading.Event()

    def slow_start() -> Any:
        start_entered.set()
        release_start.wait(5.0)
        return remote_client.return_value

    remote_client.return_value.start.side_effect = slow_start
    connect_through_load_button(workspace, script, mocker)

    future = RemoteWorkspace.load_content(workspace, script)
    qtbot.waitUntil(start_entered.is_set, timeout=5000)

    workspace.teardown()
    release_start.set()

    qtbot.waitUntil(future.done, timeout=5000)
    qtbot.waitUntil(lambda: remote_client.return_value.close.called, timeout=5000)
    assert remote_client.return_value.close.call_args_list == [call(background=True)]
    assert dialogs == []


def test_teardown_while_load_code_in_flight_cancels_without_error_dialog(
    qtbot: QtBot,
    workspace: RemoteWorkspace,
    servers: Callable[[Handler | None], FakeServer],
    script: Path,
    dialogs: list[str],
    mocker: MockerFixture,
) -> None:
    server = servers(None)
    connect_through_load_button(workspace, script, mocker, enter_server(workspace, server))

    future = RemoteWorkspace.load_content(workspace, script)
    qtbot.waitUntil(lambda: server.tokens(Command.LOAD_CODE) == [None], timeout=5000)

    workspace.teardown()
    qtbot.waitUntil(future.done, timeout=5000)
    _join_close_threads()
    qtbot.wait(50)

    assert workspace.lifecycle.closing is True
    assert dialogs == []


def test_closing_dialog_during_ping_does_not_block_workspace_reload(
    qtbot: QtBot,
    workspace: RemoteWorkspace,
    servers: Callable[[Handler | None], FakeServer],
) -> None:
    server = servers(None)

    def test_then_cancel() -> None:
        enter_server(workspace, server)()
        workspace.dialog.test_btn.click()
        qtbot.waitUntil(lambda: bool(server.requests), timeout=5000)
        workspace.dialog.reject()

    when_secrets_ready(workspace, test_then_cancel)
    start = time.perf_counter()
    res = workspace.prompt_connection_dialog()
    _join_close_threads()
    elapsed = time.perf_counter() - start

    assert res is None
    assert elapsed < 3.0
    assert workspace.env_scope.pending_tasks() == []
    assert workspace.task_scope.pending_tasks() == []


def test_unexpected_secrets_read_error_unlocks_dialog(
    workspace: RemoteWorkspace,
    mocker: MockerFixture,
) -> None:
    mocker.patch.object(workspace.dialog.secrets, "read", side_effect=RuntimeError("vault crashed"))
    observed = list[tuple[bool, bool, bool, str]]()

    def record_then_cancel() -> None:
        dialog = workspace.dialog
        ok_btn = dialog.button_box.button(QDialogButtonBox.StandardButton.Ok)
        observed.append(
            (dialog.secrets_ready, dialog.test_btn.isEnabled(), ok_btn.isEnabled(), dialog.status_label.text())
        )
        dialog.reject()

    when_secrets_ready(workspace, record_then_cancel)
    res = workspace.prompt_connection_dialog()

    assert res is None
    assert len(observed) == 1
    ready, test_enabled, ok_enabled, status_text = observed[0]
    assert (ready, test_enabled, ok_enabled) == (True, True, True)
    assert "vault crashed" in status_text
