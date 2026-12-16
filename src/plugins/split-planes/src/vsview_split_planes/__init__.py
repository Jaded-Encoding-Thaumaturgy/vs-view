from math import copysign
from typing import Annotated, Any, Literal, assert_never, override

from jetpytools import fallback
from pydantic import BaseModel
from PySide6.QtCore import QSignalBlocker, QTimer, Slot
from PySide6.QtWidgets import QBoxLayout, QDoubleSpinBox, QHBoxLayout, QLabel, QVBoxLayout, QWidget, QWidgetAction
from vapoursynth import ColorFamily, SampleType, VideoNode
from vstools import Range, scale_mask, stack_planes

from vsview.api import (
    Checkbox,
    Dropdown,
    LocalSettingsModel,
    PluginAPI,
    PluginGraphicsView,
    PluginSettings,
    SegmentedControl,
    Spin,
    WidgetPluginBase,
    hookimpl,
)


class GlobalSettings(BaseModel):
    autofit: Annotated[
        bool,
        Checkbox(
            label="Auto fit",
            text="Enable autofit by default",
            tooltip="Enable autofit by default when opening the plugin tab",
        ),
    ] = False

    shift_float_chroma: Annotated[
        bool,
        Checkbox(
            label="Shift float chroma",
            text="",
            tooltip="If checked, shift U and V by +0.5 when working in float YUV formats",
        ),
    ] = True
    offset_chroma: Annotated[
        float | Literal["min", "max"],
        Dropdown(
            label="Offset chroma",
            items=[("Fixed", 0.0), ("Min", "min"), ("Max", "max")],
            tooltip="Apply chroma plane offsetting\n"
            "- Fixed: no offset. Set a custom value from the view context menu\n"
            "- Min: move each chroma plane so its frame minimum sits at the lowest chroma value of the format\n"
            "- Max: move each chroma plane so its frame maximum sits at the peak chroma value of the format",
        ),
    ] = 0.0
    mode: Annotated[
        Literal["h", "v"],
        Dropdown(
            label="Mode",
            items=[("Horizontal", "h"), ("Vertical", "v")],
            tooltip="Stacking direction",
        ),
    ] = "h"
    write_plane_name: Annotated[
        bool,
        Checkbox(
            label="Write plane name",
            text="",
            tooltip='If checked, overlays the short plane name ("Y", "U", "V", "R", "G", ...) on each plane.',
        ),
    ] = True
    alignment: Annotated[
        int,
        Spin(
            label="Alignment",
            min=1,
            max=9,
            tooltip='Text alignment for plane labels (only used if "Write plane name" is checked`).',
        ),
    ] = 7
    scale: Annotated[
        int,
        Spin(
            label="Scale",
            min=1,
            tooltip='Font scale for plane labels (only used if "Write plane name" is checked`).',
        ),
    ] = 1


class LocalSettings(LocalSettingsModel):
    autofit: bool | None = None
    offset_chroma: float | Literal["min", "max"] | None = None


class SplitPlanesPlugin(WidgetPluginBase[GlobalSettings, LocalSettings]):
    identifier = "jet_vsview_split_planes"
    display_name = "Split Planes"
    default_visible_as_dock = False
    default_visible_as_panel = True

    def __init__(self, parent: QWidget, api: PluginAPI) -> None:
        super().__init__(parent, api)

        self.view = SplitPlanesView(self, self.api, self.settings)
        self.current_layout = QHBoxLayout(self)
        self.current_layout.setContentsMargins(0, 0, 0, 0)
        self.current_layout.setSpacing(0)
        self.current_layout.addWidget(self.view)

        self._applied_settings = self.settings.global_.model_dump()
        self.api.globalSettingsChanged.connect(self.on_settings_changed)

    @Slot()
    def on_settings_changed(self) -> None:
        if (current := self.settings.global_.model_dump()) == self._applied_settings:
            return

        if current["autofit"] != self._applied_settings["autofit"]:
            self.view.set_autofit(fallback(self.settings.local_.autofit, self.settings.global_.autofit))

        self._applied_settings = current

        self.view.refresh()
        self.view.sync_offset_controls_from_settings()


