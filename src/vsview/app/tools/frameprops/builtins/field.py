from __future__ import annotations

from ..categories import CategoryMatcher
from ..formatters import FormatterProperty

FIELD_CATEGORY = CategoryMatcher(
    name="Field",
    priority=50,
    order=30,
    description="Interlacing, combing, and inverse telecine (IVTC) field-matching metadata.",
    exact_matches={
        "_Combed",
        "_Field",
    },
)


FIELD_FORMATTERS = [
    FormatterProperty(
        prop_key="_Combed",
        value_formatter={0: "No", 1: "Yes"},
        description=(
            "Flag set by field-matching or combing-detection filters indicating "
            "whether residual interlacing/combing was detected."
        ),
    ),
    FormatterProperty(
        prop_key="_Field",
        value_formatter={0: "Bottom Field", 1: "Top Field"},
        description=(
            "Identifies whether a separated field frame came from the bottom field (<code>0</code>) "
            "or top field (<code>1</code>)."
        ),
    ),
]
