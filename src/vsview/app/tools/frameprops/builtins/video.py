from __future__ import annotations

from enum import Enum

from vapoursynth import (
    ChromaLocation,
    ColorPrimaries,
    FieldBased,
    MatrixCoefficients,
    Range,
    TransferCharacteristics,
)

from ..categories import CategoryMatcher
from ..formatters import FormatterProperty

VIDEO_CATEGORY = CategoryMatcher(
    name="Video",
    priority=150,
    order=10,
    description=(
        "Core VapourSynth video metadata including colorimetry, pixel aspect ratio, "
        "frame timing, picture type, and alpha plane."
    ),
    exact_matches={
        # Colorimetry
        "_ChromaLocation",
        "_Range",
        "_Matrix",
        "_Transfer",
        "_Primaries",
        # Others
        "_Alpha",
        "_PictType",
        "_DurationNum",
        "_DurationDen",
        "_AbsoluteTime",
        "_SARNum",
        "_SARDen",
        "_FieldBased",
    },
)


def _format_enum(value: int, enum: type[Enum]) -> str:
    return enum(value).name.split("_", 1)[1:][0]


VIDEO_FORMATTERS: list[FormatterProperty] = [
    # Enum-based formatters
    FormatterProperty(
        prop_key="_ChromaLocation",
        value_formatter=lambda v: _format_enum(v, ChromaLocation).title(),
        description=(
            "Chroma sample siting for subsampled YUV formats (e.g., Left / MPEG-2, Center / MPEG-1, Top-Left / UHD). "
            "Used by the chroma resizer during RGB conversion."
        ),
        doc_path="usage/color-management/#required-properties",
    ),
    FormatterProperty(
        prop_key="_Range",
        value_formatter=lambda v: _format_enum(v, Range).title(),
        description=(
            "Sample value range: <b>Limited</b> (TV / studio swing, e.g., 16-235 in 8-bit) or "
            "<b>Full</b> (PC swing, 0-255 in 8-bit)."
        ),
        doc_path="usage/color-management/#required-properties",
    ),
    FormatterProperty(
        prop_key="_Matrix",
        value_formatter=lambda v: _format_enum(v, MatrixCoefficients),
        description=(
            "Color matrix coefficients defining how YUV luma/chroma channels map to RGB "
            "(such as BT.709, BT.601 / 170M, or BT.2020 NCL)."
        ),
        doc_path="usage/color-management/#required-properties",
    ),
    FormatterProperty(
        prop_key="_Transfer",
        value_formatter=lambda v: _format_enum(v, TransferCharacteristics),
        description=(
            "Transfer characteristics (electro-optical transfer curve) "
            "such as BT.709, Linear, ST 2084 (PQ), or ARIB B67 (HLG). "
            "Controls SDR/HDR display conversion."
        ),
        doc_path="usage/color-management/#required-properties",
    ),
    FormatterProperty(
        prop_key="_Primaries",
        value_formatter=lambda v: _format_enum(v, ColorPrimaries),
        description=(
            "Color primaries gamut defining the chromaticity coordinates of red, green, blue, and white "
            "(such as BT.709, BT.2020, or DCI-P3)."
        ),
        doc_path="usage/color-management/#required-properties",
    ),
    FormatterProperty(
        prop_key="_FieldBased",
        value_formatter=lambda v: _format_enum(v, FieldBased).title(),
        description=(
            "Indicates whether the frame is <b>Progressive</b>, <b>Bottom Field First (BFF)</b>, "
            "or <b>Top Field First (TFF)</b>."
        ),
    ),
    # Others
    FormatterProperty(
        prop_key="_PictType",
        description=(
            "Encoded picture/frame type reported by the source filter: "
            "<code>I</code> (intra/keyframe), "
            "<code>P</code> (predicted), "
            "or <code>B</code> (bi-directionally predicted)."
        ),
    ),
    FormatterProperty(
        prop_key="_Alpha",
        description=(
            "Attached alpha (transparency) <code>VideoFrame</code> plane. "
            "Right-click this row to preview the alpha plane."
        ),
    ),
    FormatterProperty(
        prop_key="_DurationNum",
        description=(
            "Numerator of this frame's rational display duration in seconds (<code>_DurationNum / _DurationDen</code>)."
        ),
    ),
    FormatterProperty(
        prop_key="_DurationDen",
        description=(
            "Denominator of this frame's rational display duration in seconds (<code>_DurationNum / "
            "_DurationDen</code>)."
        ),
    ),
    FormatterProperty(
        prop_key="_AbsoluteTime",
        description=(
            "Timestamp of this frame in seconds from the start of the stream, as provided by the source filter."
        ),
    ),
    FormatterProperty(
        prop_key="_SARNum",
        description=(
            "Numerator of the Sample Aspect Ratio (<code>_SARNum / _SARDen</code>). "
            "Used when <b>Toggle SAR</b> is enabled in the frame viewer."
        ),
    ),
    FormatterProperty(
        prop_key="_SARDen",
        description=(
            "Denominator of the Sample Aspect Ratio (<code>_SARNum / _SARDen</code>). "
            "Used when <b>Toggle SAR</b> is enabled in the frame viewer."
        ),
    ),
]
