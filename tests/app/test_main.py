from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Callable, Collection, Generator
from pathlib import Path
from typing import ClassVar, override
from unittest.mock import MagicMock, patch

import pytest
from PySide6.QtCore import QEvent, QPoint, Qt, QTimer
from PySide6.QtGui import QAction, QCloseEvent, QDesktopServices, QKeyEvent
from PySide6.QtWidgets import QApplication, QMenu, QWidget
from pytest_mock import MockerFixture
from pytestqt.qtbot import QtBot

from tests.scripts import blank_clip_script, script_source
from vsview.app.main import MainWindow, WorkspaceToolButton
from vsview.app.plugins.manager import PluginManager
from vsview.app.settings.dialog import ShortcutEditor
from vsview.app.settings.manager import SettingsManager
from vsview.app.settings.models import GlobalSettings, WindowGeometry
from vsview.app.views.notifications import Notification, NotificationManager
from vsview.app.workspace import BaseWorkspace, PythonScriptWorkspace, VideoFileWorkspace
from vsview.assets import IconName
from vsview.vsenv import QtEventLoop, unregister_policy

pytestmark = [pytest.mark.integration, pytest.mark.qt, pytest.mark.vpy("no-policy")]


@pytest.fixture
def main_window(qapp: QApplication, qtbot: QtBot, qt_event_loop: QtEventLoop) -> MainWindow:
    window = MainWindow()
    window.stack.animations_enabled = False
    qtbot.addWidget(window)
    window.show()
    return window


@pytest.fixture(autouse=True)
def ensure_no_policy() -> Generator[None]:
    try:
        yield
    finally:
        unregister_policy()


def test_event_filter_tab_key_consumption(
    main_window: MainWindow,
    qtbot: QtBot,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Standard widget focus - Tab key should be consumed by eventFilter
    key_event_tab = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Tab, Qt.KeyboardModifier.NoModifier)
    assert main_window.eventFilter(main_window, key_event_tab) is True

    key_event_backtab = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Backtab, Qt.KeyboardModifier.ShiftModifier)
    assert main_window.eventFilter(main_window, key_event_backtab) is True

    # Non-tab key should not be consumed
    key_event_a = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_A, Qt.KeyboardModifier.NoModifier)
    assert main_window.eventFilter(main_window, key_event_a) is False

    # Focus on ShortcutEditor - Tab should pass through (not consumed)
    editor = ShortcutEditor(main_window)
    qtbot.addWidget(editor)
    editor.setFocus()

    # Stub focusWidget to return editor
    monkeypatch.setattr(main_window, "focusWidget", lambda: editor)
    assert main_window.eventFilter(main_window, key_event_tab) is False


def test_workspace_lifecycle_add_and_delete(main_window: MainWindow) -> None:
    # Add PythonScriptWorkspace
    btn1 = main_window.add_workspace(PythonScriptWorkspace)
    assert isinstance(btn1, WorkspaceToolButton)
    assert len(main_window.nav_container.buttons) == 1
    assert main_window.stack.count() == 1
    assert main_window.stack.currentWidget() is btn1.workspace

    # Add VideoFileWorkspace
    btn2 = main_window.add_workspace(VideoFileWorkspace)
    assert len(main_window.nav_container.buttons) == 2
    assert main_window.stack.count() == 2
    assert main_window.stack.currentWidget() is btn2.workspace

    # Delete active workspace (btn2) - should switch to btn1
    main_window.delete_workspace(btn2)
    assert len(main_window.nav_container.buttons) == 1
    assert main_window.nav_container.buttons[0] is btn1
    assert main_window.stack.count() == 1
    assert main_window.stack.currentWidget() is btn1.workspace

    # Delete remaining workspace (btn1)
    main_window.delete_workspace(btn1)
    assert len(main_window.nav_container.buttons) == 0
    assert main_window.stack.count() == 0


def test_deleting_a_workspace_saves_the_global_settings(main_window: MainWindow) -> None:
    btn = main_window.add_workspace(PythonScriptWorkspace)
    SettingsManager.global_settings.plugins["unsaved_plugin"] = {"value": 3}

    assert main_window.delete_workspace(btn) is True

    saved = json.loads(GlobalSettings.path_env.read_text(encoding="utf-8"))
    assert saved["plugins"]["unsaved_plugin"] == {"value": 3}


class _HookRecordingFileWorkspace(VideoFileWorkspace):
    hooks: ClassVar[list[str]]

    @override
    def on_connected(self) -> None:
        self.hooks.append("on_connected")

    @override
    def on_disconnected(self) -> None:
        self.hooks.append("on_disconnected")


