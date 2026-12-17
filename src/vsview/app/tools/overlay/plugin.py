from concurrent.futures import wait
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from logging import getLogger
from typing import ClassVar, override

import vapoursynth as vs
import vsengine.video
from jetpytools import clamp, fallback
from PySide6.QtCore import QPoint, QRect, QSignalBlocker, QSize, Qt, QTimer, Slot
from PySide6.QtGui import QColor, QCursor, QImage, QPixmap
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QHBoxLayout,
    QRadioButton,
    QSlider,
    QSpinBox,
    QToolTip,
    QVBoxLayout,
    QWidget,
)
from vsengine import UnifiedFuture

from vsview.api import (
    ColorGenerator,
    ColorPickerInput,
    GraphicsViewProxy,
    IconName,
    IconReloadMixin,
    NoCurrentViewError,
    PluginAPI,
    VideoOutputProxy,
    WidgetPluginBase,
    run_in_loop,
)

from .constants import DEFAULT_SELECTION_WIDTH, SELECTION_WIDTH_MAX, SELECTION_WIDTH_MIN, BlendMode
from .settings import GlobalSettings, LayerSettings, LocalSettings, Rect
from .ui import LayerRow

logger = getLogger(__name__)


@dataclass(slots=True)
class OverlayLayer:
    """Runtime state of one compare layer. `rect` is in base-image pixel coordinates."""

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
    default_visible_as_panel = False

    RENDER_CACHE_SIZE = 8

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
        self.selected_id: int | None = None
        self._color_gen = ColorGenerator()
        self._packed = dict[VideoOutputProxy, vs.VideoNode]()
        self._combos = dict[int, QComboBox]()
        self._blend_combos = dict[int, QComboBox]()
        self._opacity_sliders = dict[int, QSlider]()
        self._color_pickers = dict[int, ColorPickerInput]()
        self._width_spins = dict[int, QSpinBox]()
        self._layer_counter = 0
        self._pending_frame: int | None = None
        self._pending_tasks = set[UnifiedFuture[None]]()
        self._render_scheduled = False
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
            "Add compare layer",
            self,
            icon_size=self.ICON_SIZE,
            icon_states=self.DEFAULT_ICON_STATES,
        )
        self.add_btn.clicked.connect(self._on_add_layer)

        self.enable_btn = self.make_tool_button(
            IconName.COPY,
            "Toggle compare overlays",
            self,
            checkable=True,
            icon_size=self.ICON_SIZE,
            icon_states=self.DEFAULT_ICON_STATES,
        )
        self.enable_btn.toggled.connect(self._on_enable_toggled)

        self.edit_btn = self.make_tool_button(
            IconName.FRAME_CORNERS,
            "Toggle editing of the layer regions in the view",
            self,
            checkable=True,
            checked=True,
            icon_size=self.ICON_SIZE,
            icon_states=self.DEFAULT_ICON_STATES,
        )
        self.edit_btn.toggled.connect(self._on_edit_toggled)

        self.clear_btn = self.make_tool_button(
            IconName.X_CIRCLE,
            "Reset all layer regions to the full frame",
            self,
            icon_size=self.ICON_SIZE,
            icon_states=self.DEFAULT_ICON_STATES,
        )
        self.clear_btn.clicked.connect(self._on_clear_rects)

        top_bar.addWidget(self.add_btn)
        top_bar.addWidget(self.enable_btn)
        top_bar.addWidget(self.edit_btn)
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

        self.api.register_on_destroy(self._on_destroy)

    # Properties
    @property
    def enabled(self) -> bool:
        return fallback(self.settings.local_.enabled, self.settings.global_.enabled)

    @property
    def saved_layers(self) -> list[LayerSettings]:
        return fallback(self.settings.local_.layers, self.settings.global_.layers)

    # Plugin hooks
    @override
    @run_in_loop(return_future=False)
    def on_workspace_loaded(self) -> None:
        # Settings sync
        self._packed.clear()
        self.layers.clear()
        self._layer_counter = 0
        self.selected_id = None

        voutputs = self.api.voutputs
        current = self.api.current_voutput

        for saved in self.saved_layers:
            source = next((v for v in voutputs if v.vs_index == saved.vs_index), None)
            if source is None:
                source = current
            if source is None:
                continue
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

        if not self.layers:
            self._add_layer(current, self.DEFAULT_OPACITY, rect=None, persist=False)

        with QSignalBlocker(self.enable_btn):
            self.enable_btn.setChecked(self.enabled)

        self._rebuild_layer_rows()

        if self.enabled:
            self._apply_to_view()

    @override
    def on_workspace_destroy(self) -> None:
        self._on_destroy()

    @override
    @run_in_loop(return_future=False)
    def on_current_voutput_changed(self, voutput: VideoOutputProxy, tab_index: int) -> None:
        if voutput.packer.hdr:
            self._hdr_active = True
            self.setDisabled(True)
            logger.warning("The Overlay tool isn't available for HDR outputs.")
            self._clear_view()
            return

        self._hdr_active = False
        self.setEnabled(True)

        self._refresh_combos()
        if self.enabled:
            self._apply_to_view()

        super().on_current_voutput_changed(voutput, tab_index)

    @override
    def on_current_frame_changed(self, n: int) -> None:
        self._schedule_render(n)

    @override
    def on_view_rect_selection_changed(self, group: str, rect: QRect) -> None:
        self._on_rect_changed(group, rect, persist=False)

    @override
    def on_view_rect_selection_finished(self, group: str, rect: QRect) -> None:
        self._on_rect_changed(group, rect, persist=True)

    @override
    def on_hide(self) -> None:
        self._clear_view()

    # View application
    def _apply_to_view(self) -> None:
        view = self.api.current_view

        for layer in self.layers:
            self._push_rect(view, layer)
        self._update_editable(view)
        self._schedule_render(self.api.current_frame)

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
                self._schedule_render(self.api.current_frame)
        if persist:
            self._persist_layers()

    def _is_layer_editable(self, layer: OverlayLayer) -> bool:
        return layer.id == self.selected_id and self.edit_btn.isChecked()

    def _push_rect(self, view: GraphicsViewProxy, layer: OverlayLayer) -> None:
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
        if layer.image is not None and not layer.rect.isEmpty():
            self.api.current_view.set_overlay_layer(
                self,
                layer.id,
                layer.image,
                layer.rect,
                layer.opacity,
                layer.blend_mode.composition_mode,
                layer.group,
            )

    def _remove_overlay_now(self, layer: OverlayLayer) -> None:
        self.api.current_view.remove_overlay_layer(self, layer.id, group=layer.group)

    def _update_editable(self, view: GraphicsViewProxy) -> None:
        for layer in self.layers:
            view.set_rect_selection_editable(self, layer.id, self._is_layer_editable(layer), group=layer.group)

    def _clear_view(self) -> None:
        view = self.api.current_view
        view.clear_overlay_layers(self)
        view.clear_rect_selections(self)
        for layer in self.layers:
            layer.pending = False
            view.set_rect_selection_editable(self, layer.id, False, group=layer.group)
        self._sync_pending_ui()

    # Frame pipeline
    @run_in_loop(return_future=False)
    def _schedule_render(self, n: int) -> None:
        if not self.enable_btn.isChecked() or self._hdr_active or not self.isVisible():
            return
        self._pending_frame = n
        if not self._render_scheduled:
            self._render_scheduled = True
            QTimer.singleShot(0, self._render_pending)

    def _render_pending(self) -> None:
        self._render_scheduled = False
        if (n := self._pending_frame) is None:
            return

        def on_success(layer: OverlayLayer, frame: vs.VideoFrame) -> QImage:
            with frame:
                return layer.source.packer_sdr.frame_to_qimage(frame)

        def on_error(layer: OverlayLayer, error: BaseException) -> None:
            logger.error("Failed to render compare layer %d", layer.id, exc_info=error)
            self.api.notify(
                f"Failed to render compare layer {layer.id}",
                "error",
                "Overlay",
                f"{self.identifier}.on_frame_error",
            )

        def on_rendered(layer: OverlayLayer, gen: int, image: QImage | None) -> None:
            if layer not in self.layers or gen != layer.request_gen:
                return
            layer.pending = False
            if image is None:
                self._remove_overlay_now(layer)
            else:
                layer.image = QPixmap.fromImage(image)
                self._push_overlay_now(layer)
            self._sync_pending_ui()

        self._pending_frame = None
        for layer in self.layers:
            # Nothing to draw until the user draws the layer's region
            if layer.rect.isEmpty() or (packed := self._packed_source(layer.source)) is None:
                continue

            layer.request_gen += 1
            gen = layer.request_gen
            layer.pending = True
            self._push_overlay_now(layer)

            success = partial(on_success, layer)
            error = partial(on_error, layer)
            render = partial(on_rendered, layer, gen)

            with self.api.vs_context():
                fut = vsengine.video.frame(packed, n).then(success, error).map(render, on_loop=True)
                self._pending_tasks.add(fut)
                fut.add_done_callback(lambda _, f=fut: self._pending_tasks.discard(f))

        self._sync_pending_ui()

    def _packed_source(self, voutput: VideoOutputProxy) -> vs.VideoNode | None:
        if voutput in self._packed:
            return self._packed[voutput]

        with self.api.vs_context():
            try:
                packed = voutput.packer_sdr.pack_clip(voutput.vs_output.clip, voutput.vs_output.alpha)
            except Exception:
                msg = f"Failed to pack output {voutput.vs_name} for overlay"
                logger.exception(msg)
                self.api.notify(msg, "error", "Overlay")
                return None
            self._packed[voutput] = packed

        return packed

    # Layer management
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
        if self.selected_id is None:
            self.selected_id = layer.id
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

    def _on_destroy(self) -> None:
        tasks = self._pending_tasks.copy()
        self._pending_tasks.clear()
        self._debounce_timer.stop()
        self._progress_timer.stop()
        self.layers.clear()
        self._packed.clear()
        with suppress(NoCurrentViewError):
            self._clear_view()
        wait(tasks, timeout=10)

    # UI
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

    def _rebuild_layer_rows(self) -> None:
        while item := self.layers_layout.takeAt(0):
            if widget := item.widget():
                widget.deleteLater()
        self._combos.clear()
        self._blend_combos.clear()
        self._opacity_sliders.clear()
        self._color_pickers.clear()
        self._width_spins.clear()
        self._rows.clear()
        for button in self.button_group.buttons():
            self.button_group.removeButton(button)

        for layer in self.layers:
            self.layers_layout.addWidget(self._create_layer_row(layer))
        self._apply_row_pending()

    def _create_layer_row(self, layer: OverlayLayer) -> LayerRow:
        row = LayerRow(layer.color, self.layers_container)
        self._rows[layer.id] = row
        layout = QHBoxLayout(row)
        layout.setContentsMargins(4, 2, 4, 2)
        layout.setSpacing(6)

        radio = QRadioButton(row)
        radio.setChecked(layer.id == self.selected_id)
        radio.setToolTip("Select this layer to edit its region in the video view")
        self.button_group.addButton(radio, layer.id)
        radio.toggled.connect(partial(self._on_layer_selected, layer.id))
        layout.addWidget(radio)

        combo = QComboBox(row)
        combo.setObjectName("sourceCombo")
        self._fill_source_combo(combo, layer.source)
        combo.currentIndexChanged.connect(partial(self._on_source_changed, layer.id))
        self._combos[layer.id] = combo
        layout.addWidget(combo, 1)

        blend = QComboBox(row)
        blend.setObjectName("blendModeCombo")
        for mode in BlendMode:
            blend.addItem(mode.label, mode)
        with QSignalBlocker(blend):
            blend.setCurrentIndex(list(BlendMode).index(layer.blend_mode))
        blend.setToolTip("Blend mode used to draw this layer over the current frame")
        blend.currentIndexChanged.connect(partial(self._on_blend_mode_changed, layer.id))
        self._blend_combos[layer.id] = blend
        layout.addWidget(blend)

        spin = QSpinBox(row, suffix=" px", minimum=SELECTION_WIDTH_MIN, maximum=SELECTION_WIDTH_MAX, value=layer.width)
        spin.setToolTip("Pen width of this layer's selection rectangle outline in pixels")
        spin.valueChanged.connect(partial(self._on_width_changed, layer.id))
        self._width_spins[layer.id] = spin
        layout.addWidget(spin)

        slider = QSlider(Qt.Orientation.Horizontal, row)
        slider.setRange(0, self.OPACITY_SLIDER_MAX)
        slider.setValue(round(layer.opacity * self.OPACITY_SLIDER_MAX))
        slider.setMaximumWidth(120)
        slider.setToolTip(f"{round(layer.opacity * 100)}%")
        slider.valueChanged.connect(partial(self._on_opacity_changed, layer.id))
        self._opacity_sliders[layer.id] = slider
        layout.addWidget(slider)

        picker = ColorPickerInput(row, show_hex=False)
        picker.setToolTip("Outline color of this layer's selection rectangle")
        picker.color = layer.color
        picker.colorChanged.connect(partial(self._on_color_changed, layer.id))
        self._color_pickers[layer.id] = picker
        layout.addWidget(picker)

        remove_btn = self.make_tool_button(IconName.X_CIRCLE, "Remove layer", row, icon_states=self.DEFAULT_ICON_STATES)
        remove_btn.clicked.connect(partial(self._on_remove_layer, layer.id))
        layout.addWidget(remove_btn)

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
            if (combo := self._combos.get(layer.id)) is not None:
                self._fill_source_combo(combo, layer.source)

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
            created = False
            if not self.layers:
                current = self.api.current_voutput
                self._add_layer(current, self.DEFAULT_OPACITY, rect=None, persist=True, undrawn=True)
                self._rebuild_layer_rows()
                created = True
            self._apply_to_view()
            if created:
                self._show_draw_hint()
        else:
            self._clear_view()

    @Slot(bool)
    def _on_edit_toggled(self, checked: bool) -> None:
        self._update_editable(self.api.current_view)

    @Slot()
    def _on_clear_rects(self) -> None:
        view = self.api.current_view
        full = self._full_frame_rect(view)

        for layer in self.layers:
            layer.rect = QRect(full)
            layer.undrawn = False
            self._push_rect(view, layer)
            self._push_overlay_now(layer)
        self._persist_layers()

    @Slot()
    def _on_add_layer(self) -> None:
        current = self.api.current_voutput

        layer = self._add_layer(current, self.DEFAULT_OPACITY, rect=None, persist=True, undrawn=True)
        self.selected_id = layer.id
        self._rebuild_layer_rows()

        view = self.api.current_view
        self._push_rect(view, layer)
        self._update_editable(view)
        self._schedule_render(self.api.current_frame)
        self._show_draw_hint()

    @Slot(int, bool)
    def _on_layer_selected(self, layer_id: int, checked: bool) -> None:
        if not checked:
            return
        self.selected_id = layer_id
        self._update_editable(self.api.current_view)

    @Slot(int, int)
    def _on_source_changed(self, layer_id: int, index: int) -> None:
        layer = next((layer for layer in self.layers if layer.id == layer_id), None)
        combo = self._combos.get(layer_id)
        if layer is None or combo is None:
            return
        vs_index = combo.itemData(index)
        source = next((v for v in self.api.voutputs if v.vs_index == vs_index), None)
        if source is None or source == layer.source:
            return

        layer.source = source
        layer.image = None
        layer.request_gen += 1
        self._persist_layers()
        self._schedule_render(self.api.current_frame)

    @Slot(int, int)
    def _on_blend_mode_changed(self, layer_id: int, index: int) -> None:
        layer = next((layer for layer in self.layers if layer.id == layer_id), None)
        combo = self._blend_combos.get(layer_id)
        if layer is None or combo is None:
            return
        try:
            # itemData of a StrEnum comes back as its plain string value
            mode = BlendMode(combo.itemData(index))
        except ValueError:
            return
        if mode is layer.blend_mode:
            return

        layer.blend_mode = mode
        self._persist_layers()
        self._push_overlay_now(layer)

    @Slot(int, int)
    def _on_opacity_changed(self, layer_id: int, value: int) -> None:
        if (layer := next((layer for layer in self.layers if layer.id == layer_id), None)) is None:
            return

        layer.opacity = value / self.OPACITY_SLIDER_MAX
        if (slider := self._opacity_sliders.get(layer_id)) is not None:
            text = f"{value}%"
            slider.setToolTip(text)
            if slider.isVisible():
                QToolTip.showText(QCursor.pos(), text, slider)

        self._persist_layers()
        self._push_overlay_now(layer)

    @Slot(int, QColor)
    def _on_color_changed(self, layer_id: int, color: QColor) -> None:
        layer = next((layer for layer in self.layers if layer.id == layer_id), None)
        if layer is None or not color.isValid():
            return
        layer.color = color
        if (row := self._rows.get(layer_id)) is not None:
            row.color = color
        self._persist_layers()
        self._push_rect(self.api.current_view, layer)

    @Slot(int, int)
    def _on_width_changed(self, layer_id: int, value: int) -> None:
        layer = next((layer for layer in self.layers if layer.id == layer_id), None)
        if layer is None:
            return
        layer.width = value
        self._persist_layers()
        self._push_rect(self.api.current_view, layer)

    @Slot(int, bool)
    def _on_remove_layer(self, layer_id: int, checked: bool = False) -> None:
        if (layer := next((layer for layer in self.layers if layer.id == layer_id), None)) is None:
            return

        self.layers.remove(layer)
        self._combos.pop(layer_id, None)
        self._blend_combos.pop(layer_id, None)
        self._opacity_sliders.pop(layer_id, None)
        self._color_pickers.pop(layer_id, None)
        self._width_spins.pop(layer_id, None)
        self._rows.pop(layer_id, None)

        view = self.api.current_view
        view.clear_rect_selections(self, group=layer.group)
        view.remove_overlay_layer(self, layer_id, group=layer.group)

        if self.selected_id == layer_id:
            self.selected_id = self.layers[0].id if self.layers else None

        self._persist_layers()
        self._rebuild_layer_rows()
        self._update_editable(self.api.current_view)
        self._sync_pending_ui()
