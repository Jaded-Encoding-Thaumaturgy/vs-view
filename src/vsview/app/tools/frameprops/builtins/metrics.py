from __future__ import annotations

from ..categories import CategoryMatcher
from ..formatters import FormatterProperty

__all__ = ["METRICS_CATEGORY", "METRICS_FORMATTERS"]


METRICS_CATEGORY = CategoryMatcher(
    name="Metrics",
    priority=100,
    order=20,
    description=(
        "Per-frame analysis measurements such as plane statistics, scene-change flags, and quality/bitrate metrics."
    ),
    exact_matches={
        # Scene detection
        "_SceneChangeNext",
        "_SceneChangePrev",
    },
    prefixes={
        # PlaneStats
        "PlaneStats",
    },
)


METRICS_FORMATTERS = [
    # Scene change detection
    FormatterProperty(
        prop_key="_SceneChangeNext",
        value_formatter={0: "Current Scene", 1: "End of Scene"},
        description="Set to <code>1</code> when this frame is the last frame before a detected scene cut.",
    ),
    FormatterProperty(
        prop_key="_SceneChangePrev",
        value_formatter={0: "Current Scene", 1: "Start of Scene"},
        description="Set to <code>1</code> when this frame is the first frame of a new detected scene.",
    ),
    FormatterProperty(
        prop_key="PlaneStatsMin",
        description="Minimum sample value observed on the analyzed plane by <code>std.PlaneStats</code>.",
    ),
    FormatterProperty(
        prop_key="PlaneStatsMax",
        description="Maximum sample value observed on the analyzed plane by <code>std.PlaneStats</code>.",
    ),
    FormatterProperty(
        prop_key="PlaneStatsAverage",
        description=(
            "Normalized mean sample value (0.0-1.0) on the analyzed plane computed by <code>std.PlaneStats</code>."
        ),
    ),
    FormatterProperty(
        prop_key="PlaneStatsDiff",
        description=(
            "Normalized mean absolute difference between two compared clips computed by <code>std.PlaneStats</code>."
        ),
    ),
]
