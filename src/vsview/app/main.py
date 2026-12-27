from __future__ import annotations

import ctypes
import gc
import sys
from collections.abc import Callable, Generator, Sequence
from concurrent.futures import Future
from contextlib import contextmanager
from functools import partial
from logging import DEBUG, getLogger
from pathlib import Path
from typing import Any, cast, override

from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QMimeData,
    QObject,
    QPoint,
    QPropertyAnimation,
    QSignalBlocker,
    QSize,
    Qt,
    QTimer,
    Slot,
)
from PySide6.QtGui import (
    QAction,
    QCloseEvent,
    QDesktopServices,
    QDrag,
    QDragEnterEvent,
    QDragLeaveEvent,
    QDragMoveEvent,
    QDropEvent,
    QFont,
    QFontMetrics,
    QIcon,
    QKeyEvent,
    QKeySequence,
    QMouseEvent,
    QPalette,
    QResizeEvent,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QButtonGroup,
    QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QSizePolicy,
    QSpacerItem,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWhatsThis,
    QWidget,
)
from shiboken6 import Shiboken
from vsengine import UnifiedFuture
from vsengine.loops import set_loop

from ..assets import app_icon, load_fonts
from ..types import PathLike
from ..vsenv import QtEventLoop, get_policy, unregister_policy
from .cache.session import close_session
from .garbage import GarbageCollector
from .icon import IconReloadMixin
from .plugins.api import WidgetPluginBase
from .plugins.manager import PluginManager
from .settings import ActionID, SecretsManager, SettingsManager, ShortcutManager
from .settings.dialog import SettingsDialog, ShortcutEditor
from .settings.models import WindowGeometry
from .themes import AppearanceManager
from .utils import QObjectSet, WorkTracker, check_leaks
from .views import NotificationManager, StatusWidget
from .whats_this import WhatsThisLinkFilter, docs_url, format_whats_this
from .workspace import (
    BaseGenericFileWorkspace,
    BaseWorkspace,
    LoaderWorkspace,
    LoadResult,
    Phase,
    PythonScriptWorkspace,
    QuickScriptWorkspace,
    VideoFileWorkspace,
)

logger = getLogger(__name__)