class SplitPlanesView(PluginGraphicsView):
    def __init__(
        self, parent: QWidget, api: PluginAPI, settings: PluginSettings[GlobalSettings, LocalSettings]
    ) -> None:
        super().__init__(parent, api)
        self.settings = settings

        self.context_menu.addSeparator()

        # Container widget for the offset chroma controls
        self._offset_container = QWidget(self.context_menu)
        layout = QVBoxLayout(self._offset_container)
        layout.setContentsMargins(8, 4, 8, 4)
        layout.setSpacing(4)

        # Label
        label = QLabel("Offset Chroma", self._offset_container)
        layout.addWidget(label)

        # Segmented control for Min/Max/Fixed
        self.offset_segment = SegmentedControl(
            ["Fixed", "Min", "Max"],
            self._offset_container,
            QBoxLayout.Direction.LeftToRight,
        )
        layout.addWidget(self.offset_segment)

        # Spinbox for "Fixed" mode
        self.fixed_spinbox_container = QWidget(self._offset_container)
        spinbox_layout = QHBoxLayout(self.fixed_spinbox_container)
        spinbox_layout.setContentsMargins(0, 0, 0, 0)
        spinbox_layout.setSpacing(4)

        self.offset_spinbox = QDoubleSpinBox(self.fixed_spinbox_container)
        self.offset_spinbox.setRange(-1.0, 1.0)
        self.offset_spinbox.setSingleStep(0.1)
        self.offset_spinbox.setDecimals(3)
        self.offset_spinbox.setValue(0.0)
        self.offset_spinbox.setToolTip("Fixed offset value for chroma planes")
        spinbox_layout.addWidget(self.offset_spinbox)

        layout.addWidget(self.fixed_spinbox_container)

        # Add container to context menu via QWidgetAction
        action = QWidgetAction(self.context_menu)
        action.setDefaultWidget(self._offset_container)
        self.context_menu.addAction(action)

        self._offset_timer = QTimer(self, singleShot=True, interval=300)
        self._offset_timer.timeout.connect(self._apply_offset_spinbox)

        # Connect signals
        self.offset_segment.segmentChanged.connect(self.on_offset_segment_changed)
        self.offset_spinbox.valueChanged.connect(self.on_offset_spinbox_changed)

        # Set initial state from global settings
        self.sync_offset_controls_from_settings()

        self.set_autofit(fallback(self.settings.local_.autofit, self.settings.global_.autofit))

    @override
    def get_node(self, clip: VideoNode) -> VideoNode:
        if not (offset_chroma := self.settings.local_.offset_chroma):
            offset: Literal["min", "max", False] | float = False
        elif isinstance(offset_chroma, (float, int)):
            scaled = scale_mask(abs(offset_chroma), 32, clip)
            offset = copysign(scaled, offset_chroma)
        else:
            offset = offset_chroma

        shift_float_chroma = self.settings.global_.shift_float_chroma

        if (
            shift_float_chroma
            and clip.format.color_family == ColorFamily.YUV
            and clip.format.sample_type == SampleType.FLOAT
        ):
            full = clip.std.Expr(["", "x 0.5 +"])
            limited = clip.std.Expr(["", "x 0.5 + 224 219 / *"])
            clip = full.std.FrameEval(lambda n, f: limited if Range.from_video(f).is_limited else full, prop_src=clip)
            shift_float_chroma = False

        return stack_planes(
            clip,
            shift_float_chroma,
            offset,
            self.settings.global_.mode,
            self.settings.global_.write_plane_name,
            self.settings.global_.alignment,
            self.settings.global_.scale,
        )

    def sync_offset_controls_from_settings(self) -> None:
        match offset := self.settings.local_.offset_chroma:
            case int() | float() | None:
                self.offset_segment.index = 0
                self.fixed_spinbox_container.setEnabled(True)
                with QSignalBlocker(self.offset_spinbox):
                    self.offset_spinbox.setValue(offset or 0)
            case "min":
                self.offset_segment.index = 1
                self.fixed_spinbox_container.setEnabled(False)
            case "max":
                self.offset_segment.index = 2
                self.fixed_spinbox_container.setEnabled(False)
            case _:
                assert_never(offset)

    @Slot(int)
    def on_offset_segment_changed(self, index: int) -> None:
        self.fixed_spinbox_container.setEnabled(index == 0)

        match index:
            case 0:
                offset = self.offset_spinbox.value()
            case 1:
                offset = "min"
            case 2:
                offset = "max"
            case _:
                raise NotImplementedError

        self.settings.local_.offset_chroma = offset

        self.refresh()

    @Slot(float)
    def on_offset_spinbox_changed(self, value: float) -> None:
        self._offset_timer.start()

    @Slot()
    def _apply_offset_spinbox(self) -> None:
        if self.offset_segment.index == 0:
            self.settings.local_.offset_chroma = self.offset_spinbox.value()
            self.refresh()

    @override
    def _on_autofit_action(self) -> None:
        super()._on_autofit_action()
        self.settings.local_.autofit = self.autofit


@hookimpl
def vsview_register_toolpanel() -> type[WidgetPluginBase[Any, Any]]:
    return SplitPlanesPlugin


@hookimpl
def vsview_register_tooldock() -> type[WidgetPluginBase[Any, Any]]:
    return SplitPlanesPlugin
