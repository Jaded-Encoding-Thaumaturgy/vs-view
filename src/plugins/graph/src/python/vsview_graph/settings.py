from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Literal, Self, cast

from pydantic import BaseModel
from PySide6.QtCore import QKeyCombination, Qt
from PySide6.QtGui import QKeySequence

from vsview.api import ActionDefinition, Checkbox, DoubleSpin, Dropdown, Spin, format_whats_this

from .bridge import KeybindingRule
from .constants import PLUGIN_IDENTIFIER


class GraphSettings(BaseModel):
    __section_whats_this__ = format_whats_this(
        "", title="Dependency Graph Settings", doc_path="plugins/second-party/#dependency-graph"
    )

    direction: Annotated[
        Literal["TB", "LR"],
        Dropdown(
            label="Layout Direction",
            items=[("Top to Bottom (Vertical)", "TB"), ("Left to Right (Horizontal)", "LR")],
            tooltip="Orientation for the hierarchical Dagre layout",
            whats_this=format_whats_this(
                "Sets the flow orientation (Top-to-Bottom or Left-to-Right) of the filter dependency graph "
                "when using the <b>Dagre</b> layout.",
                title="Layout Direction",
                doc_path="plugins/second-party/#dependency-graph",
            ),
        ),
    ] = "TB"

    layout: Annotated[
        Literal["dagre", "breadthfirst", "concentric", "grid"],
        Dropdown(
            label="Layout Algorithm",
            items=[
                ("Dagre (Hierarchical)", "dagre"),
                ("Breadth First", "breadthfirst"),
                ("Concentric", "concentric"),
                ("Grid", "grid"),
            ],
            tooltip="Cytoscape graph layout algorithm (only Dagre honors Layout Direction)",
            whats_this=format_whats_this(
                "Selects the graph layout algorithm used to position VapourSynth filter nodes. "
                "<b>Dagre</b> is recommended for filter pipelines "
                "and is the only algorithm that honors <b>Layout Direction</b>.",
                title="Layout Algorithm",
                doc_path="plugins/second-party/#dependency-graph",
            ),
        ),
    ] = "dagre"

    rank_sep: Annotated[
        int,
        Spin(
            label="Rank Separation",
            min=20,
            max=200,
            suffix=" px",
            tooltip="Spacing between dependency ranks (Dagre layout)",
            whats_this=format_whats_this(
                "Distance in pixels between successive dependency levels in the <b>Dagre</b> layout.",
                title="Rank Separation",
                doc_path="plugins/second-party/#dependency-graph",
            ),
        ),
    ] = 60

    node_sep: Annotated[
        int,
        Spin(
            label="Node Separation",
            min=10,
            max=200,
            suffix=" px",
            tooltip="Spacing between sibling nodes (Dagre and Concentric layouts)",
            whats_this=format_whats_this(
                "Distance in pixels between sibling nodes on the same rank in the <b>Dagre</b> "
                "and <b>Concentric</b> layouts.",
                title="Node Separation",
                doc_path="plugins/second-party/#dependency-graph",
            ),
        ),
    ] = 40

    heatmap_enabled: Annotated[
        bool,
        Checkbox(
            label="Profiling Heatmap",
            text="Enable profiling heatmap by default",
            tooltip="Color-code nodes by relative execution time",
            whats_this=format_whats_this(
                "Enables the profiling heatmap by default, "
                "tinting filter nodes by their relative processing time to highlight pipeline bottlenecks.",
                title="Profiling Heatmap",
                doc_path="plugins/second-party/#dependency-graph",
            ),
        ),
    ] = False

    auto_fit_on_reload: Annotated[
        bool,
        Checkbox(
            label="Auto-Fit Viewport",
            text="Fit graph into viewport on reload",
            tooltip="Automatically fit the full graph when topology reloads",
            whats_this=format_whats_this(
                "Automatically zooms and centers the graph to fit the viewport whenever the script reloads "
                "or the graph topology changes.",
                title="Auto-Fit Viewport",
                doc_path="plugins/second-party/#dependency-graph",
            ),
        ),
    ] = True

    wheel_zoom_speed: Annotated[
        float,
        DoubleSpin(
            label="Wheel Zoom Speed",
            min=0.5,
            max=10.0,
            suffix="x",
            decimals=1,
            tooltip="Mouse wheel zoom sensitivity for the graph canvas",
            whats_this=format_whats_this(
                "Multiplier controlling how fast each mouse-wheel notch zooms the dependency graph canvas.",
                title="Wheel Zoom Speed",
                doc_path="plugins/second-party/#dependency-graph",
            ),
        ),
    ] = 3.0

    show_timings: Annotated[
        bool,
        Checkbox(
            label="Show Timings",
            text="Display execution timings on nodes",
            tooltip="Show per-node execution timings on the graph",
            whats_this=format_whats_this(
                "Displays VapourSynth node timing statistics directly on filter nodes and hover tooltips.",
                title="Show Timings",
                doc_path="plugins/second-party/#dependency-graph",
            ),
        ),
    ] = True

    timing_unit: Annotated[
        Literal["auto", "ms", "ns"],
        Dropdown(
            label="Timing Unit",
            items=[("Automatic", "auto"), ("Milliseconds (ms)", "ms"), ("Nanoseconds (ns)", "ns")],
            tooltip="Unit used when displaying node execution timings",
            whats_this=format_whats_this(
                "Controls whether per-filter timings are formatted automatically (<b>Auto</b>), "
                "in milliseconds (<b>ms</b>), or in nanoseconds (<b>ns</b>).",
                title="Timing Unit",
                doc_path="plugins/second-party/#dependency-graph",
            ),
        ),
    ] = "auto"