def test_deleting_an_inactive_workspace_keeps_the_active_one_connected(main_window: MainWindow) -> None:
    inactive = main_window.add_workspace(PythonScriptWorkspace)
    _HookRecordingFileWorkspace.hooks = []
    active = main_window.add_workspace(_HookRecordingFileWorkspace)
    assert main_window.stack.currentWidget() is active.workspace

    assert main_window.delete_workspace(inactive) is True
    active.workspace.statusLoadingStarted.emit("after delete")

    assert main_window.stack.currentWidget() is active.workspace
    assert _HookRecordingFileWorkspace.hooks == ["on_connected"]
    assert main_window.status_widget.message_text_label.text() == "after delete"


def test_plugins_of_every_open_workspace_show_notifications(main_window: MainWindow) -> None:
    background = main_window.add_workspace(PythonScriptWorkspace)
    active = main_window.add_workspace(VideoFileWorkspace)
    assert main_window.stack.currentWidget() is active.workspace

    background.workspace.plugin_controller.api.statusMessage.emit("from the background")
    active.workspace.plugin_controller.api.notify("from the active one", Notification.Severity.SUCCESS)

    assert main_window.notification_manager.notifications == [
        Notification("from the background"),
        Notification("from the active one", Notification.Severity.SUCCESS),
    ]


def test_notifications_sit_above_the_status_bar_and_follow_the_window_size(
    main_window: MainWindow, qtbot: QtBot
) -> None:
    manager = main_window.notification_manager
    manager.notify(Notification("message", timeout_ms=0))
    (card,) = manager.cards
    margin = QPoint(NotificationManager.MARGIN, NotificationManager.MARGIN)

    def corner() -> QPoint:
        return card.mapTo(main_window, QPoint(card.width(), card.height()))

    qtbot.waitUntil(lambda: corner() == QPoint(main_window.width(), main_window.statusBar().y()) - margin)

    main_window.resize(main_window.width() + 100, main_window.height() + 50)

    qtbot.waitUntil(lambda: corner() == QPoint(main_window.width(), main_window.statusBar().y()) - margin)


def test_notification_timers_run_only_while_the_window_is_active(main_window: MainWindow, qtbot: QtBot) -> None:
    other = QWidget()
    qtbot.addWidget(other)
    other.show()
    other.activateWindow()
    qtbot.waitUntil(lambda: not main_window.isActiveWindow())
    manager = main_window.notification_manager

    manager.notify(Notification("message", timeout_ms=150))
    qtbot.wait(400)
    assert len(manager.cards) == 1

    main_window.activateWindow()
    qtbot.waitUntil(lambda: manager.cards == [], timeout=2000)


def test_a_deleted_workspace_no_longer_shows_notifications(main_window: MainWindow) -> None:
    btn = main_window.add_workspace(PythonScriptWorkspace)
    api = btn.workspace.plugin_controller.api

    assert main_window.delete_workspace(btn) is True
    api.statusMessage.emit("message")
    api.notify("notification")

    assert main_window.notification_manager.notifications == []


class _HookRecordingBaseWorkspace(BaseWorkspace):
    hooks: ClassVar[list[str]]

    title = "Hook Recorder"
    icon = IconName.FILE_CODE

    @override
    def on_connected(self) -> None:
        self.hooks.append("on_connected")

    @override
    def on_disconnected(self) -> None:
        self.hooks.append("on_disconnected")


@pytest.mark.parametrize(
    "leave",
    [
        pytest.param(lambda window, _: window.add_workspace(VideoFileWorkspace), id="add_another_workspace"),
        pytest.param(lambda window, btn: window.delete_workspace(btn), id="delete_it"),
    ],
)
def test_leaving_a_workspace_that_is_not_a_loader_disconnects_it(
    main_window: MainWindow,
    leave: Callable[[MainWindow, WorkspaceToolButton[_HookRecordingBaseWorkspace]], object],
) -> None:
    _HookRecordingBaseWorkspace.hooks = []
    btn = main_window.add_workspace(_HookRecordingBaseWorkspace)

    leave(main_window, btn)

    assert _HookRecordingBaseWorkspace.hooks == ["on_connected", "on_disconnected"]


class _BrokenWorkspace(VideoFileWorkspace):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        raise RuntimeError("workspace constructor failed")


