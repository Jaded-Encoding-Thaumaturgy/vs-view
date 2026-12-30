from __future__ import annotations

import math
from typing import Any

import pytest
import vsview_frameprops_extended

from vsview.testing import FramePropsTestHarness, assert_valid_frameprops_module

pytestmark = [pytest.mark.unit]


def test_frameprops_extended_module_contract() -> None:
    categories, formatters = assert_valid_frameprops_module(vsview_frameprops_extended)

    assert [c.name for c in categories] == ["Video", "Field", "Metrics", "Wobbly"]
    assert len(formatters) == 44


@pytest.mark.parametrize(
    ("prop_key", "expected_category"),
    [
        # Built-in Video keys preserved + extended colorimetry keys added
        ("_DurationNum", "Video"),
        ("_Matrix", "Video"),
        ("_Range", "Video"),
        ("_Primaries", "Video"),
        ("_Transfer", "Video"),
        ("_ChromaLocation", "Video"),
        ("_FieldBased", "Video"),
        # Field category
        ("_Combed", "Field"),
        ("_Field", "Field"),
        ("VFMMics", "Field"),
        ("VDecimateDrop", "Field"),
        ("TFMMatch", "Field"),
        ("TDecimateCycle", "Field"),
        # Metrics category (including VFMPlaneStats overriding Field's VFM prefix by priority)
        ("_SceneChangeNext", "Metrics"),
        ("SSIMULACRA2", "Metrics"),
        ("PlaneStatsAverage", "Metrics"),
        ("VFMPlaneStatsAverage", "Metrics"),
        ("PktSize", "Metrics"),
        ("DgiFilm", "Metrics"),
        ("ciede2000", "Metrics"),
        ("psnr_y", "Metrics"),
        ("float_ssim", "Metrics"),
        # Wobbly category
        ("WobblyMatch", "Wobbly"),
        ("WobblyPresetFrames", "Wobbly"),
        # Unknown fallback
        ("CustomUnrelatedProp", "Other"),
    ],
)
def test_frameprops_extended_category_routing(
    vsview_frameprops: FramePropsTestHarness,
    prop_key: str,
    expected_category: str,
) -> None:
    vsview_frameprops.load_builtins().register_module(vsview_frameprops_extended)

    assert vsview_frameprops.get_category(prop_key) == expected_category


def test_frameprops_extended_preserves_builtin_order_and_descriptions(
    vsview_frameprops: FramePropsTestHarness,
) -> None:
    vsview_frameprops.load_builtins().register_module(vsview_frameprops_extended)

    orders = [vsview_frameprops.get_category_order(name) for name in ("Video", "Metrics", "Field", "Wobbly")]
    assert orders == sorted(orders)
    assert len(set(orders)) == 4
    assert vsview_frameprops.get_category_description("Video") is not None
    assert vsview_frameprops.get_category_description("Wobbly") is not None
    assert vsview_frameprops.get_description("_Matrix") is not None


@pytest.mark.parametrize(
    ("prop_key", "raw_value", "expected"),
    [
        ("_Matrix", 1, "BT.709"),
        ("_Matrix", 999, "999"),
        ("_FieldBased", 0, "Progressive"),
        ("_FieldBased", 2, "Top Field First"),
        ("_ChromaLocation", 0, "Left"),
        ("_Range", 1, "Full"),
        ("_Transfer", 1, "BT.709"),
        ("_Primaries", 1, "BT.709"),
        ("_Field", 1, "Top"),
        ("VFMMics", [10, -1, 0, 25, -5], "p: 10 | c: N/A | n: 0 | b: 25 | u: N/A"),
        ("TFMMics", [0, 1, 2, 3, 4], "p: 0 | c: 1 | n: 2 | b: 3 | u: 4"),
        ("VFMMatch", 0, "p"),
        ("VFMMatch", 4, "u"),
        ("TFMMatch", 2, "n"),
        ("VFMSceneChange", 0, "No"),
        ("VFMSceneChange", 1, "Yes"),
        ("VDecimateDrop", 1, "Yes"),
        ("PktSize", -1, "N/A"),
        ("PktSize", 4096, "4096"),
        ("ciede2000", math.nan, "NaN"),
        ("ciede2000", 1.25, "1.25"),
        ("float_ssim", math.nan, "NaN"),
        ("psnr_y", 48.5, "48.5"),
        ("DgiFilm", 98, "98%"),
        ("WobblyMatch", 1, "c"),
        ("WobblyMatch", "n", "n"),
        ("WobblyMatch", -1, "?"),
        ("WobblyMatch", 99, "?"),
        ("WobblyMatch", "invalid", "?"),
        ("WobblyCombed", 0, "No"),
        ("WobblyCombed", 1, "Yes"),
        ("WobblyOrphanFrame", -1, "No"),
        ("WobblyOrphanFrame", 0, "Yes (0)"),
        ("WobblyOrphanFrame", "auto", "Yes (auto)"),
        ("WobblyOrphanDeinterlace", 7, "Yes (7)"),
        ("WobblyPresetFrames", 42, "42"),
        ("WobblyPresetFrames", [10], "(10, 10)"),
        ("WobblyPresetFrames", [10, 15, 20], "(10, 20)"),
        ("WobblyPresetFrames", [], "[]"),
        ("WobblyPresetPosition", "before", "Before"),
    ],
)
def test_frameprops_extended_formatters(
    vsview_frameprops: FramePropsTestHarness,
    prop_key: str,
    raw_value: Any,
    expected: str,
) -> None:
    vsview_frameprops.load_builtins().register_module(vsview_frameprops_extended)

    assert vsview_frameprops.format_value(prop_key, raw_value) == expected