class Application(QApplication):
    def __init__(
        self,
        arguments: Sequence[str],
        /,
        no_settings: bool = False,
        init_subsystems: bool = True,
        **kwargs: Any,
    ) -> None:
        self.register_app_user_model_id()
        super().__init__(arguments, **kwargs)
        self.configure_metadata()

        if init_subsystems:
            self.setup_subsystems(no_settings=no_settings)

    def configure_metadata(self) -> None:
        self.setApplicationName("vsview")
        self.setApplicationDisplayName("VS View")
        self.setOrganizationName("Jaded Encoding Thaumaturgy")
        self.setOrganizationDomain("jet.guide")
        self.setWindowIcon(app_icon())

        if sys.platform == "linux":
            self.setDesktopFileName("vsview")

    def setup_subsystems(self, /, no_settings: bool = False) -> None:
        SettingsManager(noop=no_settings)
        loop = QtEventLoop(self)
        set_loop(loop)
        self.aboutToQuit.connect(loop.cancel)
        self.aboutToQuit.connect(close_session)
        ShortcutManager()
        SecretsManager()
        AppearanceManager()

        self._whats_this_filter = WhatsThisLinkFilter(self)
        self.installEventFilter(self._whats_this_filter)

        # Register custom plugin paths first
        for path in SettingsManager.global_settings.qt_settings.custom_plugin_paths:
            QApplication.addLibraryPath(path)

        load_fonts()

        # Appearance & Themes
        AppearanceManager.apply_all(SettingsManager.global_settings.appearance)
        SettingsManager.signals.globalChanged.connect(self._on_global_settings_changed)

        GarbageCollector.start()

        if sys.platform == "win32":
            loop.to_thread_scoped(self, "WarmupCJK", self._warmup_cjk_fallback, self.font())

    @staticmethod
    def register_app_user_model_id() -> bool:
        if sys.platform == "win32":
            try:
                set_app_id = ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID
                set_app_id.argtypes = [ctypes.c_wchar_p]
                set_app_id.restype = ctypes.HRESULT
                set_app_id("jet.vsview")
                return True
            except Exception:
                logger.exception("Can't register app ID")
        return False

    @Slot()
    def _on_global_settings_changed(self) -> None:
        AppearanceManager.apply_all(SettingsManager.global_settings.appearance)

    @staticmethod
    def _warmup_cjk_fallback(font: QFont) -> None:
        logger.log(DEBUG - 1, "Trigger DirectWrite to resolve Hiragana, Katakana, Kanji, and CJK punctuation")
        QFontMetrics(font).boundingRect(
            0,
            0,
            1000,
            1000,
            Qt.TextFlag.TextWordWrap | Qt.AlignmentFlag.AlignLeft,
            "日本語（テスト）「漢字」",  # ruff: ignore[ambiguous-unicode-character-string]
        )
        logger.log(DEBUG - 1, "DirectWrite trigger done")


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("VS View")

        self.settings_manager = SettingsManager()
        self.plugin_manager = PluginManager()
        self.notification_manager = NotificationManager(self)
        self._update_notifications_paused()

        self._setup_ui()
        self._setup_shortcuts()
        self._restore_geometry()
        self.installEventFilter(self)

    @override
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if (
            event.type() == QEvent.Type.KeyPress
            and isinstance(event, QKeyEvent)
            and event.key() in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab)
            and not isinstance(self.focusWidget(), ShortcutEditor)
        ):
            # Consume the event, completely disabling Tab/Shift+Tab focus
            return True

        return super().eventFilter(watched, event)

    @override
    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        status_bar = self.statusBar()
        bottom = status_bar.y() if status_bar.isVisibleTo(self) else self.height()
        self.notification_manager.set_anchor(QPoint(self.width(), bottom))

    @override
    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)

        if event.type() in (QEvent.Type.ActivationChange, QEvent.Type.WindowStateChange):
            self._update_notifications_paused()

    def _setup_ui(self) -> None:
        # Window Setup
        screen_geometry = self.screen().availableGeometry()
        h = round(screen_geometry.height() * 0.75)
        w = round(h * 16 / 9)
        self.resize(w, h)

        # Central Widget & Layout
        central = QWidget(self)
        main_layout = QHBoxLayout(central)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)
        self.setCentralWidget(central)

        # Sidebar
        self.sidebar = QWidget(self)
        self.sidebar.setFixedWidth(64)
        self.sidebar_layout = QVBoxLayout(self.sidebar)
        self.sidebar_layout.setContentsMargins(4, 4, 4, 4)
        self.sidebar_layout.setSpacing(8)
        self.sidebar.setVisible(self.settings_manager.global_settings.appearance.sidebar_visible)
        self.sidebar.setWhatsThis(
            format_whats_this(
                "Switch between open workspaces or drag buttons vertically to reorder them.\n"
                "Open additional workspaces from <b>New → Workspace</b>.",
                title="Workspace Sidebar",
                doc_path="usage/overview/#1-the-sidebar",
            )
        )

        # Container for dynamic page buttons
        self.nav_container = DraggableNavContainer(self.sidebar)
        self.sidebar_layout.addWidget(self.nav_container)

        self.button_group = QButtonGroup(self)
        self.button_group.setExclusive(True)

        self.sidebar_layout.addItem(QSpacerItem(20, 20, QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Expanding))

        main_layout.addWidget(self.sidebar)

        # Content area
        self.stack = StackedWidget(self)
        self.stack.currentChanged.connect(self._on_stack_current_changed)
        main_layout.addWidget(self.stack)

        # Connect signals
        self.button_group.buttonClicked.connect(self._on_sidebar_button_clicked)

        # Menu Bar
        self.menu_bar = self.menuBar()
        self.menu_bar.setNativeMenuBar(False)

        self.new_menu = self.menu_bar.addMenu("New")

        self.load_script_action = QAction("Load Script...", self.new_menu)
        self.load_script_action.triggered.connect(self._on_load_script)
        self.new_menu.addAction(self.load_script_action)

        self.load_file_action = QAction("Load File...", self.new_menu)
        self.load_file_action.triggered.connect(self._on_load_file)
        self.new_menu.addAction(self.load_file_action)

        self.workspace_submenu = QMenu("Workspace", self.new_menu)
        self.new_menu.addMenu(self.workspace_submenu)

        self.script_subaction = QAction(PythonScriptWorkspace.title, self.workspace_submenu)
        self.script_subaction.triggered.connect(lambda: self.add_workspace(PythonScriptWorkspace))
        self.workspace_submenu.addAction(self.script_subaction)

        self.file_subaction = QAction(VideoFileWorkspace.title, self.workspace_submenu)
        self.file_subaction.triggered.connect(lambda: self.add_workspace(VideoFileWorkspace))
        self.workspace_submenu.addAction(self.file_subaction)

        self.quick_script_subaction = QAction(QuickScriptWorkspace.title, self.workspace_submenu)
        self.quick_script_subaction.triggered.connect(lambda: self.add_workspace(QuickScriptWorkspace))
        self.workspace_submenu.addAction(self.quick_script_subaction)

        self.workspace_submenu.aboutToShow.connect(
            self._populate_workspace_menu,
            Qt.ConnectionType.SingleShotConnection,
        )

        self.view_menu = self.menu_bar.addMenu("View")

        self.view_sidebar_action = QAction(
            "Sidebar",
            self.view_menu,
            checkable=True,
            checked=self.settings_manager.global_settings.appearance.sidebar_visible,
        )
        self.view_sidebar_action.triggered.connect(self._on_view_sidebar_action_triggered)
        self.view_menu.addAction(self.view_sidebar_action)
        self.view_menu.addSeparator()

        self.view_tooldocks_submenu = QMenu("Tool Docks", self.view_menu)
        self.view_tooldocks_submenu.aboutToShow.connect(self._populate_tooldocks_menu)
        self.view_menu.addMenu(self.view_tooldocks_submenu)

        self.view_toolpanels_submenu = QMenu("Tool Panels", self.view_menu)
        self.view_toolpanels_submenu.aboutToShow.connect(self._populate_toolpanels_menu)
        self.view_menu.addMenu(self.view_toolpanels_submenu)

        self.settings_action = QAction("Settings", self)
        self.settings_action.triggered.connect(self._on_open_settings_when_plugins_loaded)
        self.menu_bar.addAction(self.settings_action)

        self.help_menu = self.menu_bar.addMenu("Help")

        self.whats_this_action = QWhatsThis.createAction(self)
        self.help_menu.addAction(self.whats_this_action)
        self.help_menu.addSeparator()

        self.help_doc_act = QAction("Documentation", self)
        self.help_doc_act.triggered.connect(lambda: QDesktopServices.openUrl(docs_url("usage/overview/")))
        self.help_menu.addAction(self.help_doc_act)

        self.help_usage_submenu = QMenu("Workspace", self)
        self.help_menu.addMenu(self.help_usage_submenu)

        self.help_usage_workspace_act = QAction("Workspaces", self)
        self.help_usage_workspace_act.triggered.connect(
            lambda: QDesktopServices.openUrl(docs_url("usage/workspaces/workspace/"))
        )
        self.help_usage_submenu.addAction(self.help_usage_workspace_act)

        self.help_usage_color_management_act = QAction("Color Management", self)
        self.help_usage_color_management_act.triggered.connect(
            lambda: QDesktopServices.openUrl(docs_url("usage/color-management/"))
        )
        self.help_usage_submenu.addAction(self.help_usage_color_management_act)

        self.help_usage_config_act = QAction("Configuration", self)
        self.help_usage_config_act.triggered.connect(lambda: QDesktopServices.openUrl(docs_url("usage/configuration/")))
        self.help_usage_submenu.addAction(self.help_usage_config_act)

        self.help_usage_plugins_act = QAction("Plugins", self)
        self.help_usage_plugins_act.triggered.connect(lambda: QDesktopServices.openUrl(docs_url("plugins/overview/")))
        self.help_menu.addAction(self.help_usage_plugins_act)

        self.help_usage_contributing_act = QAction("Contributing", self)
        self.help_usage_contributing_act.triggered.connect(lambda: QDesktopServices.openUrl(docs_url("contributing/")))
        self.help_menu.addAction(self.help_usage_contributing_act)

        self.status_widget = StatusWidget(self)
        self.statusBar().addWidget(self.status_widget, 1)
        self.status_widget.set_ready()

        self.plugin_manager.call_when_loaded(self._init_view_tools_settings)

        self._connected_workspace: BaseWorkspace | None = None
        self._notification_connected = QObjectSet[BaseWorkspace]()
        self._pending_disposals = set[Future[None]]()
        self._teardown_track = WorkTracker()

    def _setup_shortcuts(self) -> None:
        sm = ShortcutManager()

        sm.register_action(ActionID.LOAD_SCRIPT, self.load_script_action)
        sm.register_action(ActionID.LOAD_FILE, self.load_file_action)
        sm.register_action(ActionID.WORKSPACE_SCRIPT, self.script_subaction)
        sm.register_action(ActionID.WORKSPACE_FILE, self.file_subaction)
        sm.register_action(ActionID.WORKSPACE_QUICK_SCRIPT, self.quick_script_subaction)

    @override
    def closeEvent(self, event: QCloseEvent) -> None:
        for btn in self.nav_container.buttons:
            if Shiboken.isValid(btn.workspace) and not btn.workspace.confirm_close():
                event.ignore()
                return

        self._save_geometry()
        self.disconnect_workspace()

        # We're deleting the current workspace at the end
        workspace = self.stack.currentWidget()

        for btn in self.nav_container.buttons:
            if btn.workspace is not workspace and Shiboken.isValid(btn.workspace):
                self._disconnect_workspace_notifications(btn.workspace)
                btn.workspace.deleteLater()

        if isinstance(workspace, BaseWorkspace) and Shiboken.isValid(workspace):
            self._disconnect_workspace_notifications(workspace)
            workspace.deleteLater()

        self.settings_manager.save_global(emit_changed=False)

        super().closeEvent(event)

    def load_new_script(
        self, path: Path, **vsargs: Any
    ) -> tuple[WorkspaceToolButton[PythonScriptWorkspace], UnifiedFuture[LoadResult]]:
        btn = self.add_workspace(PythonScriptWorkspace)
        btn.workspace.vsargs = vsargs
        return btn, btn.workspace.load_content(path)

    def load_new_file(self, path: Path) -> tuple[WorkspaceToolButton[VideoFileWorkspace], UnifiedFuture[LoadResult]]:
        btn = self.add_workspace(VideoFileWorkspace)
        return btn, btn.workspace.load_content(path)

    def add_workspace[WorkspaceT: BaseWorkspace](
        self, workspace_t: type[WorkspaceT]
    ) -> WorkspaceToolButton[WorkspaceT]:
        get_policy()

        children_before = {Shiboken.getCppPointer(child)[0] for child in self.children()}

        try:
            workspace = workspace_t(self)
        except Exception:
            for child in self.children():
                if Shiboken.getCppPointer(child)[0] not in children_before and isinstance(child, QWidget):
                    QWidget.deleteLater(child)

            self._unregister_policy_if_idle()
            raise

        # Connected for the workspace's whole life, so plugins of background workspaces can still notify.
        if isinstance(workspace, LoaderWorkspace):
            workspace.notificationRequested.connect(self.notification_manager.notify)
            workspace.plugin_controller.statusMessage.connect(self.notification_manager.notify_message)
            workspace.plugin_controller.notificationRequested.connect(self.notification_manager.notify)
            workspace.playback.notificationRequested.connect(self.notification_manager.notify)
            self._notification_connected.add(workspace)

        self.disconnect_workspace()

        btn = WorkspaceToolButton(self, workspace.title, workspace)
        btn.customContextMenuRequested.connect(self._on_sidebar_context_menu_requested)

        self.nav_container.add_button(btn)
        self.button_group.addButton(btn)

        btn.setChecked(True)
        self.stack.addWidget(workspace)
        self.stack.setCurrentWidget(workspace)

        return btn

    def delete_workspace[WorkspaceT: BaseWorkspace](self, btn: WorkspaceToolButton[WorkspaceT]) -> bool:
        wk = btn.workspace

        if Shiboken.isValid(wk) and not wk.confirm_close():
            return False

        # Removing a page that is not current emits no currentChanged, so nothing would reconnect the active workspace.
        if wk is self._connected_workspace:
            self.disconnect_workspace()

        # Switching to another workspace before deleting the workspace and the environment,
        # otherwise we're getting a dead environment when `self.stack.removeWidget` because it triggers
        # currentChanged.connect(self.on_current_changed) in StackWidget
        if btn.isChecked() and len(buttons := self.nav_container.buttons) > 1:
            nbtn = buttons[max(0, buttons.index(btn) - 1)]
            nbtn.setChecked(True)
            nbtn.click()

        self.stack.removeWidget(wk)

        self.button_group.removeButton(btn)
        self.nav_container.remove_button(btn)

        self._disconnect_workspace_notifications(wk)

        def on_disposal_done(disposal: Future[None]) -> None:
            self._pending_disposals.discard(disposal)
            self._unregister_policy_if_idle()

        with self._teardown_track:
            disposal = wk.teardown()
        self._pending_disposals.add(disposal)
        disposal.add_loop_callback(on_disposal_done, owner=self)

        wk.deleteLater()
        btn.deleteLater()

        with QSignalBlocker(self.settings_manager.signals):
            self.settings_manager.save_global()

        def gccollect() -> None:
            # Run only if VSVIEW_DEBUG is set
            with check_leaks.ctx():
                gc.collect()

        QTimer.singleShot(0, self, gccollect)

        return True

    def clear_workspace[WorkspaceT: BaseWorkspace](self, btn: WorkspaceToolButton[WorkspaceT]) -> None:
        old_index = self.nav_container.buttons.index(btn)
        workspace_type = type(btn.workspace)

        self.setUpdatesEnabled(False)
        self.button_group.blockSignals(True)

        try:
            if not self.delete_workspace(btn):
                return
            new_btn = self.add_workspace(workspace_type)

            self.nav_container.move_button(new_btn, old_index)
        finally:
            self.button_group.blockSignals(False)
            self.setUpdatesEnabled(True)
            self.update()

    def connect_workspace(self, workspace: BaseWorkspace) -> None:
        if isinstance(workspace, LoaderWorkspace):
            self.status_widget.connect_workspace(workspace)
        else:
            self.status_widget.clear()
            self.status_widget.set_ready()

        self._connected_workspace = workspace
        workspace.on_connected()

    def disconnect_workspace(self) -> None:
        if (workspace := self._connected_workspace) is None:
            return

        if isinstance(workspace, LoaderWorkspace):
            self.status_widget.disconnect_workspace(workspace)

        workspace.on_disconnected()
        self._connected_workspace = None

    def update_connection(self, workspace: BaseWorkspace) -> None:
        self.disconnect_workspace()
        self.connect_workspace(workspace)

        if isinstance(workspace, LoaderWorkspace) and workspace.outputs_manager.current_voutput:
            workspace._emit_output_info()

    def _disconnect_workspace_notifications(self, wk: BaseWorkspace) -> None:
        if wk not in self._notification_connected:
            return
        self._notification_connected.discard(wk)
        if isinstance(wk, LoaderWorkspace):
            wk.notificationRequested.disconnect(self.notification_manager.notify)
            wk.plugin_controller.statusMessage.disconnect(self.notification_manager.notify_message)
            wk.plugin_controller.notificationRequested.disconnect(self.notification_manager.notify)
            wk.playback.notificationRequested.disconnect(self.notification_manager.notify)

    def _unregister_policy_if_idle(self) -> None:
        if not self.nav_container.buttons and not self._pending_disposals and self._teardown_track.is_idle:
            unregister_policy()

    def _update_notifications_paused(self) -> None:
        self.notification_manager.set_paused(not self.isActiveWindow() or self.isMinimized())

    def _save_geometry(self) -> None:
        # For maximized windows, use normalGeometry to get the unmaximized dimensions
        # For normal windows, use pos() and size() to avoid frame coordinate issues that cause drift
        # on multi-monitor setups. (Like mine :))
        is_max = self.isMaximized()

        if is_max:
            normal_geom = self.normalGeometry()
            x, y = normal_geom.x(), normal_geom.y()
            w, h = normal_geom.width(), normal_geom.height()
        else:
            pos = self.pos()
            size = self.size()
            x, y = pos.x(), pos.y()
            w, h = size.width(), size.height()

        self.settings_manager.global_settings.window_geometry = WindowGeometry(
            x=x,
            y=y,
            width=w,
            height=h,
            is_maximized=is_max,
        )

    def _restore_geometry(self) -> None:
        geom = self.settings_manager.global_settings.window_geometry

        if geom.width is not None and geom.height is not None:
            self.resize(geom.width, geom.height)

        if geom.x is not None and geom.y is not None:
            # Validate that the position is within any available screen
            target_pos = QPoint(geom.x, geom.y)
            is_visible = False

            for screen in QApplication.screens():
                if screen.availableGeometry().contains(target_pos):
                    is_visible = True
                    break

            if is_visible:
                self.move(geom.x, geom.y)
            else:
                # Position is off-screen (monitor disconnected?), center on primary
                logger.debug("Saved position %s is off-screen, centering on primary", target_pos)
                primary = QApplication.primaryScreen()
                if primary:
                    screen_geom = primary.availableGeometry()
                    self.move(
                        screen_geom.x() + (screen_geom.width() - self.width()) // 2,
                        screen_geom.y() + (screen_geom.height() - self.height()) // 2,
                    )

        if geom.is_maximized:
            self.showMaximized()

    # SIGNALS
    @Slot()
    def _on_load_script(self) -> None:
        btn = self.add_workspace(PythonScriptWorkspace)
        btn.workspace.load_btn.click()

    @Slot()
    def _on_load_file(self) -> None:
        btn = self.add_workspace(VideoFileWorkspace)
        btn.workspace.load_btn.click()

    @Slot()
    def _on_open_settings_when_plugins_loaded(self) -> None:
        if not self.plugin_manager.loaded and not self.plugin_manager.load_failed:
            logger.warning("Plugins are still loading...")

        self.plugin_manager.call_when_loaded(self._on_open_settings)

    def _on_open_settings(self) -> None:
        # Get current workspace's script path if available
        dialog = SettingsDialog(
            content
            if isinstance((wk := self.stack.currentWidget()), BaseGenericFileWorkspace)
            and hasattr(wk, "content")
            and isinstance(content := wk.content, PathLike)
            and Path(content).exists()
            else None,
            self,
        )
        dialog.exec()

    def _show_sidebar_context_menu(self, pos: QPoint, btn: WorkspaceToolButton[Any]) -> None:
        menu = QMenu(self)

        reload_action: QAction | None = None
        if isinstance(btn.workspace, LoaderWorkspace):
            reload_action = menu.addAction("Reload")
            reload_action.setShortcut(QKeySequence(ShortcutManager.get_key(ActionID.RELOAD)))
            reload_action.setEnabled(btn.workspace.lifecycle.phase in (Phase.LOADED, Phase.FAILED))

        clear_action = menu.addAction("Clear")
        delete_action = menu.addAction("Delete")

        selected = menu.exec(btn.mapToGlobal(pos))
        menu.deleteLater()

        if not Shiboken.isValid(btn):
            return

        if selected is reload_action and isinstance(btn.workspace, LoaderWorkspace) and Shiboken.isValid(btn.workspace):
            if btn.workspace.stack.currentWidget() is btn.workspace.error_page:
                btn.workspace.reload_btn.click()
            else:
                btn.workspace.reload_content()
        elif selected is clear_action:
            self.clear_workspace(btn)
        elif selected is delete_action:
            self.delete_workspace(btn)

    @Slot(QPoint)
    def _on_sidebar_context_menu_requested(self, pos: QPoint) -> None:
        btn = self.sender()
        if isinstance(btn, WorkspaceToolButton):
            self._show_sidebar_context_menu(pos, btn)

    @Slot()
    def _populate_workspace_menu(self) -> None:
        def populate_wk_menu() -> None:
            self.workspace_submenu.addSeparator()

            for wk_t in self.plugin_manager.workspaces:
                subaction = QAction(wk_t.title, self.workspace_submenu)
                subaction.triggered.connect(partial(self.add_workspace, wk_t))
                self.workspace_submenu.addAction(subaction)

        self.plugin_manager.call_when_loaded(populate_wk_menu)

    def _init_view_tools_settings(self) -> None:
        view_tools = self.settings_manager.global_settings.view_tools

        for dock in self.plugin_manager.tooldocks:
            view_tools.docks.setdefault(dock.identifier, dock.default_visible_as_dock)

        for panel in self.plugin_manager.toolpanels:
            view_tools.panels.setdefault(panel.identifier, panel.default_visible_as_panel)

    def _populate_plugin_menu(
        self,
        menu: QMenu,
        plugins: list[type[WidgetPluginBase[Any, Any]]],
        settings: dict[str, bool],
        callback: Callable[[LoaderWorkspace[Any], str, bool], None],
        default_visible: Callable[[type[WidgetPluginBase[Any, Any]]], bool],
    ) -> None:
        menu.clear()

        for plugin in sorted(plugins, key=lambda p: p.display_name):
            action = QAction(
                plugin.display_name,
                menu,
                checkable=True,
                checked=settings.get(plugin.identifier, default_visible(plugin)),
            )

            @Slot(bool)
            def on_toggled(checked: bool, identifier: str = plugin.identifier) -> None:
                settings[identifier] = checked
                workspace = self.stack.currentWidget()
                if isinstance(workspace, LoaderWorkspace) and workspace.plugins_loaded:
                    callback(workspace, identifier, checked)

            action.toggled.connect(on_toggled)
            menu.addAction(action)

    @Slot()
    def _populate_tooldocks_menu(self) -> None:
        def toggle_dock(wk: LoaderWorkspace[Any], identifier: str, checked: bool) -> None:
            if not wk.dock_toggle_btn.isChecked():
                return
            for dock in wk.docks:
                if dock.objectName() == identifier:
                    dock.setVisible(checked)
                    return

        self.plugin_manager.call_when_loaded(
            lambda: self._populate_plugin_menu(
                self.view_tooldocks_submenu,
                self.plugin_manager.tooldocks,
                self.settings_manager.global_settings.view_tools.docks,
                toggle_dock,
                lambda plugin: plugin.default_visible_as_dock,
            )
        )

    @Slot()
    def _populate_toolpanels_menu(self) -> None:
        def toggle_panel(wk: LoaderWorkspace[Any], identifier: str, checked: bool) -> None:
            tabs = wk.plugin_splitter.plugin_tabs
            for plugin in wk.plugins:
                if plugin.identifier == identifier and (index := tabs.indexOf(plugin)) != -1:
                    tabs.setTabVisible(index, checked)
                    return

        self.plugin_manager.call_when_loaded(
            lambda: self._populate_plugin_menu(
                self.view_toolpanels_submenu,
                self.plugin_manager.toolpanels,
                self.settings_manager.global_settings.view_tools.panels,
                toggle_panel,
                lambda plugin: plugin.default_visible_as_panel,
            )
        )

    @Slot(QAbstractButton)
    def _on_sidebar_button_clicked(self, btn: WorkspaceToolButton[Any]) -> None:
        self.stack.animate_to_widget(btn.workspace)

    @Slot(bool)
    def _on_view_sidebar_action_triggered(self, checked: bool) -> None:
        self.sidebar.setVisible(checked)
        self.settings_manager.global_settings.appearance.sidebar_visible = checked

    @Slot(int)
    def _on_stack_current_changed(self, index: int) -> None:
        old_widget = self.stack.last_widget

        if isinstance(old_widget, BaseWorkspace) and Shiboken.isValid(old_widget):
            old_widget.clear_env_cache_if_alive()

        if index < 0:
            self.stack.last_widget = None
            return

        widget = self.stack.widget(index)

        if isinstance(widget, BaseWorkspace):
            self.update_connection(widget)

        if isinstance(widget, LoaderWorkspace):
            widget.on_shown()

        self.stack.last_widget = widget


