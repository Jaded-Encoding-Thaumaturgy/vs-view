from __future__ import annotations

import shutil
import sys
from collections.abc import Sequence
from enum import StrEnum
from functools import cache
from itertools import chain, count, cycle, islice
from logging import getLogger
from pathlib import Path
from typing import Annotated, Any, Literal, Self, override
from uuid import UUID, uuid4

import pluggy
from jetpytools import cachedproperty, classproperty, to_arr
from pathvalidate import sanitize_filename
from pydantic import BaseModel, ConfigDict, Field
from PySide6.QtCore import QItemSelection, QItemSelectionModel, QPoint, QSignalBlocker, Qt, Slot
from PySide6.QtGui import QAction, QColor, QKeySequence, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFileDialog,
    QHeaderView,
    QMenu,
    QMessageBox,
    QSplitter,
    QTableView,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from vsview.api import (
    ActionDefinition,
    Checkbox,
    ColorGenerator,
    Dropdown,
    FilePicker,
    Frame,
    IconName,
    IconReloadMixin,
    LocalSettingsModel,
    NotificationSeverity,
    PluginAPI,
    ScriptScene,
    TaskLane,
    Time,
    VideoOutputProxy,
    WidgetPluginBase,
    assert_main_thread,
    format_whats_this,
    to_thread_in_lane,
)

from ...plugins.entrypoints import collect_hook_results, load_entrypoints
from ...utils import atomic_open
from . import specs
from .api import Parser, Serializer
from .constants import PLUGIN_DISPLAY_NAME, PLUGIN_IDENTIFIER
from .models import AbstractRange, RangeFrame, RangeTime, SceneRow, UnifiedRange
from .parsers import AssParser, PythonListFramesParser, internal_parsers
from .serializer import PythonListFramesSerializer, internal_serializers
from .ui import (
    Col,
    RangeCol,
    RangeTableDelegate,
    RangeTableModel,
    SceneTableDelegate,
    SceneTableModel,
    confirm_scene_removal,
)
from .utils import color_from_name, monkey_patch_parser
from .worker import FFV1_ARGS, H264_ARGS, ExportQueueManager

logger = getLogger(__name__)


manager = pluggy.PluginManager("vsview.scening")
manager.add_hookspecs(specs)


@cache
def load_plugins() -> None:
    n = load_entrypoints(manager, "vsview.scening")
    logger.debug("Loaded %d plugins", n)


class ShortcutDefinition(StrEnum):
    definition: ActionDefinition

    CYCLE_TOOLBAR_STYLE = "cycle_toolbar_style", "Cycle toolbar style", ""

    REMOVE_SCENE = "remove_scene", "Remove selected scene", "Delete"

    TOGGLE_RANGE_START = "toggle_range_start", "Toggle range start", "Q"
    TOGGLE_RANGE_END = "toggle_range_end", "Toggle range end", "W"
    TOGGLE_FIRST_FRAME = "toggle_first_frame", "Toggle range start as first frame", "Ctrl+Home"
    TOGGLE_LAST_FRAME = "toggle_last_frame", "Toggle range end as last frame", "Ctrl+End"
    VALIDATE_RANGE = "validate_range", "Validate selected range", "E"
    ADD_SINGLE_FRAME = "add_single_frame", "Add Single Frame", "R"
    REMOVE_RANGE = "remove_range", "Remove selected range", "Delete"

    def __new__(cls, value: str, label: str, default_key: str = "") -> Self:
        obj = str.__new__(cls, value)
        obj._value_ = value
        obj.definition = ActionDefinition(f"{PLUGIN_IDENTIFIER}.{value}", label, default_key)
        return obj


class GlobalSettings(BaseModel):
    model_config = ConfigDict(ignored_types=(classproperty,))

    toolbar_style: Annotated[
        Qt.ToolButtonStyle,
        Dropdown(
            label="Toolbar Style",
            items=[
                ("Icon Only", Qt.ToolButtonStyle.ToolButtonIconOnly),
                ("Text Only", Qt.ToolButtonStyle.ToolButtonTextOnly),
                ("Text Beside Icon", Qt.ToolButtonStyle.ToolButtonTextBesideIcon),
                ("Text Under Icon", Qt.ToolButtonStyle.ToolButtonTextUnderIcon),
            ],
            tooltip="Button display style for Scening toolbars",
            whats_this=format_whats_this(
                "Chooses whether the Scening toolbars show icons only, text only, text beside icons, "
                "or text under icons.",
                title="Toolbar Style",
                doc_path="plugins/first-party/#scening",
            ),
        ),
    ] = Qt.ToolButtonStyle.ToolButtonTextBesideIcon

    exclusive: Annotated[
        bool,
        Checkbox(
            label="Enable exclusive (Python-style) ranges",
            text="",
            tooltip="Display, edit, and copy range end frames as exclusive (end + 1)",
            whats_this=format_whats_this(
                "When enabled, range end frames are displayed, edited, and copied as <code>last_frame + 1</code> "
                "(like Python slices). "
                "Clip export names and Python List (Frames) exports follow the same convention; "
                "stored ranges remain unchanged.",
                title="Exclusive (Python-Style) Ranges",
                doc_path="plugins/first-party/#scening",
            ),
        ),
    ] = False

    ffmpeg_path: Annotated[
        str,
        FilePicker(
            label="FFmpeg Executable",
            file_filter="Executable (*.exe);;All Files (*.*)" if sys.platform == "win32" else "All Files (*)",
            dialog_title="Select FFmpeg Executable",
            tooltip="Path to the FFmpeg binary used for exporting scene clips",
            whats_this=format_whats_this(
                "Path to the <code>ffmpeg</code> executable used when exporting ranges as video clips "
                "from the ranges context menu.",
                title="FFmpeg Executable",
                doc_path="plugins/first-party/#scening",
            ),
            from_ui=lambda p: p.strip(),
        ),
    ] = Field(default_factory=lambda: shutil.which("ffmpeg") or "")

    last_selected_parser: str = ""

    @classproperty
    @classmethod
    def toolbar_styles(cls) -> cycle[Qt.ToolButtonStyle]:
        return cycle(list(Qt.ToolButtonStyle)[:-1])


