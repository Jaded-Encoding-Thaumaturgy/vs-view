"""Settings models for vsview."""

from __future__ import annotations

import math
import os
import sys
from base64 import b64decode, b64encode
from collections.abc import Callable, Sequence
from copy import deepcopy
from datetime import time, timedelta
from logging import getLogger
from operator import attrgetter
from threading import Lock
from typing import Annotated, Any, Generic, Literal, NamedTuple, TypeVar, get_args, get_origin, override

import vapoursynth as vs
from jetpytools import clamp, classproperty
from platformdirs import user_config_path
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    PlainValidator,
    PrivateAttr,
    SerializerFunctionWrapHandler,
    ValidationError,
    model_serializer,
)
from pygments.styles import get_all_styles as get_pygments_styles
from PySide6.QtCore import QPointF, Qt, QTime
from PySide6.QtGui import QColor, QKeySequence, QStandardItem, QStandardItemModel
from PySide6.QtWidgets import QColorDialog, QStyleFactory, QWidget

from ...assets import ICON_PROVIDERS
from ...assets.themes import ThemeRegistry
from ...env import getenv_bool
from ...types import VPath
from ..cache.job import RenderJob
from ..cache.storage import CUSTOM_ROOT_NAME, default_root
from ..themes import AppearanceManager
from ..whats_this import format_whats_this
from .action import ActionID
from .enums import Resizer
from .metadata import (
    Checkbox,
    DoubleSpin,
    Dropdown,
    FilePicker,
    LineEdit,
    ListEdit,
    PathListEdit,
    Spin,
    WidgetMetadata,
    WidgetTimeEdit,
)

if sys.version_info >= (3, 13):
    QWidgetT = TypeVar("QWidgetT", bound=QWidget, default=QWidget)
else:
    import typing_extensions

    QWidgetT = typing_extensions.TypeVar("QWidgetT", bound=QWidget, default=QWidget)


logger = getLogger(__name__)


class SettingEntry(NamedTuple, Generic[QWidgetT]):
    """A setting field with its key path, section, and metadata."""

    key: str
    """Dotted path to the setting (e.g., 'timeline.mode')."""
    section: str
    """UI section name (e.g., 'Timeline')."""
    metadata: WidgetMetadata[QWidgetT]
    """Widget metadata for this setting."""
    section_whats_this: str | None = None
    """Optional What's This help for the section containing this setting."""

    @property
    def name(self) -> str:
        return f"{self.section} > {self.metadata.label}"


def extract_settings(
    model: type[BaseModel],
    prefix: str = "",
    section: str | None = None,
    section_prefix: str | None = None,
    section_whats_this: str | None = None,
) -> list[SettingEntry]:
    result = list[SettingEntry]()

    if model_section_attr := getattr(model, "__section__", None):
        model_section = f"{section_prefix} - {model_section_attr}" if section_prefix else model_section_attr
        model_section_whats_this = getattr(model, "__section_whats_this__", None)
    else:
        model_section = section or section_prefix
        model_section_whats_this = getattr(model, "__section_whats_this__", None) or section_whats_this

    for field_name, field_info in model.model_fields.items():
        key = f"{prefix}{field_name}" if prefix else field_name

        metadata = next(
            (meta for meta in field_info.metadata if isinstance(meta, WidgetMetadata)),
            None,
        )

        if metadata is None:
            # Check if it's a nested BaseModel
            inner_type = field_info.annotation
            if isinstance(inner_type, type) and issubclass(inner_type, BaseModel):
                result.extend(
                    extract_settings(
                        inner_type,
                        f"{key}.",
                        model_section,
                        section_prefix,
                        model_section_whats_this,
                    )
                )
            elif _has_nested_widget_metadata(inner_type):
                logger.warning(
                    "Ignoring the setting '%s': "  # no format
                    "its widget metadata must be on the outer Annotated of the field",
                    key,
                )
        else:
            if model_section is None:
                raise ValueError(f"No section defined for setting '{key}'. Add __section__ to the model class.")
            result.append(
                SettingEntry(
                    key=key,
                    section=model_section,
                    metadata=metadata,
                    section_whats_this=model_section_whats_this,
                )
            )

    return result


def _has_nested_widget_metadata(annotation: Any) -> bool:
    if get_origin(annotation) is Annotated and any(isinstance(m, WidgetMetadata) for m in annotation.__metadata__):
        return True
    return any(_has_nested_widget_metadata(arg) for arg in get_args(annotation))


# -----------------------------------------------------------------------------------


