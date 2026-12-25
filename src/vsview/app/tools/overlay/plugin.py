from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from logging import getLogger
from typing import ClassVar, override

import vapoursynth as vs
import vsengine.video
from jetpytools import clamp, fallback
from PySide6.QtCore import QPoint, QRect, QSignalBlocker, QSize, QTimer, Slot
from PySide6.QtGui import QColor, QCursor, QImage, QPixmap
from PySide6.QtWidgets import QButtonGroup, QComboBox, QHBoxLayout, QToolTip, QVBoxLayout, QWidget
from shiboken6 import Shiboken
from vsengine import UnifiedFuture

from vsview.api import (
    ColorGenerator,
    GraphicsViewProxy,
    IconName,
    IconReloadMixin,
    NoCurrentViewError,
    NoEnvironmentError,
    PluginAPI,
    VideoOutputProxy,
    WidgetPluginBase,
    assert_main_thread,
    format_whats_this,
    from_thread,
)

from .constants import DEFAULT_SELECTION_WIDTH, SELECTION_WIDTH_MAX, SELECTION_WIDTH_MIN, BlendMode
from .settings import GlobalSettings, LayerSettings, LocalSettings, Rect
from .ui import LayerRow

logger = getLogger(__name__)


@dataclass(slots=True)
class OverlayLayer:
    """Runtime state of one overlay layer. `rect` is in base-image pixel coordinates."""

    GROUP_PREFIX: ClassVar[str] = "layer"

    id: int
    source: VideoOutputProxy
    opacity: float
    rect: QRect
    color: QColor
    width: int
    blend_mode: BlendMode
    image: QPixmap | None = None
    request_gen: int = 0
    pending: bool = False
    undrawn: bool = False

    @property
    def group(self) -> str:
        return f"{self.GROUP_PREFIX}{self.id}"