class LocalSettings(LocalSettingsModel):
    scenes: list[SceneRow] = Field(default_factory=list)


class SceningPlugin(WidgetPluginBase[GlobalSettings, LocalSettings], IconReloadMixin):
    identifier = PLUGIN_IDENTIFIER
    display_name = PLUGIN_DISPLAY_NAME

    shortcuts = tuple(s.definition for s in ShortcutDefinition)

    def __init__(self, parent: QWidget, api: PluginAPI) -> None:
        super().__init__(parent, api)
        IconReloadMixin.__init__(self)

        self.output_map = dict[int, str]()
        self.export_manager = ExportQueueManager(self.api, self.settings)
        self._pending_start: Frame | Time | None = None
        self._pending_end: Frame | Time | None = None
        self._script_defaults = dict[UUID, tuple[bool, set[int]]]()

        self.setup_ui()
        self.setup_shortcuts()
        self.load_settings()

        self.register_icon_callback(self.on_reload_icon)

        self.api.register_on_destroy(self.shutdown_exports)

        self._update_toolbar_style()
        self._update_action_labels()

    def setup_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        self.splitter = QSplitter(self, orientation=Qt.Orientation.Vertical)
        layout.addWidget(self.splitter)

        self.scenes_container = QWidget(self.splitter)
        scenes_layout = QVBoxLayout(self.scenes_container)
        scenes_layout.setContentsMargins(0, 0, 0, 0)
        scenes_layout.setSpacing(0)

        # Top toolbar
        self.scenes_toolbar = QToolBar(self.scenes_container, movable=False)
        scenes_layout.addWidget(self.scenes_toolbar)

        self.new_scene_action = self.make_action(IconName.PLUS, "Create a new scene", self.scenes_container)
        self.new_scene_action.setText("Create new scene")
        self.new_scene_action.setWhatsThis(
            format_whats_this(
                "Creates a new named scene list that can hold frame/time ranges "
                "and render colored markers on the timeline.",
                title="Create New Scene",
                doc_path="plugins/first-party/#scening",
            )
        )
        self.new_scene_action.triggered.connect(self.on_new_scene)
        self.scenes_toolbar.addAction(self.new_scene_action)

        self.import_scene_action = self.make_action(
            IconName.FILE_IMPORT,
            "Import a file suitable for scening",
            self.scenes_container,
        )
        self.import_scene_action.setText("Import scene...")
        self.import_scene_action.setWhatsThis(
            format_whats_this(
                "Imports scenes or bookmarks from supported formats "
                "(such as chapters, ASS/SRT, QP files, or Python frame lists).",
                title="Import Scene",
                doc_path="plugins/first-party/#scening",
            )
        )
        self.import_scene_action.triggered.connect(self.on_import_scene)
        self.scenes_toolbar.addAction(self.import_scene_action)

        self.export_scene_action = self.make_action(
            IconName.FILE_EXPORT,
            "Export a scene to a supported format",
            self.scenes_container,
        )
        self.export_scene_action.setText("Export scene...")
        self.export_scene_action.setWhatsThis(
            format_whats_this(
                "Exports the selected scene's ranges to a supported scening or chapter format.",
                title="Export Scene",
                doc_path="plugins/first-party/#scening",
            )
        )
        self.export_scene_action.setDisabled(True)
        self.export_scene_action.triggered.connect(self.on_export_scene)
        self.scenes_toolbar.addAction(self.export_scene_action)

        # Scenes model + delegate
        self.scenes_model = SceneTableModel(self.output_map, self.scenes_container)
        self.scenes_model.scenesModified.connect(self._persist_scenes)
        self.scenes_model.sceneDisplayModified.connect(self._refresh_scene_on_timeline)
        self.scenes_model.sceneColorModified.connect(self._refresh_scene_on_timeline)
        self.scenes_model.sceneCheckOutputsModified.connect(self._refresh_scene_on_timeline)
        self.scenes_model.sceneRemoved.connect(self._on_scene_removed)
        self.scenes_delegate = SceneTableDelegate(self.output_map, self.scenes_container)
        self.scenes_delegate.duplicateRequested.connect(self._on_duplicate_requested)

        self.scenes_view = QTableView(self.scenes_container, showGrid=False)
        self.scenes_view.setAlternatingRowColors(False)
        self.scenes_view.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.scenes_view.setSortingEnabled(False)
        self.scenes_view.verticalHeader().setVisible(False)
        self.scenes_view.setModel(self.scenes_model)
        self.scenes_view.setItemDelegate(self.scenes_delegate)
        self.scenes_view.selectionModel().selectionChanged.connect(self.on_scene_selection_changed)
        self.scenes_view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.scenes_view.customContextMenuRequested.connect(self._on_scenes_context_menu)
        self.scenes_view.setWhatsThis(
            format_whats_this(
                "Lists all scene lists in this workspace. "
                "Choose each scene's color, target outputs, and whether its ranges appear on the timeline.",
                title="Scenes List",
                doc_path="plugins/first-party/#scening",
            )
        )

        # Scenes column sizing
        header = self.scenes_view.horizontalHeader()
        header.setSectionResizeMode(Col.COLOR, QHeaderView.ResizeMode.Fixed)
        header.resizeSection(Col.COLOR, 40)
        header.setSectionResizeMode(Col.NAME, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(Col.OUTPUTS, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(Col.DISPLAY, QHeaderView.ResizeMode.Fixed)
        header.resizeSection(Col.DISPLAY, 55)
        header.setSectionResizeMode(Col.DELETE, QHeaderView.ResizeMode.Fixed)
        header.resizeSection(Col.DELETE, 30)

        scenes_layout.addWidget(self.scenes_view)
        self.splitter.addWidget(self.scenes_container)

        self.range_container = QWidget(self.splitter)
        self.range_container.setDisabled(True)
        range_layout = QVBoxLayout(self.range_container)
        range_layout.setContentsMargins(0, 0, 0, 0)
        range_layout.setSpacing(0)

        # Range toolbar
        self.range_toolbar = QToolBar(self.range_container, movable=False)
        range_layout.addWidget(self.range_toolbar)

        self.range_start_action = self.make_action(
            IconName.MARK_IN,
            "Toggle start of new range",
            self.range_container,
            checkable=True,
            icon_states=self.DEFAULT_ICON_STATES,
        )
        self.range_start_action.setIconText("Mark in")
        self.range_start_action.setWhatsThis(
            format_whats_this(
                "Marks the current frame as the start boundary of a pending range.",
                title="Mark Range Start",
                doc_path="plugins/first-party/#scening",
            )
        )
        self.range_start_action.toggled.connect(self.on_range_start_toggle)

        self.range_end_action = self.make_action(
            IconName.MARK_OUT,
            "Toggle end of new range",
            self.range_container,
            checkable=True,
            icon_states=self.DEFAULT_ICON_STATES,
        )
        self.range_end_action.setIconText("Mark out")
        self.range_end_action.setWhatsThis(
            format_whats_this(
                "Marks the current frame as the end boundary of a pending range.",
                title="Mark Range End",
                doc_path="plugins/first-party/#scening",
            )
        )
        self.range_end_action.toggled.connect(self.on_range_end_toggle)

        self.add_range_action = self.make_action(
            IconName.SCENE_ADD,
            "Add current selected range",
            self.range_container,
            icon_states=self.DEFAULT_ICON_STATES,
        )
        self.add_range_action.setIconText("Add range")
        self.add_range_action.setWhatsThis(
            format_whats_this(
                "Commits the marked start and end frames as a new range in the selected scene.",
                title="Add Range",
                doc_path="plugins/first-party/#scening",
            )
        )
        self.add_range_action.setDisabled(True)
        self.add_range_action.triggered.connect(self.on_add_range_triggered)

        self.add_frame_action = self.make_action(
            IconName.FRAME_ADD,
            "Add current frame as a single-frame bookmark",
            self.range_container,
            icon_states=self.DEFAULT_ICON_STATES,
        )
        self.add_frame_action.setIconText("Add frame")
        self.add_frame_action.setWhatsThis(
            format_whats_this(
                "Adds the current frame as a single-frame marker (without an end boundary) to the selected scene.",
                title="Add Single Frame",
                doc_path="plugins/first-party/#scening",
            )
        )
        self.add_frame_action.triggered.connect(self.on_add_frame_triggered)

        self.range_toolbar.addActions(
            [
                self.range_start_action,
                self.range_end_action,
                self.add_range_action,
                self.add_frame_action,
            ]
        )

        self.ranges_model = RangeTableModel(self.range_container, self.api, lambda: self.settings.global_.exclusive)
        self.ranges_model.rangesModified.connect(self._persist_scenes)
        self.ranges_model.rangeDataModified.connect(self._refresh_range_on_timeline)
        self.ranges_model.modelReset.connect(self._update_ranges_header_width)
        self.ranges_model.rowsInserted.connect(self._update_ranges_header_width)
        self.ranges_model.rowsRemoved.connect(self._update_ranges_header_width)

        self.ranges_delegate = RangeTableDelegate(self.range_container)

        self.ranges_view = QTableView(self.range_container)
        self.ranges_view.setAlternatingRowColors(True)
        self.ranges_view.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.ranges_view.setSortingEnabled(True)
        self.ranges_view.verticalHeader().setVisible(True)
        self.ranges_view.setModel(self.ranges_model)
        self.ranges_view.setItemDelegate(self.ranges_delegate)
        self.ranges_view.selectionModel().selectionChanged.connect(self.on_range_selection_changed)

        # Context menu & Ctrl+C
        self.ranges_view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.ranges_view.customContextMenuRequested.connect(self._on_ranges_context_menu)
        self.ranges_view.setWhatsThis(
            format_whats_this(
                "Displays the frame ranges and single-frame bookmarks in the selected scene. "
                "Double-click to edit values, press <b>Ctrl+C</b> to copy ranges, "
                "or right-click to seek, split, merge, or export clips via FFmpeg.",
                title="Scene Ranges",
                doc_path="plugins/first-party/#scening",
            )
        )

        self.copy_frames_action = QAction(
            "Copy frames",
            self.ranges_view,
            shortcut=QKeySequence(QKeySequence.StandardKey.Copy),
            shortcutContext=Qt.ShortcutContext.WidgetShortcut,
        )
        self.copy_frames_action.triggered.connect(self._copy_ranges_frames)

        self.remove_range_action = QAction(self.ranges_view)
        self.remove_range_action.triggered.connect(self.on_remove_range_triggered)

        self.ranges_view.addActions([self.copy_frames_action, self.remove_range_action])

        r_header = self.ranges_view.horizontalHeader()
        r_header.setSectionResizeMode(RangeCol.START_FRAME, QHeaderView.ResizeMode.Interactive)
        r_header.setSectionResizeMode(RangeCol.END_FRAME, QHeaderView.ResizeMode.Interactive)
        r_header.setSectionResizeMode(RangeCol.START_TIME, QHeaderView.ResizeMode.Interactive)
        r_header.setSectionResizeMode(RangeCol.END_TIME, QHeaderView.ResizeMode.Interactive)
        r_header.setSectionResizeMode(RangeCol.LABEL, QHeaderView.ResizeMode.Stretch)
        r_header.resizeSection(RangeCol.START_FRAME, 72)
        r_header.resizeSection(RangeCol.END_FRAME, 72)
        r_header.resizeSection(RangeCol.START_TIME, 88)
        r_header.resizeSection(RangeCol.END_TIME, 88)
        r_header.setMinimumSectionSize(67)

        v_header = self.ranges_view.verticalHeader()
        v_header.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        v_header.setDefaultSectionSize(24)

        range_layout.addWidget(self.ranges_view)
        self.splitter.addWidget(self.range_container)

    def setup_shortcuts(self) -> None:
        self.api.register_shortcut(
            ShortcutDefinition.REMOVE_SCENE.definition,
            self.on_remove_scene_triggered,
            self.scenes_view,
            context=Qt.ShortcutContext.WidgetShortcut,
        )
        self.api.register_action(
            ShortcutDefinition.TOGGLE_RANGE_START.definition,
            self.range_start_action,
            context=Qt.ShortcutContext.WindowShortcut,
        )
        self.api.register_action(
            ShortcutDefinition.TOGGLE_RANGE_END.definition,
            self.range_end_action,
            context=Qt.ShortcutContext.WindowShortcut,
        )
        self.api.register_shortcut(
            ShortcutDefinition.TOGGLE_FIRST_FRAME.definition,
            self.on_first_frame_toggle,
            self.range_container,
            context=Qt.ShortcutContext.WindowShortcut,
        )
        self.api.register_shortcut(
            ShortcutDefinition.TOGGLE_LAST_FRAME.definition,
            self.on_last_frame_toggle,
            self.range_container,
            context=Qt.ShortcutContext.WindowShortcut,
        )
        self.api.register_action(
            ShortcutDefinition.VALIDATE_RANGE.definition,
            self.add_range_action,
            context=Qt.ShortcutContext.WindowShortcut,
        )
        self.api.register_action(
            ShortcutDefinition.ADD_SINGLE_FRAME.definition,
            self.add_frame_action,
            context=Qt.ShortcutContext.WindowShortcut,
        )
        self.api.register_action(
            ShortcutDefinition.REMOVE_RANGE.definition,
            self.remove_range_action,
            context=Qt.ShortcutContext.WidgetShortcut,
        )

        self.api.register_shortcut(
            ShortcutDefinition.CYCLE_TOOLBAR_STYLE.definition,
            self.on_cycle_toolbar_style,
            self,
            context=Qt.ShortcutContext.WidgetWithChildrenShortcut,
        )

    def load_settings(self) -> None:
        self._color_gen = ColorGenerator()

        if scenes := self.settings.local_.scenes:
            self._color_gen.continue_from(scenes[-1].color)

        self._counter = count(len(scenes) + 1)

        # Load scenes from settings
        for scene in self.settings.local_.scenes:
            self.scenes_model.add_scene(scene, emit_signal=False)

    @override
    def on_workspace_loaded(self) -> None:
        assert_main_thread("SceningPlugin.on_workspace_loaded")
        self.output_map.clear()
        self.output_map.update((out.vs_index, out.vs_name) for out in self.api.voutputs)
        self._sync_script_scenes(self.api.script_scenes)

    @override
    def on_workspace_destroy(self) -> None:
        assert_main_thread("SceningPlugin.on_workspace_destroy")
        self.export_manager.cancel_all(wait=False)

    @override
    def on_current_voutput_changed(self, voutput: VideoOutputProxy, tab_index: int) -> None:
        cachedproperty.clear_cache(self.ranges_model)

        self.on_scene_selection_changed()

        return super().on_current_voutput_changed(voutput, tab_index)

    @override
    def on_global_settings_changed(self, changed: frozenset[str]) -> None:
        if "toolbar_style" in changed:
            self._update_toolbar_style()
        if "exclusive" in changed:
            self.ranges_model.refresh()

    def on_reload_icon(self) -> None:
        cachedproperty.clear_cache(self.scenes_delegate)
        self.scenes_view.viewport().update()
        self._update_action_labels()

    def shutdown_exports(self) -> Any:
        if self.export_manager.is_running:
            to_thread_in_lane(TaskLane.WAITER, self.api.ui_scope, "ShutdownSceningExport", self.export_manager.shutdown)

    @Slot()
    def on_new_scene(self) -> None:
        new_scene = SceneRow(color=self._color_gen.next_color(), name=f"New Scene {str(next(self._counter)).zfill(2)}")

        idx = self.scenes_model.add_scene(new_scene)
        self.scenes_view.scrollTo(idx)
        self.scenes_view.setCurrentIndex(idx)

    @Slot()
    def on_import_scene(self) -> None:
        load_plugins()

        parsers = internal_parsers + collect_hook_results(manager.hook.vsview_scening_register_parser, Parser)

        filters = {f"{p.filter.label} (*.{' *.'.join(to_arr(p.filter.suffix))})": p for p in parsers}
        files, selected_filter = QFileDialog.getOpenFileNames(
            self,
            "Import scene file(s)",
            selectedFilter=self.settings.global_.last_selected_parser,
            filter=";;".join(sorted(filters)),
        )
        self.settings.global_.last_selected_parser = selected_filter

        if not files:
            logger.info("No file selected")
            return

        def on_success(result: tuple[list[SceneRow], list[str], list[str]]) -> None:
            scenes, failed, without_ranges = result
            self.scenes_model.add_scene(scenes)

            parts = list[str]()
            if scenes and (failed or without_ranges):
                parts.append(f"Imported {len(scenes)} scene(s)")
            if without_ranges:
                parts.append(f"No ranges found in {', '.join(without_ranges)}")
            if failed:
                parts.append(f"Importing failed for {', '.join(failed)}")

            self.api.notify(
                ". ".join(parts) or f"Importing {', '.join(files)} completed",
                NotificationSeverity.WARNING if failed or without_ranges else NotificationSeverity.SUCCESS,
            )

        def on_error(exc: BaseException) -> None:
            self.api.notify(f"Importing {', '.join(files)} failed: {exc}", NotificationSeverity.ERROR)

        self.api.env_scope.to_thread_named(
            "ParseImportedFiles",
            self.parse_imported_files,
            files,
            filters[selected_filter],
            self.api.current_voutput,
            self.ranges_model.end_offset,
        ).then(on_success, on_error, on_loop=True, owner=self)

    def parse_imported_files(
        self,
        files: list[str],
        parser: Parser,
        v: VideoOutputProxy,
        end_offset: int,
    ) -> tuple[list[SceneRow], list[str], list[str]]:
        src_fps = v.vs_output.clip.fps

        scenes = list[SceneRow]()
        failed = list[str]()
        without_ranges = list[str]()

        with monkey_patch_parser(parser, self._color_gen):
            for file in files:
                pfile = Path(file)
                try:
                    with pfile.open("rb") as f:
                        result = parser.parse(f, pfile.stem, src_fps)
                    parsed = result if not isinstance(result, SceneRow) else [result]
                    for p in parsed:
                        if isinstance(parser, AssParser):
                            AssParser.snap_to_frames(p, v)
                except Exception:
                    logger.exception("Error parsing file: %s", file)
                    failed.append(file)
                    continue

                if end_offset and isinstance(parser, PythonListFramesParser):
                    for r in chain.from_iterable(scene.ranges for scene in parsed):
                        if isinstance(r, RangeFrame) and r.end is not None:
                            r.end = max(r.start, r.end - 1)

                if file_scenes := [s for s in parsed if s.ranges]:
                    scenes.extend(file_scenes)
                else:
                    without_ranges.append(file)

        return scenes, failed, without_ranges

    @Slot()
    def on_export_scene(self) -> None:
        load_plugins()

        serializers = internal_serializers + collect_hook_results(
            manager.hook.vsview_scening_register_serializer, Serializer
        )

        filters = {f"{p.filter.label} (*.{' *.'.join(to_arr(p.filter.suffix))})": p for p in serializers}
        file, selected_filter = QFileDialog.getSaveFileName(
            self,
            "Export scene file",
            filter=";;".join(sorted(filters)),
        )

        if not file:
            logger.info("Export aborted")
            return

        self.api.ui_scope.to_thread_named(
            "SerializeExportedScene",
            self.serialize_exported_scene,
            self.scenes_view.selectionModel().selectedRows()[0].data(self.scenes_model.SceneRowRole),
            file,
            filters[selected_filter],
            self.api.current_voutput,
            self.ranges_model.end_offset,
        ).then(
            lambda _: self.api.notify(f"Exporting {file} completed", NotificationSeverity.SUCCESS),
            lambda exc: self.api.notify(f"Exporting {file} failed: {exc}", NotificationSeverity.ERROR),
        )

    def serialize_exported_scene(
        self,
        scene: SceneRow,
        file: str,
        serializer: Serializer,
        v: VideoOutputProxy,
        end_offset: int = 0,
    ) -> None:
        ranges = (UnifiedRange(r, v.frame_to_time, v.time_to_frame) for r in scene.ranges)

        if end_offset and isinstance(serializer, PythonListFramesSerializer):
            ranges = (
                UnifiedRange(
                    RangeFrame(start=ur.as_frames()[0], end=ur.as_frames()[1] + end_offset, label=ur.label),
                    v.frame_to_time,
                    v.time_to_frame,
                )
                for ur in ranges
            )

        with atomic_open(file) as f:
            serializer.serialize(f, ranges)

    @Slot()
    def on_remove_scene_triggered(self) -> None:
        if not (scenes := [s for s in self._selected_scenes() if not s.read_only]):
            return

        if not confirm_scene_removal(self, scenes):
            return

        rows = sorted(
            (
                idx.row()
                for idx in self.scenes_view.selectionModel().selectedRows()
                if not idx.data(self.scenes_model.SceneRowRole).read_only
            ),
            reverse=True,
        )

        self.scenes_model.remove_scene(rows)

    @Slot()
    def on_scene_selection_changed(self) -> None:
        if selected_indexes := self.scenes_view.selectionModel().selectedRows():
            self.range_container.setEnabled(True)
            if len(selected_indexes) == 1:
                self.export_scene_action.setEnabled(True)
            else:
                self.export_scene_action.setEnabled(False)

            all_scenes = list[SceneRow]()

            for index in selected_indexes:
                all_scenes.append(index.data(self.scenes_model.SceneRowRole))

            self.ranges_model.set_scenes(all_scenes)

            # Add displayable scenes to the timeline
            for scene in all_scenes:
                self._refresh_scene_on_timeline(scene, update=False)

            # Remove old references
            for scene in set(self.scenes_model.scenes).difference(all_scenes):
                self.api.timeline.clear_notches(self, group=scene.notch_id, update=False)
            self.api.timeline.update()

            self._update_range_actions()
        else:
            self.range_container.setDisabled(True)
            self.export_scene_action.setDisabled(True)
            self.range_start_action.setChecked(False)
            self.api.timeline.clear_notches(self)

    @Slot()
    def on_cycle_toolbar_style(self) -> None:
        if (current_style := self.scenes_toolbar.toolButtonStyle()) != self.range_toolbar.toolButtonStyle():
            logger.warning("Toolbar styles mismatch. Forcing update.")

        styles = islice(GlobalSettings.toolbar_styles, current_style.value + 1, None)
        self.settings.global_.toolbar_style = next(styles)
        self._update_toolbar_style()

    @Slot()
    def on_range_selection_changed(self) -> None:
        selected = self.ranges_view.selectionModel().selectedRows()

        self.remove_range_action.setEnabled(
            any(not idx.data(self.ranges_model.SceneRowRole).read_only for idx in selected)
        )

        if len(selected) == 1:
            start, _ = self.ranges_model.data(selected[0], self.ranges_model.RangeRole).as_frames(
                self.api.current_voutput
            )
            self.api.playback.seek(start)

    @Slot(bool)
    def on_range_start_toggle(self, checked: bool) -> None:
        if checked:
            self._pending_start = self.api.current_frame if self.api.timeline.mode == "frame" else self.api.current_time

            if self.range_end_action.isChecked():
                self.add_range_action.setEnabled(True)
        else:
            self._pending_start = None
            self.add_range_action.setDisabled(True)

    @Slot()
    def on_first_frame_toggle(self) -> None:
        if not self.range_start_action.isEnabled():
            return

        if self.range_start_action.isChecked():
            self.range_start_action.setChecked(False)
            return

        with QSignalBlocker(self.range_start_action):
            self.range_start_action.setChecked(True)
        self._pending_start = Frame() if self.api.timeline.mode == "frame" else Time()

        if self.range_end_action.isChecked():
            self.add_range_action.setEnabled(True)

    @Slot(bool)
    def on_range_end_toggle(self, checked: bool) -> None:
        if checked:
            self._pending_end = self.api.current_frame if self.api.timeline.mode == "frame" else self.api.current_time

            if self.range_start_action.isChecked():
                self.add_range_action.setEnabled(True)
        else:
            self._pending_end = None
            self.add_range_action.setDisabled(True)

    @Slot()
    def on_last_frame_toggle(self) -> None:
        if not self.range_end_action.isEnabled():
            return

        if self.range_end_action.isChecked():
            self.range_end_action.setChecked(False)
            return

        with QSignalBlocker(self.range_end_action):
            self.range_end_action.setChecked(True)

        v = self.api.current_voutput
        num_frames = v.vs_output.clip.num_frames

        self._pending_end = (
            Frame(num_frames - 1) if self.api.timeline.mode == "frame" else v.frame_to_time(num_frames - 1)
        )

        if self.range_start_action.isChecked():
            self.add_range_action.setEnabled(True)

    @Slot()
    def on_add_range_triggered(self) -> None:
        selected_indexes = self.scenes_view.selectionModel().selectedRows()

        # Shouldn't happen
        if not selected_indexes or self._pending_start is None or self._pending_end is None:
            raise NotImplementedError

        index = next(reversed(selected_indexes))
        scene: SceneRow = index.data(self.scenes_model.SceneRowRole)
        self._add_range(self._pending_start, self._pending_end, scene)

    @Slot()
    def on_add_frame_triggered(self) -> None:
        selected_indexes = self.scenes_view.selectionModel().selectedRows()

        # Shouldn't happen
        if not selected_indexes:
            raise NotImplementedError

        index = next(reversed(selected_indexes))
        scene: SceneRow = index.data(self.scenes_model.SceneRowRole)
        current = self.api.current_frame if self.api.timeline.mode == "frame" else self.api.current_time
        self._add_range(current, current, scene)

    @Slot()
    def on_remove_range_triggered(self) -> None:
        if not (selected_indexes := self.ranges_view.selectionModel().selectedRows()):
            return

        for r, scene in self.ranges_model.remove_ranges(selected_indexes):
            self.api.timeline.discard_notch(self, [r.to_tuple()], r.id, group=scene.notch_id, update=False)

        self.api.timeline.update()

    def _add_range(self, start: Frame | Time, end: Frame | Time, scene: SceneRow) -> None:
        if scene.read_only:
            return

        r: RangeFrame | RangeTime

        if isinstance(start, Frame):
            if not isinstance(end, Frame):
                end = self.api.current_voutput.time_to_frame(end)
            s, e = sorted([start, end])
            r = RangeFrame(start=s, end=e)
        elif isinstance(start, Time):
            if not isinstance(end, Time):
                end = self.api.current_voutput.frame_to_time(end)
            s, e = sorted([start, end])
            r = RangeTime(start=s, end=e)

        self.ranges_model.add_range(r, scene)

        self.ranges_view.scrollToBottom()
        self.range_start_action.setChecked(False)
        self.range_end_action.setChecked(False)

        if scene.display and (not scene.checked_outputs or self.api.current_voutput.vs_index in scene.checked_outputs):
            self.api.timeline.add_notch(self, [r.to_tuple()], scene.color, r.label, r.id, group=scene.notch_id)

    def _selected_scenes(self) -> list[SceneRow]:
        return [idx.data(self.scenes_model.SceneRowRole) for idx in self.scenes_view.selectionModel().selectedRows()]

    def _update_range_actions(self) -> None:
        # Ranges are added to the last selected scene, as in on_add_range_triggered
        editable = bool(scenes := self._selected_scenes()) and not scenes[-1].read_only

        if not editable:
            self.range_start_action.setChecked(False)
            self.range_end_action.setChecked(False)
            self.add_range_action.setEnabled(False)

        for action in (self.range_start_action, self.range_end_action, self.add_frame_action):
            action.setEnabled(editable)

    def _sync_script_scenes(self, script_scenes: Sequence[ScriptScene]) -> None:
        old = {scene.id: scene for scene in self.scenes_model.scenes if scene.read_only}

        if not old and not script_scenes:
            return

        new = list[SceneRow]()
        defaults = dict[UUID, tuple[bool, set[int]]]()

        for script_scene in script_scenes:
            scene = SceneRow.from_script(
                script_scene,
                QColor(script_scene.color) if script_scene.color else color_from_name(script_scene.name),
            )
            defaults[scene.id] = (scene.display, set(scene.checked_outputs))

            # Keep what the user toggled since the last run, and follow the script for the rest
            if (prev := old.get(scene.id)) is not None and (prev_defaults := self._script_defaults.get(scene.id)):
                if prev.display != prev_defaults[0]:
                    scene.display = prev.display
                if prev.checked_outputs != prev_defaults[1]:
                    scene.checked_outputs = set(prev.checked_outputs)

            new.append(scene)

        self._script_defaults = defaults

        selection_model = self.scenes_view.selectionModel()
        selected_ids = {scene.id for scene in self._selected_scenes()}

        with QSignalBlocker(selection_model):
            self.scenes_model.remove_scene(
                [row for row, scene in enumerate(self.scenes_model.scenes) if scene.read_only],
                emit_signal=False,
            )
            self.scenes_model.insert_scenes(0, new, emit_signal=False)

            selection = QItemSelection()
            for row, scene in enumerate(self.scenes_model.scenes):
                if scene.id in selected_ids:
                    selection.select(self.scenes_model.index(row, 0), self.scenes_model.index(row, 0))
            selection_model.select(
                selection,
                QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows,
            )

        self.on_scene_selection_changed()

    def _duplicate_scenes(self, scenes: Sequence[SceneRow]) -> None:
        if not scenes:
            return

        copies = [
            SceneRow(
                color=self._color_gen.next_color(),
                name=f"{scene.name} (copy)",
                checked_outputs=set(scene.checked_outputs),
                ranges=[r.model_copy(update={"id": uuid4()}) for r in scene.ranges],
            )
            for scene in scenes
        ]

        first = self.scenes_model.add_scene(copies)
        last = self.scenes_model.index(first.row() + len(copies) - 1, 0)

        self.scenes_view.selectionModel().select(
            QItemSelection(first, last),
            QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows,
        )
        self.scenes_view.scrollTo(last)

    @Slot(object)
    def _on_duplicate_requested(self, scene: SceneRow) -> None:
        self._duplicate_scenes([scene])

    @Slot(QPoint)
    def _on_scenes_context_menu(self, pos: QPoint) -> None:
        if not (scenes := self._selected_scenes()):
            return

        plural = "s" if len(scenes) > 1 else ""

        menu = QMenu(self.scenes_view)
        menu.addAction(
            self.make_icon((IconName.COPY, self.palette().color(QPalette.ColorRole.Text))),
            f"Duplicate scene{plural}",
            lambda: self._duplicate_scenes(scenes),
        )
        menu.addSeparator()

        delete_action = menu.addAction(f"Delete scene{plural}", self.on_remove_scene_triggered)
        delete_action.setEnabled(any(not scene.read_only for scene in scenes))

        menu.exec(self.scenes_view.viewport().mapToGlobal(pos))
        menu.deleteLater()

    @Slot(object)
    def _on_scene_removed(self, scene: SceneRow) -> None:
        self.api.timeline.clear_notches(self, group=scene.notch_id, update=True)

    @Slot()
    def _persist_scenes(self) -> None:
        scenes = [scene for scene in self.scenes_model.scenes if not scene.read_only]
        self.settings.local_.scenes = scenes

        if scenes:
            self._color_gen.continue_from(scenes[-1].color)

    @Slot(object)
    def _refresh_scene_on_timeline(self, scene: SceneRow, *, update: bool = True) -> None:
        self.api.timeline.clear_notches(self, group=scene.notch_id, update=False)

        if scene.display and (not scene.checked_outputs or self.api.current_voutput.vs_index in scene.checked_outputs):
            for r in scene.ranges:
                self.api.timeline.add_notch(
                    self,
                    [r.to_tuple()],
                    scene.color,
                    r.label,
                    r.id,
                    group=scene.notch_id,
                    update=False,
                )

        if update:
            self.api.timeline.update()

    @Slot(object, object)
    def _refresh_range_on_timeline(self, r: RangeFrame | RangeTime, scene: SceneRow, *, update: bool = True) -> None:
        self.api.timeline.discard_notch(self, [r.to_tuple()], r.id, group=scene.notch_id, update=False)
        if scene.display and (not scene.checked_outputs or self.api.current_voutput.vs_index in scene.checked_outputs):
            self.api.timeline.add_notch(
                self,
                [r.to_tuple()],
                scene.color,
                r.label,
                r.id,
                group=scene.notch_id,
                update=False,
            )

        if update:
            self.api.timeline.update()

    def _shown_frames(self, r: AbstractRange[Any], v: VideoOutputProxy) -> tuple[int, int]:
        s, e = r.as_frames(v)
        return s, e + self.ranges_model.end_offset

    def _selected_ranges(self) -> list[RangeFrame | RangeTime]:
        return [idx.data(self.ranges_model.RangeRole) for idx in self.ranges_view.selectionModel().selectedRows()]

    @Slot()
    def _copy_ranges_frames(self) -> None:
        v = self.api.current_voutput
        text = ", ".join(str(self._shown_frames(r, v)) for r in self._selected_ranges())

        QApplication.clipboard().setText(f"[{text}]")

    def _copy_ranges_start_frames(self) -> None:
        v = self.api.current_voutput
        text = ", ".join(str(r.as_frames(v)[0]) for r in self._selected_ranges())

        QApplication.clipboard().setText(f"[{text}]")

    def _copy_ranges_end_frames(self) -> None:
        v = self.api.current_voutput
        text = ", ".join(str(self._shown_frames(r, v)[1]) for r in self._selected_ranges())

        QApplication.clipboard().setText(f"[{text}]")

    def _copy_ranges_timestamps(self) -> None:
        v = self.api.current_voutput
        parts = list[str]()

        for r in self._selected_ranges():
            s, e = r.as_times(v)
            parts.append(f'("{s.to_ts()}", "{e.to_ts()}")')

        QApplication.clipboard().setText(f"[{', '.join(parts)}]")

    def _copy_ranges_start_timestamps(self) -> None:
        v = self.api.current_voutput
        text = ", ".join(f'"{r.as_times(v)[0].to_ts()}"' for r in self._selected_ranges())

        QApplication.clipboard().setText(f"[{text}]")

    def _copy_ranges_end_timestamps(self) -> None:
        v = self.api.current_voutput
        text = ", ".join(f'"{r.as_times(v)[1].to_ts()}"' for r in self._selected_ranges())

        QApplication.clipboard().setText(f"[{text}]")

    def _copy_ranges_labels(self) -> None:
        text = ", ".join(f'"{r.label}"' for r in self._selected_ranges())

        QApplication.clipboard().setText(f"[{text}]")

    @Slot(QPoint)
    def _on_ranges_context_menu(self, pos: QPoint) -> None:
        if not (selected_rows := self.ranges_view.selectionModel().selectedRows()):
            return

        v = self.api.current_voutput
        scene: SceneRow | None = selected_rows[0].data(self.ranges_model.SceneRowRole)

        menu = QMenu(self.ranges_view)
        menu.addAction(self.copy_frames_action)
        menu.addAction("Copy start frames only", self._copy_ranges_start_frames)
        menu.addAction("Copy end frames only", self._copy_ranges_end_frames)
        menu.addSeparator()

        menu.addAction("Copy timestamps", self._copy_ranges_timestamps)
        menu.addAction("Copy start timestamps only", self._copy_ranges_start_timestamps)
        menu.addAction("Copy end timestamps only", self._copy_ranges_end_timestamps)
        menu.addSeparator()

        menu.addAction("Copy labels", self._copy_ranges_labels)
        menu.addSeparator()

        self.remove_range_action.setText("Remove selected range" + ("s" if len(selected_rows) > 1 else ""))
        menu.addAction(self.remove_range_action)
        menu.addSeparator()

        export_menu = menu.addMenu("Export")
        if not (allowed := scene is not None and (not scene.checked_outputs or v.vs_index in scene.checked_outputs)):
            export_menu.setToolTip(f"Current output [{v.vs_index}] is not enabled for this scene.")
            export_menu.setEnabled(allowed)
        elif scene:
            export_menu.addAction("H.264 (8-bit YUV)", lambda: self._export_selected_ranges("h264", scene, v))
            export_menu.addAction("Lossless FFV1", lambda: self._export_selected_ranges("ffv1", scene, v))

        menu.exec(self.ranges_view.viewport().mapToGlobal(pos))
        menu.deleteLater()

    def _export_selected_ranges(self, fmt: Literal["h264", "ffv1"], scene: SceneRow, voutput: VideoOutputProxy) -> None:
        if not (selected_rows := self.ranges_view.selectionModel().selectedRows()):
            raise NotImplementedError

        selected_ranges: list[AbstractRange[Any]] = [idx.data(self.ranges_model.RangeRole) for idx in selected_rows]

        if not (Path(self.settings.global_.ffmpeg_path).is_file()):
            QMessageBox.critical(
                self,
                "FFmpeg Not Found",
                "Could not find the FFmpeg executable.\n\n"
                "Please install FFmpeg or set its path in Scening plugin settings.",
            )
            return

        if fmt == "h264":
            ext = ".mp4"
            filter_str = "MP4 Video (*.mp4);;All Files (*.*)"
            ffmpeg_args = H264_ARGS
        else:
            ext = ".mkv"
            filter_str = "MKV Video (*.mkv);;All Files (*.*)"
            ffmpeg_args = FFV1_ARGS

        def file_name(stem: str, ext: str) -> str:
            return sanitize_filename(stem, "_", max_len=255 - len(ext.encode())) + ext

        default_dir = self.api.file_path.parent if self.api.file_path else Path.cwd()
        default_file = default_dir / file_name(f"{scene.name}_{voutput.vs_name}", ext).replace(" ", "_")

        if len(selected_ranges) == 1:
            r = selected_ranges[0]
            s, e = self._shown_frames(r, voutput)
            default_file = default_file.with_name(file_name(f"{default_file.stem}_{s}-{e}_{r.label}", ext))
            chosen, _ = QFileDialog.getSaveFileName(self, "Export Clip", str(default_file), filter=filter_str)
            if not chosen:
                return
            dest_files = [Path(chosen if chosen.endswith(ext) else f"{chosen}{ext}")]
        else:
            chosen, _ = QFileDialog.getSaveFileName(
                self,
                f"Export {len(selected_ranges)} Clips (Base Name)",
                str(default_file),
                filter=filter_str,
            )
            if not chosen:
                return
            base = Path(chosen if chosen.endswith(ext) else f"{chosen}{ext}")

            dest_files = list[Path]()
            for i, r in enumerate(selected_ranges, 1):
                s, e = self._shown_frames(r, voutput)
                dest_files.append(base.with_name(file_name(f"{base.stem}_{s}-{e}_{r.label or i}", base.suffix)))

            if (existing := [f for f in dest_files if f.exists()]) and not self._confirm_overwrite(existing):
                return

        self.export_manager.enqueue(selected_ranges, voutput, dest_files, ffmpeg_args, fmt)

    def _confirm_overwrite(self, files: list[Path]) -> bool:
        names = "\n".join(f.name for f in files[:10])
        if len(files) > 10:
            names += f"\n... and {len(files) - 10} more"

        answer = QMessageBox.question(
            self,
            "Overwrite Files?",
            f"{len(files)} file(s) already exist:\n\n{names}\n\nDo you want to replace them?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    @Slot()
    def _update_ranges_header_width(self) -> None:
        rows = self.ranges_model.rowCount()
        width = self.ranges_view.verticalHeader().fontMetrics().horizontalAdvance(str(rows)) + 12
        self.ranges_view.verticalHeader().setFixedWidth(max(width, 24))

    def _update_action_labels(self) -> None:
        def set_text(action: QAction, action_id: str, base_text: str) -> None:
            key = self.api.get_shortcut_label(action_id)
            action.setIconText(f"{base_text} ({key})" if key else base_text)

        set_text(self.range_start_action, ShortcutDefinition.TOGGLE_RANGE_START.definition, "Mark in")
        set_text(self.range_end_action, ShortcutDefinition.TOGGLE_RANGE_END.definition, "Mark out")
        set_text(self.add_range_action, ShortcutDefinition.VALIDATE_RANGE.definition, "Add range")
        set_text(self.add_frame_action, ShortcutDefinition.ADD_SINGLE_FRAME.definition, "Add frame")

    def _update_toolbar_style(self) -> None:
        style = self.settings.global_.toolbar_style
        self.scenes_toolbar.setToolButtonStyle(style)
        self.range_toolbar.setToolButtonStyle(style)
