from __future__ import annotations

from logging import getLogger
from typing import Annotated, Self, override

from pydantic import BaseModel, model_validator
from vapoursynth import AudioNode, Error, SampleType

from vsview.api import Dropdown, NodeProcessor, NotificationSeverity, Spin, format_whats_this

logger = getLogger(__name__)


class GlobalSettings(BaseModel):
    __section_whats_this__ = format_whats_this(
        "", title="Audio Convert Settings", doc_path="plugins/first-party/#audio-convert"
    )

    bits: Annotated[
        int,
        Dropdown(
            label="Bitdepth",
            items=[(str(i), i) for i in [16, 24, 32]],
            tooltip="Output bits per sample (float always uses 32-bit)",
            whats_this=format_whats_this(
                "Target output bit depth per audio sample. "
                "Integer formats support 16, 24, or 32 bits; float output always uses 32-bit.",
                title="Audio Bitdepth",
                doc_path="plugins/first-party/#audio-convert",
            ),
        ),
    ] = 32
    sample_type: Annotated[
        SampleType,
        Dropdown(
            label="Sample type",
            items=[(s.name.title(), s) for s in SampleType],
            tooltip="Target sample representation (Integer or Float)",
            whats_this=format_whats_this(
                "Audio sample representation passed to <code>std.AudioResample</code> "
                "(Integer PCM or 32-bit IEEE Float).",
                title="Sample Type",
                doc_path="plugins/first-party/#audio-convert",
            ),
        ),
    ] = SampleType.FLOAT
    sample_rate: Annotated[
        int | None,
        Spin(
            label="Sample rate",
            min=0,
            max=1_000_000,
            suffix=" Hz",
            min_text="None",
            tooltip="Target sample rate in Hz (0 disables resampling)",
            whats_this=format_whats_this(
                "Target audio sample rate in Hertz. "
                "Leave at <code>0</code> (None) to keep the clip's original sample rate.",
                title="Sample Rate",
                doc_path="plugins/first-party/#audio-convert",
            ),
            to_ui=lambda v: 0 if v is None else v,
            from_ui=lambda v: None if v <= 0 else v,
        ),
    ] = None
    dither_type: Annotated[
        str | None,
        Dropdown(
            label="Dither Type",
            items=[
                ("None", "none"),
                ("Rectangular", "rectangular"),
                ("Triangular", "triangular"),
            ],
            tooltip="Dithering applied when converting to integer samples",
            whats_this=format_whats_this(
                "Dithering shape applied by <code>std.AudioResample</code> "
                "when quantizing audio to an integer bit depth. "
                "<b>Triangular</b> (TPDF) is recommended for general playback.",
                title="Audio Dither Type",
                doc_path="plugins/first-party/#audio-convert",
            ),
        ),
    ] = "triangular"

    @model_validator(mode="after")
    def _float_uses_32_bits(self) -> Self:
        if self.sample_type == SampleType.FLOAT:
            self.bits = 32
        return self


class AudioConvert(NodeProcessor[AudioNode, GlobalSettings]):
    identifier = "jet_vsview_audioconvert"
    display_name = "Audio Convert"

    @override
    def prepare(self, audio: AudioNode) -> AudioNode:
        logger.debug(
            "Using std.AudioResample on audio %r (%s Hz %s %s %r)",
            audio,
            self.settings.global_.sample_rate,
            self.settings.global_.sample_type.name,
            self.settings.global_.bits,
            self.settings.global_.dither_type,
        )
        try:
            return audio.std.AudioResample(
                samplerate=self.settings.global_.sample_rate,
                sampletype=self.settings.global_.sample_type,
                bits=self.settings.global_.bits,
                dither_type=self.settings.global_.dither_type,
            )
        except Error as e:
            self.api.notify(
                f"{self.display_name} failed, playing the audio unconverted: {e}",
                NotificationSeverity.WARNING,
                exc_info=True,
            )
            return audio