class OverlayPlugin(WidgetPluginBase[GlobalSettings, LocalSettings], IconReloadMixin):
    identifier = "jet_vsview_overlay"
    display_name = "Overlay"
    default_visible_as_dock = True

    OPACITY_SLIDER_MAX = 100
    DEFAULT_OPACITY = 1.0

    ICON_SIZE = QSize(24, 24)

    LOADING_DEBOUNCE_MS = 120
    PROGRESS_INTERVAL_MS = 16
    PROGRESS_LOOP_MS = 1200

    def __init__(self, parent: QWidget, api: PluginAPI) -> None:
        super().__init__(parent, api)
        IconReloadMixin.__init__(self)

        self.layers = list[OverlayLayer]()
        self._color_gen = ColorGenerator()
        self._packed = dict[VideoOutputProxy, vs.VideoNode | None]()
        self._playback_sources = dict[str, VideoOutputProxy]()
        self._layer_counter = 0
        self._pending_tasks = set[UnifiedFuture[QImage | None]]()
        self._hdr_active = False
        self._rows = dict[int, LayerRow]()
        self._progress_shown = False

        self._debounce_timer = QTimer(self, singleShot=True, interval=self.LOADING_DEBOUNCE_MS)
        self._debounce_timer.timeout.connect(self._on_loading_debounce_timeout)
        self._progress_timer = QTimer(self, interval=self.PROGRESS_INTERVAL_MS)
        self._progress_timer.timeout.connect(self._animate_progress)

        self.main_layout = QVBoxLayout(self)
        self.main_layout.setContentsMargins(4, 4, 4, 4)
        self.main_layout.setSpacing(8)

        top_bar = QHBoxLayout()
        top_bar.setContentsMargins(0, 0, 0, 0)

        self.add_btn = self.make_tool_button(
            IconName.PLUS,
            "Add overlay layer",
            self,
            icon_size=self.ICON_SIZE,
            icon_states=self.DEFAULT_ICON_STATES,
        )
        self.add_btn.setWhatsThis(
            format_whats_this(
                "Adds a new overlay layer composited on top of the active video output "
                "for side-by-side region or blend comparison.",
                title="Add Overlay Layer",
                doc_path="plugins/first-party/#overlay",
            )
        )
        self.add_btn.clicked.connect(self._on_add_layer)

        self.enable_btn = self.make_tool_button(
            IconName.CHECK_CIRCLE,
            "Toggle overlays",
            self,
            checkable=True,
            icon_size=self.ICON_SIZE,
            icon_states=self.DEFAULT_ICON_STATES,
        )
        self.enable_btn.setWhatsThis(
            format_whats_this(
                "Enables or disables drawing all configured overlay layers in the frame viewer.",
                title="Toggle Overlays",
                doc_path="plugins/first-party/#overlay",
            )
        )
        self.enable_btn.toggled.connect(self._on_enable_toggled)

        self.edit_btn = self.make_tool_button(
            IconName.FRAME_CORNERS,
            "Toggle editing of layer regions",
            self,
            checkable=True,
            checked=False,
            icon_size=self.ICON_SIZE,
            icon_states=self.DEFAULT_ICON_STATES,
        )
        self.edit_btn.setWhatsThis(
            format_whats_this(
                "Lets you draw, move, and resize the selected overlay layer's clip region "
                "directly on the video viewer.",
                title="Edit Layer Regions",
                doc_path="plugins/first-party/#overlay",
            )
        )
        self.edit_btn.toggled.connect(self._on_edit_toggled)

        self.sync_btn = self.make_tool_button(
            IconName.LINK,
            "Sync overlay rendering with playback",
            self,
            checkable=True,
            checked=False,
            icon_size=self.ICON_SIZE,
            icon_states=self.DEFAULT_ICON_STATES,
        )
        self.sync_btn.setWhatsThis(
            format_whats_this(
                "Prefetches overlay layer frames in lockstep with video playback "
                "for frame-accurate composite playback. "
                "May reduce playback FPS on heavy filter chains.",
                title="Sync With Playback",
                doc_path="plugins/first-party/#overlay",
            )
        )
        self.sync_btn.toggled.connect(self._on_sync_toggled)

        self.clear_btn = self.make_tool_button(
            IconName.X_CIRCLE,
            "Clear all layer regions",
            self,
            icon_size=self.ICON_SIZE,
            icon_states=self.DEFAULT_ICON_STATES,
        )
        self.clear_btn.setWhatsThis(
            format_whats_this(
                "Clears custom clip rectangles from all overlay layers without deleting the layers themselves.",
                title="Clear Layer Regions",
                doc_path="plugins/first-party/#overlay",
            )
        )
        self.clear_btn.clicked.connect(self._on_clear_rects)

        top_bar.addWidget(self.add_btn)
        top_bar.addWidget(self.enable_btn)
        top_bar.addWidget(self.edit_btn)
        top_bar.addWidget(self.sync_btn)
        top_bar.addWidget(self.clear_btn)
        top_bar.addStretch()
        self.main_layout.addLayout(top_bar)

        self.layers_container = QWidget(self)
        self.layers_layout = QVBoxLayout(self.layers_container)
        self.layers_layout.setContentsMargins(0, 0, 0, 0)
        self.layers_layout.setSpacing(4)
        self.main_layout.addWidget(self.layers_container)
        self.main_layout.addStretch()

        self.button_group = QButtonGroup(self, exclusive=True)
        self._sync_toolbar_state()

        self.api.register_on_destroy(self._on_destroy)

    # Properties
    @property
    def selected_id(self) -> int | None:
        checked_id = self.button_group.checkedId()
        return checked_id if checked_id >= 0 else None

    @property
    def enabled(self) -> bool:
        return fallback(self.settings.local_.enabled, self.settings.global_.enabled)

    @property
    def sync_playback(self) -> bool:
        return fallback(self.settings.local_.sync_playback, self.settings.global_.sync_playback)

    @property
    def saved_layers(self) -> list[LayerSettings]:
        return fallback(self.settings.local_.layers, self.settings.global_.layers)

    # Plugin hooks
    @override
    def on_workspace_loaded(self) -> None:
        assert_main_thread("OverlayPlugin.on_workspace_loaded")
        # Settings sync
        self._packed.clear()
        self._playback_sources.clear()
        self.layers.clear()
        self._layer_counter = 0

        voutputs = self.api.voutputs
        current = self.api.current_voutput

        for saved in self.saved_layers:
            source = next((v for v in voutputs if v.vs_index == saved.vs_index), current)
            rect = QRect(*saved.rect) if saved.rect is not None else QRect()
            color = QColor(saved.color) if saved.color else None
            self._add_layer(
                source,
                saved.opacity,
                rect=rect,
                color=color,
                width=saved.width,
                blend_mode=saved.blend_mode,
                persist=False,
                undrawn=not saved.drawn,
            )

        with QSignalBlocker(self.enable_btn):
            self.enable_btn.setChecked(self.enabled and bool(self.layers))
        with QSignalBlocker(self.sync_btn):
            self.sync_btn.setChecked(self.sync_playback)

        self._rebuild_layer_rows()

        if self.layers:
            self._color_gen.continue_from(self.layers[-1].color)

        if self.enable_btn.isChecked() and self._is_shown:
            self._apply_to_view()

    @override
    def on_current_voutput_changed(self, voutput: VideoOutputProxy, tab_index: int) -> None:
        assert_main_thread("OverlayPlugin.on_current_voutput_changed")
        if voutput.packer.hdr:
            self._hdr_active = True
            self.setDisabled(True)
            logger.warning("The Overlay tool isn't available for HDR outputs.")
            self._clear_views()
            return

        self._hdr_active = False
        self.setEnabled(True)

        self._refresh_combos()
        if self.enable_btn.isChecked():
            self._apply_to_view()
        else:
            self._clear_views()
        self._refresh_playback_if_synced()

    @override
    def on_current_frame_changed(self, n: int) -> None:
        from_thread(self._render_frame, n)

    @override
    def get_playback_nodes(self) -> dict[str, vs.VideoNode]:
        self._playback_sources.clear()
        if (
            not Shiboken.isValid(self)
            or not self.enable_btn.isChecked()
            or not self.sync_btn.isChecked()
            or self._hdr_active
            or not self._is_shown
        ):
            return {}

        nodes = dict[str, vs.VideoNode]()
        for layer in self.layers:
            if layer.rect.isEmpty():
                continue
            key = str(layer.source.vs_index)
            if key in nodes:
                continue
            if (packed := self._packed_source(layer.source)) is not None:
                nodes[key] = packed
                self._playback_sources[key] = layer.source
        return nodes

    @override
    def on_playback_frame(self, n: int, frames: Mapping[str, vs.VideoFrame]) -> None:
        images = dict[str, QImage]()
        for key, frame in frames.items():
            if (source := self._playback_sources.get(key)) is not None:
                images[key] = source.packer_sdr.frame_to_qimage(frame)
        from_thread(self._apply_playback_images, images)

    @override
    def on_playback_stopped(self) -> None:
        assert_main_thread("OverlayPlugin.on_playback_stopped")
        self._playback_sources.clear()
        if not self.sync_btn.isChecked():
            self._render_frame(self.api.current_frame)

    @override
    def on_view_rect_selection_changed(self, group: str, rect: QRect) -> None:
        self._on_rect_changed(group, rect, persist=False)

    @override
    def on_view_rect_selection_finished(self, group: str, rect: QRect) -> None:
        self._on_rect_changed(group, rect, persist=True)

    @override
    def on_hide(self) -> None:
        self._clear_views()
        self._refresh_playback_if_synced()

    def layer_row(self, layer_id: int) -> LayerRow | None:
        return self._rows.get(layer_id)

    @property
    def _is_shown(self) -> bool:
        return not self.visibleRegion().isEmpty()

    # View application
    def _apply_to_view(self) -> None:
        view = self.api.current_view
        view.clear_overlay_layers(self)
        view.clear_rect_selections(self)

        for layer in self.layers:
            self._push_rect(view, layer)
        self._update_editable(view)
        self._render_frame(self.api.current_frame)

    def _on_rect_changed(self, group: str, rect: QRect, persist: bool) -> None:
        if (layer := self._layer_by_group(group)) is None:
            return
        was_undrawn = layer.undrawn
        layer.rect = rect
        layer.undrawn = rect.isEmpty()
        if rect.isEmpty():
            self._remove_overlay_now(layer)
        else:
            if was_undrawn:
                # Re-push so the freshly drawn selection picks up the layer's current style
                self._push_rect(self.api.current_view, layer)
            self._push_overlay_now(layer)
            if layer.image is None:
                self._render_frame(self.api.current_frame)
        if persist:
            self._persist_layers()
            active_keys = {str(item.source.vs_index) for item in self.layers if not item.rect.isEmpty()}
            if active_keys != self._playback_sources.keys():
                self._refresh_playback_if_synced()

    def _is_layer_editable(self, layer: OverlayLayer) -> bool:
        return self.enable_btn.isChecked() and layer.id == self.selected_id and self.edit_btn.isChecked()

    def _push_rect(self, view: GraphicsViewProxy, layer: OverlayLayer) -> None:
        if not self.enable_btn.isChecked():
            return
        if layer.rect.isEmpty() and not layer.undrawn:
            layer.rect = self._full_frame_rect(view)
            if not layer.rect.isEmpty():
                self._persist_layers()
            if layer.rect.isEmpty():
                return
        # An undrawn layer keeps its empty rect: the view registers it as an editable selection to draw on
        view.add_rect_selection(
            self,
            layer.rect,
            group=layer.group,
            color=layer.color,
            width=layer.width,
            rect_id=layer.id,
            editable=self._is_layer_editable(layer),
            shade=False,
        )

    def _push_overlay_now(self, layer: OverlayLayer) -> None:
        if layer.image is None or layer.rect.isEmpty() or not self.enable_btn.isChecked() or not self._is_shown:
            return
        z_order = next((i for i, item in enumerate(self.layers) if item is layer), 0)
        with suppress(NoCurrentViewError):
            self.api.current_view.set_overlay_layer(
                self,
                layer.id,
                layer.image,
                layer.rect,
                layer.opacity,
                layer.blend_mode.composition_mode,
                layer.group,
                z_order=z_order,
            )

    def _remove_overlay_now(self, layer: OverlayLayer) -> None:
        for view in self.api.views:
            view.remove_overlay_layer(self, layer.id, group=layer.group)

    def _update_editable(self, view: GraphicsViewProxy) -> None:
        for layer in self.layers:
            view.set_rect_selection_editable(self, layer.id, self._is_layer_editable(layer), group=layer.group)

    def _clear_views(self) -> None:
        for view in self.api.views:
            view.clear_overlay_layers(self)
            view.clear_rect_selections(self)
            for layer in self.layers:
                view.set_rect_selection_editable(self, layer.id, False, group=layer.group)
        for layer in self.layers:
            layer.request_gen += 1
            layer.pending = False
        self._sync_pending_ui()

    # Frame pipeline
    def _render_frame(self, n: int) -> None:
        assert_main_thread("OverlayPlugin._render_frame")
        if not Shiboken.isValid(self) or not self.enable_btn.isChecked() or self._hdr_active or not self._is_shown:
            return

        def on_success(layer: OverlayLayer, frame: vs.VideoFrame) -> QImage:
            with frame:
                return layer.source.packer_sdr.frame_to_qimage(frame)

        def on_error(layer: OverlayLayer, error: BaseException) -> None:
            self.api.notify(
                f"Failed to render overlay layer {layer.id}",
                "error",
                "Overlay",
                f"{self.identifier}.on_frame_error",
                exc_info=error,
            )

        def on_rendered(layer: OverlayLayer, gen: int, image: QImage | None) -> None:
            if (
                not Shiboken.isValid(self)
                or gen != layer.request_gen
                or not any(current is layer for current in self.layers)
            ):
                return
            layer.pending = False
            if image is None:
                layer.image = None
                self._remove_overlay_now(layer)
            else:
                layer.image = QPixmap.fromImage(image)
                self._push_overlay_now(layer)
            self._sync_pending_ui()

        is_playing = self.api.is_playing
        for layer in self.layers:
            # Nothing to draw until the user draws the layer's region
            if layer.rect.isEmpty():
                continue
            if (packed := self._packed_source(layer.source)) is None or not (0 <= n < packed.num_frames):
                layer.request_gen += 1
                layer.pending = False
                layer.image = None
                self._remove_overlay_now(layer)
                continue
            if is_playing and layer.pending:
                continue

            layer.request_gen += 1
            gen = layer.request_gen
            layer.pending = True

            success = partial(on_success, layer)
            error = partial(on_error, layer)
            render = partial(on_rendered, layer, gen)

            try:
                with self.api.vs_context():
                    fetched = vsengine.video.frame(packed, n).then(success, error).catch(error)
            except NoEnvironmentError:
                layer.pending = False
                continue

            fetched.map(render, on_loop=True)
            self._pending_tasks.add(fetched)
            fetched.add_loop_callback(lambda _, f=fetched: self._pending_tasks.discard(f))

        self._sync_pending_ui()

    def _apply_playback_images(self, images: dict[str, QImage]) -> None:
        assert_main_thread("OverlayPlugin._apply_playback_images")
        if not Shiboken.isValid(self) or not self.enable_btn.isChecked() or self._hdr_active or not self._is_shown:
            return

        for layer in self.layers:
            if layer.rect.isEmpty():
                continue
            layer.request_gen += 1
            layer.pending = False
            if (image := images.get(str(layer.source.vs_index))) is not None:
                layer.image = QPixmap.fromImage(image)
                self._push_overlay_now(layer)
            else:
                layer.image = None
                self._remove_overlay_now(layer)

        self._sync_pending_ui()

    def _refresh_playback_if_synced(self) -> None:
        if self.api.is_playing and self.sync_btn.isChecked():
            self.api.playback.refresh_nodes()

    def _packed_source(self, voutput: VideoOutputProxy) -> vs.VideoNode | None:
        if voutput in self._packed:
            return self._packed[voutput]

        try:
            with self.api.vs_context():
                packed = voutput.packer_sdr.pack_clip(voutput.vs_output.clip, voutput.vs_output.alpha)
        except NoEnvironmentError:
            return None
        except Exception:  # ruff: ignore[catch-exception-or-base-exception]
            self.api.notify(
                f"Failed to pack output {voutput.vs_name} for overlay",
                "error",
                "Overlay",
                exc_info=True,
            )
            self._packed[voutput] = None
            return None

        self._packed[voutput] = packed
        return packed

    # Layer management

    def _default_layer_source(self) -> VideoOutputProxy:
        current = self.api.current_voutput
        used = {layer.source.vs_index for layer in self.layers}
        candidates = [voutput for voutput in self.api.voutputs if voutput is not current]
        return next((v for v in candidates if v.vs_index not in used), candidates[0] if candidates else current)

    def _add_layer(
        self,
        source: VideoOutputProxy,
        opacity: float,
        rect: QRect | None,
        persist: bool,
        color: QColor | None = None,
        width: int = DEFAULT_SELECTION_WIDTH,
        blend_mode: BlendMode = BlendMode.NORMAL,
        undrawn: bool = False,
    ) -> OverlayLayer:
        layer = OverlayLayer(
            id=self._layer_counter,
            source=source,
            opacity=clamp(opacity, 0.0, 1.0),
            rect=QRect(rect) if rect else QRect(),
            color=color if color is not None and color.isValid() else self._color_gen.next_color(),
            width=clamp(width, SELECTION_WIDTH_MIN, SELECTION_WIDTH_MAX),
            blend_mode=blend_mode,
            undrawn=undrawn,
        )
        self._layer_counter += 1
        self.layers.append(layer)
        if persist:
            self._persist_layers()
        return layer

    def _layer_by_group(self, group: str) -> OverlayLayer | None:
        if not group.startswith(OverlayLayer.GROUP_PREFIX):
            return None
        try:
            layer_id = int(group[len(OverlayLayer.GROUP_PREFIX) :])
        except ValueError:
            return None
        return next((layer for layer in self.layers if layer.id == layer_id), None)

    def _full_frame_rect(self, view: GraphicsViewProxy) -> QRect:
        pixmap = view.pixmap
        if pixmap.isNull():
            return QRect()
        return QRect(0, 0, pixmap.width(), pixmap.height())

    def _persist_layers(self) -> None:
        self.settings.local_.layers = [
            LayerSettings(
                vs_index=layer.source.vs_index,
                opacity=layer.opacity,
                rect=None if layer.rect.isEmpty() else Rect.from_qrect(layer.rect),
                color=layer.color.name(),
                width=layer.width,
                blend_mode=layer.blend_mode,
                drawn=not layer.undrawn,
            )
            for layer in self.layers
        ]

    def _on_destroy(self) -> set[UnifiedFuture[QImage | None]]:
        tasks = self._pending_tasks.copy()
        self._pending_tasks.clear()
        self._debounce_timer.stop()
        self._progress_timer.stop()
        with suppress(NoCurrentViewError):
            self._clear_views()
        self.layers.clear()
        self._packed.clear()
        self._playback_sources.clear()
        self._rebuild_layer_rows()
        return tasks

    # UI
    def _sync_toolbar_state(self) -> None:
        has_layers = bool(self.layers)
        self.enable_btn.setEnabled(has_layers)
        self.edit_btn.setEnabled(has_layers)
        self.clear_btn.setEnabled(has_layers)

    def _sync_pending_ui(self) -> None:
        if any(layer.pending for layer in self.layers):
            if self._progress_shown:
                self._apply_row_pending()
            else:
                self._debounce_timer.start()
        else:
            self._debounce_timer.stop()
            self._progress_shown = False
            self._apply_row_pending()
            self._progress_timer.stop()

    def _apply_row_pending(self) -> None:
        for layer in self.layers:
            if (row := self._rows.get(layer.id)) is not None:
                row.pending = self._progress_shown and layer.pending

    def _rebuild_layer_rows(self, selected_id: int | None = None) -> None:
        if selected_id not in {layer.id for layer in self.layers}:
            selected_id = self.layers[0].id if self.layers else None

        while item := self.layers_layout.takeAt(0):
            if widget := item.widget():
                widget.deleteLater()
        self._rows.clear()
        for button in self.button_group.buttons():
            self.button_group.removeButton(button)

        for layer in self.layers:
            self.layers_layout.addWidget(self._create_layer_row(layer, selected_id))
        self._sync_toolbar_state()
        self._apply_row_pending()

    def _create_layer_row(self, layer: OverlayLayer, selected_id: int | None) -> LayerRow:
        remove_btn = self.make_tool_button(IconName.X_CIRCLE, "Remove layer", icon_states=self.DEFAULT_ICON_STATES)
        row = LayerRow(remove_btn, self.layers_container, opacity_max=self.OPACITY_SLIDER_MAX)
        self._rows[layer.id] = row

        row.select_radio.setChecked(layer.id == selected_id)
        self.button_group.addButton(row.select_radio, layer.id)
        row.select_radio.toggled.connect(self._on_layer_selected)
        row.selectRequested.connect(partial(row.select_radio.setChecked, True))

        self._fill_source_combo(row.source_combo, layer.source)
        row.source_combo.currentIndexChanged.connect(partial(self._on_source_changed, layer.id))

        with QSignalBlocker(row.blend_mode_combo):
            row.blend_mode_combo.setCurrentIndex(list(BlendMode).index(layer.blend_mode))
        row.blend_mode_combo.currentIndexChanged.connect(partial(self._on_blend_mode_changed, layer.id))

        with QSignalBlocker(row.width_spin):
            row.width_spin.setValue(layer.width)
        row.width_spin.valueChanged.connect(partial(self._on_width_changed, layer.id))

        row.opacity_slider.setValue(round(layer.opacity * self.OPACITY_SLIDER_MAX))
        row.opacity_slider.setToolTip(f"{round(layer.opacity * 100)}%")
        row.opacity_slider.valueChanged.connect(partial(self._on_opacity_changed, layer.id))

        row.color_picker.color = layer.color
        row.color_picker.colorChanged.connect(partial(self._on_color_changed, layer.id))

        remove_btn.clicked.connect(partial(self._on_remove_layer, layer.id))

        return row

    def _fill_source_combo(self, combo: QComboBox, selected: VideoOutputProxy) -> None:
        with QSignalBlocker(combo):
            combo.clear()
            for voutput in self.api.voutputs:
                combo.addItem(voutput.vs_name, voutput.vs_index)
            index = combo.findData(selected.vs_index)
            combo.setCurrentIndex(max(index, 0))

    def _refresh_combos(self) -> None:
        for layer in self.layers:
            if (row := self._rows.get(layer.id)) is not None:
                self._fill_source_combo(row.source_combo, layer.source)

    def _show_draw_hint(self) -> None:
        if self.edit_btn.isChecked():
            text = "Drag in the video view to draw the new layer's region"
        else:
            text = "Enable region editing with this button,\nthen drag in the video view to draw the new layer's region"
        QToolTip.showText(self.edit_btn.mapToGlobal(QPoint(0, self.edit_btn.height())), text, self.edit_btn)

    # Slots
    @Slot()
    def _on_loading_debounce_timeout(self) -> None:
        if not any(layer.pending for layer in self.layers):
            return
        self._progress_shown = True
        self._apply_row_pending()
        self._progress_timer.start()

    @Slot()
    def _animate_progress(self) -> None:
        if not (rows := [row for row in self._rows.values() if row.pending]):
            self._progress_timer.stop()
            return
        delta = self.PROGRESS_INTERVAL_MS / self.PROGRESS_LOOP_MS
        for row in rows:
            row.advance_progress(delta)

    @Slot(bool)
    def _on_enable_toggled(self, checked: bool) -> None:
        self.update_local_settings(enabled=checked)

        if checked:
            self._apply_to_view()
        else:
            self._clear_views()
        self._refresh_playback_if_synced()

    @Slot(bool)
    def _on_edit_toggled(self, checked: bool) -> None:
        if checked:
            self.enable_btn.setChecked(True)
        self._update_editable(self.api.current_view)

    @Slot(bool)
    def _on_sync_toggled(self, checked: bool) -> None:
        self.update_local_settings(sync_playback=checked)
        if self.api.is_playing:
            self.api.playback.refresh_nodes()

    @Slot()
    def _on_clear_rects(self) -> None:
        if not self.layers:
            return

        for view in self.api.views:
            view.clear_overlay_layers(self)
            view.clear_rect_selections(self)

        view = self.api.current_view
        for layer in self.layers:
            layer.rect = QRect()
            layer.undrawn = True
            self._push_rect(view, layer)
        self._persist_layers()
        self._refresh_playback_if_synced()

    @Slot()
    def _on_add_layer(self) -> None:
        layer = self._add_layer(
            self._default_layer_source(),
            self.DEFAULT_OPACITY,
            rect=None,
            persist=True,
            undrawn=True,
        )
        self._sync_toolbar_state()
        self.layers_layout.addWidget(self._create_layer_row(layer, layer.id))

        was_enabled = self.enable_btn.isChecked()
        self.enable_btn.setChecked(True)
        self.edit_btn.setChecked(True)
        if was_enabled:
            self._push_rect(self.api.current_view, layer)
            self._render_frame(self.api.current_frame)
        self._show_draw_hint()

    @Slot(bool)
    def _on_layer_selected(self, checked: bool) -> None:
        if not checked:
            return
        self._update_editable(self.api.current_view)

    def _on_source_changed(self, layer_id: int, index: int) -> None:
        layer = next((layer for layer in self.layers if layer.id == layer_id), None)
        row = self._rows.get(layer_id)
        if layer is None or row is None:
            return
        vs_index = row.source_combo.itemData(index)
        source = next((v for v in self.api.voutputs if v.vs_index == vs_index), None)
        if source is None or source == layer.source:
            return

        layer.source = source
        layer.image = None
        layer.request_gen += 1
        self._remove_overlay_now(layer)
        self._persist_layers()
        self._render_frame(self.api.current_frame)
        self._refresh_playback_if_synced()

    def _on_blend_mode_changed(self, layer_id: int, index: int) -> None:
        layer = next((layer for layer in self.layers if layer.id == layer_id), None)
        row = self._rows.get(layer_id)
        if layer is None or row is None:
            return
        try:
            # itemData of a StrEnum comes back as its plain string value
            mode = BlendMode(row.blend_mode_combo.itemData(index))
        except ValueError:
            return
        if mode is layer.blend_mode:
            return

        layer.blend_mode = mode
        self._persist_layers()
        self._push_overlay_now(layer)

    def _on_opacity_changed(self, layer_id: int, value: int) -> None:
        if (layer := next((layer for layer in self.layers if layer.id == layer_id), None)) is None:
            return

        layer.opacity = value / self.OPACITY_SLIDER_MAX
        if (row := self._rows.get(layer_id)) is not None:
            slider = row.opacity_slider
            text = f"{value}%"
            slider.setToolTip(text)
            if slider.isVisible():
                QToolTip.showText(QCursor.pos(), text, slider)

        self._persist_layers()
        self._push_overlay_now(layer)

    def _on_color_changed(self, layer_id: int, color: QColor) -> None:
        layer = next((layer for layer in self.layers if layer.id == layer_id), None)
        if layer is None or not color.isValid():
            return

        layer.color = color
        if (row := self._rows.get(layer_id)) is not None:
            row.update()

        if layer_id == self.layers[-1].id:
            self._color_gen.continue_from(color)

        self._persist_layers()
        self._push_rect(self.api.current_view, layer)

    def _on_width_changed(self, layer_id: int, value: int) -> None:
        layer = next((layer for layer in self.layers if layer.id == layer_id), None)
        if layer is None:
            return
        layer.width = value
        self._persist_layers()
        self._push_rect(self.api.current_view, layer)

    def _on_remove_layer(self, layer_id: int, checked: bool = False) -> None:
        index = next((i for i, layer in enumerate(self.layers) if layer.id == layer_id), None)
        if index is None:
            return

        layer = self.layers[index]
        selected_id = self.selected_id
        if layer_id == self.layers[-1].id and len(self.layers) >= 2:
            self._color_gen.continue_from(self.layers[-2].color)

        self.layers.remove(layer)
        self._rows.pop(layer_id, None)

        for view in self.api.views:
            view.set_rect_selection_editable(self, layer_id, False, group=layer.group)
            view.clear_rect_selections(self, group=layer.group)
            view.remove_overlay_layer(self, layer_id, group=layer.group)

        self._persist_layers()
        if selected_id == layer_id and self.layers:
            selected_id = self.layers[min(index, len(self.layers) - 1)].id
        self._rebuild_layer_rows(selected_id)
        self._update_editable(self.api.current_view)
        self._sync_pending_ui()

        if not self.layers:
            self.enable_btn.setChecked(False)
            self.edit_btn.setChecked(False)
        else:
            self._refresh_playback_if_synced()
