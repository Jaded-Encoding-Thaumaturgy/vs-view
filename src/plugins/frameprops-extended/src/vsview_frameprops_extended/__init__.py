import math
from typing import Any

from vstools import ChromaLocation, Field, FieldBased, Matrix, Primaries, Range, Transfer

from vsview.app.tools.frameprops.api import CategoryMatcher, FormatterProperty, hookimpl
from vsview.app.tools.frameprops.builtins.video import VIDEO_CATEGORY as BUILTIN_VIDEO_CATEGORY


def _handle_na(value: int) -> str:
    return "N/A" if value < 0 else str(value)


def _format_ivtc_mics(mics: list[int]) -> str:
    return " | ".join(f"{key}: {_handle_na(value)}" for key, value in zip("pcnbu", mics))


def _handle_nan(value: Any) -> str:
    return "NaN" if isinstance(value, float) and math.isnan(value) else str(value)


def _format_wobbly_match(x: Any) -> str:
    if (x_s := str(x)) in ["p", "c", "n", "b", "u"]:
        return x_s

    if isinstance(x, int) and 0 <= x < 5:
        return ["p", "c", "n", "b", "u"][x]

    return "?"


def _format_orphan_frame(m: Any) -> str:
    return f"Yes ({m})" if not isinstance(m, int) or m >= 0 else "No"


def _format_preset_frames(r: Any) -> str:
    return str(r) if isinstance(r, int) else f"({r[0]}, {r[-1]})"


VIDEO_CATEGORY = CategoryMatcher(
    name="Video",
    priority=150 + 1,
    order=10,
    # The registry replaces a category by name, so keep every key of the built-in "Video" category.
    exact_matches=BUILTIN_VIDEO_CATEGORY.exact_matches
    | {
        # Colorimetry
        "_ChromaLocation",
        Range.prop_key,
        "_Matrix",
        "_Transfer",
        "_Primaries",
        # Others
        "_Alpha",
        "_PictType",
        "_SARNum",
        "_SARDen",
        "_FieldBased",
    },
)

VIDEO_FORMATTERS: list[FormatterProperty] = [
    FormatterProperty(
        prop_key="_ChromaLocation",
        value_formatter=lambda v: ChromaLocation.from_param(v).pretty_string,
    ),
    FormatterProperty(
        prop_key="_Range",
        value_formatter=lambda v: Range.from_param(v).pretty_string,
    ),
    FormatterProperty(
        prop_key="_Matrix",
        value_formatter=lambda v: Matrix.from_param(v).pretty_string,
    ),
    FormatterProperty(
        prop_key="_Transfer",
        value_formatter=lambda v: Transfer.from_param(v).pretty_string,
    ),
    FormatterProperty(
        prop_key="_Primaries",
        value_formatter=lambda v: Primaries.from_param(v).pretty_string,
    ),
    FormatterProperty(
        prop_key="_FieldBased",
        value_formatter=lambda v: FieldBased.from_param(v).pretty_string,
    ),
    FormatterProperty(
        prop_key="_Field",
        value_formatter=lambda v: Field.from_param(v).pretty_string,
    ),
]


FIELD_CATEGORY = CategoryMatcher(
    name="Field",
    priority=50 + 1,
    order=30,
    exact_matches={
        "_Combed",
        "_Field",
    },
    prefixes={
        # VIVTC
        "VFM",
        "VDecimate",
        # TIVTC
        "TFM",
        "TDecimate",
    },
)


