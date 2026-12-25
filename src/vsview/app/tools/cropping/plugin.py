from __future__ import annotations

from contextlib import suppress
from logging import getLogger
from typing import Any, ClassVar, override

from jetpytools import clamp
from PySide6.QtCore import QRect, QSignalBlocker, QSize, Qt, Slot
from PySide6.QtWidgets import QGridLayout, QGroupBox, QHBoxLayout, QLabel, QSpinBox, QVBoxLayout, QWidget

from vsview.api import (
    ActionDefinition,
    IconName,
    IconReloadMixin,
    NoCurrentViewError,
    NotificationSeverity,
    PluginAPI,
    VideoOutputProxy,
    WidgetPluginBase,
    assert_main_thread,
    format_whats_this,
)

from .settings import GlobalSettings
from .utils import CommandLabel, CommandRow, CropValues, CustomRect, CustomSize, crop_mods

logger = getLogger(__name__)


class RegionSelectorPlugin(WidgetPluginBase[GlobalSettings], IconReloadMixin):
    identifier: ClassVar[str] = "jet_vsview_regionselector"
    display_name: ClassVar[str] = "Region Selector"
    shortcuts = (ActionDefinition(f"{identifier}.toggle", "Toggle region selector", "C"),)

    RECT_SELECTION_ID: ClassVar[str] = "crop"

    def __init__(self, parent: QWidget, api: PluginAPI) -> None:
        super().__init__(parent, api)
        IconReloadMixin.__init__(self)

        self.crop_rect = QRect()

        self.main_layout = QVBoxLayout(self)
        self.main_layout.setContentsMargins(4, 4, 4, 4)
        self.main_layout.setSpacing(8)

        self.setup_ui()
        self.setup_shortcuts()

        self.api.globalSettingsChanged.connect(self._on_global_settings_changed)
        self.api.register_on_destroy(self._on_environment_clear)

    def setup_ui(self) -> None:
        self.enable_btn = self.make_tool_button(
            IconName.FRAME_CORNERS,
            "Toggle region selector",
            self,
            checkable=True,
            icon_size=QSize(24, 24),
            icon_states=self.DEFAULT_ICON_STATES,
        )
        self.enable_btn.setWhatsThis(
            format_whats_this(
                "Enables interactive click-and-drag rectangle selection directly on the frame viewer. "
                "Drag handles to resize or drag inside the box to reposition.",
                title="Toggle Region Selector",
                doc_path="plugins/first-party/#region-selector",
            )
        )
        self.enable_btn.toggled.connect(self.on_region_toggled)

        self.clear_btn = self.make_tool_button(
            IconName.X_CIRCLE,
            "Clear selection",
            self,
            icon_size=QSize(24, 24),
            icon_states=self.DEFAULT_ICON_STATES,
        )
        self.clear_btn.setWhatsThis(
            format_whats_this(
                "Clears the current crop rectangle from the viewer and resets all crop values.",
                title="Clear Selection",
                doc_path="plugins/first-party/#region-selector",
            )
        )
        self.clear_btn.clicked.connect(self.clear_selection)

        top_bar_layout = QHBoxLayout()
        top_bar_layout.addWidget(self.enable_btn)
        top_bar_layout.addWidget(self.clear_btn)
        top_bar_layout.addStretch()
        self.main_layout.addLayout(top_bar_layout)

        self.info_group = QGroupBox("Selection Details", self)
        self.info_group.setWhatsThis(
            format_whats_this(
                "Shows and edits exact crop margins and resulting dimensions. "
                "Values automatically respect the clip's chroma subsampling requirements and the configured <b>Mod</b> "
                "step in Settings.",
                title="Selection Details",
                doc_path="plugins/first-party/#region-selector",
            )
        )
        self.info_grid = QGridLayout(self.info_group)
        self.info_grid.setContentsMargins(8, 8, 8, 8)
        self.info_grid.setSpacing(8)

        self.left_spin = self._add_spin_field("Left:", 0, 0)
        self.right_spin = self._add_spin_field("Right:", 0, 1)
        self.top_spin = self._add_spin_field("Top:", 1, 0)
        self.bottom_spin = self._add_spin_field("Bottom:", 1, 1)
        self.width_spin = self._add_spin_field("Width:", 2, 0)
        self.height_spin = self._add_spin_field("Height:", 2, 1)

        self.main_layout.addWidget(self.info_group)

        self.cmd_group = QGroupBox(
            "Command" + ("s" if len(self.settings.global_.code_format) > 1 else ""),
            self,
        )
        self.cmd_group.setWhatsThis(
            format_whats_this(
                "Generated VapourSynth crop expressions updated live from the current selection. "
                "Customize templates in <b>Settings → Global → Plugins → Region Selector</b>.",
                title="Generated Crop Commands",
                doc_path="plugins/first-party/#region-selector",
            )
        )
        self.cmd_group_layout = QVBoxLayout(self.cmd_group)
        self.cmd_labels = list[CommandLabel]()
        self.cmd_rows = list[CommandRow]()
        self._setup_cmd_labels()

        self.main_layout.addWidget(self.cmd_group)
        self.main_layout.addStretch()

    def setup_shortcuts(self) -> None:
        self.api.register_shortcut(
            f"{self.identifier}.toggle",
            self.enable_btn.toggle,
            self,
            context=Qt.ShortcutContext.WindowShortcut,
        )

    @property
    def left_box(self) -> QSpinBox:
        return self.left_spin

    @property
    def right_box(self) -> QSpinBox:
        return self.right_spin

    @property
    def top_box(self) -> QSpinBox:
        return self.top_spin

    @property
    def bottom_box(self) -> QSpinBox:
        return self.bottom_spin

    @property
    def width_box(self) -> QSpinBox:
        return self.width_spin

    @property
    def height_box(self) -> QSpinBox:
        return self.height_spin

    @property
    def command_label(self) -> CommandLabel:
        return self.cmd_labels[0]

    def _add_spin_field(self, text: str, row: int, column: int) -> QSpinBox:
        name_label = QLabel(text, self.info_group)
        font = name_label.font()
        font.setBold(True)
        name_label.setFont(font)

        spin = QSpinBox(self.info_group)
        spin.setSingleStep(self.settings.global_.mod)
        spin.setKeyboardTracking(False)
        spin.valueChanged.connect(self._on_crop_spin_changed)

        self.info_grid.addWidget(name_label, row, column * 2)
        self.info_grid.addWidget(spin, row, column * 2 + 1)
        return spin

    def _setup_cmd_labels(self) -> None:
        while item := self.cmd_group_layout.takeAt(0):
            if w := item.widget():
                w.deleteLater()

        self.cmd_labels.clear()
        self.cmd_rows.clear()

        for code_fmt in self.settings.global_.code_format:
            copy_btn = self.make_tool_button(
                IconName.CLIPBOARD,
                "Copy command to clipboard",
                icon_states=self.DEFAULT_ICON_STATES,
            )
            row = CommandRow(code_fmt, copy_btn, self.cmd_group)
            row.copied.connect(self._on_command_copied)

            self.cmd_labels.append(row.cmd_label)
            self.cmd_rows.append(row)
            self.cmd_group_layout.addWidget(row)

        self._update_cmd_rows(None)

    def _update_cmd_rows(self, values: CropValues | None) -> None:
        for row in self.cmd_rows:
            if values is None:
                row.cmd_label.show_placeholder()
            else:
                row.cmd_label.format(**values._asdict())
            row.copy_btn.setEnabled(values is not None)

    # Plugin API Hooks
    @override
    def on_hide(self) -> None:
        if self.enable_btn.isChecked():
            self.enable_btn.setChecked(False)

    @override
    def on_current_voutput_changed(self, voutput: VideoOutputProxy, tab_index: int) -> None:
        assert_main_thread("RegionSelectorPlugin.on_current_voutput_changed")
        # TODO: Add support for HDR
        if voutput.packer.hdr:
            self.setDisabled(True)
            logger.warning("The Cropping tool isn't available for HDR outputs.")
        else:
            self.setEnabled(True)
        view = self.api.current_view
        view.set_rect_selection_editable(self, self.RECT_SELECTION_ID, self.enable_btn.isChecked())
        if not self.crop_rect.isEmpty():
            view.add_rect_selection(self, self.crop_rect, **self._rect_selection_config())
        self._apply_view_selection(self.crop_rect)

    @override
    def on_view_rect_selection_changed(self, group: str, rect: QRect) -> None:
        self._apply_view_selection(rect)

    @override
    def on_view_rect_selection_finished(self, group: str, rect: QRect) -> None:
        self._apply_view_selection(rect)

    def _on_environment_clear(self) -> None:
        with suppress(NoCurrentViewError):
            self.api.current_view.set_rect_selection_editable(self, self.RECT_SELECTION_ID, False)

    # Hook
    @Slot()
    def clear_selection(self) -> None:
        self.api.current_view.clear_rect_selections(self)
        self._apply_view_selection(QRect())

    @Slot(bool)
    def on_region_toggled(self, checked: bool) -> None:
        self.api.current_view.set_rect_selection_editable(self, self.RECT_SELECTION_ID, checked)
        if checked:
            self._apply_view_selection(self.crop_rect)

    @Slot(str)
    def _on_command_copied(self, text: str) -> None:
        self.api.notify(f"Copied to clipboard: {text}", NotificationSeverity.SUCCESS)

    @Slot()
    def _on_global_settings_changed(self) -> None:
        self.left_spin.setSingleStep(self.settings.global_.mod)
        self.right_spin.setSingleStep(self.settings.global_.mod)
        self.top_spin.setSingleStep(self.settings.global_.mod)
        self.bottom_spin.setSingleStep(self.settings.global_.mod)
        self.width_spin.setSingleStep(self.settings.global_.mod)
        self.height_spin.setSingleStep(self.settings.global_.mod)

        self._setup_cmd_labels()
        self._apply_view_selection(self.crop_rect, force=True)

    def _rect_selection_config(self) -> dict[str, Any]:
        return {
            "color": self.settings.global_.selection_outline_color,
            "width": self.settings.global_.selection_outline_width,
            "rect_id": self.RECT_SELECTION_ID,
        }

    def _apply_view_selection(self, rect: QRect, force: bool = False) -> None:
        assert_main_thread("RegionSelectorPlugin._apply_view_selection")
        clip = self.api.current_voutput.vs_output.clip
        image_size = CustomSize.from_clip(clip)

        if rect.isEmpty():
            snapped_rect = QRect()
        else:
            snapped_rect = CustomRect(rect)
            try:
                snapped_rect.sanitize(image_size, *crop_mods(clip.format, self.settings.global_.mod))
                if snapped_rect.isNull() or snapped_rect.width() <= 0 or snapped_rect.height() <= 0:
                    snapped_rect = QRect()
            except ValueError:
                snapped_rect = QRect()

        if (rect != snapped_rect) or force:
            self.api.current_view.add_rect_selection(self, snapped_rect, **self._rect_selection_config())

        self.crop_rect = snapped_rect
        self._update_fields()

    def _update_fields(self) -> None:
        clip = self.api.current_voutput.vs_output.clip
        image_size = CustomSize.from_clip(clip)
        image_w = image_size.width()
        image_h = image_size.height()

        # A smaller step would be snapped back by the subsampling, so the arrows would not move.
        mod_x, mod_y = crop_mods(clip.format, self.settings.global_.mod)
        for spin in (self.left_spin, self.right_spin, self.width_spin):
            spin.setSingleStep(mod_x)
        for spin in (self.top_spin, self.bottom_spin, self.height_spin):
            spin.setSingleStep(mod_y)

        if self.crop_rect.isEmpty():
            values = CropValues()
            self._update_cmd_rows(None)
        else:
            values = CropValues.from_rect(self.crop_rect, image_size)
            self._update_cmd_rows(values)

        left_max = max(image_w - values.right - 1, 0)
        right_max = max(image_w - values.left - 1, 0)
        top_max = max(image_h - values.bottom - 1, 0)
        bottom_max = max(image_h - values.top - 1, 0)
        width_max = max(values.width, image_w - values.left)
        height_max = max(values.height, image_h - values.top)

        with (
            QSignalBlocker(self.left_spin),
            QSignalBlocker(self.top_spin),
            QSignalBlocker(self.right_spin),
            QSignalBlocker(self.bottom_spin),
            QSignalBlocker(self.width_spin),
            QSignalBlocker(self.height_spin),
        ):
            self.left_spin.setRange(0, left_max)
            self.right_spin.setRange(0, right_max)
            self.top_spin.setRange(0, top_max)
            self.bottom_spin.setRange(0, bottom_max)
            self.width_spin.setRange(0, width_max)
            self.height_spin.setRange(0, height_max)

            self.left_spin.setValue(min(values.left, left_max))
            self.right_spin.setValue(min(values.right, right_max))
            self.top_spin.setValue(min(values.top, top_max))
            self.bottom_spin.setValue(min(values.bottom, bottom_max))
            self.width_spin.setValue(min(values.width, width_max))
            self.height_spin.setValue(min(values.height, height_max))

    @Slot(int)
    def _on_crop_spin_changed(self, value: int) -> None:
        clip = self.api.current_voutput.vs_output.clip
        image_size = CustomSize.from_clip(clip)

        image_w = image_size.width()
        image_h = image_size.height()

        left = self.left_spin.value()
        top = self.top_spin.value()
        right = self.right_spin.value()
        bottom = self.bottom_spin.value()

        if self.sender() == self.width_spin:
            right = image_w - left - self.width_spin.value()
        elif self.sender() == self.height_spin:
            bottom = image_h - top - self.height_spin.value()

        right = clamp(right, 0, image_w - left - 1)
        bottom = clamp(bottom, 0, image_h - top - 1)

        try:
            rect = CustomRect.from_crop(
                left,
                top,
                right,
                bottom,
                image_size,
                *crop_mods(clip.format, self.settings.global_.mod),
            )
        except ValueError:
            rect = QRect()
        self.api.current_view.add_rect_selection(self, rect, **self._rect_selection_config(), finished=True)
