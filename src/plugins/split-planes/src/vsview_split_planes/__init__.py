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
    format_whats_this,
    hookimpl,
)


class GlobalSettings(BaseModel):
    __section_whats_this__ = format_whats_this(
        "", title="Split Planes Settings", doc_path="plugins/second-party/#split-planes"
    )

    autofit: Annotated[
        bool,
        Checkbox(
            label="Auto fit",
            text="Enable autofit by default",
            tooltip="Fit stacked planes to the viewport by default",
            whats_this=format_whats_this(
                "Automatically scales the stacked planes view to fit inside the panel when opened.",
                title="Auto Fit",
                doc_path="plugins/second-party/#split-planes",
            ),
        ),
    ] = False

    shift_float_chroma: Annotated[
        bool,
        Checkbox(
            label="Shift float chroma",
            text="",
            tooltip="Shift float YUV chroma (U/V) by +0.5 for grayscale display",
            whats_this=format_whats_this(
                "Shifts floating-point YUV chroma planes "
                "(normally centered around <code>0.0</code> in <code>[-0.5, 0.5]</code>) by <code>+0.5</code> "
                "so neutral chroma renders as mid-gray instead of clipping negative values to black.",
                title="Shift Float Chroma",
                doc_path="plugins/second-party/#split-planes",
            ),
        ),
    ] = True
    offset_chroma: Annotated[
        float | Literal["min", "max"],
        Dropdown(
            label="Offset chroma",
            items=[("Fixed", 0.0), ("Min", "min"), ("Max", "max")],
            tooltip="Default chroma plane offset mode (Fixed, Min, or Max)",
            whats_this=format_whats_this(
                "Adjusts chroma plane brightness to make subtle chroma artifacts easier to inspect:"
                "<ul>"
                "<li><b>Fixed</b>: Apply a constant offset (customizable from the view's right-click menu).</li>"
                "<li><b>Min</b>: Shift each chroma plane so its minimum aligns with the format minimum.</li>"
                "<li><b>Max</b>: Shift each chroma plane so its maximum aligns with the format peak.</li>"
                "</ul>",
                title="Offset Chroma",
                doc_path="plugins/second-party/#split-planes",
            ),
        ),
    ] = 0.0
    mode: Annotated[
        Literal["h", "v"],
        Dropdown(
            label="Mode",
            items=[("Horizontal", "h"), ("Vertical", "v")],
            tooltip="Plane stacking direction (horizontal or vertical)",
            whats_this=format_whats_this(
                "Arranges the separated planes horizontally side by side or vertically stacked.",
                title="Stacking Mode",
                doc_path="plugins/second-party/#split-planes",
            ),
        ),
    ] = "h"
    write_plane_name: Annotated[
        bool,
        Checkbox(
            label="Write plane name",
            text="",
            tooltip="Overlay plane names (Y, U, V, R, G, B) on each plane",
            whats_this=format_whats_this(
                "Overlays each plane's short name (<code>Y</code>, <code>U</code>, <code>V</code>, <code>R</code>, "
                "<code>G</code>, <code>B</code>) onto the stacked view.",
                title="Write Plane Name",
                doc_path="plugins/second-party/#split-planes",
            ),
        ),
    ] = True
    alignment: Annotated[
        int,
        Spin(
            label="Alignment",
            min=1,
            max=9,
            tooltip="Numpad-style text alignment (1-9) for plane labels",
            whats_this=format_whats_this(
                "ASS/numpad-style alignment (1-9) used when <b>Write plane name</b> is enabled.",
                title="Label Alignment",
                doc_path="plugins/second-party/#split-planes",
            ),
        ),
    ] = 7
    scale: Annotated[
        int,
        Spin(
            label="Scale",
            min=1,
            tooltip="Integer font scale for plane labels",
            whats_this=format_whats_this(
                "Integer font scaling factor for plane labels when <b>Write plane name</b> is enabled.",
                title="Label Scale",
                doc_path="plugins/second-party/#split-planes",
            ),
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
        self.setWhatsThis(
            format_whats_this(
                "Separates and displays each color plane individually as grayscale images. "
                "Right-click to adjust zoom, Autofit, or <b>Offset Chroma</b> (Fixed, Min, or Max).",
                title="Split Planes",
                doc_path="plugins/second-party/#split-planes",
            )
        )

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
