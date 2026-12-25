"""Frame Properties Tool."""

from vsview.api import format_whats_this

from .categories import CategoryRegistry
from .formatters import FormatterRegistry


def frameprop_whats_this(raw_key: str) -> str:
    if info := FormatterRegistry.get_description(raw_key):
        description, doc_path = info
        return format_whats_this(
            description,
            title=raw_key,
            doc_path=doc_path or "plugins/first-party/#frame-properties",
        )

    return format_whats_this(
        "Custom or filter-specific VapourSynth frame property attached to this frame. "
        "Right-click the row to copy its key or value (or preview it if it holds a <code>VideoFrame</code>).",
        title=raw_key,
        doc_path="plugins/first-party/#frame-properties",
    )


def category_whats_this(category_name: str) -> str:
    description = (
        CategoryRegistry.get_category_description(category_name)
        or "Uncategorized or custom VapourSynth frame properties attached to this frame."
    )
    return format_whats_this(
        description,
        title=f"{category_name} Properties",
        doc_path="plugins/first-party/#frame-properties",
    )
