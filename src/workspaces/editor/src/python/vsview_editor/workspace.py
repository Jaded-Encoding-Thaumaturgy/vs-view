from __future__ import annotations

import html
import linecache
import subprocess
from collections.abc import Sequence
from enum import StrEnum
from logging import getLogger
from pathlib import Path
from typing import Any, Literal, Self, assert_never, override
from uuid import uuid4

from jetpytools import SPath, fallback
from PySide6.QtCore import QSize, Qt, QTimer, QUrl, QUrlQuery, Signal, Slot
from PySide6.QtGui import QDragEnterEvent, QDragMoveEvent, QDropEvent, QPalette, QShowEvent
from PySide6.QtWidgets import (
    QDockWidget,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QSizePolicy,
    QTabWidget,
    QToolBar,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import Shiboken
from vsengine import UnifiedFuture

from vsview.api import (
    ActionDefinition,
    IconName,
    IconReloadMixin,
    PluginAPI,
    PluginSettings,
    run_in_background,
    run_in_loop,
)
from vsview.api._helpers import output_metadata
from vsview.api.workspace import PluginWorkspace
from vsview.app.plugins.manager import PluginManager
from vsview.app.settings import SettingsManager
from vsview.app.utils import atomic_write
from vsview.app.workspace import BaseGenericFileWorkspace, LoadResult, Phase, VSEngineWorkspace, get_default_script
from vsview.env import getenv_bool
from vsview.vsenv import QtEventLoop, create_environment

from .console import GlobalConsoleHub
from .lsp import DEV_SERVER_ORIGIN, LSP_PYREFLY_CONFIG, LSPProcessManager
from .settings import GlobalSettings, LocalSettings
from .stubs import get_stubs_dir
from .utils import ContentPath, WorkspaceUri, disk_stamp, extract_supported_script_files, find_ruff
from .web import (
    ApplyFormatPayload,
    JsToPyCommand,
    MonacoEditorWidget,
    OpenTabPayload,
    PyToJsCommand,
    TabInfo,
    TabSavedPayload,
)

logger = getLogger(__name__)


class MonacoEditorDock(QDockWidget, IconReloadMixin):
    # Resolve the dist directory relative to this module
    WEB_DIST_DIR = Path(__file__).parent / "web_dist"
    INDEX_PATH = WEB_DIST_DIR / "index.html"

    DEFAULT_SCRIPT_URI = "file:///workspace/script.py"

    ICON_SIZE = QSize(22, 22)
    ICON_COLOR = QPalette.ColorRole.ToolTipText

    runClicked = Signal()
    mainFileChanged = Signal(object)
    statusSavingScriptStarted = Signal(str)
    statusSavingScriptFinished = Signal(str)
    statusSavingScriptErrored = Signal(str)

    def __init__(
        self,
        parent: QWidget,
        loop: QtEventLoop,
        api: PluginAPI,
        settings: PluginSettings[GlobalSettings, LocalSettings],
    ) -> None:
        super().__init__("Code Editor", parent)
        self.setFeatures(
            QDockWidget.DockWidgetFeature.DockWidgetMovable | QDockWidget.DockWidgetFeature.DockWidgetFloatable
        )
        self.setObjectName(self.__class__.__name__)
        self.setAcceptDrops(True)
        self.loop = loop
        self.api = api
        self.settings = settings

        self._active_filepath: Path | None = None
        self._active_tab_uri: str | None = None
        self._main_filepath: Path | None = None
        self._main_tab_uri: str | None = None
        self._default_content = get_default_script().replace("\r\n", "\n")
        self._open_tabs = list[TabInfo]()
        self._disk_stamps = dict[Path, tuple[int, int]]()

        self.editor = MonacoEditorWidget(self)
        self.editor.bridge.webReady.connect(self._on_editor_ready)
        self.editor.bridge.commandReceived.connect(self._on_command_received)
        self.editor.filesDropped.connect(self.open_files)

        query = QUrlQuery()
        query.addQueryItem("initialTheme", QUrl.toPercentEncoding(self.settings.global_.options.theme).toStdString())
        query.addQueryItem("windowColorRole", self.palette().color(QPalette.ColorRole.Window).name())
        query.addQueryItem("windowTextRole", self.palette().color(QPalette.ColorRole.WindowText).name())
        query.addQueryItem("accentColor", self.palette().color(QPalette.ColorRole.Accent).name())

        if getenv_bool("VSVIEW_EDITOR_DEV"):
            url = QUrl(DEV_SERVER_ORIGIN)
        elif MonacoEditorDock.INDEX_PATH.is_file():
            url = QUrl.fromLocalFile(MonacoEditorDock.INDEX_PATH)
        else:
            self.api.notify(
                f"The editor frontend is not built: {MonacoEditorDock.INDEX_PATH} is missing",
                "error",
                title="Editor",
            )
            self.editor.setHtml(
                "<h3>The editor frontend is not built.</h3>"
                f"<p><code>{html.escape(str(MonacoEditorDock.INDEX_PATH))}</code> is missing.</p>"
            )
            url = None

        if url is not None:
            url.setQuery(query)
            self.editor.load(url)

        # Initialize LSP Process Manager
        self.lsp_manager = LSPProcessManager(self, self.api)

        container = QWidget(self)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(4)

        self.toolbar = QToolBar(self, movable=False)

        # File Group
        self.new_btn = self.make_tool_button(
            IconName.FILE_PLUS,
            "New Script",
            self,
            icon_size=self.ICON_SIZE,
            color_role=self.ICON_COLOR,
        )
        self.new_btn.clicked.connect(self._on_new_clicked)

        self.open_btn = self.make_tool_button(
            IconName.FILE_IMPORT,
            "Open Script",
            self,
            icon_size=self.ICON_SIZE,
            color_role=self.ICON_COLOR,
        )
        self.open_btn.clicked.connect(self._on_open_clicked)

        self.save_btn = self.make_tool_button(
            IconName.SAVE,
            "Save Script",
            self,
            icon_size=self.ICON_SIZE,
            color_role=self.ICON_COLOR,
        )
        self.save_btn.clicked.connect(lambda: self.editor.bridge.dispatch(PyToJsCommand.TRIGGER_SAVE))

        self.save_as_btn = self.make_tool_button(
            IconName.FILE_EXPORT,
            "Save Script As...",
            self,
            icon_size=self.ICON_SIZE,
            color_role=self.ICON_COLOR,
        )
        self.save_as_btn.clicked.connect(lambda: self.editor.bridge.dispatch(PyToJsCommand.TRIGGER_SAVE_AS))

        # Code Tools Group
        self.format_btn = self.make_tool_button(
            IconName.BRACKETS_ANGLE,
            "Format Code (Ruff)",
            self,
            icon_size=self.ICON_SIZE,
            color_role=self.ICON_COLOR,
        )
        self.format_btn.clicked.connect(lambda: self.editor.bridge.dispatch(PyToJsCommand.TRIGGER_FORMAT))

        self.wrap_btn = self.make_tool_button(
            IconName.TEXT_ALIGN_LEFT,
            "Toggle Word Wrap",
            self,
            icon_size=self.ICON_SIZE,
            color_role=self.ICON_COLOR,
        )
        self.wrap_btn.clicked.connect(lambda: self.editor.bridge.dispatch(PyToJsCommand.TOGGLE_WORD_WRAP))

        self.console_btn = self.make_tool_button(
            IconName.TERMINAL,
            "Toggle Console",
            self,
            icon_size=self.ICON_SIZE,
            color_role=self.ICON_COLOR,
        )
        self.console_btn.clicked.connect(lambda: self.editor.bridge.dispatch(PyToJsCommand.CONSOLE_TOGGLE))

        # Execution Group
        self.run_btn = self.make_tool_button(
            IconName.PLAY,
            "Run script",
            self,
            icon_size=self.ICON_SIZE,
            color_role=self.ICON_COLOR,
        )
        self.run_btn.clicked.connect(lambda: self.editor.bridge.dispatch(PyToJsCommand.TRIGGER_RUN))

        self.toolbar.addWidget(self.new_btn)
        self.toolbar.addWidget(self.open_btn)
        self.toolbar.addWidget(self.save_btn)
        self.toolbar.addWidget(self.save_as_btn)

        spacer1 = QWidget(self.toolbar)
        spacer1.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.toolbar.addWidget(spacer1)

        self.toolbar.addWidget(self.format_btn)
        self.toolbar.addWidget(self.wrap_btn)
        self.toolbar.addWidget(self.console_btn)

        spacer2 = QWidget(self.toolbar)
        spacer2.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.toolbar.addWidget(spacer2)

        self.toolbar.addWidget(self.run_btn)

        layout.addWidget(self.toolbar, 0)
        layout.addWidget(self.editor, 1)

        status_bar = QWidget(self)
        status_layout = QHBoxLayout(status_bar)
        status_layout.setContentsMargins(4, 2, 4, 2)
        status_layout.addStretch()

        self.cursor_label = QLabel("Ln 1, Col 1", status_bar)
        self.cursor_label.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")
        status_layout.addWidget(self.cursor_label)

        layout.addWidget(status_bar, 0)
        self.setWidget(container)

        self._setup_shortcuts()

    def _setup_shortcuts(self) -> None:
        self.api.register_shortcut(EditorShortcut.NEW_SCRIPT.definition, self.new_btn.click, self)
        self.api.register_shortcut(EditorShortcut.OPEN_SCRIPT.definition, self.open_btn.click, self)
        self.api.register_shortcut(EditorShortcut.SAVE_SCRIPT.definition, self.save_btn.click, self)
        self.api.register_shortcut(EditorShortcut.SAVE_SCRIPT_AS.definition, self.save_as_btn.click, self)
        self.api.register_shortcut(EditorShortcut.FORMAT_DOCUMENT.definition, self.format_btn.click, self)
        self.api.register_shortcut(EditorShortcut.TOGGLE_WORD_WRAP.definition, self.wrap_btn.click, self)
        self.api.register_shortcut(EditorShortcut.TOGGLE_CONSOLE.definition, self.console_btn.click, self)
        self.api.register_shortcut(EditorShortcut.RUN_SCRIPT.definition, self.run_btn.click, self)
        self.api.register_shortcut(
            EditorShortcut.GENERATE_STUBS.definition, lambda: self._generate_stubs(force=True), self
        )
        self.api.register_shortcut(EditorShortcut.RESTART_LSP.definition, self.restart_lsp, self)

    @override
    def deleteLater(self) -> None:
        GlobalConsoleHub.unregister(self.editor.bridge)
        return super().deleteLater()

    @override
    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if extract_supported_script_files(event.mimeData()):
            event.acceptProposedAction()
            return
        event.ignore()

    @override
    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        if extract_supported_script_files(event.mimeData()):
            event.acceptProposedAction()
            return
        event.ignore()

    @override
    def dropEvent(self, event: QDropEvent) -> None:
        if files := extract_supported_script_files(event.mimeData()):
            event.acceptProposedAction()
            self.open_files(files)
            return
        event.ignore()

    @property
    def main_filepath(self) -> Path | None:
        return self._main_filepath

    @property
    def active_filepath(self) -> Path | None:
        return self._active_filepath

    @property
    def active_tab_uri(self) -> str | None:
        return self._active_tab_uri

    @property
    def main_tab_uri(self) -> str | None:
        return self._main_tab_uri

    @property
    def default_content(self) -> str:
        return self._default_content

    @property
    def open_tabs(self) -> Sequence[TabInfo]:
        return tuple(self._open_tabs)

    @property
    def dirty_tabs(self) -> list[TabInfo]:
        return [t for t in self._open_tabs if t.get("isDirty", False)]

    def open_file(self, filepath: Path) -> bool:
        try:
            with (resolved := filepath.resolve()).open(encoding="utf-8", newline="") as f:
                content = f.read()
        except Exception as e:  # ruff: ignore[catch-exception-or-base-exception]
            self.api.notify(f"Error opening script {filepath}: {e}", "error", title="Editor", exc_info=True)
            return False

        uri = resolved.as_uri()

        replace_tab = self._get_replaceable_default_tab()
        is_main = replace_tab["isMain"] if replace_tab else False

        payload: OpenTabPayload = {"uri": uri, "content": content, "language": "python", "isMain": is_main}
        if replace_tab:
            payload["replaceUri"] = replace_tab["uri"]
            self._open_tabs = [t for t in self._open_tabs if t is not replace_tab]

        self._active_filepath = resolved
        self._active_tab_uri = uri

        self.editor.bridge.dispatch(PyToJsCommand.OPEN_TAB, payload)

        existing = self._find_tab(uri)
        if not (existing and existing.get("isDirty", False)):
            self._record_disk_stamp(resolved)
        if existing:
            if not existing.get("isDirty", False):
                existing["content"] = content
            if is_main:
                existing["isMain"] = True
        else:
            self._open_tabs.append(
                TabInfo(
                    uri=uri,
                    title=resolved.name,
                    isMain=is_main,
                    isDirty=False,
                    language="python",
                    content=content,
                )
            )
        return True

    def save_script(
        self,
        filepath: Path,
        content: str,
        tab_uri: str | None = None,
        version_id: int | None = None,
    ) -> UnifiedFuture[Path]:
        old_uri = tab_uri or self._active_tab_uri or filepath.resolve().as_uri()
        self.statusSavingScriptStarted.emit("Saving script...")

        def on_saved(filepath: Path, old_uri: str) -> None:
            if not Shiboken.isValid(self):
                return

            if self._active_tab_uri in (None, old_uri):
                self._active_filepath = filepath
                self._active_tab_uri = filepath.as_uri()

            self._record_disk_stamp(filepath.resolve())
            self.statusSavingScriptFinished.emit("Saved")
            payload: TabSavedPayload = {"uri": filepath.as_uri(), "oldUri": old_uri}
            if version_id is not None:
                payload["versionId"] = version_id
            self.editor.bridge.dispatch(PyToJsCommand.TAB_SAVED, payload)

        def on_failed(filepath: Path, exc: BaseException | None = None) -> None:
            if exc is not None:
                self.api.notify(f"Error saving script to {filepath}: {exc}", "error", title="Editor", exc_info=exc)

            if not Shiboken.isValid(self):
                return

            self.statusSavingScriptErrored.emit("Error while saving script")

        future = self._write_script(filepath, content)
        future.then(
            lambda saved_path: on_saved(saved_path, old_uri),
            lambda exc: on_failed(filepath, exc),
            cancel_cb=lambda: on_failed(filepath),
        )
        return future

    @Slot()
    def restart_lsp(self) -> None:
        self._send_pyrefly_settings()
        script_dir = self._active_filepath.parent if self._active_filepath else Path.cwd()
        port = self.lsp_manager.restart_server(config=LSP_PYREFLY_CONFIG, workspace_dir=script_dir)
        if port > 0:
            self.editor.bridge.dispatch(
                PyToJsCommand.LSP_CONNECT,
                LSP_PYREFLY_CONFIG.to_payload(port, self.lsp_manager.servers[LSP_PYREFLY_CONFIG.id].url_path),
            )

    @Slot()
    def _on_editor_ready(self) -> None:
        """Initialize script and start LSP bridge when Monaco is ready."""
        if self._open_tabs:
            for i, tab in enumerate(self._open_tabs):
                payload: OpenTabPayload = {
                    "uri": tab["uri"],
                    "content": tab.get("content", ""),
                    "language": tab.get("language", "python"),
                    "isMain": tab.get("isMain", False),
                }
                if i == 0 and tab["uri"] != self.DEFAULT_SCRIPT_URI:
                    payload["replaceUri"] = self.DEFAULT_SCRIPT_URI
                self.editor.bridge.dispatch(PyToJsCommand.OPEN_TAB, payload)
            if self._active_tab_uri:
                self.editor.bridge.dispatch(PyToJsCommand.SELECT_TAB, {"uri": self._active_tab_uri})
        else:
            self.editor.bridge.dispatch(
                PyToJsCommand.OPEN_TAB,
                {
                    "uri": self.DEFAULT_SCRIPT_URI,
                    "content": self._default_content,
                    "language": "python",
                    "isMain": True,
                },
            )
            logger.debug("Default script loaded into Monaco editor")

        self._on_settings_changed()
        self._generate_stubs(force=False)
        self.restart_lsp()

    @Slot(str, dict)
    def _on_command_received(self, command: JsToPyCommand, payload: dict[str, Any]) -> None:
        match command:
            case JsToPyCommand.MAIN_CONTENT_CHANGED | JsToPyCommand.COPY_TO_CLIPBOARD:
                ...
            case JsToPyCommand.CURSOR_POSITION_CHANGED:
                self._on_cursor_changed(int(payload["line"]), int(payload["column"]))
            case JsToPyCommand.ACTIVE_TAB_CHANGED:
                self._on_tab_changed(str(payload["uri"]), "active")
            case JsToPyCommand.MAIN_TAB_CHANGED:
                self._on_tab_changed(str(payload["uri"]), "main")
            case JsToPyCommand.TAB_STATE_CHANGED:
                if isinstance(tabs := payload["tabs"], list):
                    self._on_tab_state_changed(tabs)
            case JsToPyCommand.SAVE_REQUESTED:
                self._on_save_clicked(payload["content"], payload["uri"], payload["versionId"])
            case JsToPyCommand.SAVE_AS_REQUESTED:
                self._on_save_as_clicked(payload["content"], payload["uri"], payload["versionId"])
            case JsToPyCommand.FORMAT_REQUESTED:
                self._on_format_clicked(payload["content"], payload["uri"], payload["versionId"])
            case JsToPyCommand.RUN_REQUESTED:
                self.runClicked.emit()
            case JsToPyCommand.GENERATE_STUBS_REQUESTED:
                self._generate_stubs(force=True)
            case JsToPyCommand.RESTART_LSP_REQUESTED:
                self.restart_lsp()
            case JsToPyCommand.CONSOLE_RESIZED:
                self._on_console_resized(int(payload["cols"]))
            case _:
                assert_never(command)

    def _on_cursor_changed(self, line: int, col: int) -> None:
        self.cursor_label.setText(f"Ln {line}, Col {col}")

    def _on_tab_state_changed(self, tabs: list[TabInfo]) -> None:
        # Update the known dicts in place: confirm_close holds them while its dialog lets new state arrive.
        previous = {tab["uri"]: tab for tab in self._open_tabs}
        for tab in tabs:
            if (old := previous.get(tab["uri"])) is not None:
                old.update(tab)
        self._open_tabs = [previous.get(tab["uri"], tab) for tab in tabs]

    def _on_tab_changed(self, uri: str, kind: Literal["active", "main"]) -> None:
        setattr(self, f"_{kind}_tab_uri", uri or None)
        if not uri:
            setattr(self, f"_{kind}_filepath", None)
        else:
            if local_path := WorkspaceUri(uri).local_path:
                setattr(self, f"_{kind}_filepath", local_path)
            else:
                setattr(self, f"_{kind}_filepath", None)

        if kind == "main":
            self.mainFileChanged.emit(self._main_filepath)

    def _on_save_clicked(self, content: str, tab_uri: str, version_id: int) -> None:
        if filepath := WorkspaceUri(tab_uri).local_path:
            if self.confirm_overwrite(filepath):
                self.save_script(filepath, content, tab_uri, version_id)
        else:
            self._on_save_as_clicked(content, tab_uri, version_id)

    def _on_save_as_clicked(self, content: str, tab_uri: str, version_id: int) -> None:
        filepath, _ = QFileDialog.getSaveFileName(
            self,
            "Save Script",
            "",
            "VapourSynth Script (*.vpy);;All Files (*)",
        )
        if filepath and self.confirm_overwrite(Path(filepath)):
            self.save_script(Path(filepath), content, tab_uri, version_id)

    def _on_format_clicked(self, content: str, tab_uri: str, version_id: int) -> None:
        self.format_btn.setDisabled(True)

        if not (ruff_binary := find_ruff()):
            self.api.notify("ruff executable not found; cannot format the document", "error", title="Editor")
            self.format_btn.setEnabled(True)
            return

        @run_in_background(name="RuffFormat", owner=self)
        def run_ruff() -> None:
            res = subprocess.run(
                [ruff_binary, "format", "-"],
                input=content.encode("utf-8"),
                capture_output=True,
                check=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )

            if (formatted := res.stdout.decode("utf-8")) and formatted != content:
                payload: ApplyFormatPayload = {"uri": tab_uri, "versionId": version_id, "text": formatted}
                self.loop.from_thread(self.editor.bridge.dispatch, PyToJsCommand.APPLY_FORMAT, payload).result(1.0)
                logger.debug("Formatted with Ruff")

        (
            run_ruff()
            .catch(lambda e: self.api.notify(f"Error formatting code: {e}", "error", title="Editor", exc_info=e))
            .add_loop_callback(lambda _: self.format_btn.setEnabled(True))
        )

    @Slot()
    def _on_new_clicked(self) -> None:
        self._active_filepath = None
        self.editor.bridge.dispatch(
            PyToJsCommand.OPEN_TAB,
            {
                "uri": f"file:///workspace/untitled_{uuid4().hex[:4]}.py",
                "content": get_default_script(),
                "language": "python",
                "isMain": False,
            },
        )

    @Slot(list)
    def open_files(self, filepaths: Sequence[Path]) -> None:
        """Open multiple script files in editor tabs."""
        for path in filepaths:
            self.open_file(path)

    @Slot()
    def _on_open_clicked(self) -> None:
        filepath, _ = QFileDialog.getOpenFileName(
            self,
            "Open VapourSynth Script",
            "",
            "VapourSynth Script (*.vpy *.py);;All Files (*)",
        )
        if filepath:
            self.open_file(Path(filepath))

    def confirm_overwrite(self, filepath: Path) -> bool:
        """Ask before saving over a file that another program changed since the editor opened or last saved it."""
        resolved = filepath.resolve()
        known = self._disk_stamps.get(resolved)
        if known is None or (current := disk_stamp(resolved)) is None or current == known:
            return True

        reply = QMessageBox.warning(
            self,
            "File Changed on Disk",
            f"'{resolved.name}' was changed by another program since it was opened or last saved.\n\n"
            "Save anyway and overwrite those changes?",
            QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        return reply == QMessageBox.StandardButton.Save

    @run_in_background(name="SaveScript")
    def _write_script(self, filepath: Path, content: str) -> Path:
        atomic_write(filepath, content, newline="")
        return filepath.resolve()

    def _on_console_resized(self, width: int) -> None:
        GlobalConsoleHub.set_width(self.editor.bridge, width)

    @Slot()
    def _on_settings_changed(self) -> None:
        self._send_pyrefly_settings()
        self._send_editor_options()
        self.editor.bridge.dispatch(PyToJsCommand.SET_THEME, {"theme": self.settings.global_.options.theme})

    @run_in_background(name="GenerateStubs")
    def _generate_stubs(self, force: bool = False) -> None:
        stubs_dir = get_stubs_dir()
        stub_file = stubs_dir / "vapoursynth" / "__init__.pyi"

        if force or not stub_file.exists():
            stubs_dir.mkdir(parents=True, exist_ok=True)
            try:
                logger.debug("Generating VapourSynth stubs at %s...", stub_file)
                with create_environment() as env, env.use():
                    from vsstubs import output_stubs

                    output_stubs(input_file=None, output=stub_file)
                logger.debug("VapourSynth stubs generated successfully.")
            except Exception as e:  # ruff: ignore[catch-exception-or-base-exception]
                self.api.notify(f"Failed to generate VapourSynth stubs: {e}", "error", title="Editor", exc_info=True)

        self.loop.from_thread(self._send_pyrefly_settings)

    def _send_pyrefly_settings(self) -> None:
        settings = self.settings.global_.pyrefly
        if (stubs_path := get_stubs_dir()) not in settings.extra_search_paths:
            settings.extra_search_paths = [*settings.extra_search_paths, stubs_path]

        self.editor.bridge.dispatch(
            PyToJsCommand.UPDATE_LSP_SETTINGS,
            {"section": "pyrefly", "settingsJson": settings.model_dump_json(by_alias=True)},
        )

    def _send_editor_options(self) -> None:
        self.editor.bridge.dispatch(
            PyToJsCommand.UPDATE_OPTIONS,
            {"optionsJson": self.settings.global_.options.model_dump_json(by_alias=True)},
        )

    def _record_disk_stamp(self, resolved: Path) -> None:
        if (stamp := disk_stamp(resolved)) is not None:
            self._disk_stamps[resolved] = stamp
        else:
            self._disk_stamps.pop(resolved, None)

    def _is_default_tab(self, tab: TabInfo) -> bool:
        if tab.get("uri") != self.DEFAULT_SCRIPT_URI or tab.get("isDirty", False):
            return False
        if content := tab.get("content"):
            return content.replace("\r\n", "\n") == self._default_content
        return True

    def _find_tab(self, uri: str) -> TabInfo | None:
        target_path = WorkspaceUri(uri).local_path
        for tab in self._open_tabs:
            tab_uri = tab.get("uri", "")
            if target_path is not None:
                if (p := WorkspaceUri(tab_uri).local_path) is not None and p.resolve() == target_path.resolve():
                    return tab
            elif tab_uri == uri:
                return tab
        return None

    def _get_replaceable_default_tab(self) -> TabInfo | None:
        if len(self._open_tabs) == 1 and self._is_default_tab(self._open_tabs[0]):
            return self._open_tabs[0]

        if self._active_tab_uri:
            for tab in self._open_tabs:
                if tab.get("uri") == self._active_tab_uri and self._is_default_tab(tab):
                    return tab
        return None


class EditorShortcut(StrEnum):
    definition: ActionDefinition

    NEW_SCRIPT = "new_script", "New Script", "Ctrl+N"
    OPEN_SCRIPT = "open_script", "Open Script", "Ctrl+O"
    SAVE_SCRIPT = "save_script", "Save Script", "Ctrl+S"
    SAVE_SCRIPT_AS = "save_script_as", "Save Script As...", "Ctrl+Shift+S"
    FORMAT_DOCUMENT = "format_document", "Format Document", "Shift+Alt+F"
    TOGGLE_WORD_WRAP = "toggle_word_wrap", "Toggle Word Wrap", "Alt+Z"
    TOGGLE_CONSOLE = "toggle_console", "Toggle Console", "Ctrl+`"
    RUN_SCRIPT = "run_script", "Run Script", "F5"
    GENERATE_STUBS = "generate_stubs", "Generate Stubs", ""
    RESTART_LSP = "restart_lsp", "Restart Language Server", ""
    FOCUS_CODE_EDITOR = "focus_code_editor", "Focus Code Editor", "Ctrl+F1"
    FOCUS_PREVIEW = "focus_preview", "Focus Preview", "Ctrl+F2"

    def __new__(cls, value: str, label: str, default_key: str = "") -> Self:
        obj = str.__new__(cls, value)
        obj._value_ = value
        obj.definition = ActionDefinition(f"jet_vsview_editor.{value}", label, default_key)
        return obj


class StackDock(QDockWidget):
    """QDockWidget containing the workspace stack (video preview & controls)."""

    def __init__(self, parent: QWidget, stack: QWidget) -> None:
        super().__init__("Preview", parent)
        self.setFeatures(
            QDockWidget.DockWidgetFeature.DockWidgetMovable | QDockWidget.DockWidgetFeature.DockWidgetFloatable
        )
        self.setObjectName(self.__class__.__name__)
        container = QFrame(self, frameShape=QFrame.Shape.StyledPanel, frameShadow=QFrame.Shadow.Sunken)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(stack)
        self.setWidget(container)


class EditorWorkspace(
    BaseGenericFileWorkspace[ContentPath],
    VSEngineWorkspace[ContentPath],
    PluginWorkspace[GlobalSettings, LocalSettings],
):
    """Workspace with a Monaco editor for writing and running VapourSynth scripts."""

    title = "Editor"
    icon = IconName.CODE

    content_type = "code"

    identifier = "jet_vsview_editor"
    display_name = "Editor"

    shortcuts = (
        EditorShortcut.NEW_SCRIPT.definition,
        EditorShortcut.OPEN_SCRIPT.definition,
        EditorShortcut.SAVE_SCRIPT.definition,
        EditorShortcut.SAVE_SCRIPT_AS.definition,
        EditorShortcut.FORMAT_DOCUMENT.definition,
        EditorShortcut.TOGGLE_WORD_WRAP.definition,
        EditorShortcut.TOGGLE_CONSOLE.definition,
        EditorShortcut.RUN_SCRIPT.definition,
        EditorShortcut.GENERATE_STUBS.definition,
        EditorShortcut.RESTART_LSP.definition,
        EditorShortcut.FOCUS_CODE_EDITOR.definition,
        EditorShortcut.FOCUS_PREVIEW.definition,
    )

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.content = ContentPath(
            get_default_script(),
            (SPath.cwd() / f"<vsview editor {uuid4().hex[:8].upper()}>").to_str(),
        )
        self._pending_reload_code: str | None = None
        self._initial_docks_resized = False
        self._saved_dock_sizes: tuple[int, int] | None = None

        self.tbar.setVisible(False)
        self.content_area.setVisible(False)

        self.setDockNestingEnabled(True)
        self.setTabPosition(Qt.DockWidgetArea.LeftDockWidgetArea, QTabWidget.TabPosition.North)
        self.setTabPosition(Qt.DockWidgetArea.RightDockWidgetArea, QTabWidget.TabPosition.North)
        self.setTabPosition(Qt.DockWidgetArea.TopDockWidgetArea, QTabWidget.TabPosition.North)
        self.setTabPosition(Qt.DockWidgetArea.BottomDockWidgetArea, QTabWidget.TabPosition.North)

        self.code_dock = MonacoEditorDock(self, self.loop, self.api, self.settings)
        self.code_dock.runClicked.connect(self._on_run_clicked)
        self.code_dock.mainFileChanged.connect(self._on_main_file_changed)
        self.code_dock.statusSavingScriptStarted.connect(self.statusLoadingStarted.emit)
        self.code_dock.statusSavingScriptFinished.connect(self.statusLoadingFinished.emit)
        self.code_dock.statusSavingScriptErrored.connect(self.statusLoadingErrored.emit)

        self.stack_dock = StackDock(self, self.stack)

        self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, self.code_dock)
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.stack_dock)

        self._central_widget.hide()

        self.stack.setCurrentWidget(self.loaded_page)

        self.api.register_shortcut(EditorShortcut.FOCUS_CODE_EDITOR.definition, self._focus_code_dock, self)
        self.api.register_shortcut(EditorShortcut.FOCUS_PREVIEW.definition, self._focus_preview_dock, self)
        self.api.globalSettingsChanged.connect(self.code_dock._on_settings_changed)
        self.api.aboutToSaveLocal.connect(self._on_about_to_save_local)

    @property
    @override
    def current_file_path(self) -> Path | None:
        return p if (p := self.code_dock.main_filepath) and p.is_file() else None

    @property
    def _has_run(self) -> bool:
        """Whether a run is loading or loaded. False before the first run and after a failed run."""
        return self.lifecycle.phase not in (Phase.EMPTY, Phase.FAILED)

    @override
    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if not self._initial_docks_resized:
            self._initial_docks_resized = True
            QTimer.singleShot(0, self._apply_default_dock_sizes)

    @override
    def on_teardown_started(self) -> None:
        GlobalConsoleHub.unregister(self.code_dock.editor.bridge)
        self.code_dock.editor.bridge.dispatch(PyToJsCommand.LSP_DISCONNECT)
        self.code_dock.lsp_manager.stop()
        super().on_teardown_started()

    @override
    def on_teardown_finished(self) -> None:
        self.code_dock.deleteLater()
        linecache.cache.pop(self.content.filename, None)
        output_metadata.pop(self.content.filename, None)
        super().on_teardown_finished()

    @property
    @override
    def _script_content(self) -> Any:
        return self.content.code

    @property
    @override
    def _script_kwargs(self) -> dict[str, Any]:
        return {"filename": self.content.filename}

    @override
    def on_connected(self) -> None:
        GlobalConsoleHub.register(self.code_dock.editor.bridge)

    @override
    def on_disconnected(self) -> None:
        GlobalConsoleHub.unregister(self.code_dock.editor.bridge)

    @override
    def confirm_close(self) -> bool:
        if not (tabs := self.code_dock.dirty_tabs):
            return True

        for tab in tabs:
            uri = tab.get("uri", "")
            title = tab.get("title", "Untitled")

            self.code_dock.editor.bridge.dispatch(PyToJsCommand.SELECT_TAB, {"uri": uri})

            reply = QMessageBox.question(
                self,
                "Save Changes?",
                f"'{title}' has unsaved changes. Do you want to save them?",
                QMessageBox.StandardButton.Save
                | QMessageBox.StandardButton.Discard
                | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Save,
            )

            if reply == QMessageBox.StandardButton.Cancel:
                return False

            if reply == QMessageBox.StandardButton.Save:
                if (content := tab.get("content")) is None:
                    QMessageBox.warning(self, "Save Failed", f"'{title}' could not be saved: its text is not known.")
                    return False

                if not (target := WorkspaceUri(uri).local_path):
                    filepath, _ = QFileDialog.getSaveFileName(
                        self,
                        f"Save {title}",
                        "",
                        "VapourSynth Script (*.vpy *.py);;All Files (*)",
                    )
                    if not filepath:
                        return False
                    target = Path(filepath)

                if not self.code_dock.confirm_overwrite(target):
                    return False

                try:
                    self.code_dock.save_script(target, content, uri, tab.get("versionId")).result()
                except (OSError, UnicodeError, ValueError):
                    QMessageBox.warning(
                        self,
                        "Save Failed",
                        f"'{title}' could not be saved to {target}. See the log for details.",
                    )
                    return False

        return True

    @override
    def get_output_metadata(self) -> dict[int, str]:
        return output_metadata.get(self.content.filename, {})

    @override
    def loader(self) -> None:
        # Register source with linecache so traceback can display source lines for virtual files
        linecache.cache[self.content.filename] = (
            len(self.content.code),
            None,
            self.content.splitlines(keepends=True),
            self.content.filename,
        )

        with GlobalConsoleHub.bind_execution(self.code_dock.editor.bridge):
            return super().loader()

    @override
    def on_before_reload(self) -> None:
        if (code := self._pending_reload_code) is not None:
            self._pending_reload_code = None
            self._replace_content(code)

    @override
    def reload_content(self, code: str | None = None) -> UnifiedFuture[LoadResult]:
        self._save_current_dock_sizes()
        code = fallback(code, self.code_dock.editor.bridge.main_content)

        if not self._has_run:
            self._replace_content(code)
            return self.load_content(
                self.content,
                self.playback.state.current_frame,
                self.playback.state.current_time.total_seconds(),
                self.outputs_manager.current_video_index,
            )

        self._pending_reload_code = code
        return super().reload_content()

    @run_in_loop(return_future=False)
    @override
    def set_loaded_page(self) -> None:
        self.content_area.setVisible(True)
        self.tbar.setVisible(True)
        self.stack.setCurrentWidget(self.loaded_page)
        if not self._initial_docks_resized:
            self._initial_docks_resized = True
            QTimer.singleShot(0, self._restore_dock_sizes)

    @run_in_loop(return_future=False)
    @override
    def set_error_page(self) -> None:
        self.content_area.setVisible(False)
        self.tbar.setVisible(False)
        self.stack.setCurrentWidget(self.loaded_page)
        if not self._initial_docks_resized:
            self._initial_docks_resized = True
            QTimer.singleShot(0, self._restore_dock_sizes)

    def _apply_default_dock_sizes(self) -> None:
        if (w := self.width()) > 0:
            code_w = max(1, w // 3)
            stack_w = max(1, w - code_w)
            self.resizeDocks([self.code_dock, self.stack_dock], [code_w, stack_w], Qt.Orientation.Horizontal)
            self._saved_dock_sizes = (code_w, stack_w)

    def _save_current_dock_sizes(self) -> None:
        if self.code_dock.isVisible() and self.stack_dock.isVisible():
            cw = self.code_dock.width()
            sw = self.stack_dock.width()
            if cw > 0 and sw > 0:
                self._saved_dock_sizes = (cw, sw)

    def _restore_dock_sizes(self) -> None:
        if state := self.settings.local_.dock_state:
            res = self.restoreState(state)
            if not res:
                self.api.notify("Failed to restore the dock state", "warning", title="Editor")
            return

        if self._saved_dock_sizes and all(s > 0 for s in self._saved_dock_sizes):
            self.resizeDocks(
                [self.code_dock, self.stack_dock],
                self._saved_dock_sizes,
                Qt.Orientation.Horizontal,
            )

    def _replace_content(self, code: str) -> None:
        linecache.cache.pop(self.content.filename, None)
        output_metadata.pop(self.content.filename, None)
        self.content = ContentPath(code, self.content.filename)

    @Slot(object)
    def _on_main_file_changed(self, new_path: Path | None) -> None:
        linecache.cache.pop(self.content.filename, None)
        output_names = output_metadata.pop(self.content.filename, None)
        if new_path:
            code = self.code_dock.editor.bridge.main_content
            if is_file := new_path.is_file():
                try:
                    code = new_path.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError) as e:
                    self.api.notify(
                        f"Could not read the main script {new_path}, using the editor text: {e}",
                        "warning",
                        title="Editor",
                    )
            self.content = ContentPath(code, str(new_path))

            if is_file:
                if not self._has_run:
                    self.init_load()
                elif not PluginManager.load_failed:
                    self.plugin_controller.populate_local_settings()
                self.api.localSettingsChanged.emit(str(SettingsManager.local_settings_path(new_path)))
        else:
            self.content = ContentPath(
                self.code_dock.editor.bridge.main_content,
                f"<vsview editor {uuid4().hex[:4]}>",
            )

        if self._has_run and output_names is not None:
            output_metadata[self.content.filename] = output_names

        self._restore_dock_sizes()

    @Slot()
    def _on_run_clicked(self) -> None:
        self._save_current_dock_sizes()
        self.code_dock.run_btn.setDisabled(True)

        f = self.reload_content(code=self.code_dock.editor.bridge.main_content)
        f.add_loop_callback(lambda _: self.code_dock.run_btn.setEnabled(True))

    @Slot()
    def _focus_code_dock(self) -> None:
        self.code_dock.show()
        self.code_dock.raise_()
        self.code_dock.editor.setFocus()

    @Slot()
    def _focus_preview_dock(self) -> None:
        self.stack_dock.show()
        self.stack_dock.raise_()
        self.stack_dock.setFocus()

    @Slot(str)
    def _on_about_to_save_local(self, filepath: str) -> None:
        if self.current_file_path:
            self.settings.local_.dock_state = bytes(self.saveState().data())