class ShortcutConfig(BaseModel):
    """Configuration for a single keyboard shortcut."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    action_id: str
    key_sequence: Annotated[
        QKeySequence,
        BeforeValidator(QKeySequence),
        AfterValidator(lambda seq: seq if not seq.isEmpty() else QKeySequence()),
        PlainSerializer(lambda seq: seq.toString(QKeySequence.SequenceFormat.PortableText), return_type=str),
    ]
    is_custom: bool = False


def _get_qt_themes_items(
    color_scheme: Qt.ColorScheme | None = None,
) -> Sequence[tuple[str, str | None]] | QStandardItemModel:
    if color_scheme is not None:
        items: list[tuple[str, str | None]] = [("None (Default)", None)]
        items.extend((theme.name, theme.id) for theme in ThemeRegistry.get_for_scheme(color_scheme))
        return items

    all_themes = sorted(
        [*ThemeRegistry.get_for_scheme(Qt.ColorScheme.Dark), *ThemeRegistry.get_for_scheme(Qt.ColorScheme.Light)],
        key=lambda t: t.name,
    )

    model = QStandardItemModel()
    item = QStandardItem("None (Default)")
    item.setData(None, Qt.ItemDataRole.UserRole)
    model.appendRow(item)

    is_dark = AppearanceManager.is_dark

    for theme in all_themes:
        item = QStandardItem(theme.name)
        item.setData(theme.id, Qt.ItemDataRole.UserRole)
        item.setEnabled(theme.is_dark == is_dark)
        model.appendRow(item)

    return model


def _get_icon_weights(provider_id: str | None = None) -> list[tuple[str, str]]:
    if not provider_id or provider_id not in ICON_PROVIDERS:
        return []
    provider = ICON_PROVIDERS[provider_id]
    return [(weight.title(), weight) for weight in provider.weights]


def _is_valid_zoom_factor(factor: float) -> bool:
    return math.isfinite(factor) and factor > 0


def _get_style() -> list[tuple[str, str]]:
    return [(k.title(), k.lower()) for k in QStyleFactory.keys()]  # ruff: ignore[in-dict-keys]


class AppearanceSettings(BaseModel):
    """Settings for the application appearance."""

    __section__ = "Appearance"
    __section_whats_this__ = format_whats_this(
        "Customize VSView's color scheme, Qt widget style, builtin palette themes, "
        "custom QSS stylesheets, icons, and tab bar visibility.",
        title="Appearance Settings",
        doc_path="usage/appearance/",
    )

    theme: Annotated[
        Qt.ColorScheme | None,
        Dropdown(
            label="Color Scheme",
            items=[("System Default", None), ("Light", Qt.ColorScheme.Light), ("Dark", Qt.ColorScheme.Dark)],
            tooltip="OS color scheme preference (may require restart)",
            whats_this=format_whats_this(
                "Selects the application color scheme preference for window title bars, "
                "standard dialogs, and platform menus. "
                "Also filters which Palette Themes are listed.\n\n"
                "You may need to restart VSView for platform chrome changes to fully take effect.",
                title="Color Scheme",
                doc_path="usage/appearance/#color-scheme",
            ),
        ),
    ] = Qt.ColorScheme.Dark

    style: Annotated[
        str | None,
        Dropdown(
            label="Widget Style",
            items=_get_style,
            tooltip="Qt widget rendering style (Fusion recommended for themes)",
            whats_this=format_whats_this(
                "Controls the Qt widget rendering style used for buttons, inputs, and scrollbars. "
                "Select <b>Fusion</b> for the most consistent appearance with Palette Themes.\n\n"
                "You may need to restart VSView for all widgets to update cleanly.",
                title="Widget Style",
                doc_path="usage/appearance/#widget-style",
            ),
        ),
    ] = None

    palette_theme: Annotated[
        str | None,
        Dropdown(
            label="Palette Theme",
            depends_on="appearance.theme",
            items=_get_qt_themes_items,
            default_value=None,
            tooltip="Builtin or custom Qt color palette theme",
            whats_this=format_whats_this(
                "Applies a color palette theme across all UI color roles (backgrounds, buttons, text, and accents). "
                "Pairing a palette theme with the <b>Fusion</b> widget style is recommended for consistent contrast.",
                title="Palette Theme",
                doc_path="usage/appearance/#palette-theme",
            ),
        ),
    ] = None

    custom_stylesheet: Annotated[
        str | None,
        FilePicker(
            label="Custom Stylesheet",
            file_filter="Stylesheets (*.qss)",
            dialog_title="Select QSS File",
            tooltip="Optional .qss stylesheet applied on top of the active style",
            whats_this=format_whats_this(
                "Path to a custom Qt Style Sheet (<code>.qss</code>) file applied on top of the active widget style "
                "and palette theme.",
                title="Custom Stylesheet",
                doc_path="usage/appearance/#custom-stylesheet",
            ),
        ),
    ] = None

    icon_provider: Annotated[
        str,
        Dropdown(
            label="Icon Provider",
            items=[(provider.name, provider_id) for provider_id, provider in ICON_PROVIDERS.items()],
            tooltip="Icon set used across menus and toolbars",
            whats_this=format_whats_this(
                "Chooses the icon family used for toolbar buttons, docks, and dialogs.",
                title="Icon Provider",
                doc_path="usage/appearance/#icons",
            ),
        ),
    ] = "phosphor"

    icon_weight: Annotated[
        str,
        Dropdown(
            label="Icon Weight",
            depends_on="appearance.icon_provider",
            items=_get_icon_weights,
            default_value="regular",
            tooltip="Stroke weight for the active icon provider",
            whats_this=format_whats_this(
                "Selects the visual weight or variant supported by the active Icon Provider.",
                title="Icon Weight",
                doc_path="usage/appearance/#icons",
            ),
        ),
    ] = "regular"

    editor_theme: Annotated[
        str,
        Dropdown(
            label="Editor Theme",
            items=[
                (style_name.replace("-", " ").replace("_", " ").title(), style_name)
                for style_name in sorted(get_pygments_styles())
            ],
            tooltip="Syntax highlighting theme for the Quick Script editor",
            whats_this=format_whats_this(
                "Selects the Pygments syntax highlighting color scheme used "
                "inside the Quick Script workspace code editor.",
                title="Editor Theme",
                doc_path="usage/workspaces/quick-script/",
            ),
        ),
    ] = "gruvbox-dark"

    tab_bar: Annotated[
        Qt.CheckState,
        PlainValidator(lambda v: v if isinstance(v, Qt.CheckState) else Qt.CheckState(v)),
        PlainSerializer(lambda v: v.value, return_type=int),
        Checkbox(
            label="Tab Bar",
            text="Control the visibility of the tab bar",
            tooltip="Output tab bar visibility (checked: always, unchecked: hidden, partial: multiple tabs)",
            whats_this=format_whats_this(
                "Controls when the output tab bar is shown:"
                "<ul>"
                "<li><b>Checked</b>: Always visible</li>"
                "<li><b>Unchecked</b>: Always hidden</li>"
                "<li><b>Partially checked</b>: Visible only when multiple outputs are open</li>"
                "</ul>",
                title="Tab Bar Visibility",
                doc_path="usage/workspaces/workspace/#1-workspace-tabs",
            ),
            tristate=True,
        ),
    ] = Qt.CheckState.Checked

    sidebar_visible: bool = True


# Settings Models with Annotated Widget Metadata and Defaults
class TimelineSettings(BaseModel):
    """Settings for the timeline component."""

    __section__ = "Timeline"
    __section_whats_this__ = format_whats_this(
        "Configure how the scrub timeline displays ticks, hover magnification, and fine frame-by-frame seeking.",
        title="Timeline Settings",
        doc_path="usage/workspaces/workspace/#4-timeline",
    )

    mode: Annotated[
        Literal["frame", "time"],
        Dropdown(
            label="Display Mode",
            items=[("Frame", "frame"), ("Time", "time")],
            tooltip="Default timeline tick unit (frame numbers or timestamps)",
            whats_this=format_whats_this(
                "Sets the default unit shown along the timeline ruler: 0-based <b>Frame</b> numbers or <b>Time</b> "
                "(HH:MM:SS.mmm). "
                "Can also be toggled per script from the timeline context menu.",
                title="Display Mode",
                doc_path="usage/workspaces/workspace/#mode",
            ),
        ),
    ] = "frame"

    display_scale: Annotated[
        float,
        DoubleSpin(
            label="Display Scale",
            min=1.0,
            max=2.5,
            suffix="x",
            decimals=2,
            tooltip="Height and font scaling factor for the timeline bar",
            whats_this=format_whats_this(
                "Scales the vertical size, notches, and labels of the timeline bar "
                "for readability on high-DPI or wide displays.",
                title="Display Scale",
                doc_path="usage/workspaces/workspace/#4-timeline",
            ),
        ),
    ] = 1.25

    notches_margin: Annotated[
        int,
        Spin(
            label="Label Notches Margin",
            min=1,
            max=100,
            suffix=" %",
            tooltip="Minimum spacing margin between timeline ruler labels",
            whats_this=format_whats_this(
                "Controls the extra horizontal spacing required between neighboring tick labels "
                "on the timeline ruler to prevent overlap.",
                title="Label Notches Margin",
                doc_path="usage/workspaces/workspace/#4-timeline",
            ),
        ),
    ] = 10

    seek_step: Annotated[
        int,
        Spin(
            label="Default Seek Step",
            min=1,
            max=1_000_000,
            suffix=" frames",
            tooltip="Default frame jump size for step-forward / step-backward actions",
            whats_this=format_whats_this(
                "Default number of frames jumped when clicking the multi-frame seek buttons "
                "or pressing the step shortcuts. "
                "Can be overridden per script in the playback context menu.",
                title="Default Seek Step",
                doc_path="usage/workspaces/workspace/#3-playback-controls",
            ),
        ),
    ] = 24

    view_hover_zoom: Annotated[
        bool,
        Checkbox(
            label="Hover Preview",
            text="Show zoomed preview on hover",
            tooltip="Magnify the timeline area under the cursor on hover",
            whats_this=format_whats_this(
                "Displays a magnified floating preview of the timeline notches and markers around the cursor "
                "when hovering over the scrub bar.",
                title="Hover Preview",
                doc_path="usage/workspaces/workspace/#4-timeline",
            ),
        ),
    ] = True

    hover_zoom_factor: Annotated[
        float,
        DoubleSpin(
            label="Hover Zoom Factor",
            min=1.0,
            max=20.0,
            suffix="x",
            decimals=1,
            tooltip="Magnification factor for the timeline hover preview",
            whats_this=format_whats_this(
                "Controls how strongly the timeline hover popup zooms in around the cursor position.",
                title="Hover Zoom Factor",
                doc_path="usage/workspaces/workspace/#4-timeline",
            ),
        ),
    ] = 8.0

    hover_zoom_radius: Annotated[
        int,
        Spin(
            label="Hover Zoom Radius",
            min=10,
            max=500,
            suffix=" px",
            tooltip="Width/radius of the timeline hover preview in pixels",
            whats_this=format_whats_this(
                "Sets the horizontal radius (in pixels) of the magnified region shown by the timeline hover preview.",
                title="Hover Zoom Radius",
                doc_path="usage/workspaces/workspace/#4-timeline",
            ),
        ),
    ] = 100

    fine_seek_distance: Annotated[
        int,
        Spin(
            label="Fine Seek Distance",
            min=1,
            max=50,
            suffix=" px per frame",
            tooltip="Pixels per frame when holding Shift to fine-seek on the timeline",
            whats_this=format_whats_this(
                "Hold <b>Shift</b> while dragging on the timeline to scrub frame by frame with high precision. "
                "This value sets how many horizontal pixels the cursor must travel to advance by one frame.",
                title="Fine Seek Distance",
                doc_path="usage/workspaces/workspace/#4-timeline",
            ),
        ),
    ] = 2


class PlaybackSettings(BaseModel):
    """Settings for the video playback stuff"""

    __section__ = "Playback"
    __section_whats_this__ = format_whats_this(
        "Configure video and audio buffering, in-memory frame cache, surround downmixing, "
        "audio sync delay, and FPS measurement.",
        title="Playback Settings",
        doc_path="usage/workspaces/workspace/#3-playback-controls",
    )

    buffer_size: Annotated[
        int,
        Spin(
            label="Buffer Size",
            min=1,
            max=120,
            suffix=" frames",
            tooltip="Number of upcoming video frames buffered during playback",
            whats_this=format_whats_this(
                "Number of decoded video frames requested ahead of the playhead during playback. "
                "Higher values smooth out heavy filter chains at the cost of extra RAM and startup latency.",
                title="Video Buffer Size",
                doc_path="usage/workspaces/workspace/#3-playback-controls",
            ),
        ),
    ] = 15

    audio_buffer_size: Annotated[
        int,
        Spin(
            label="Audio Buffer Size",
            min=1,
            max=10,
            suffix=" frames",
            tooltip="Audio frames buffered in memory and on the output device",
            whats_this=format_whats_this(
                "Number of VapourSynth audio frames buffered both in memory and queued on the audio output device.\n\n"
                "<b>3</b> is a good default. Increase this value if you experience audio stuttering or dropouts.",
                title="Audio Buffer Size",
                doc_path="usage/workspaces/workspace/#3-playback-controls",
            ),
        ),
    ] = 3

    cache_size: Annotated[
        int,
        Spin(
            label="Cache size",
            min=0,
            max=1_000_000,
            suffix=" frames",
            tooltip="In-memory cache size for recently viewed packed frames",
            whats_this=format_whats_this(
                "Maximum number of recently displayed packed RGB frames kept in memory per output "
                "for instant back-and-forth stepping. "
                "Set to <code>0</code> to disable in-memory frame caching.",
                title="Frame Cache Size",
                doc_path="usage/workspaces/workspace/#3-playback-controls",
            ),
        ),
    ] = 10

    fps_history_size: Annotated[
        int,
        Spin(
            label="FPS History Size (0 = auto)",
            min=0,
            max=10_000,
            suffix=" frames",
            min_text="Automatic",
            max_text="WAY TOO MUCH",
            tooltip="Rolling sample window for playback FPS calculation (0 = automatic)",
            whats_this=format_whats_this(
                "Number of recent frame intervals averaged to compute the displayed playback FPS. "
                "Leave at <code>0</code> to size the rolling window automatically from the clip's nominal framerate.",
                title="FPS History Size",
                doc_path="usage/workspaces/workspace/#3-playback-controls",
            ),
        ),
    ] = 0

    default_volume: Annotated[
        float,
        Spin(
            label="Default Volume",
            suffix=" %",
            tooltip="Initial audio playback volume for newly opened scripts",
            whats_this=format_whats_this(
                "Default audio output volume (0-100%) applied when opening a script "
                "that does not have a saved local volume.",
                title="Default Volume",
                doc_path="usage/workspaces/workspace/#3-playback-controls",
            ),
            from_ui=lambda v: v / 100,
            to_ui=lambda v: round(v * 100),
        ),
    ] = 0.5

    downmix: Annotated[
        bool,
        Checkbox(
            label="Downmix",
            text="Always downmix surround to stereo",
            tooltip="Downmix multi-channel audio to stereo by default",
            whats_this=format_whats_this(
                "Automatically downmixes multi-channel surround <code>AudioNode</code> outputs to stereo when "
                "<code>set_output(..., downmix=None)</code> (the default) is used.",
                title="Surround Downmix",
                doc_path="usage/workspaces/workspace/#3-playback-controls",
            ),
        ),
    ] = True

    audio_delay: Annotated[
        float,
        DoubleSpin(
            label="Audio Delay",
            min=-10000,
            max=10000,
            suffix=" ms",
            decimals=3,
            tooltip="Default audio sync offset in milliseconds (+ delays, - advances)",
            whats_this=format_whats_this(
                "Shifts audio playback relative to video in milliseconds. "
                "Positive values delay audio (plays later); negative values advance audio (plays earlier). "
                "Can also be adjusted per script from the playback context menu.",
                title="Audio Delay",
                doc_path="usage/workspaces/workspace/#3-playback-controls",
            ),
            to_ui=lambda v: v * 1000,
            from_ui=lambda v: v / 1000,
        ),
    ] = 0.0

    fps_update_interval: Annotated[
        float,
        DoubleSpin(
            label="FPS Update Interval",
            min=0.1,
            max=60.0,
            suffix=" s",
            decimals=1,
            tooltip="How often the live playback FPS readout refreshes",
            whats_this=format_whats_this(
                "Time interval (in seconds) between updates to the live playback FPS readout in the status bar.",
                title="FPS Update Interval",
                doc_path="usage/workspaces/workspace/#3-playback-controls",
            ),
        ),
    ] = 1.0


class RenderCacheSettings(BaseModel):
    """Settings for the background render cache"""

    __section__ = "Render Cache"
    __section_whats_this__ = format_whats_this(
        "Configure the disk-backed background render cache for smooth playback of heavy VapourSynth filter chains.",
        title="Render Cache Settings",
        doc_path="usage/workspaces/workspace/#render-cache",
    )

    enabled: Annotated[
        bool,
        Checkbox(
            label="Render Cache",
            text="Enable the render cache",
            tooltip="Enable background rendering of frame ranges to disk (applies on next script load)",
            whats_this=format_whats_this(
                "Allows pre-rendering marked frame ranges in the background to disk "
                "so heavy scripts play back smoothly at full speed.\n\n"
                "Changes apply on the next script load.",
                title="Enable Render Cache",
                doc_path="usage/workspaces/workspace/#render-cache",
            ),
        ),
    ] = True

    scratch_directory: Annotated[
        str,
        LineEdit(
            label="Cache Directory",
            tooltip="Custom directory for cached frames (empty uses default; requires restart)",
            whats_this=format_whats_this(
                f"Directory where VSView stores background-rendered frames. VSView creates a "
                f"<code>{CUSTOM_ROOT_NAME}</code> subfolder "
                f"inside it and only writes there.\n\n"
                f"Leave empty to use the default location: <code>{default_root()}</code>. Applies after a restart.",
                title="Cache Directory",
                doc_path="usage/workspaces/workspace/#render-cache",
            ),
        ),
    ] = ""

    max_disk_gb: Annotated[
        int,
        Spin(
            label="Disk Quota",
            min=5,
            max=2000,
            suffix=" GB",
            tooltip="Maximum total disk space used across all cached scripts",
            whats_this=format_whats_this(
                "Upper disk-space limit shared across cached frames from all open scripts. "
                "Oldest entries are evicted automatically when the quota is reached.",
                title="Disk Quota",
                doc_path="usage/workspaces/workspace/#render-cache",
            ),
        ),
    ] = 50

    concurrency: Annotated[
        int,
        Spin(
            label="Frames in Flight",
            min=RenderJob.MIN_CONCURRENCY,
            max=RenderJob.MAX_CONCURRENCY,
            suffix=" frames",
            tooltip="Concurrent frame requests issued during background rendering",
            whats_this=format_whats_this(
                "Number of frames requested concurrently from VapourSynth by a background render job. "
                "Higher values improve throughput on multi-core CPUs at the expense of RAM. Read when a render starts.",
                title="Frames in Flight",
                doc_path="usage/workspaces/workspace/#render-cache",
            ),
        ),
    ] = max(2, (os.cpu_count() or 16) // 4)

    render_after_reload: Annotated[
        bool,
        Checkbox(
            label="After Reload",
            text="Render again after reload",
            tooltip="Automatically restart active render-cache ranges after script reload",
            whats_this=format_whats_this(
                "When enabled, any render-cache range started in the current session automatically restarts rendering "
                "after you reload the script.",
                title="Render Again After Reload",
                doc_path="usage/workspaces/workspace/#render-cache",
            ),
        ),
    ] = False


class ViewSettings(BaseModel):
    """Settings for the GraphicsView components"""

    __section__ = "View"
    __section_whats_this__ = format_whats_this(
        "Configure RGB conversion, bit depth, dithering, chroma upsampling, color management policy, "
        "zoom presets, and PNG export.",
        title="View & Color Management Settings",
        doc_path="usage/color-management/",
    )

    png_compression_level: Annotated[
        int,
        Spin(
            label="PNG Compression Level",
            min=-1,
            max=100,
            suffix="",
            tooltip="Qt PNG quality/compression level (-1: default, 0: smallest, 100: fastest)",
            whats_this=format_whats_this(
                "Controls compression when saving frame screenshots as PNG via Qt:"
                "<ul>"
                "<li><b>-1</b>: Default (approx. zlib level 4)</li>"
                "<li><b>0</b>: Maximum compression / smallest file (zlib level 9)</li>"
                "<li><b>100</b>: Fastest save / largest file (zlib level 0)</li>"
                "</ul>",
                title="PNG Compression Level",
                doc_path="usage/configuration/",
            ),
        ),
    ] = -1

    bit_depth: Annotated[
        int,
        Dropdown(
            label="Bit Depth",
            items=[("8-bit", 8), ("10-bit", 10)],
            tooltip="Output RGB display bit depth (8-bit or 10-bit)",
            whats_this=format_whats_this(
                "Selects the packed RGB bit depth used when displaying frames in the viewer.",
                title="Display Bit Depth",
                doc_path="usage/color-management/",
            ),
        ),
    ] = 8

    dither_type: Annotated[
        str,
        Dropdown(
            label="Dithering Method",
            items=[
                ("None (Round to nearest)", "none"),
                ("Ordered (Bayer patterned dither)", "ordered"),
                ("Random (Pseudo-random noise of magnitude 0.5)", "random"),
                ("Error Diffusion (Floyd-Steinberg)", "error_diffusion"),
            ],
            tooltip="Dithering algorithm used when converting clips to display RGB",
            whats_this=format_whats_this(
                "Selects the <code>zimg</code> dithering algorithm applied when reducing bit depth to the display RGB "
                "target:"
                "<ul>"
                "<li><b>None</b>: Round to nearest value (fastest, may show banding)</li>"
                "<li><b>Ordered</b>: Deterministic Bayer matrix pattern</li>"
                "<li><b>Random</b>: Pseudo-random noise (good balance of speed and quality)</li>"
                "<li><b>Error Diffusion</b>: Classic Floyd-Steinberg</li>"
                "</ul>",
                title="Dithering Method",
                doc_path="usage/color-management/",
            ),
        ),
    ] = "random"

    chroma_resizer: Annotated[
        Resizer,
        Dropdown(
            label="Chroma Resizer",
            items=[(v.label, v) for v in Resizer],
            tooltip="Kernel used to upsample subsampled chroma planes to RGB",
            whats_this=format_whats_this(
                "Scaling kernel used by <code>zimg</code> when upsampling subsampled chroma "
                "(such as YUV420 or YUV422) to full-resolution RGB for preview.",
                title="Chroma Resizer",
                doc_path="usage/color-management/",
            ),
        ),
    ] = Resizer.LANCZOS3

    props_policy: Annotated[
        Literal["error", "warn", "ignore"],
        Dropdown(
            label="Frame property policy",
            items=[(policy.title(), policy) for policy in ("error", "warn", "ignore")],
            tooltip="How missing _Matrix, _Transfer, or _Primaries frame properties are handled",
            whats_this=format_whats_this(
                "Determines how VSView handles clips with missing or unspecified color properties "
                "(<code>_Matrix</code>, <code>_Transfer</code>, and <code>_Primaries</code>) during RGB conversion:"
                "<ul>"
                "<li><b>Error</b>: Fail conversion when required properties are missing.</li>"
                "<li><b>Warn</b>: Skip color-space conversion for missing properties and log a warning.</li>"
                "<li><b>Ignore</b>: Same as Warn without emitting log warnings.</li>"
                "</ul>",
                title="Frame Property Policy",
                doc_path="usage/color-management/#frame-property-policy",
            ),
        ),
    ] = "error"

    output_transfer: Annotated[
        vs.TransferCharacteristics,
        Dropdown(
            label="Output Transfer",
            items=[
                ("BT709", vs.TransferCharacteristics.TRANSFER_BT709),
                ("Linear", vs.TransferCharacteristics.TRANSFER_LINEAR),
                ("BT2020_10", vs.TransferCharacteristics.TRANSFER_BT2020_10),
                ("ST2084 (PQ)", vs.TransferCharacteristics.TRANSFER_ST2084),
                ("ARIB_B67 (HLG)", vs.TransferCharacteristics.TRANSFER_ARIB_B67),
            ],
            tooltip="Target transfer curve for SDR-to-RGB display conversion",
            whats_this=format_whats_this(
                "Target transfer characteristics used when converting SDR clips to RGB for display. "
                "Can be overridden per clip via keyword arguments to <code>set_output()</code>.",
                title="Output Transfer",
                doc_path="usage/color-management/#sdr-output-target",
            ),
        ),
    ] = vs.TransferCharacteristics.TRANSFER_BT709

    output_primaries: Annotated[
        vs.ColorPrimaries,
        Dropdown(
            label="Output Primaries",
            items=[
                ("BT709", vs.ColorPrimaries.PRIMARIES_BT709),
                ("BT2020", vs.ColorPrimaries.PRIMARIES_BT2020),
                ("DCI-P3 (ST432_1)", vs.ColorPrimaries.PRIMARIES_ST432_1),
                ("DCI-P3 (ST431_2)", vs.ColorPrimaries.PRIMARIES_ST431_2),
            ],
            tooltip="Target color primaries for SDR-to-RGB display conversion",
            whats_this=format_whats_this(
                "Target color primaries gamut used when converting SDR clips to RGB for display. "
                "Can be overridden per clip via keyword arguments to <code>set_output()</code>.",
                title="Output Primaries",
                doc_path="usage/color-management/#sdr-output-target",
            ),
        ),
    ] = vs.ColorPrimaries.PRIMARIES_BT709

    zoom_factors: Annotated[
        list[float],
        AfterValidator(lambda v: sorted(x for x in v if _is_valid_zoom_factor(x)) or [1.0]),
        LineEdit(
            label="Zoom Factors",
            tooltip="Comma-separated zoom presets for the video viewer",
            whats_this=format_whats_this(
                "Comma-separated list of zoom levels (for example <code>0.5, 1.0, 2.0, 4.0</code>) stepped through by "
                "wheel zoom, "
                "zoom shortcuts, and the viewer context-menu slider.",
                title="Zoom Factors",
                doc_path="usage/workspaces/workspace/#2-frame-viewer",
            ),
            default_value=[1.0],
            to_ui=lambda v: ", ".join(map(str, v)),
            from_ui=lambda v: [f for x in v.split(",") if x.strip() and _is_valid_zoom_factor(f := float(x))] or [1.0],
        ),
    ] = [0.25, 0.5, 0.75, 1.0, 2.0, 4.0, 8.0, 16.0, 32.0]

    checkerboard_size: Annotated[
        int,
        Spin(
            label="Checkerboard Size",
            min=2,
            max=256,
            suffix=" px",
            tooltip="Tile size for the transparency checkerboard behind alpha clips",
            whats_this=format_whats_this(
                "Size (in pixels) of each square in the transparency checkerboard rendered behind clips that carry an "
                "<code>_Alpha</code> plane.",
                title="Checkerboard Size",
                doc_path="usage/configuration/",
            ),
        ),
    ] = 16


class WindowGeometry(BaseModel):
    """Window position and size."""

    x: int | None = None
    y: int | None = None
    width: int | None = None
    height: int | None = None
    is_maximized: bool = False


class ViewTools(BaseModel):
    docks: dict[str, bool] = Field(default_factory=dict)
    panels: dict[str, bool] = Field(default_factory=dict)


class QtSettings(BaseModel):
    model_config = ConfigDict(validate_assignment=True)

    custom_colors: list[
        Annotated[
            QColor,
            PlainValidator(lambda v: v if isinstance(v, QColor) else QColor(v)),
            PlainSerializer(lambda color: color.name(), return_type=str),
        ]
    ] = Field(default_factory=list)

    custom_plugin_paths: Annotated[
        list[str],
        PathListEdit(
            label="Custom plugins paths",
            default_value=[],
            tooltip="Extra directories searched for Qt platform/image plugins",
            whats_this=format_whats_this(
                "Additional directories passed to <code>QApplication.addLibraryPath()</code> on startup "
                "for loading custom Qt plugins (such as platform styles or image-format plugins). "
                "Applies after a restart.",
                title="Custom Qt Plugin Paths",
                doc_path="usage/configuration/",
            ),
        ),
    ] = Field(default_factory=list)

    @override
    def model_post_init(self, context: Any) -> None:
        if self.custom_colors:
            self.sync_to_dialog()
        else:
            self.sync_from_dialog()

    def sync_to_dialog(self) -> None:
        max_colors = QColorDialog.customCount()

        for i, color in enumerate(self.custom_colors):
            if i >= max_colors:
                break

            QColorDialog.setCustomColor(i, color)

    def sync_from_dialog(self) -> None:
        new_colors = list[QColor]()

        for i in range(QColorDialog.customCount()):
            if (color := QColorDialog.customColor(i)).isValid():
                new_colors.append(color)

        self.custom_colors.clear()
        self.custom_colors.extend(new_colors)

    @model_serializer(mode="wrap")
    def sync_before_serialize(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        self.sync_from_dialog()
        return handler(self)


PluginsType = Annotated[
    dict[str, dict[str, Any] | BaseModel],
    PlainSerializer(
        lambda d: {k: v.model_dump() if isinstance(v, BaseModel) else v for k, v in d.items()},
        return_type=dict[str, dict[str, Any]],
    ),
]


class BaseSettings(BaseModel):
    plugins: PluginsType = Field(default_factory=dict)

    _materialize_lock: Lock = PrivateAttr(default_factory=Lock)

    @property
    def materialize_lock(self) -> Lock:
        return self._materialize_lock

    def get_plugin_model(self, identifier: str, model_cls: type[BaseModel]) -> BaseModel:
        if isinstance(entry := self.plugins.get(identifier), model_cls):
            return entry

        with self._materialize_lock:
            # Another thread may have converted the entry while this one waited
            if isinstance(entry := self.plugins.get(identifier), model_cls):
                return entry

            raw = entry.model_dump() if isinstance(entry, BaseModel) else entry or {}

            try:
                model, dropped = validate_lenient(model_cls, raw)
            except ValidationError as e:
                logger.warning("The plugin %r has invalid settings, using the defaults:\n%s", identifier, e)
                model = model_cls()
            else:
                if dropped:
                    logger.warning(
                        "Invalid settings of plugin %r were reset to their defaults: %s",
                        identifier,
                        ", ".join(dropped),
                    )

            self.plugins[identifier] = model
            return model

    def get_nested_value(self, key: str) -> Any:
        obj: Any = self

        for part in key.split("."):
            obj = obj[part] if isinstance(obj, dict) else getattr(obj, part)

        return obj

    @staticmethod
    def set_nested_value(data: dict[str, Any], key: str, value: Any) -> None:
        parts = key.split(".")
        for part in parts[:-1]:
            data = data.setdefault(part, {})
        data[parts[-1]] = value


def validate_lenient[M: BaseModel](model_cls: type[M], data: Any) -> tuple[M, list[str]]:
    """
    Validate `data`, resetting each invalid field to its default instead of failing.

    Returns:
        The model and the dotted paths of the fields that were reset.

    Raises:
        ValidationError: An error cannot be fixed by resetting a field, for example a missing required field.
    """
    dropped = list[str]()

    while True:
        try:
            return model_cls.model_validate(data), dropped
        except ValidationError as e:
            paths = set[tuple[int | str, ...]]()

            for error in e.errors():
                if (path := _invalid_key_path(data, error["loc"])) is None:
                    raise
                paths.add(path)

            if not dropped:
                data = deepcopy(data)

            # Longest first, so dropping a parent key never comes before dropping one of its children
            for path in sorted(paths, key=len, reverse=True):
                _drop_key(data, path)
                dropped.append(".".join(map(str, path)))


def _invalid_key_path(data: Any, loc: tuple[int | str, ...]) -> tuple[int | str, ...] | None:
    # The deepest dict key on the error path. Dropping it makes the field use its default.
    # Parts that are not in the data (union members, validator names, missing fields) end the walk.
    node, path = data, None

    for i, part in enumerate(loc):
        if isinstance(node, dict) and part in node:
            path = loc[: i + 1]
        elif not (isinstance(node, list) and isinstance(part, int) and 0 <= part < len(node)):
            break
        if isinstance(node, list) and isinstance(part, int):  # ruff: ignore[if-with-identical-branches]
            node = node[part]
        elif isinstance(node, dict) and isinstance(part, str):
            node = node[part]
        else:
            raise NotImplementedError

    return path


def _drop_key(data: Any, path: tuple[int | str, ...]) -> None:
    *parents, key = path

    for part in parents:
        data = data[part]

    data.pop(key, None)


Base64Bytes = Annotated[
    bytes | None,
    BeforeValidator(lambda v: b64decode(v) if isinstance(v, str) else v),
    PlainSerializer(lambda v: b64encode(v).decode("ascii") if isinstance(v, bytes) else None, return_type=str | None),
]


def _get_default_workspaces() -> list[str]:
    from ...logging import is_gui_mode

    # Run VSView Editor as default workspace when launched from pythonw and PYAPP environment variable
    return ["editor"] if is_gui_mode() and getenv_bool("PYAPP") else ["script", "file", "quick-script"]


def _get_workspace_items() -> list[tuple[str, str]]:
    from ..plugins.manager import PluginManager
    from ..workspace import BaseWorkspace, PythonScriptWorkspace, QuickScriptWorkspace, VideoFileWorkspace

    workspaces: list[type[BaseWorkspace]] = [
        PythonScriptWorkspace,
        VideoFileWorkspace,
        QuickScriptWorkspace,
        *PluginManager.workspaces,
    ]
    return [(w.title, w.title.lower().replace(" ", "-")) for w in workspaces]


class GlobalSettings(BaseSettings):
    """
    Application-wide settings stored in the package directory.

    These settings apply to all scripts and workspaces.
    """

    __section__ = "General"
    __section_whats_this__ = format_whats_this(
        "Application-wide startup, autosave, notification, and script-loading behavior.",
        title="General Settings",
        doc_path="usage/configuration/",
    )
    model_config = ConfigDict(ignored_types=(classproperty, classproperty.cached))

    shortcuts: list[ShortcutConfig] = Field(
        default_factory=lambda: [
            ShortcutConfig(action_id=action, key_sequence=action.definition.default_key) for action in ActionID
        ]
    )

    default_workspaces: Annotated[
        list[str],
        ListEdit(
            label="Default workspaces",
            value_type=str,
            default_value=_get_default_workspaces,
            dialog_label_text="Select workspace:",
            items=_get_workspace_items,
            unique=False,
            sort=False,
            allow_empty=True,
            tooltip="Workspaces opened automatically on startup",
            whats_this=format_whats_this(
                "Ordered list of workspaces opened automatically when VSView launches without file arguments or "
                "<code>--workspace</code> CLI flags.",
                title="Default Workspaces",
                doc_path="usage/configuration/",
            ),
        ),
    ] = Field(default_factory=_get_default_workspaces)

    autosave: Annotated[
        time,
        WidgetTimeEdit(
            label="Settings auto save interval",
            min=QTime(),
            max=QTime(0, 30, 0, 0),
            display_format="mm:ss",
            tooltip="Auto-save interval (mm:ss) for per-script local settings",
            whats_this=format_whats_this(
                "How frequently per-script local settings (last frame, layout, synchronization, tool state) are "
                "automatically saved to disk.\n\n"
                "Global settings are saved when applying the Settings dialog and when VSView closes.",
                title="Settings Auto-Save Interval",
                doc_path="usage/configuration/",
            ),
            to_ui=lambda tm, _qtime_cls=QTime: _qtime_cls(0, tm.minute, tm.second, 0),
            from_ui=lambda qtime: qtime.toPython(),
        ),
    ] = time(0, 2, 0, 0)

    status_message_timeout: Annotated[
        int,
        DoubleSpin(
            label="Message timeout",
            min=0,
            max=1_000_000,
            suffix=" s",
            decimals=3,
            to_ui=lambda v: v / 1000.0,
            from_ui=lambda v: round(v * 1000.0),
            tooltip="Duration before transient status-bar messages clear",
            whats_this=format_whats_this(
                "How long transient status messages remain visible in the status bar "
                "before reverting to the default state.",
                title="Status Message Timeout",
                doc_path="usage/workspaces/workspace/#7-status-bar",
            ),
        ),
    ] = 5000

    notification_timeout: Annotated[
        int,
        DoubleSpin(
            label="Notification timeout",
            min=0,
            max=1_000_000,
            suffix=" s",
            decimals=3,
            to_ui=lambda v: v / 1000.0,
            from_ui=lambda v: round(v * 1000.0),
            tooltip="Auto-dismiss duration for toast notifications (0 = stay open)",
            whats_this=format_whats_this(
                "How long toast notifications stay visible before auto-dismissing. "
                "Set to <code>0</code> to keep notifications open until manually closed. "
                "Error notifications always remain visible until dismissed.",
                title="Notification Timeout",
                doc_path="usage/configuration/",
            ),
        ),
    ] = 5000

    notification_max_visible: Annotated[
        int,
        Spin(
            label="Visible notifications",
            min=1,
            max=10,
            tooltip="Maximum toast notifications displayed at once",
            whats_this=format_whats_this(
                "Maximum number of toast notifications stacked on screen simultaneously. "
                "Additional notifications queue until an active one is dismissed.",
                title="Visible Notifications",
                doc_path="usage/configuration/",
            ),
        ),
    ] = 3

    chdir: Annotated[
        bool,
        Checkbox(
            label="Change directory",
            text="Change working directory on script load",
            tooltip="Change process working directory to the script folder (not thread-safe)",
            whats_this=format_whats_this(
                "Changes the process working directory to the loaded script's folder when opening a script.\n\n"
                "<b>Warning:</b> The working directory is process-wide and not thread-safe. "
                "Background tasks or other open workspaces using relative paths may behave unexpectedly. "
                "Leave disabled unless a script strictly requires it.",
                title="Change Working Directory",
                doc_path="usage/configuration/",
            ),
        ),
    ] = False

    loaded_page_disable_duration: Annotated[
        int,
        Spin(
            label="Loaded page disable duration",
            min=0,
            max=500,
            suffix=" ms",
            min_text="Immediately",
            max_text="∞",
            tooltip="Delay before blocking UI input during slow frame renders (500 ms = never)",
            whats_this=format_whats_this(
                "How long to wait while a frame is rendering before temporarily disabling workspace interactions "
                "with a busy overlay.\n\n"
                "Set to <code>0 ms</code> to block immediately, or <code>500 ms</code> (∞) to never disable the page "
                "during slow renders.",
                title="Loaded Page Disable Duration",
                doc_path="usage/configuration/",
            ),
        ),
    ] = 50

    appearance: AppearanceSettings = AppearanceSettings()
    timeline: TimelineSettings = TimelineSettings()
    playback: PlaybackSettings = PlaybackSettings()
    render_cache: RenderCacheSettings = RenderCacheSettings()
    view: ViewSettings = ViewSettings()

    # Hidden
    window_geometry: WindowGeometry = WindowGeometry()
    view_tools: ViewTools = ViewTools()
    qt_settings: QtSettings = QtSettings()

    def get_shortcut_config(self, action_id: str) -> ShortcutConfig | None:
        """Get the ShortcutConfig for a specific action."""
        return next((s for s in self.shortcuts if s.action_id == action_id), None)

    def get_key(self, action_id: str) -> QKeySequence:
        """Get the key sequence for a specific action."""
        from .shortcuts import ShortcutManager

        return ShortcutManager.get_key(action_id)

    @classproperty.cached
    @classmethod
    def config_path(cls) -> VPath:
        return VPath(
            user_config_path(
                "vsview",
                appauthor=False,
                roaming=getenv_bool("VSVIEW_GLOBAL_SETTINGS_ROAMING"),
                ensure_exists=True,
            )
        )

    @classproperty.cached
    @classmethod
    def path(cls) -> VPath:
        r"""
        Get the global settings path.

        Default locations:
        - Windows: `%LOCALAPPDATA%\vsview\global_settings.json`
        - Linux:   `~/.config/vsview/global_settings.json`
        - macOS:   `~/Library/Application Support/vsview/global_settings.json`

        If the `VSVIEW_GLOBAL_SETTINGS_ROAMING` environment variable is set (Windows only),
        it uses: `%APPDATA%\vsview\global_settings.json`
        """
        return cls.config_path / "global_settings.json"

    @classproperty.cached
    @classmethod
    def path_env(cls) -> VPath:
        r"""
        Get the scoped global settings path.

        If the `VSVIEW_GLOBAL_SETTINGS_ENVIRONMENT` environment variable is set,
        the path is scoped to the current Python environment using the environment's
        parent directory name and the executable's modification timestamp:
        `{base_config_path}\{env_parent_name}\{executable_mtime_ns}\global_settings.json`
        """
        if getenv_bool("VSVIEW_GLOBAL_SETTINGS_ENVIRONMENT") and sys.executable:
            env_dir = VPath(sys.prefix)

            # We are inside a virtual environment
            if sys.prefix != sys.base_prefix:
                env_dir = env_dir.parent

            return cls.config_path / env_dir.name / str(os.stat(sys.executable).st_mtime_ns) / "global_settings.json"

        return cls.path


def fallback_global(attr: str) -> Callable[[Any | None], Any]:
    """Fallback to global settings if the value is None."""

    getter = attrgetter(attr)

    def validator(v: Any | None) -> Any:
        if v is not None:
            return v
        from .manager import SettingsManager

        return getter(SettingsManager.global_settings)

    return validator


class ZoneSettings(BaseModel):
    start: int = 0
    end: int = 99
    length: int = 100
    follow: bool = True
    """Play `length` frames from the current frame instead of the fixed `start`-`end` range."""
    loop: bool = False
    step: int = 1

    def bounds(self, current: int, total: int) -> tuple[int, int]:
        """Inclusive frame bounds of the zone in a clip of `total` frames."""
        last = max(0, total - 1)

        # The zone is shared by all the outputs, so it is clamped to each clip instead of being stored clamped.
        if not self.follow:
            start = clamp(self.start, 0, last)
            return start, clamp(self.end, start, last)

        current = clamp(current, 0, last)

        return (
            (current, min(last, current + self.length - 1))
            if self.step > 0
            else (max(0, current - self.length + 1), current)
        )

    def frames(self, current: int, total: int) -> range:
        start, end = self.bounds(current, total)
        return range(start, end + 1)[:: self.step]

    def set_follow(self, follow: bool, current: int, total: int) -> None:
        if follow:
            self.follow = True
        elif self.follow:
            self._freeze(current, total)

    def set_start(self, frame: int, current: int, total: int) -> None:
        if self.follow:
            self._freeze(current, total)

        self.start = frame
        self.end = max(self.end, frame)
        self.length = self.end - self.start + 1

    def set_end(self, frame: int, current: int, total: int) -> None:
        if self.follow:
            self._freeze(current, total)

        self.end = frame
        self.start = min(self.start, frame)
        self.length = self.end - self.start + 1

    def set_length(self, length: int, total: int) -> None:
        if self.follow:
            self.length = length
            return

        self.end = min(max(0, total - 1), self.start + length - 1)
        self.length = self.end - self.start + 1

    def set_range(self, start: int, end: int) -> None:
        self.follow = False
        self.start = start
        self.end = end
        self.length = end - start + 1

    def _freeze(self, current: int, total: int) -> None:
        self.start, self.end = self.bounds(current, total)
        self.length = self.end - self.start + 1
        self.follow = False


class LocalPlaybackSettings(BaseModel):
    seek_step: Annotated[
        int,
        BeforeValidator(fallback_global("timeline.seek_step")),
    ] = Field(default=None, validate_default=True)
    speed: float = 1.0
    uncapped: bool = False
    zone: ZoneSettings = Field(default_factory=ZoneSettings)

    last_audio_index: Annotated[int, AfterValidator(lambda i: max(0, i))] = 0
    current_volume: float = 0.5
    muted: bool = False
    audio_delay: Annotated[
        float,
        BeforeValidator(fallback_global("playback.audio_delay")),
    ] = Field(default=None, validate_default=True)


class LocalTimelineSettings(BaseModel):
    mode: Annotated[
        Literal["frame", "time"],
        BeforeValidator(fallback_global("timeline.mode")),
    ] = Field(default=None, validate_default=True)


class CacheRange(BaseModel):
    """An inclusive frame range of the render cache."""

    start: int | None = None
    end: int | None = None
    started: bool = Field(default=False, exclude=True)
    """A render of this range was started in this session. Used by `render_after_reload`."""

    @property
    def frames(self) -> range | None:
        """The frames of the range, when both ends are set."""
        if self.start is None or self.end is None:
            return None
        return range(self.start, self.end + 1)


class LocalRenderCacheSettings(BaseModel):
    ranges: dict[int, CacheRange] = Field(default_factory=dict)
    """Cache ranges keyed by the VapourSynth output index."""
    concurrency: Annotated[
        int | None,
        AfterValidator(
            lambda v: clamp(v, RenderJob.MIN_CONCURRENCY, RenderJob.MAX_CONCURRENCY) if v is not None else None
        ),
    ] = None
    """Frames in flight of this script, or None to use the global setting."""


class SynchronizationSettings(BaseModel):
    __section__ = "Synchronization"
    __section_whats_this__ = format_whats_this(
        "Controls how playhead position, zoom level, scroll offset, and autofit stay synchronized when switching "
        "between output tabs.",
        title="Synchronization Settings",
        doc_path="usage/workspaces/workspace/#1-workspace-tabs",
    )

    sync_playhead: Annotated[
        int,
        Checkbox(
            label="Sync Playhead",
            text="Sync playhead across outputs",
            tooltip="Keep current frame or time synchronized across output tabs",
            whats_this=format_whats_this(
                "Synchronizes the timeline playhead when switching between output tabs in this script. "
                "You can also cycle between off, frame sync, and time sync from the toolbar button.",
                title="Sync Playhead",
                doc_path="usage/workspaces/workspace/#1-workspace-tabs",
            ),
        ),
    ] = 1
    sync_zoom: Annotated[
        bool,
        Checkbox(
            label="Sync Zoom",
            text="Sync zoom level across outputs",
            tooltip="Keep zoom level synchronized across output tabs",
            whats_this=format_whats_this(
                "Maintains the same zoom factor when switching between different output tabs in this script.",
                title="Sync Zoom",
                doc_path="usage/workspaces/workspace/#1-workspace-tabs",
            ),
        ),
    ] = True
    sync_scroll: Annotated[
        bool,
        Checkbox(
            label="Sync Scroll",
            text="Sync scroll position across outputs",
            tooltip="Keep viewport pan position synchronized across output tabs",
            whats_this=format_whats_this(
                "Preserves the pan/scroll viewport center when switching between output tabs "
                "so you can inspect the exact same image region.",
                title="Sync Scroll",
                doc_path="usage/workspaces/workspace/#1-workspace-tabs",
            ),
        ),
    ] = True
    autofit_all_views: Annotated[
        bool,
        Checkbox(
            label="Auto fit",
            text="Enable autofit on all views",
            tooltip="Automatically fit frames to the viewport on all outputs",
            whats_this=format_whats_this(
                "Automatically scales every output view so the entire video frame fits within the visible viewport.",
                title="Auto Fit All Views",
                doc_path="usage/workspaces/workspace/#2-frame-viewer",
            ),
        ),
    ] = False


class LayoutSettings(BaseModel):
    """Layout settings for plugin splitter and dock widgets."""

    plugin_splitter_sizes: list[int] | None = None
    """Splitter sizes from QSplitter.sizes()"""

    plugin_tab_index: int = 0
    """Currently selected plugin tab index"""

    dock_state: Base64Bytes = None
    """Base64-encoded QMainWindow.saveState() byte array for dock positions"""


def _to_qpointf(v: Any) -> Any:
    if not v or isinstance(v, QPointF):
        return v

    try:
        return QPointF(*v)
    except TypeError as e:
        raise ValueError(f"Expected two numbers, got {v!r}") from e


class LocalViewSettings(BaseModel):
    """View-specific settings, stored per script."""

    last_zoom: float | None = None
    """The last zoom factor applied to the view."""

    last_center: Annotated[
        QPointF | None,
        PlainValidator(_to_qpointf),
        PlainSerializer(lambda v: v.toTuple() if isinstance(v, QPointF) else None),
    ] = None
    """The last center position of the view."""


class LocalSettings(BaseSettings):
    """
    Per-script settings stored in the .vsjet directory.

    These settings are specific to a single script file.
    """

    __section__ = "General"

    source_path: str = ""
    last_frame: int = 0
    last_time: timedelta = timedelta()
    last_output_tab_index: Annotated[int, AfterValidator(lambda i: max(0, i))] = 0
    playback: LocalPlaybackSettings = Field(default_factory=LocalPlaybackSettings)
    timeline: LocalTimelineSettings = Field(default_factory=LocalTimelineSettings)
    synchronization: SynchronizationSettings = Field(default_factory=SynchronizationSettings)
    layout: LayoutSettings = Field(default_factory=LayoutSettings)
    view: LocalViewSettings = Field(default_factory=LocalViewSettings)
    render_cache: LocalRenderCacheSettings = Field(default_factory=LocalRenderCacheSettings)