# Qt PortableText key names that differ from DOM `KeyboardEvent.key` values.
QT_TO_DOM_KEYS = {
    "Return": "Enter",
    "Up": "ArrowUp",
    "Down": "ArrowDown",
    "Left": "ArrowLeft",
    "Right": "ArrowRight",
    "Space": " ",
    "Esc": "Escape",
    "Del": "Delete",
    "Ins": "Insert",
    "PgUp": "PageUp",
    "PgDown": "PageDown",
    "Print": "PrintScreen",
    "Menu": "ContextMenu",
}


class GraphShortcut(StrEnum):
    definition: ActionDefinition

    FIT = "fit", "Fit Graph", "F"
    RESET_VIEW = "reset_view", "Reset Zoom", "Ctrl+0"
    TOGGLE_HEATMAP = "toggle_heatmap", "Toggle Heatmap", "H"
    TOGGLE_PATTERNS = "toggle_patterns", "Toggle Edge Patterns", "P"
    TOGGLE_OVERVIEW = "toggle_overview", "Toggle Overview Panel", "L"
    RELOAD = "reload", "Reload Graph", "R"
    FOCUS_SEARCH = "focus_search", "Focus Node Search", "/"
    SELECT_ROOT = "select_root", "Select Root Node", "Home"
    SELECT_DEEPEST_LEAF = "select_deepest_leaf", "Select Deepest Leaf", "End"
    CENTER_SELECTED = "center_selected", "Center Selected Node", "Return"
    NAVIGATE_UP = "navigate_up", "Navigate Up / Cycle Inward", "Up"
    NAVIGATE_DOWN = "navigate_down", "Navigate Down / Cycle Outward", "Down"

    def __new__(cls, value: str, label: str, default_key: str = "") -> Self:
        obj = str.__new__(cls, value)
        obj._value_ = value
        obj.definition = ActionDefinition(f"{PLUGIN_IDENTIFIER}.{value}", label, default_key)
        return obj

    @property
    def action_name(self) -> str:
        """CamelCase identifier matching TypeScript KeybindingActions."""
        parts = self.value.split("_")
        return parts[0] + "".join(p.capitalize() for p in parts[1:])

    def to_rule(self, key_sequence: QKeySequence) -> KeybindingRule | None:
        """Convert a configured QKeySequence into a preconfigured payload for the TS frontend."""
        if key_sequence.isEmpty():
            return None

        combo = cast(QKeyCombination, key_sequence[0])  # type: ignore[pyrefly:bad-index,ty:not-subscriptable]
        mods = combo.keyboardModifiers()
        key_text = QKeySequence(combo.key()).toString(QKeySequence.SequenceFormat.PortableText)

        return {
            "action": self.action_name,
            "key": QT_TO_DOM_KEYS.get(key_text, key_text),
            "ctrl": bool(mods & Qt.KeyboardModifier.ControlModifier),
            "shift": bool(mods & Qt.KeyboardModifier.ShiftModifier),
            "alt": bool(mods & Qt.KeyboardModifier.AltModifier),
            "meta": bool(mods & Qt.KeyboardModifier.MetaModifier),
        }