FIELD_FORMATTERS = [
    # VIVTC
    FormatterProperty(
        prop_key="VFMMics",
        value_formatter=_format_ivtc_mics,
        description="VIVTC VFM combing metrics (MIC) for each candidate field match (<code>p, c, n, b, u</code>).",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
    FormatterProperty(
        prop_key="VFMMatch",
        value_formatter={0: "p", 1: "c", 2: "n", 3: "b", 4: "u"},
        description=(
            "Field match chosen by VIVTC VFM: <code>p</code> (previous), <code>c</code> (current), <code>n</code> "
            "(next), <code>b</code>, or <code>u</code>."
        ),
        doc_path="plugins/second-party/#frameprops-extended",
    ),
    FormatterProperty(
        prop_key="VFMSceneChange",
        value_formatter={0: "No", 1: "Yes"},
        description="Whether VIVTC VFM detected a scene change at this frame.",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
    FormatterProperty(
        prop_key="VDecimateDrop",
        value_formatter={0: "No", 1: "Yes"},
        description="Indicates whether VIVTC VDecimate marked this frame as a duplicate to be dropped.",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
    FormatterProperty(
        prop_key="VDecimateMaxBlockDiff",
        value_formatter=str,
        description="Highest single-block difference metric computed by VIVTC VDecimate against the previous frame.",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
    FormatterProperty(
        prop_key="VDecimateTotalDiff",
        value_formatter=str,
        description="Total frame difference metric computed by VIVTC VDecimate against the previous frame.",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
    # TIVTC
    FormatterProperty(
        prop_key="TFMMics",
        value_formatter=_format_ivtc_mics,
        description="TIVTC TFM combing metrics (MIC) for each candidate field match (<code>p, c, n, b, u</code>).",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
    FormatterProperty(
        prop_key="TFMMatch",
        value_formatter={0: "p", 1: "c", 2: "n", 3: "b", 4: "u"},
        description=(
            "Field match chosen by TIVTC TFM: <code>p</code>, <code>c</code>, <code>n</code>, <code>b</code>, or "
            "<code>u</code>."
        ),
        doc_path="plugins/second-party/#frameprops-extended",
    ),
]


METRICS_CATEGORY = CategoryMatcher(
    name="Metrics",
    priority=100 + 1,
    order=20,
    exact_matches={
        # Scene detection
        "_SceneChangeNext",
        "_SceneChangePrev",
        "SceneChange",
        # DMetrics
        "MMetrics",
        "VMetrics",
        "SSIMULACRA2",
    },
    prefixes={
        # PlaneStats
        "PlaneStats",
        "psm",
        "VFMPlaneStats",
        # DGIndex (via vssource)
        "Dgi",
        # Scene-based graining (via lvsfunc)
        "SceneGrain",
        # Packet sizes (via lvsfunc)
        "Pkt",
        # VMAF
        "ciede2000",
        "psnr_",
    },
    suffixes={
        # VMAF
        "_ssim",
    },
)


METRICS_FORMATTERS = [
    # DMetrics
    FormatterProperty(
        prop_key="MMetrics",
        description="DMetrics motion metric measuring temporal difference between adjacent frames.",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
    FormatterProperty(
        prop_key="VMetrics",
        description="DMetrics vertical combing/interlacing metric for this frame.",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
    # Packet sizes
    FormatterProperty(
        prop_key="PktSize",
        value_formatter=_handle_na,
        description="Encoded bitstream packet size (in bytes) of this frame from the source container.",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
    FormatterProperty(
        prop_key="PktSceneAvgSize",
        value_formatter=_handle_na,
        description="Mean encoded packet size across the current scene.",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
    FormatterProperty(
        prop_key="PktSceneMinSize",
        value_formatter=_handle_na,
        description="Smallest encoded packet size observed in the current scene.",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
    FormatterProperty(
        prop_key="PktSceneMaxSize",
        value_formatter=_handle_na,
        description="Largest encoded packet size observed in the current scene.",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
    # VMAF
    FormatterProperty(
        prop_key="ciede2000",
        value_formatter=_handle_nan,
        description="CIEDE2000 perceptual color-difference quality score computed by VMAF.",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
    FormatterProperty(
        prop_key="float_ssim",
        value_formatter=_handle_nan,
        description="Structural Similarity Index (SSIM) score for this frame computed by VMAF.",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
    FormatterProperty(
        prop_key="float_ms_ssim",
        value_formatter=_handle_nan,
        description="Multi-Scale Structural Similarity (MS-SSIM) score computed by VMAF.",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
    FormatterProperty(
        prop_key="psnr_y",
        value_formatter=_handle_nan,
        description="Peak Signal-to-Noise Ratio (dB) on the luma (Y) plane computed by VMAF.",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
    FormatterProperty(
        prop_key="psnr_cb",
        value_formatter=_handle_nan,
        description="Peak Signal-to-Noise Ratio (dB) on the Cb chroma plane computed by VMAF.",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
    FormatterProperty(
        prop_key="psnr_cr",
        value_formatter=_handle_nan,
        description="Peak Signal-to-Noise Ratio (dB) on the Cr chroma plane computed by VMAF.",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
    FormatterProperty(
        prop_key="psnr_hvs",
        value_formatter=_handle_nan,
        description="Combined PSNR-HVS perceptual quality score computed by VMAF.",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
    FormatterProperty(
        prop_key="psnr_hvs_y",
        value_formatter=_handle_nan,
        description="PSNR-HVS perceptual quality score on the luma (Y) plane computed by VMAF.",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
    FormatterProperty(
        prop_key="psnr_hvs_cb",
        value_formatter=_handle_nan,
        description="PSNR-HVS perceptual quality score on the Cb chroma plane computed by VMAF.",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
    FormatterProperty(
        prop_key="psnr_hvs_cr",
        value_formatter=_handle_nan,
        description="PSNR-HVS perceptual quality score on the Cr chroma plane computed by VMAF.",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
    # DGIndex
    FormatterProperty(
        prop_key="DgiFieldOp",
        description="DGIndex field operation mode (e.g., Honor Pulldown Flags, Force Film, or Ignore Pulldown).",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
    FormatterProperty(
        prop_key="DgiOrder",
        description="Field order reported by DGIndex (top-field-first or bottom-field-first).",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
    FormatterProperty(
        prop_key="DgiFilm",
        value_formatter=lambda v: f"{v}%",
        description="Percentage of soft-telecined FILM content reported by DGIndex.",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
]


WOBBLY_CATEGORY = CategoryMatcher(
    name="Wobbly",
    order=100,
    prefixes={"Wobbly"},
    description="Manual IVTC, pattern-matching, freeze-frame, and preset metadata attached by Wobbly.",
)


WOBBLY_FORMATTERS = [
    FormatterProperty(
        prop_key="WobblyMatch",
        value_formatter=_format_wobbly_match,
        description="Field match chosen in Wobbly for this frame (<code>p, c, n, b, u</code>).",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
    FormatterProperty(
        prop_key="WobblyCombed",
        value_formatter={0: "No", 1: "Yes"},
        description="Whether this frame is flagged as combed in the Wobbly project.",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
    FormatterProperty(
        prop_key="WobblyCycleFps",
        description="Effective framerate of the decimation cycle containing this frame in Wobbly.",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
    FormatterProperty(
        prop_key="WobblyFreeze",
        description="Freeze-frame replacement applied by Wobbly at this frame, if any.",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
    FormatterProperty(
        prop_key="WobblyInterlacedFades",
        value_formatter={0: "No", 1: "Yes"},
        description="Indicates whether this frame belongs to a Wobbly interlaced-fade range.",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
    FormatterProperty(
        prop_key="WobblyOrphanFrame",
        value_formatter=_format_orphan_frame,
        description="Indicates whether this frame is an orphan field (and its match index) in Wobbly.",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
    FormatterProperty(
        prop_key="WobblyOrphanDeinterlace",
        value_formatter=_format_orphan_frame,
        description="Indicates whether Wobbly applied orphan-field deinterlacing to this frame.",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
    FormatterProperty(
        prop_key="WobblyPreset",
        description="Name of the active Wobbly filtering preset applied to this frame.",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
    FormatterProperty(
        prop_key="WobblyPresetPosition",
        value_formatter=lambda v: str(v).title(),
        description="Stage at which the Wobbly preset is applied.",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
    FormatterProperty(
        prop_key="WobblyPresetFrames",
        value_formatter=_format_preset_frames,
        description="Frame or inclusive frame range covered by the active Wobbly preset.",
        doc_path="plugins/second-party/#frameprops-extended",
    ),
]


@hookimpl
def vsview_frameprops_register_category_matchers() -> Any:
    return [VIDEO_CATEGORY, FIELD_CATEGORY, METRICS_CATEGORY, WOBBLY_CATEGORY]


@hookimpl
def vsview_frameprops_register_formatter_properties() -> Any:
    return VIDEO_FORMATTERS, FIELD_FORMATTERS, METRICS_FORMATTERS, WOBBLY_FORMATTERS
