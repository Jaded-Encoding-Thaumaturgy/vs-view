from __future__ import annotations

import base64
from functools import partial
from logging import getLogger
from pathlib import Path
from typing import Any, Literal, NamedTuple, assert_never, cast, override

import vapoursynth as vs
import vsgraph
from jetpytools import fallback
from PySide6.QtCore import QUrl, QUrlQuery, Slot
from PySide6.QtGui import QCursor, QImage, QShowEvent
from PySide6.QtWidgets import QApplication, QFileDialog, QMenu, QVBoxLayout, QWidget
from shiboken6 import Shiboken
from vsengine import Cancelled
from vsengine.futures import UnifiedFuture

from vsview.api import (
    NotificationSeverity,
    PluginAPI,
    VideoOutputProxy,
    WidgetPluginBase,
    assert_main_thread,
    assert_not_main_thread,
    format_whats_this,
    run_in_background,
    to_thread_scoped,
)
from vsview.env import getenv_bool

from .analysis import enrich_cytoscape_payload
from .bridge import (
    ExportFormat,
    GraphOptionsPayload,
    JsToPyCommand,
    NodeCopyTarget,
    NodeTimingUpdate,
    OutputItem,
    PyToJsCommand,
)
from .call import build_filter_call, build_node_report
from .constants import PLUGIN_DISPLAY_NAME, PLUGIN_IDENTIFIER
from .settings import GraphSettings, GraphShortcut
from .theme import extract_theme_tokens
from .web import GraphWebView

logger = getLogger(__name__)


class CachedGraph(NamedTuple):
    graph: vsgraph.Graph[Any]
    payload: dict[str, Any]


