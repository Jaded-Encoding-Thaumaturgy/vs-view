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
    format_whats_this,
    hookimpl,
)


class GlobalSettings(BaseModel):
    __section_whats_this__ = format_whats_this(
        "", title="FFT Spectrum Settings", doc_path="plugins/second-party/#fft-spectrum"
    )

    autofit: Annotated[
        bool,
        Checkbox(
            label="Auto fit",
            text="Enable autofit by default",
            tooltip="Fit the FFT spectrum to the viewport by default",
            whats_this=format_whats_this(
                "Automatically scales the FFT spectrum canvas to fit inside the plugin panel when opened.",
                title="Auto Fit",
                doc_path="plugins/second-party/#fft-spectrum",
            ),
        ),
    ] = True

    mode: Annotated[
        Literal["h", "v"],
        Dropdown(
            label="Mode",
            items=[("Horizontal", "h"), ("Vertical", "v")],
            tooltip="Plane stacking orientation (horizontal or vertical)",
            whats_this=format_whats_this(
                "Stacks individual plane FFT spectra side by side (<b>Horizontal</b>) "
                "or top to bottom (<b>Vertical</b>).",
                title="Stacking Mode",
                doc_path="plugins/second-party/#fft-spectrum",
            ),
        ),
    ] = "v"
    write_plane_name: Annotated[
        bool,
        Checkbox(
            label="Write plane name",
            text="",
            tooltip="Overlay plane names (Y, U, V, R, G, B) on each spectrum",
            whats_this=format_whats_this(
                "Draws each plane's short label "
                "(such as <code>Y</code>, <code>U</code>, <code>V</code>, "
                "or <code>R</code>, <code>G</code>, <code>B</code>) "
                "over its FFT magnitude plot.",
                title="Write Plane Name",
                doc_path="plugins/second-party/#fft-spectrum",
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
                "ASS/numpad-style alignment (1 = bottom-left, 7 = top-left, 9 = top-right) "
                "used by <code>text.Text</code> when <b>Write plane name</b> is enabled.",
                title="Label Alignment",
                doc_path="plugins/second-party/#fft-spectrum",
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
                "Integer font scaling factor passed to <code>text.Text</code> when <b>Write plane name</b> is enabled.",
                title="Label Scale",
                doc_path="plugins/second-party/#fft-spectrum",
            ),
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
        self.setWhatsThis(
            format_whats_this(
                "Displays the 2D Fast Fourier Transform (FFT) magnitude spectrum of each plane in the current frame. "
                "Low frequencies sit at the center and higher spatial frequencies radiate outward.",
                title="FFT Spectrum",
                doc_path="plugins/second-party/#fft-spectrum",
            )
        )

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