def test_add_workspace_with_a_raising_constructor_keeps_the_active_one_connected(
    main_window: MainWindow, qtbot: QtBot
) -> None:
    _HookRecordingFileWorkspace.hooks = []
    active = main_window.add_workspace(_HookRecordingFileWorkspace)
    buttons_before = list(main_window.nav_container.buttons)

    with pytest.raises(RuntimeError, match="workspace constructor failed"):
        main_window.add_workspace(_BrokenWorkspace)
    active.workspace.statusLoadingStarted.emit("after failed add")
    qtbot.waitUntil(lambda: not main_window.findChildren(_BrokenWorkspace), timeout=2000)

    assert main_window.nav_container.buttons == buttons_before
    assert main_window.stack.count() == 1
    assert main_window.stack.currentWidget() is active.workspace
    assert _HookRecordingFileWorkspace.hooks == ["on_connected"]
    assert main_window.status_widget.message_text_label.text() == "after failed add"


def _choose_popup_action(qtbot: QtBot, text: str) -> None:
    # QMenu.exec runs a nested event loop, so the timer fires while the menu is open.
    def choose() -> None:
        menu = QApplication.activePopupWidget()
        if not isinstance(menu, QMenu):
            QTimer.singleShot(10, choose)
            return
        menu.setActiveAction(next(action for action in menu.actions() if action.text() == text))
        qtbot.keyClick(menu, Qt.Key.Key_Return)

    QTimer.singleShot(0, choose)


_VALID_SCRIPT = script_source(blank_clip_script, length=10)


def test_sidebar_reload_on_a_failed_workspace_loads_the_content_again(
    main_window: MainWindow,
    qtbot: QtBot,
    mocker: MockerFixture,
    tmp_path: Path,
    init_plugin_manager: PluginManager,
) -> None:
    btn = main_window.add_workspace(PythonScriptWorkspace)
    workspace = btn.workspace
    script = tmp_path / "script.vpy"
    script.write_text("import vapoursynth as vs\n", encoding="utf-8")
    fut = workspace.load_content(script)
    qtbot.waitUntil(lambda: fut.done() and workspace.stack.currentWidget() is workspace.error_page, timeout=5000)
    script.write_text(_VALID_SCRIPT, encoding="utf-8")
    _choose_popup_action(qtbot, "Reload")
    reload_content = mocker.spy(workspace, "reload_content")

    btn.customContextMenuRequested.emit(QPoint(0, 0))

    qtbot.waitUntil(lambda: workspace.stack.currentWidget() is workspace.loaded_page, timeout=5000)
    reload_content.assert_not_called()
    assert len(workspace.outputs_manager.voutputs) == 1


def test_workspace_delete_cancelled_by_confirm_close(main_window: MainWindow) -> None:
    btn = main_window.add_workspace(PythonScriptWorkspace)

    with patch.object(btn.workspace, "confirm_close", return_value=False) as confirm_close:
        main_window.delete_workspace(btn)

    # Workspace deletion should be cancelled
    assert len(main_window.nav_container.buttons) == 1
    assert main_window.stack.count() == 1
    confirm_close.assert_called_once()


def test_restore_geometry_offscreen_fallback(
    qtbot: QtBot,
    qt_event_loop: QtEventLoop,
) -> None:
    # Set out-of-bounds coordinates prior to window construction
    SettingsManager.global_settings.window_geometry = WindowGeometry(
        x=-10000,
        y=-10000,
        width=800,
        height=600,
        is_maximized=False,
    )

    # Window initialization automatically restores geometry and executes offscreen fallback
    window = MainWindow()
    qtbot.addWidget(window)
    window.show()

    # Window position should be reset into valid primary screen bounds (x >= 0, y >= 0)
    pos = window.pos()
    assert pos.x() >= 0
    assert pos.y() >= 0


def test_view_sidebar_toggle(main_window: MainWindow) -> None:
    initial_state = main_window.sidebar.isVisible()

    # Trigger action toggle through public QAction trigger()
    main_window.view_sidebar_action.trigger()

    assert main_window.sidebar.isVisible() == (not initial_state)
    assert main_window.settings_manager.global_settings.appearance.sidebar_visible == (not initial_state)


def test_draggable_nav_container_move_button(main_window: MainWindow) -> None:
    btn1 = main_window.add_workspace(PythonScriptWorkspace)
    btn2 = main_window.add_workspace(VideoFileWorkspace)

    nav = main_window.nav_container
    assert nav.buttons == [btn1, btn2]

    # Move btn2 to index 0
    nav.move_button(btn2, 0)
    assert nav.buttons == [btn2, btn1]

    # Move btn2 back to index 1
    nav.move_button(btn2, 1)
    assert nav.buttons == [btn1, btn2]