class StackedWidget(QStackedWidget):
    ANIMATION_DURATION = 150

    def __init__(self, /, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        self.last_widget: QWidget | None = self.currentWidget()
        self._animation: QPropertyAnimation | None = None
        self._overlay: QLabel | None = None
        self.animations_enabled = True

    @override
    def removeWidget(self, widget: QWidget) -> None:
        if widget is self.last_widget:
            self.last_widget = None
        super().removeWidget(widget)

    def animate_to_widget(self, widget: QWidget, *, animated: bool = True) -> None:
        if (current := self.currentWidget()) is widget or widget is None or current is None:
            return

        if not animated or not self.animations_enabled:
            self.setCurrentWidget(widget)
            return

        if self._animation is not None and self._animation.state() == QPropertyAnimation.State.Running:
            self._animation.stop()
            self._finish_animation()

        # Grab screenshot of current widget
        pixmap = current.grab()

        # Switch to new widget immediately (underneath the overlay)
        self.setCurrentWidget(widget)

        # Create overlay label with the screenshot
        self._overlay = QLabel(self)
        self._overlay.setPixmap(pixmap)
        self._overlay.setGeometry(self.rect())
        self._overlay.raise_()
        self._overlay.show()

        effect = QGraphicsOpacityEffect(self._overlay)
        self._overlay.setGraphicsEffect(effect)
        effect.setOpacity(1.0)

        # Create fade-out animation for overlay
        self._animation = QPropertyAnimation(effect, b"opacity", self)
        self._animation.setDuration(self.ANIMATION_DURATION)
        self._animation.setStartValue(1.0)
        self._animation.setEndValue(0.0)
        self._animation.setEasingCurve(QEasingCurve.Type.OutQuad)
        self._animation.finished.connect(self._finish_animation)
        self._animation.start()

    @contextmanager
    def disable_animation(self) -> Generator[None]:
        self.animations_enabled = False
        try:
            yield
        finally:
            self.animations_enabled = True

    @Slot()
    def _finish_animation(self) -> None:
        if self._overlay is not None:
            self._overlay.deleteLater()
            self._overlay = None

        self._animation = None


DRAG_MIME_TYPE = "application/x-workspace-button"


class DraggableNavContainer(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(8)
        self._layout.setAlignment(Qt.AlignmentFlag.AlignTop)

        self.buttons = list[WorkspaceToolButton[Any]]()
        self._drop_index = -1
        self.setAcceptDrops(True)

        # Drop indicator line
        self._drop_indicator = QFrame(self)
        self._drop_indicator.setFrameShape(QFrame.Shape.HLine)
        self._drop_indicator.setStyleSheet("background-color: palette(accent); min-height: 2px; max-height: 2px;")
        self._drop_indicator.hide()

    @override
    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasFormat(DRAG_MIME_TYPE):
            event.acceptProposedAction()

    @override
    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        if event.mimeData().hasFormat(DRAG_MIME_TYPE):
            self._drop_index = self._get_drop_index(int(event.position().y()))
            self._update_drop_indicator(self._drop_index)
            event.acceptProposedAction()

    @override
    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:
        self._drop_indicator.hide()
        self._drop_index = -1

    @override
    def dropEvent(self, event: QDropEvent) -> None:
        self._drop_indicator.hide()

        if not event.mimeData().hasFormat(DRAG_MIME_TYPE):
            return

        source = cast(WorkspaceToolButton[Any], event.source())

        if source not in self.buttons:
            return

        old_index = self.buttons.index(source)
        new_index = self._drop_index if self._drop_index <= old_index else self._drop_index - 1

        if 0 <= new_index < len(self.buttons) and new_index != old_index:
            self.move_button(source, new_index)

        self._drop_index = -1
        event.acceptProposedAction()

    def add_button(self, btn: WorkspaceToolButton[Any]) -> None:
        self.buttons.append(btn)
        self._layout.addWidget(btn)

    def remove_button(self, btn: WorkspaceToolButton[Any]) -> None:
        if btn in self.buttons:
            self.buttons.remove(btn)
            self._layout.removeWidget(btn)

    def move_button(self, btn: WorkspaceToolButton[Any], new_index: int) -> None:
        if btn not in self.buttons or self.buttons.index(btn) == new_index:
            return

        self.buttons.remove(btn)
        self.buttons.insert(new_index, btn)
        self._layout.removeWidget(btn)
        self._layout.insertWidget(new_index, btn)

    def _get_drop_index(self, pos_y: int) -> int:
        for i, btn in enumerate(self.buttons):
            if pos_y < btn.y() + btn.height() // 2:
                return i
        return len(self.buttons)

    def _update_drop_indicator(self, index: int) -> None:
        if index < 0 or not self.buttons:
            self._drop_indicator.hide()
            return

        target = self.buttons[min(index, len(self.buttons) - 1)]
        y_pos = target.y() - 4 if index < len(self.buttons) else target.y() + target.height() + 2

        self._drop_indicator.setGeometry(0, y_pos, self.width(), 2)
        self._drop_indicator.show()
        self._drop_indicator.raise_()


class WorkspaceToolButton[WorkspaceT: BaseWorkspace](QToolButton, IconReloadMixin):
    ICON_SIZE = QSize(30, 30)

    def __init__(self, /, parent: QWidget, title: str, workspace: WorkspaceT) -> None:
        super().__init__(parent)
        self.workspace: WorkspaceT = workspace

        self._set_icon()
        self.setIconSize(self.ICON_SIZE)
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self.setCheckable(True)
        self.setAutoRaise(True)
        self.setToolTip(title)
        self.setFixedSize(56, 56)

        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)

        self.register_icon_callback(self._set_icon)

        # Drag tracking
        self._drag_start_pos: QPoint | None = None

    @override
    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_start_pos = event.position().toPoint()
        super().mousePressEvent(event)

    @override
    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if (
            self._drag_start_pos is not None
            and event.buttons() & Qt.MouseButton.LeftButton
            and (event.position().toPoint() - self._drag_start_pos).manhattanLength() >= 10
        ):
            self._drag_start_pos = None
            drag = QDrag(self)
            mime_data = QMimeData()
            mime_data.setData(DRAG_MIME_TYPE, b"")
            drag.setMimeData(mime_data)
            drag.setPixmap(self.grab())
            drag.setHotSpot(QPoint(self.width() // 2, self.height() // 2))
            drag.exec(Qt.DropAction.MoveAction)
        else:
            super().mouseMoveEvent(event)

    @override
    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._drag_start_pos = None
        super().mouseReleaseEvent(event)

    def _set_icon(self) -> None:
        if Shiboken.isValid(self.workspace):
            self.setIcon(self._make_icon(self.workspace))

    def _make_icon(self, workspace: BaseWorkspace) -> QIcon:
        palette = self.palette()
        on_role = self.get_on_color_role()
        icons = {
            (QIcon.Mode.Normal, QIcon.State.Off): (workspace.icon, palette.color(QPalette.ColorRole.Accent)),
            (QIcon.Mode.Normal, QIcon.State.On): (workspace.icon, palette.color(on_role)),
            (QIcon.Mode.Active, QIcon.State.Off): (workspace.icon, palette.color(QPalette.ColorRole.Accent)),
            (QIcon.Mode.Active, QIcon.State.On): (workspace.icon, palette.color(on_role)),
            (QIcon.Mode.Disabled, QIcon.State.Off): (workspace.icon, palette.color(QPalette.ColorRole.Accent)),
            (QIcon.Mode.Disabled, QIcon.State.On): (workspace.icon, palette.color(on_role)),
        }

        return self.make_icon(icons, size=self.ICON_SIZE)
