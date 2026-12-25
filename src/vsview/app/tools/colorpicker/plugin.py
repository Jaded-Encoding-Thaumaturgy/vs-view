from __future__ import annotations

import ctypes
from colorsys import rgb_to_hls, rgb_to_hsv
from enum import Enum, auto
from functools import partial
from logging import getLogger
from math import ceil, floor, log, log10
from struct import unpack
from typing import Annotated, Any, override

import vapoursynth as vs
from jetpytools import clamp
from pydantic import BaseModel
from PySide6.QtCore import QPoint, QSize, Qt, Slot
from PySide6.QtGui import QContextMenuEvent, QCursor, QImage, QMouseEvent, QResizeEvent
from PySide6.QtWidgets import (
    QApplication,
    QBoxLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QToolButton,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from vsview.api import (
    IconName,
    IconReloadMixin,
    NotificationSeverity,
    Packer,
    PluginAPI,
    Spin,
    VideoOutputProxy,
    WidgetPluginBase,
    assert_main_thread,
    format_whats_this,
    get_monospace_font,
)

from .utils import get_chroma_offsets, scale_value_to_float

logger = getLogger(__name__)

# ctypes data types for pixel extraction
DATA_TYPES: dict[vs.SampleType, dict[int, type[ctypes._SimpleCData[Any]]]] = {
    vs.INTEGER: {
        1: ctypes.c_uint8,
        2: ctypes.c_uint16,
        4: ctypes.c_uint32,
    },
    vs.FLOAT: {
        2: ctypes.c_char,  # half-float handled specially via struct.unpack
        4: ctypes.c_float,
    },
}


class TrackingState(Enum):
    INACTIVE = auto()
    """Eyedropper mode off"""

    ACTIVE = auto()
    """Tracking mouse movement"""

    DEACTIVATING = auto()
    """Right-clicked, waiting for context menu block"""


class PositionLabel(QLabel):
    def __init__(self, parent: QWidget, font_size: int = 12) -> None:
        super().__init__("Pos: —, —", parent)
        self.setFont(get_monospace_font(font_size))
        self.setCursor(Qt.CursorShape.IBeamCursor)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._cursor_pos = QPoint(0, 0)

    @property
    def cursor_pos(self) -> QPoint:
        return self._cursor_pos

    @cursor_pos.setter
    def cursor_pos(self, value: QPoint) -> None:
        self._cursor_pos = value
        self.setText(f"Pos: {self._cursor_pos.x()}, {self._cursor_pos.y()}")


class GlobalSettings(BaseModel):
    __section_whats_this__ = format_whats_this(
        "", title="Color Picker Settings", doc_path="plugins/first-party/#color-picker"
    )

    decimals_nb: Annotated[
        int,
        Spin(
            label="Decimals",
            min=0,
            max=10,
            tooltip="Decimal places for normalized and float values",
            whats_this=format_whats_this(
                "Number of decimal digits displayed for normalized (0.0-1.0) and floating-point pixel samples.",
                title="Decimal Precision",
                doc_path="plugins/first-party/#color-picker",
            ),
        ),
    ] = 5


class ColorPickerPlugin(WidgetPluginBase[GlobalSettings], IconReloadMixin):
    identifier = "jet_vsview_colorpicker"
    display_name = "Color Picker"

    # Grid column indices
    COL_LABEL = 0
    COL_VALUES_START = 1

    RGBA_FORMATS: tuple[QImage.Format, ...] = tuple(p.qt_alpha for p in Packer.FormatConfig)

    def __init__(self, parent: QWidget, api: PluginAPI) -> None:
        super().__init__(parent, api)
        IconReloadMixin.__init__(self)

        self.tracking = TrackingState.INACTIVE

        self.current_num_planes = 0
        self.current_rgb_cols = 3  # Track RGB columns (3 for RGB, 4 for RGBA)

        # Format strings for source values
        self.src_hex_fmt = ""
        self.src_dec_fmt = ""
        self.src_norm_fmt = f"{{:.{self.settings.global_.decimals_nb}f}}"

        # Value label storage: {row_name: [labels]}
        self.src_labels = dict[str, list[QLabel]]()
        self.rgb_labels = dict[str, list[QLabel]]()
        self.src_copy_btns = dict[str, QToolButton]()
        self.rgb_copy_btns = dict[str, QToolButton]()

        self.setup_ui()
        self.api.globalSettingsChanged.connect(self._on_global_settings_changed)
        self.api.register_on_destroy(lambda: self.eyedropper_btn.setChecked(False))

    def setup_ui(self) -> None:
        self.main_container = QWidget(self)
        self.main_container.setMaximumWidth(1000)
        self.main_container.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self.outer_layout = QHBoxLayout(self)
        self.outer_layout.setContentsMargins(0, 0, 0, 0)
        self.outer_layout.setSpacing(0)
        self.outer_layout.addStretch(1)
        self.outer_layout.addWidget(self.main_container, alignment=Qt.AlignmentFlag.AlignLeft)
        self.outer_layout.addStretch(1)

        self.main_layout = QVBoxLayout(self.main_container)
        self.main_layout.setContentsMargins(4, 4, 4, 4)
        self.main_layout.setSpacing(8)

        # Top bar: toggle & position
        top_bar_layout = QBoxLayout(QBoxLayout.Direction.LeftToRight)

        self.position_label = PositionLabel(self)
        self.position_label.setWhatsThis(
            format_whats_this(
                "Pixel coordinates (X, Y) of the sampled point in the active video frame.",
                title="Sampled Position",
                doc_path="plugins/first-party/#color-picker",
            )
        )
        top_bar_layout.addWidget(self.position_label)

        top_bar_layout.addStretch()

        self.color_preview = QLabel(self)
        self.color_preview.setFixedSize(32, 24)
        self.color_preview.setStyleSheet("background-color: transparent; border-radius: 4px;")
        self.color_preview.setWhatsThis(
            format_whats_this(
                "Live color swatch of the rendered RGB pixel under the eyedropper.",
                title="Color Preview",
                doc_path="plugins/first-party/#color-picker",
            )
        )
        top_bar_layout.addWidget(self.color_preview)

        self.eyedropper_btn = self.make_tool_button(
            IconName.PIPETTE,
            "Pick color from image",
            self,
            checkable=True,
            icon_size=QSize(24, 24),
            icon_states=self.DEFAULT_ICON_STATES,
        )
        self.eyedropper_btn.setWhatsThis(
            format_whats_this(
                "Toggles live pixel sampling over the frame viewer. "
                "Left-click to freeze a pixel; right-click to exit eyedropper mode.",
                title="Color Eyedropper",
                doc_path="plugins/first-party/#color-picker",
            )
        )
        self.eyedropper_btn.toggled.connect(self._on_eyedropper_toggle)
        top_bar_layout.addWidget(self.eyedropper_btn)

        self.main_layout.addLayout(top_bar_layout)

        # Container for the two groups (responsive layout)
        self.groups_layout = QBoxLayout(QBoxLayout.Direction.TopToBottom)
        self.groups_layout.setSpacing(8)
        self.main_layout.addLayout(self.groups_layout)

        group_font = self.font()
        group_font.setPointSize(10)

        # Source section
        self.src_group = QGroupBox("Source", self)
        self.src_group.setWhatsThis(
            format_whats_this(
                "Raw native plane values read directly from the VapourSynth source frame (such as Y, U, V or R, G, B) "
                "in decimal, normalized, and hexadecimal form.",
                title="Source Plane Values",
                doc_path="plugins/first-party/#color-picker",
            )
        )
        self.src_group.setFont(group_font)
        self.src_grid = QGridLayout(self.src_group)
        self.src_grid.setContentsMargins(4, 4, 4, 4)
        self.src_grid.setSpacing(2)
        self.groups_layout.addWidget(self.src_group)

        # Rendered section
        self.rgb_group = QGroupBox("Rendered (RGB)", self)
        self.rgb_group.setWhatsThis(
            format_whats_this(
                "Color-managed display RGB values (plus HLS and HSV conversions) "
                "sampled from the rendered viewer image.",
                title="Rendered RGB Values",
                doc_path="plugins/first-party/#color-picker",
            )
        )
        self.rgb_group.setFont(group_font)
        self.rgb_grid = QGridLayout(self.rgb_group)
        self.rgb_grid.setContentsMargins(4, 4, 4, 4)
        self.rgb_grid.setSpacing(2)
        self.groups_layout.addWidget(self.rgb_group)

        # Initialize grids
        self.setup_grid_rows(
            self.src_grid,
            self.src_labels,
            self.src_copy_btns,
            ["Dec", "Norm", "Hex"],
            3,
        )
        self.setup_grid_rows(
            self.rgb_grid,
            self.rgb_labels,
            self.rgb_copy_btns,
            ["Dec", "Norm", "Hex", "HLS", "HSV"],
            self.current_rgb_cols,
        )

        self.main_layout.addStretch()

    @override
    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)

        if self.height() < 350 and self.width() > 300:
            self.groups_layout.setDirection(QBoxLayout.Direction.LeftToRight)
        else:
            self.groups_layout.setDirection(QBoxLayout.Direction.TopToBottom)

    # Plugin hooks
    @override
    def on_current_voutput_changed(self, voutput: VideoOutputProxy, tab_index: int) -> None:
        # TODO: Add support for HDR
        if voutput.packer.hdr:
            self.setDisabled(True)
            logger.warning("The ColorPicker tool isn't available on HDR outputs.")
        else:
            self.setEnabled(True)

        if self.tracking == TrackingState.ACTIVE and not self.api.is_playing:
            self._refresh_tracking()

    @override
    def on_frame_displayed(self, n: int) -> None:
        if self.tracking == TrackingState.ACTIVE:
            self._refresh_tracking()

    @override
    def on_view_context_menu(self, event: QContextMenuEvent) -> None:
        if self.tracking == TrackingState.DEACTIVATING or self.eyedropper_btn.isChecked():
            self.eyedropper_btn.setChecked(False)
            event.ignore()

    @override
    def on_view_mouse_moved(self, event: QMouseEvent) -> None:
        if self.tracking == TrackingState.DEACTIVATING and event.buttons() == Qt.MouseButton.NoButton:
            self.tracking = TrackingState.ACTIVE
            self.api.current_view.viewport.set_cursor(Qt.CursorShape.CrossCursor)

        if self.tracking == TrackingState.ACTIVE and not self.api.is_playing:
            self.update_labels(event.position().toPoint())

    @override
    def on_view_mouse_pressed(self, event: QMouseEvent) -> None:
        if self.tracking == TrackingState.ACTIVE and event.button() == Qt.MouseButton.RightButton:
            self.tracking = TrackingState.DEACTIVATING
            self.api.current_view.viewport.set_cursor(Qt.CursorShape.OpenHandCursor)
            event.accept()

    @override
    def on_view_mouse_released(self, event: QMouseEvent) -> None:
        if self.tracking == TrackingState.ACTIVE and event.button() == Qt.MouseButton.LeftButton:
            self.api.current_view.viewport.set_cursor(Qt.CursorShape.CrossCursor)

    # Plugin methods
    def setup_grid_rows(
        self,
        grid: QGridLayout,
        labels_dict: dict[str, list[QLabel]],
        copy_btns_dict: dict[str, QToolButton],
        row_names: list[str],
        num_cols: int,
    ) -> None:
        # Clear existing widgets
        while grid.count():
            if (item := grid.takeAt(0)) and (widget := item.widget()):
                widget.deleteLater()

        labels_dict.clear()
        copy_btns_dict.clear()

        for row_idx, name in enumerate(row_names):
            # Row label
            lbl = QLabel(f"{name}:", self)
            lbl.setFixedWidth(45)
            grid.addWidget(lbl, row_idx, self.COL_LABEL)

            # Value labels
            val_labels = list[QLabel]()

            for col in range(num_cols):
                val_lbl = QLabel(
                    "—",
                    self,
                    textInteractionFlags=Qt.TextInteractionFlag.TextSelectableByMouse,
                    alignment=Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                )
                val_lbl.setFont(get_monospace_font(10))
                val_lbl.setMinimumWidth(65)
                val_lbl.setCursor(Qt.CursorShape.IBeamCursor)
                val_labels.append(val_lbl)
                grid.addWidget(val_lbl, row_idx, self.COL_VALUES_START + col)

            labels_dict[name] = val_labels

            # Copy button
            copy_btn = self.make_tool_button(IconName.CLIPBOARD, f"Copy {name} values", self)
            copy_btn.setFixedSize(24, 24)
            copy_btn.clicked.connect(partial(self._on_copy_btn_clicked, name, labels_dict, copy_btns_dict))
            grid.addWidget(copy_btn, row_idx, self.COL_VALUES_START + num_cols)
            copy_btns_dict[name] = copy_btn

    def update_labels(self, local_pos: QPoint | None = None) -> None:
        assert_main_thread("ColorPickerPlugin.update_labels")
        with self.api.current_voutput.vs_output.clip.get_frame(self.api.current_frame) as vsframe:
            self.update_format_strings(vsframe)

            if local_pos is None:
                local_pos = self.api.current_view.viewport.cursor_pos

            pos_f = self.api.current_view.map_to_image(local_pos)
            pos = QPoint(floor(pos_f.x()), floor(pos_f.y()))

            if (image := self.api.current_view.image).isNull() or not image.valid(pos):
                return

            self._update_source_labels(pos, vsframe)
            self._update_rgb_labels(pos, image)

    def update_format_strings(self, frame: vs.VideoFrame) -> None:
        assert_main_thread("ColorPickerPlugin.update_format_strings")
        # Read format on VideoFrame to gracefully support variable format clips
        self.src_group.setTitle(f"Source ({frame.format.name})")

        # Update source grid
        if (num_planes := frame.format.num_planes) != self.current_num_planes:
            self.current_num_planes = num_planes
            self.setup_grid_rows(
                self.src_grid,
                self.src_labels,
                self.src_copy_btns,
                ["Dec", "Norm", "Hex"],
                num_planes,
            )

        if frame.format.sample_type == vs.INTEGER:
            src_max_val = 2**frame.format.bits_per_sample - 1

            hex_width = ceil(log(max(src_max_val, 2), 16))
            dec_width = ceil(log10(max(src_max_val, 2)))

            self.src_hex_fmt = f"{{:<{hex_width}X}}"
            self.src_dec_fmt = f"{{:<{dec_width}d}}"
        else:
            self.src_hex_fmt = ""  # No hex for float
            self.src_dec_fmt = f"{{:.{self.settings.global_.decimals_nb}f}}"

        self.src_norm_fmt = f"{{:.{self.settings.global_.decimals_nb}f}}"

    # Internal methods
    def _refresh_tracking(self) -> None:
        assert_main_thread("ColorPickerPlugin._refresh_tracking")
        self.api.current_view.viewport.set_cursor(Qt.CursorShape.CrossCursor)
        self.update_labels()

    def _update_source_labels(self, pos: QPoint, frame: vs.VideoFrame) -> None:
        src_vals = self._extract_pixel_values(frame, pos)

        self._set_row_values(self.src_labels, "Dec", [self.src_dec_fmt.format(v) for v in src_vals])

        if frame.format.sample_type == vs.INTEGER:
            self._set_row_values(self.src_labels, "Hex", [self.src_hex_fmt.format(v) for v in src_vals])

            is_rgb = frame.format.color_family == vs.RGB
            with self.api.vs_context():
                norm_vals = [
                    clamp(scale_value_to_float(v, frame, (chroma := i > 0 and not is_rgb)) + 0.5 * chroma, 0, 1.0)
                    for i, v in enumerate(src_vals)
                ]
        else:
            self._set_row_values(self.src_labels, "Hex", ["—"] * len(src_vals))

            norm_vals = list[float]()
            for i, v in enumerate(src_vals):
                if i == 0 or frame.format.color_family == vs.RGB:
                    norm_vals.append(clamp(v, 0, 1))
                else:
                    norm_vals.append(clamp(v, -0.5, 0.5) + 0.5)

        self._set_row_values(self.src_labels, "Norm", [self.src_norm_fmt.format(v) for v in norm_vals])

    def _update_rgb_labels(self, pos: QPoint, image: QImage) -> None:
        img_format = image.format()
        color = image.pixelColor(pos)

        has_alpha = img_format in self.RGBA_FORMATS
        max_val = 2 ** image.pixelFormat().redSize() - 1

        # Rebuild grid if alpha state changed
        required_cols = 4 if has_alpha else 3
        if required_cols != self.current_rgb_cols:
            self.current_rgb_cols = required_cols
            self.setup_grid_rows(
                self.rgb_grid,
                self.rgb_labels,
                self.rgb_copy_btns,
                ["Dec", "Norm", "Hex", "HLS", "HSV"],
                self.current_rgb_cols,
            )

        fmt_name = self.api.current_voutput.packer.format.vs.name
        self.rgb_group.setTitle(f"Rendered ({fmt_name[:3]}{'A' if has_alpha else ''}{fmt_name[3:]})")

        r_f, g_f, b_f, a_f = color.redF(), color.greenF(), color.blueF(), color.alphaF()
        r, g, b, a = round(r_f * max_val), round(g_f * max_val), round(b_f * max_val), round(a_f * max_val)

        self.position_label.cursor_pos = pos

        rgb_norm = f"{{:.{self.settings.global_.decimals_nb}f}}"
        hex_fmt = f"{{:0{len(f'{max_val:X}')}X}}"

        # Build value lists based on alpha presence
        hex_vals = [hex_fmt.format(r), hex_fmt.format(g), hex_fmt.format(b)]
        dec_vals = [f"{r}", f"{g}", f"{b}"]
        norm_vals = [rgb_norm.format(r_f), rgb_norm.format(g_f), rgb_norm.format(b_f)]

        if has_alpha:
            hex_vals.append(hex_fmt.format(a))
            dec_vals.append(f"{a}")
            norm_vals.append(rgb_norm.format(a_f))

        self._set_row_values(self.rgb_labels, "Hex", hex_vals)
        self._set_row_values(self.rgb_labels, "Dec", dec_vals)
        self._set_row_values(self.rgb_labels, "Norm", norm_vals)

        hls = rgb_to_hls(r_f, g_f, b_f)
        hsv = rgb_to_hsv(r_f, g_f, b_f)

        # HLS/HSV always 3 values. Pad with "—" for alpha column.
        hls_vals = [f"{int(hls[0] * 360)}°", f"{int(hls[1] * 100)}%", f"{int(hls[2] * 100)}%"]
        hsv_vals = [f"{int(hsv[0] * 360)}°", f"{int(hsv[1] * 100)}%", f"{int(hsv[2] * 100)}%"]

        if has_alpha:
            hls_vals.append("—")
            hsv_vals.append("—")

        self._set_row_values(self.rgb_labels, "HLS", hls_vals)
        self._set_row_values(self.rgb_labels, "HSV", hsv_vals)

        preview_r, preview_g, preview_b = round(r_f * 255), round(g_f * 255), round(b_f * 255)
        self.color_preview.setStyleSheet(
            f"background-color: rgb({preview_r},{preview_g},{preview_b}); "
            "border: 1px solid palette(mid); border-radius: 4px;"
        )

    def _set_row_values(self, labels_dict: dict[str, list[QLabel]], row_name: str, values: list[str]) -> None:
        for i, val in enumerate(values):
            labels_dict[row_name][i].setText(val)

    def _extract_pixel_values(self, frame: vs.VideoFrame, pos: QPoint) -> list[float]:
        results = list[float]()

        fmt = frame.format
        bps = fmt.bytes_per_sample
        data_type = DATA_TYPES[fmt.sample_type][bps]

        for plane in range(fmt.num_planes):
            stride = frame.get_stride(plane)
            ptr = frame.get_read_ptr(plane)

            plane_h, plane_w = frame[plane].shape
            buffer_size = (stride * plane_h) // ctypes.sizeof(data_type)
            buffer = (data_type * buffer_size).from_address(ptr.value or 0)

            # Get offsets to match the grid alignment
            off_y, off_x = get_chroma_offsets(frame) if plane else (0.0, 0.0)

            y = clamp(floor((pos.y() * plane_h / frame.height) + off_y), 0, plane_h - 1)
            x = clamp(floor((pos.x() * plane_w / frame.width) + off_x), 0, plane_w - 1)

            # fp16
            if fmt.sample_type == vs.FLOAT and bps == 2:
                byte_offset = y * stride + x * 2
                res = unpack("e", buffer[byte_offset : byte_offset + 2])[0]  # type: ignore[pyrefly:bad-argument-type,ty:invalid-argument-type]
            else:
                res = buffer[y * (stride // bps) + x]

            results.append(res)

        return results

    @Slot(bool)
    def _on_eyedropper_toggle(self, checked: bool) -> None:
        if checked:
            self.tracking = TrackingState.ACTIVE
            self.api.current_view.viewport.set_cursor(Qt.CursorShape.CrossCursor)
        else:
            self.tracking = TrackingState.INACTIVE
            self.api.current_view.viewport.set_cursor(Qt.CursorShape.OpenHandCursor)

    @Slot()
    def _on_global_settings_changed(self) -> None:
        self.src_norm_fmt = f"{{:.{self.settings.global_.decimals_nb}f}}"
        if self.tracking == TrackingState.ACTIVE:
            self.update_labels()

    def _on_copy_btn_clicked(
        self,
        row_name: str,
        labels_dict: dict[str, list[QLabel]],
        copy_btns_dict: dict[str, QToolButton],
        *_: Any,
    ) -> None:
        labels = labels_dict.get(row_name, [])
        values = [lbl.text() for lbl in labels if lbl.text() != "—"]

        if not values:
            return

        text = ", ".join(values)

        QApplication.clipboard().setText(text)
        QToolTip.showText(QCursor.pos(), "Copied!", copy_btns_dict[row_name])
        self.api.notify(f"Copied {text!r} to clipboard", NotificationSeverity.SUCCESS)