def test_close_event_clean_teardown(main_window: MainWindow) -> None:
    btn = main_window.add_workspace(PythonScriptWorkspace)
    # pyrefly: ignore[method-assign]
    btn.workspace.confirm_close = MagicMock(return_value=True)

    event = QCloseEvent()
    main_window.closeEvent(event)

    btn.workspace.confirm_close.assert_called_once()


def test_closing_the_window_saves_global_writes_made_in_about_to_save_global(main_window: MainWindow) -> None:
    main_window.add_workspace(PythonScriptWorkspace)

    def flush() -> None:
        SettingsManager.global_settings.plugins["flushing_plugin"] = {"state": "flushed"}

    SettingsManager.signals.aboutToSaveGlobal.connect(flush)

    main_window.closeEvent(QCloseEvent())

    saved = json.loads(GlobalSettings.path_env.read_text(encoding="utf-8"))
    assert saved["plugins"]["flushing_plugin"] == {"state": "flushed"}


def test_closing_the_window_does_not_announce_changed_global_settings(main_window: MainWindow) -> None:
    main_window.add_workspace(PythonScriptWorkspace)
    changes = list[None]()
    SettingsManager.signals.globalChanged.connect(lambda: changes.append(None))

    main_window.closeEvent(QCloseEvent())

    assert GlobalSettings.path_env.is_file() is True
    assert changes == []


def test_workspace_clear_action(main_window: MainWindow) -> None:
    btn1 = main_window.add_workspace(PythonScriptWorkspace)
    btn2 = main_window.add_workspace(VideoFileWorkspace)

    assert main_window.nav_container.buttons == [btn1, btn2]

    # Clear workspace at index 0 (btn1)
    main_window.clear_workspace(btn1)

    # Nav container should still have 2 buttons, with index 0 holding a new PythonScriptWorkspace
    assert len(main_window.nav_container.buttons) == 2
    new_btn = main_window.nav_container.buttons[0]
    assert new_btn is not btn1
    assert isinstance(new_btn.workspace, PythonScriptWorkspace)


def test_stack_switch_clears_old_workspace_cache(main_window: MainWindow) -> None:
    btn1 = main_window.add_workspace(PythonScriptWorkspace)
    btn2 = main_window.add_workspace(VideoFileWorkspace)

    mock_env = MagicMock()
    mock_env.disposed = False
    btn1.workspace._env = mock_env

    # Switch stack to btn1 then to btn2
    main_window.stack.setCurrentWidget(btn1.workspace)
    main_window.stack.setCurrentWidget(btn2.workspace)

    # Leaving btn1 should trigger mock_env.core.clear_cache()
    mock_env.core.clear_cache.assert_called_once()


def _extract_menu_urls(menu: QMenu, *, skip: Collection[QAction] = ()) -> list[tuple[str, str]]:
    urls = list[tuple[str, str]]()
    for action in menu.actions():
        if action.isSeparator() or action in skip:
            continue
        if isinstance(submenu := action.menu(), QMenu):
            urls.extend(_extract_menu_urls(submenu, skip=skip))
        else:
            mock_open = MagicMock()
            with patch.object(QDesktopServices, "openUrl", mock_open):
                action.trigger()
            if mock_open.called:
                raw_url = mock_open.call_args[0][0]
                url_str = raw_url.toString() if hasattr(raw_url, "toString") else str(raw_url)
                urls.append((action.text(), url_str))
    return urls


def test_help_menu_urls_format(main_window: MainWindow) -> None:
    help_urls = _extract_menu_urls(main_window.help_menu, skip=(main_window.whats_this_action,))

    assert len(help_urls) > 0

    for action_text, url in help_urls:
        assert url.startswith("https://"), f"Action '{action_text}' has invalid URL: {url}"


@pytest.mark.network
def test_help_menu_urls_availability(main_window: MainWindow) -> None:
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    help_urls = _extract_menu_urls(main_window.help_menu, skip=(main_window.whats_this_action,))

    assert len(help_urls) > 0

    for action_text, url in help_urls:
        req = urllib.request.Request(url, headers=headers, method="HEAD")
        try:
            with urllib.request.urlopen(req, timeout=10) as response:
                status_code = response.status
        except urllib.error.HTTPError as err:
            if err.code in (403, 405):
                req_get = urllib.request.Request(url, headers=headers, method="GET")
                with urllib.request.urlopen(req_get, timeout=10) as response_get:
                    status_code = response_get.status
            else:
                raise

        assert status_code == 200, f"URL for '{action_text}' returned status {status_code}: {url}"
