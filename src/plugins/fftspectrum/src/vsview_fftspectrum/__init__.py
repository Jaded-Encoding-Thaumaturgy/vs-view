from typing import Annotated, Any, Literal, override

from pydantic import BaseModel
from PySide6.QtCore import Slot
from PySide6.QtWidgets import QHBoxLayout, QWidget
from vapoursynth import SampleType, VideoNode
from vstools import DitherType, Range, finalize_output, join, split, stack_planes

from vsview.api import (
    Checkbox,
    Dropdown,
    PluginAPI,
    PluginGraphicsView,
    PluginSettings,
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
    ] = True

    mode: Annotated[
        Literal["h", "v"],
        Dropdown(
            label="Mode",
            items=[("Horizontal", "h"), ("Vertical", "v")],
            tooltip="Stacking direction",
        ),
    ] = "v"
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
    ] = 2


class FFTSpectrumPlugin(WidgetPluginBase[GlobalSettings]):
    identifier = "jet_vsview_fftspectrum"
    display_name = "FFT Spectrum"
    default_visible_as_dock = False
    default_visible_as_panel = True

    def __init__(self, parent: QWidget, api: PluginAPI) -> None:
        super().__init__(parent, api)

        self.view = FFTSpectrumView(self, self.api, self.settings)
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
            self.view.set_autofit(self.settings.global_.autofit)

        self._applied_settings = current
        self.view.refresh()


class FFTSpectrumView(PluginGraphicsView):
    def __init__(self, parent: QWidget, api: PluginAPI, settings: PluginSettings[GlobalSettings]) -> None:
        super().__init__(parent, api)
        self.settings = settings
        self.autofit = self.settings.global_.autofit

    @finalize_output(bits=8, range_in=Range.FULL, range_out=Range.FULL, dither_type=DitherType.NONE)
    @override
    def get_node(self, clip: VideoNode) -> VideoNode:
        clip = clip.resize.Point(format=clip.format.replace(sample_type=SampleType.FLOAT, bits_per_sample=32))
        planes = split(clip)

        if len(planes) == 1:
            return planes[0].fftspectrum_rs.FFTSpectrum()

        def fft(p: VideoNode, text: str) -> VideoNode:
            p = p.fftspectrum_rs.FFTSpectrum()

            if self.settings.global_.write_plane_name:
                p = p.text.Text(text, self.settings.global_.alignment, self.settings.global_.scale)

            return p

        planes = [fft(p, k) for k, p in zip(clip.format.color_family.name[:3], planes)]
        # TODO: Add grid frequencies
        clip_fft = join(planes, clip.format.color_family)
        return stack_planes(clip_fft, False, False, self.settings.global_.mode)


@hookimpl
def vsview_register_toolpanel() -> type[WidgetPluginBase[Any, Any]]:
    return FFTSpectrumPlugin


@hookimpl
def vsview_register_tooldock() -> type[WidgetPluginBase[Any, Any]]:
    return FFTSpectrumPlugin