class GraphPlugin(WidgetPluginBase[GraphSettings, None]):
    WEB_DIST_DIR = Path(__file__).parent / "web_dist"
    INDEX_PATH = WEB_DIST_DIR / "index.html"

    identifier = PLUGIN_IDENTIFIER
    display_name = PLUGIN_DISPLAY_NAME

    shortcuts = tuple(s.definition for s in GraphShortcut)

    def __init__(self, parent: QWidget, api: PluginAPI) -> None:
        super().__init__(parent, api)

        self._selected_idx: int | None = None
        self._is_dirty = False
        self._selected_node_id: str | None = None

        self._graph_cache = dict[int, CachedGraph]()
        self._generation = 0
        self._sent_key: tuple[int, int] | None = None
        self._last_sent_timings = dict[str, int]()

        self._load_ready = False

        self._sent_options = dict[str, Any]()
        self._view_direction: Literal["TB", "LR"] | None = None
        self._pending_png_path: str | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        self.view = GraphWebView(self)
        self.setWhatsThis(
            format_whats_this(
                "Interactive VapourSynth filter dependency graph. "
                "Use the right-click menu or keyboard shortcuts to fit, reset, reload, toggle the profiling heatmap, "
                "or export the graph as PNG, DOT, or Mermaid.",
                title="Dependency Graph",
                doc_path="plugins/second-party/#dependency-graph",
            )
        )
        self.view.setWhatsThis(
            format_whats_this(
                "Interactive VapourSynth filter dependency graph. "
                "Right-click to fit, reset, reload, or copy/save the graph.",
                title="Dependency Graph",
                doc_path="plugins/second-party/#dependency-graph",
            )
        )
        layout.addWidget(self.view)
        self.view.bridge.webReady.connect(self._on_web_ready)
        self.view.bridge.commandReceived.connect(self._on_command_received)

        self.context_menu = QMenu(self)
        self.fit_act = self.context_menu.addAction("Fit to View")
        self.fit_act.triggered.connect(self._on_fit_view_triggered)
        self.reset_act = self.context_menu.addAction("Reset View")
        self.reset_act.triggered.connect(self._on_reset_view_triggered)
        self.reload_act = self.context_menu.addAction("Reload Graph")
        self.reload_act.triggered.connect(self._on_reload_graph_triggered)

        self.context_menu.addSeparator()

        copy_menu = self.context_menu.addMenu("Copy Graph as")
        copy_png_act = copy_menu.addAction("PNG Image")
        copy_png_act.triggered.connect(self._on_copy_png_triggered)
        copy_menu.addSeparator()

        for fmt in ExportFormat:
            act = copy_menu.addAction(fmt.label)
            act.triggered.connect(partial(self._export_graph, fmt, clipboard=True))

        save_menu = self.context_menu.addMenu("Save Graph as")
        save_png_act = save_menu.addAction("PNG Image…")
        save_png_act.triggered.connect(self._on_save_png_image)
        save_menu.addSeparator()

        for fmt in ExportFormat:
            act = save_menu.addAction(f"{fmt.label}…")
            act.triggered.connect(partial(self._export_graph, fmt, clipboard=False))

        self.addActions([self.fit_act, self.reset_act, self.reload_act])

        self.api.globalSettingsChanged.connect(self._sync_web_options)
        self.api.globalSettingsChanged.connect(self._sync_keybindings)
        self.api.register_on_destroy(self.on_destroy)

        self.api.register_action(GraphShortcut.FIT.definition, self.fit_act)
        self.api.register_action(GraphShortcut.RESET_VIEW.definition, self.reset_act)
        self.api.register_action(GraphShortcut.RELOAD.definition, self.reload_act)

    @property
    def default_export_dir(self) -> Path:
        return path.parent if (path := self.api.file_path) else Path.home()

    @property
    def default_export_stem(self) -> str:
        return path.stem if (path := self.api.file_path) else "dependency-graph"

    @property
    def selected_output_index(self) -> int | None:
        """The currently selected video output index, or None if following the active output."""
        return self._selected_idx

    @override
    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if self._is_dirty or (self._sent_key is None and self.view.bridge.is_ready):
            self.view.sync_theme()
            self.update_outputs()
            self.update_graph(force_layout=True)

    @override
    def deleteLater(self) -> None:
        self.view.deleteLater()
        super().deleteLater()

    @override
    def on_current_voutput_changed(self, voutput: VideoOutputProxy, tab_index: int) -> None:
        if not self._load_ready:
            self._load_page()
            self._load_ready = True

        self.update_outputs()
        if self._selected_idx is None:
            self.update_graph(force_layout=False)

    @override
    def on_playback_stopped(self) -> None:
        if self._is_dirty:
            self.update_graph()

    def on_destroy(self) -> None:
        self._generation += 1
        self._selected_idx = None
        self._graph_cache.clear()
        self._sent_key = None
        self._last_sent_timings.clear()
        self._is_dirty = False
        self._selected_node_id = None

    def select_output(self, index: int | None) -> None:
        self._selected_idx = index if (index is not None and index >= 0) else None
        self.update_outputs()
        self.update_graph(force_layout=True)

    def update_outputs(self) -> None:
        assert_main_thread("GraphPlugin.update_outputs")
        if not self.view.bridge.is_ready:
            return

        voutputs = self.api.voutputs
        current_vs_index = self.api.current_voutput.vs_index
        outputs = list[OutputItem]()

        for v in voutputs:
            # fmt:off
            is_active = (
                (self._selected_idx == v.vs_index)
                or
                (self._selected_idx is None and v.vs_index == current_vs_index)
            )
            # fmt:on
            outputs.append({"index": v.vs_index, "name": v.vs_name, "isActive": is_active})

        self.view.bridge.dispatch(
            PyToJsCommand.SET_OUTPUTS,
            {"outputs": outputs, "following": self._selected_idx is None},
        )

    def update_graph(self, *, force_layout: bool = False, refresh: bool = False) -> UnifiedFuture[None]:
        assert_main_thread("GraphPlugin.update_graph")
        if not self.view.bridge.is_ready:
            return UnifiedFuture.resolve(None)

        if self.api.is_playing or (not force_layout and not self.isVisible()):
            self._is_dirty = True
            return UnifiedFuture.resolve(None)

        self._is_dirty = False
        generation = self._generation
        key = self._current_output_key()

        if refresh:
            self._graph_cache.pop(key, None)

        def apply_graph(cached: CachedGraph) -> None:
            assert_main_thread("GraphPlugin._apply_graph_on_main")
            node_ids = {n.id for n in cached.graph.nodes}
            sent_key = (generation, key)
            must_send_data = force_layout or sent_key != self._sent_key

            timings = list[NodeTimingUpdate]()
            timings_map = dict[str, int]()
            for n in cached.graph.nodes:
                timings.append(
                    {"id": n.id, "processing_time_ns": n.processing_time_ns, "processing_time_ms": n.processing_time_ms}
                )
                timings_map[n.id] = n.processing_time_ns

            if must_send_data:
                self._sent_key = sent_key

                # Drop a selection that no longer exists in the new topology
                if self._selected_node_id is not None and self._selected_node_id not in node_ids:
                    self._selected_node_id = None

                self._last_sent_timings = timings_map
                self.view.bridge.dispatch(PyToJsCommand.SET_DATA, cached.payload)

                # A freshly loaded page has no selection of its own to restore after setData
                if self._selected_node_id is not None:
                    self.view.bridge.dispatch(PyToJsCommand.SELECT_NODE, {"id": self._selected_node_id})
                return

            timings_changed = timings_map != self._last_sent_timings

            # An explicit refresh always echoes the timings even when the values themselves did not change.
            if not timings_changed and not refresh:
                return

            self._last_sent_timings = timings_map
            self.view.bridge.dispatch(PyToJsCommand.UPDATE_TIMINGS, {"timings": timings})

        def dispatch_error() -> None:
            self.view.bridge.dispatch(
                PyToJsCommand.SET_ERROR,
                {"message": f"Failed to inspect the dependency graph of output {key}. See the log for details."},
            )

        if (cached := self._graph_cache.get(key)) is not None:
            return UnifiedFuture.from_call(apply_graph, cached)

        if (source_clip := self._resolve_source_clip(key)) is None:
            return UnifiedFuture.from_call(dispatch_error)

        def finish(cached: CachedGraph | None) -> None:
            if not Shiboken.isValid(self) or generation != self._generation:
                return
            if cached is None:
                dispatch_error()
                return
            self._graph_cache[key] = cached
            apply_graph(cached)

        return to_thread_scoped(self.api.env_scope, "ExtractGraph", self._extract_graph, key, source_clip).map(
            finish, on_loop=True
        )

    @Slot()
    def _on_web_ready(self) -> None:
        self._sent_key = None
        self._last_sent_timings.clear()
        self._sent_options.clear()
        self._view_direction = None
        self._sync_web_options()
        self._sync_keybindings()
        self.view.sync_theme()
        self.update_outputs()
        self.update_graph(force_layout=True)

    @Slot(str, dict)
    def _on_command_received(self, command: JsToPyCommand, payload: dict[str, Any]) -> None:
        match command:
            case JsToPyCommand.RELOAD:
                self._reload()
            case JsToPyCommand.OUTPUT_SELECT:
                self.select_output(payload.get("index"))
            case JsToPyCommand.NODE_SELECT:
                self._selected_node_id = payload["id"]
            case JsToPyCommand.NODE_DESELECT:
                self._selected_node_id = None
            case JsToPyCommand.NODE_COPY:
                self._copy_node_info(
                    str(payload["id"]), NodeCopyTarget(payload["target"]), int(payload.get("frameIdx", 0))
                )
            case JsToPyCommand.CONTEXT_MENU:
                if (direction := payload.get("direction")) in ("TB", "LR"):
                    self._view_direction = direction
                self.context_menu.exec(QCursor.pos())
            case JsToPyCommand.EXPORT_GRAPH:
                self._export_graph(ExportFormat(payload["format"]), clipboard=payload["clipboard"])
            case JsToPyCommand.SAVE_IMAGE:
                destination = payload.get("destination")
                if destination == "clipboard":
                    self._copy_image(payload["dataBase64"])
                elif destination == "file":
                    if (path := self._pending_png_path) is None:
                        logger.warning("Ignoring PNG image save that was not requested from the save dialog")
                        return
                    self._pending_png_path = None
                    self._save_image(path, payload["dataBase64"])
                else:
                    logger.error("Malformed Payload")
            case _:
                assert_never(command)

    @Slot()
    def _on_fit_view_triggered(self) -> None:
        self.view.bridge.dispatch(PyToJsCommand.FIT_VIEW)

    @Slot()
    def _on_reset_view_triggered(self) -> None:
        self.view.bridge.dispatch(PyToJsCommand.RESET_VIEW)

    @Slot()
    def _on_reload_graph_triggered(self) -> None:
        self._reload()

    @Slot()
    def _on_copy_png_triggered(self) -> None:
        self.view.bridge.dispatch(PyToJsCommand.REQUEST_PNG_EXPORT, {"destination": "clipboard"})

    @Slot()
    def _on_save_png_image(self) -> None:
        selected, _ = QFileDialog.getSaveFileName(
            self,
            "Save Graph Image",
            str(self.default_export_dir / f"{self.default_export_stem}-graph.png"),
            "PNG image (*.png)",
        )
        if not selected:
            return

        self._pending_png_path = selected
        self.view.bridge.dispatch(PyToJsCommand.REQUEST_PNG_EXPORT, {"destination": "file"})

    @Slot()
    def _sync_web_options(self) -> None:
        if not self.view.bridge.is_ready:
            return

        settings = self.settings.global_
        options: GraphOptionsPayload = {
            "direction": settings.direction,
            "layout": settings.layout,
            "rankSep": settings.rank_sep,
            "nodeSep": settings.node_sep,
            "heatmap": settings.heatmap_enabled,
            "showTimings": settings.show_timings,
            "timingUnit": settings.timing_unit,
            "autoFitOnReload": settings.auto_fit_on_reload,
            "wheelSensitivity": settings.wheel_zoom_speed,
        }

        # globalSettingsChanged fires for every global save, including other plugins' settings.
        # Re-sending unchanged values would revert view-only toggles made from the HUD.
        changed = {key: value for key, value in options.items() if self._sent_options.get(key, ...) != value}
        if not changed:
            return

        self._sent_options.update(changed)
        if "direction" in changed:
            self._view_direction = None
        self.view.bridge.dispatch(PyToJsCommand.SET_OPTIONS, cast(GraphOptionsPayload, changed))

    @Slot()
    def _sync_keybindings(self) -> None:
        if not self.view.bridge.is_ready:
            return

        rules = [
            rule
            for shortcut in GraphShortcut
            if (rule := shortcut.to_rule(self.api.get_shortcut_key_sequence(shortcut.definition))) is not None
        ]
        self.view.bridge.dispatch(PyToJsCommand.SET_KEYBINDINGS, {"keybindings": rules})

    def _load_page(self) -> None:
        assert_main_thread("GraphPlugin._load_page")
        tokens = extract_theme_tokens(self.palette())
        query = QUrlQuery()
        query.addQueryItem("windowColorRole", tokens["bg"])
        query.addQueryItem("windowTextRole", tokens["textPrimary"])
        query.addQueryItem("accentColor", tokens["accent"])

        url = (
            QUrl("http://localhost:5174")
            if getenv_bool("VSVIEW_GRAPH_DEV")
            else QUrl.fromLocalFile(GraphPlugin.INDEX_PATH)
        )
        url.setQuery(query)
        self.view.load(url)

    def _copy_node_info(self, node_id: str, target: NodeCopyTarget, frame_idx: int = 0) -> None:
        assert_main_thread("GraphPlugin._copy_node_info")
        if target == NodeCopyTarget.ID:
            QApplication.clipboard().setText(node_id)
            self.api.statusMessage.emit(f"Copied {target.description}")
            return

        generation = self._generation
        key = self._current_output_key()
        cached = self._graph_cache.get(key)
        source_clip: vs.VideoNode | None = None
        if cached is None and (source_clip := self._resolve_source_clip(key)) is None:
            return

        @run_in_background(name="CopyNodeInfo", owner=self.api.env_scope)
        def build_info() -> tuple[CachedGraph, str] | None:
            nonlocal cached
            if cached is None and (source_clip is None or (cached := self._extract_graph(key, source_clip)) is None):
                return None

            if (node := cached.graph.nodes_by_id.get(node_id)) is None:
                self.api.notify(
                    f"Cannot copy {target.description}: node '{node_id}' not found in current graph.",
                    NotificationSeverity.WARNING,
                    self.display_name,
                )
                return None

            with self.api.vs_context():
                match target:
                    case NodeCopyTarget.CALL:
                        text = build_filter_call(node, frame_idx)
                    case NodeCopyTarget.REPORT:
                        text = build_node_report(node, is_root=node.id == cached.graph.root_id)
                    case _:
                        assert_never(target)

            return cached, text

        def on_done(result: tuple[CachedGraph, str] | None) -> None:
            if not Shiboken.isValid(self) or result is None:
                return
            extracted, text = result
            if generation == self._generation:
                self._graph_cache[key] = extracted
            QApplication.clipboard().setText(text)
            self.api.statusMessage.emit(f"Copied {target.description}")

        build_info().map(on_done, on_loop=True)

    def _export_graph(self, fmt: ExportFormat, clipboard: bool) -> None:
        assert_main_thread("GraphPlugin._export_graph")
        selected_path: str | None = None
        if not clipboard:
            selected, _ = QFileDialog.getSaveFileName(
                self,
                "Export Dependency Graph",
                str(self.default_export_dir / f"{self.default_export_stem}-graph{fmt.suffix}"),
                fmt.file_filter,
            )
            if not selected:
                return
            selected_path = selected

        generation = self._generation
        key = self._current_output_key()
        cached = self._graph_cache.get(key)
        source_clip: vs.VideoNode | None = None
        if cached is None and (source_clip := self._resolve_source_clip(key)) is None:
            return

        direction = fallback(self._view_direction, self.settings.global_.direction)

        @run_in_background(name="ExportGraph", owner=self.api.env_scope)
        def get_graph() -> tuple[CachedGraph, str] | None:
            nonlocal cached
            if cached is None and (source_clip is None or (cached := self._extract_graph(key, source_clip)) is None):
                return None

            with self.api.vs_context():
                match fmt:
                    case ExportFormat.DOT:
                        text = cached.graph.to_dot(direction=direction)
                    case ExportFormat.MERMAID:
                        text = cached.graph.to_mermaid()
                    case ExportFormat.ASCII:
                        text = cached.graph.to_ascii()
                    case ExportFormat.JSON:
                        text = cached.graph.to_json(indent=2)
                    case _:
                        assert_never(fmt)

            if selected_path is not None:
                Path(selected_path).write_text(text, encoding="utf-8")

            return cached, text

        def on_done(result: tuple[CachedGraph, str] | None) -> None:
            if not Shiboken.isValid(self) or result is None:
                return
            extracted, text = result
            if generation == self._generation:
                self._graph_cache[key] = extracted
            if clipboard:
                QApplication.clipboard().setText(text)
                self.api.statusMessage.emit(f"Copied dependency graph as {fmt.upper()}")
            elif selected_path is not None:
                self.api.statusMessage.emit(f"Saved dependency graph to {selected_path}")

        get_graph().map(on_done, on_loop=True)

    def _reload(self) -> None:
        self.update_outputs()
        self.update_graph(refresh=True)

    def _current_output_key(self) -> int:
        return fallback(self._selected_idx, self.api.current_voutput.vs_index)

    def _resolve_source_clip(self, key: int) -> vs.VideoNode | None:
        assert_main_thread("GraphPlugin._resolve_source_clip")
        if (voutput := next((v for v in self.api.voutputs if v.vs_index == key), None)) is None:
            self.api.notify(
                f"Failed to extract graph: output {key} does not exist",
                NotificationSeverity.ERROR,
                self.display_name,
            )
            return None
        return voutput.source_clip

    def _extract_graph(self, key: int, source_clip: vs.VideoNode) -> CachedGraph | None:
        assert_not_main_thread("GraphPlugin._extract_graph")
        with self.api.vs_context():
            try:
                graph = vsgraph.get_graph(source_clip)
                return CachedGraph(graph=graph, payload=enrich_cytoscape_payload(graph, graph.to_cytoscape()))
            except Exception as e:
                self.api.notify(f"Failed to extract graph from output {key}: {e}", "error", self.display_name)
                logger.debug("Full traceback:", exc_info=e)
                return None

    def _copy_image(self, data_base64: str) -> None:
        assert_main_thread("GraphPlugin._copy_image")

        @run_in_background(name="DecodeImage", owner=self.api.ui_scope)
        def decode_image() -> QImage:
            encoded = data_base64.split(",", 1)[-1].strip()
            image = QImage()
            if not image.loadFromData(base64.b64decode(encoded, validate=True), "PNG"):
                self.api.notify("Failed to copy graph image: the image is empty or invalid", "error", self.display_name)
                raise Cancelled
            return image

        def on_decoded(image: QImage) -> None:
            if not Shiboken.isValid(self):
                return
            QApplication.clipboard().setImage(image)
            self.api.statusMessage.emit("Copied graph image to clipboard")
            logger.info("Copied graph image to clipboard")

        decode_image().map(on_decoded, on_loop=True)

    def _save_image(self, path: str, data_base64: str) -> UnifiedFuture[None]:
        def save() -> None:
            encoded = data_base64.split(",", 1)[-1].strip()
            if not (data := base64.b64decode(encoded, validate=True)):
                self.api.notify("Failed to save graph image: the image is empty", "error", self.display_name)
                return
            Path(path).write_bytes(data)
            self.api.statusMessage.emit(f"Saved graph image to {path}")
            logger.info("Saved graph image to %s", path)

        return to_thread_scoped(self.api.ui_scope, "SaveImage", save)
