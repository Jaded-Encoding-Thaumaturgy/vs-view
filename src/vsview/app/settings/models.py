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
from .action import ActionID
from .enums import Resizer
from .metadata import (
    Checkbox,
    ColorPicker,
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

    @property
    def name(self) -> str:
        return f"{self.section} > {self.metadata.label}"


def extract_settings(
    model: type[BaseModel],
    prefix: str = "",
    section: str | None = None,
    section_prefix: str | None = None,
) -> list[SettingEntry]:
    result = list[SettingEntry]()

    if model_section_attr := getattr(model, "__section__", None):
        model_section = f"{section_prefix} - {model_section_attr}" if section_prefix else model_section_attr
    else:
        model_section = section or section_prefix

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
                result.extend(extract_settings(inner_type, f"{key}.", model_section, section_prefix))
            elif _has_nested_widget_metadata(inner_type):
                logger.warning(
                    "Ignoring the setting '%s': "  # no format
                    "its widget metadata must be on the outer Annotated of the field",
                    key,
                )
        else:
            if model_section is None:
                raise ValueError(f"No section defined for setting '{key}'. Add __section__ to the model class.")
            result.append(SettingEntry(key=key, section=model_section, metadata=metadata))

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

    theme: Annotated[
        Qt.ColorScheme | None,
        Dropdown(
            label="Color Scheme",
            items=[("System Default", None), ("Light", Qt.ColorScheme.Light), ("Dark", Qt.ColorScheme.Dark)],
            tooltip=(
                "Operating system color scheme preference.\n"
                "Controls window title bars, standard dialogs, and platform menus.\n"
                "You may have to restart the application for the changes to fully take effect."
            ),
        ),
    ] = Qt.ColorScheme.Dark

    style: Annotated[
        str | None,
        Dropdown(
            label="Widget Style",
            items=_get_style,
            tooltip=(
                "Qt widget rendering style.\n"
                "Controls primitive shapes, buttons, scrollbars. "
                'Select "Fusion" for full compatibility with Palette Themes\n'
                "You may have to restart the application for the changes to fully take effect."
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
            tooltip=(
                "Color palette theme. "
                "Sets all UI color roles (buttons, backgrounds, highlights, and text).\n"
                'It is also recommended to use the "Fusion" widget style,'
                "as it provides the most consistent appearance across all controls."
            ),
        ),
    ] = None

    custom_stylesheet: Annotated[
        str | None,
        FilePicker(
            label="Custom Stylesheet",
            file_filter="Stylesheets (*.qss)",
            dialog_title="Select QSS File",
            tooltip="Path to a custom .qss stylesheet file to apply on top of the active style.",
        ),
    ] = None

    icon_provider: Annotated[
        str,
        Dropdown(
            label="Icon Provider",
            items=[(provider.name, provider_id) for provider_id, provider in ICON_PROVIDERS.items()],
            tooltip="Provider for icon rendering",
        ),
    ] = "phosphor"

    icon_weight: Annotated[
        str,
        Dropdown(
            label="Icon Weight",
            depends_on="appearance.icon_provider",
            items=_get_icon_weights,
            default_value="regular",
            tooltip="Weight of icons",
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
            tooltip="Theme for the editor of the Quick Script workspace",
        ),
    ] = "gruvbox-dark"

    tab_bar: Annotated[
        Qt.CheckState,
        PlainValidator(lambda v: v if isinstance(v, Qt.CheckState) else Qt.CheckState(v)),
        PlainSerializer(lambda v: v.value, return_type=int),
        Checkbox(
            label="Tab Bar",
            text="Control the visibility of the tab bar",
            tooltip=(
                "Control the visibility of the tab bar.\n"
                "- Checked: Always visible\n"
                "- Unchecked: Always hidden\n"
                "- Partially Checked: Visible only when multiple tabs are open"
            ),
            tristate=True,
        ),
    ] = Qt.CheckState.Checked

    sidebar_visible: bool = True


# Settings Models with Annotated Widget Metadata and Defaults
class TimelineSettings(BaseModel):
    """Settings for the timeline component."""

    __section__ = "Timeline"

    mode: Annotated[
        Literal["frame", "time"],
        Dropdown(
            label="Display Mode",
            items=[("Frame", "frame"), ("Time", "time")],
            tooltip="Display mode for the timeline",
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
            tooltip="Display scale for the timeline",
        ),
    ] = 1.25

    notches_margin: Annotated[
        int,
        Spin(
            label="Label Notches Margin",
            min=1,
            max=100,
            suffix=" %",
            tooltip="Margin for notches in the timeline",
        ),
    ] = 10

    seek_step: Annotated[
        int,
        Spin(
            label="Default Seek Step",
            min=1,
            max=1_000_000,
            suffix=" frames",
            tooltip="Default seek step for the timeline",
        ),
    ] = 24

    view_hover_zoom: Annotated[
        bool,
        Checkbox(
            label="Hover Preview",
            text="Show zoomed preview on hover",
            tooltip="Show a zoomed preview of the timeline and notch labels when hovering.",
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
            tooltip="Magnification factor for the hover preview.",
        ),
    ] = 8.0

    hover_zoom_radius: Annotated[
        int,
        Spin(
            label="Hover Zoom Radius",
            min=10,
            max=500,
            suffix=" px",
            tooltip="Radius of the zoomed area in pixels.",
        ),
    ] = 100

    fine_seek_distance: Annotated[
        int,
        Spin(
            label="Fine Seek Distance",
            min=1,
            max=50,
            suffix=" px per frame",
            tooltip=(
                "Hold Shift over the timeline to seek frame by frame.\n"
                "The mouse must move this many pixels to go to the next frame."
            ),
        ),
    ] = 2


class PlaybackSettings(BaseModel):
    """Settings for the video playback stuff"""

    __section__ = "Playback"

    buffer_size: Annotated[
        int,
        Spin(
            label="Buffer Size",
            min=1,
            max=120,
            suffix=" frames",
            tooltip="Number of frames to buffer during playback",
        ),
    ] = 15

    audio_buffer_size: Annotated[
        int,
        Spin(
            label="Audio Buffer Size",
            min=1,
            max=10,
            suffix=" frames",
            tooltip="Number of audio frames to buffer both in memory and on the audio device.\n"
            "3 is a good default. Increase it if you experience audio stuttering or dropouts.",
        ),
    ] = 3

    cache_size: Annotated[
        int,
        Spin(
            label="Cache size",
            min=0,
            max=1_000_000,
            suffix=" frames",
            tooltip="Number of frames to cache",
        ),
    ] = 10

    fps_history_size: Annotated[
        int,
        Spin(
            label="FPS History Size (0 = auto)",
            min=0,
            max=10_000,
            suffix=" frames",
            tooltip="Number of frames to keep in the FPS history",
        ),
    ] = 0

    default_volume: Annotated[
        float,
        Spin(
            label="Default Volume",
            suffix=" %",
            from_ui=lambda v: v / 100,
            to_ui=lambda v: round(v * 100),
        ),
    ] = 0.5

    downmix: Annotated[
        bool,
        Checkbox(
            label="Downmix",
            text="Always downmix surround to stereo",
            tooltip=(
                "Always downmix surround to stereo when AudioNode is passed through "
                "set_output and its downmix parameter is None (default)."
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
            tooltip="Delay the audio in milliseconds. Positive values delay audio, negative values advance it.",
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
            tooltip="Interval for updating the FPS display in seconds",
        ),
    ] = 1.0


class RenderCacheSettings(BaseModel):
    """Settings for the background render cache"""

    __section__ = "Render Cache"

    enabled: Annotated[
        bool,
        Checkbox(
            label="Render Cache",
            text="Enable the render cache",
            tooltip="Render a frame range in the background and play it back from disk.\n"
            "Applies on the next script load.",
        ),
    ] = True

    scratch_directory: Annotated[
        str,
        LineEdit(
            label="Cache Directory",
            tooltip="Directory for the cached frames. Applies after a restart.\n"
            f"VSView creates a {CUSTOM_ROOT_NAME} folder in it and only writes there.\n"
            f"Leave it empty to use the default directory:\n{default_root()}",
        ),
    ] = ""

    max_disk_gb: Annotated[
        int,
        Spin(
            label="Disk Quota",
            min=5,
            max=2000,
            suffix=" GB",
            tooltip="Maximum disk space for the cached frames of all open scripts",
        ),
    ] = 50

    concurrency: Annotated[
        int,
        Spin(
            label="Frames in Flight",
            min=RenderJob.MIN_CONCURRENCY,
            max=RenderJob.MAX_CONCURRENCY,
            suffix=" frames",
            tooltip="Number of frames the background render requests at the same time.\n"  # no fmt
            "Read when a render starts.",
        ),
    ] = max(2, (os.cpu_count() or 16) // 4)

    render_after_reload: Annotated[
        bool,
        Checkbox(
            label="After Reload",
            text="Render again after reload",
            tooltip="After a reload, restart the renders that were started before it.",
        ),
    ] = False


class ViewSettings(BaseModel):
    """Settings for the GraphicsView components"""

    __section__ = "View"

    png_compression_level: Annotated[
        int,
        Spin(
            label="PNG Compression Level",
            min=-1,
            max=100,
            suffix="",
            tooltip="The PNG Compression level.\n"
            "The default -1 uses zlib level ~4\n"
            "- Smallest file (zlib level 9): 0\n"
            "- Fastest save (zlib level 0): 100",
        ),
    ] = -1

    bit_depth: Annotated[
        int,
        Dropdown(
            label="Bit Depth",
            items=[("8-bit", 8), ("10-bit", 10)],
            tooltip="Bit depth for the views",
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
        ),
    ] = "random"

    chroma_resizer: Annotated[
        Resizer,
        Dropdown(
            label="Chroma Resizer",
            items=[(v.label, v) for v in Resizer],
            tooltip="Chroma resizer for the views",
        ),
    ] = Resizer.LANCZOS3

    props_policy: Annotated[
        Literal["error", "warn", "ignore"],
        Dropdown(
            label="Frame property policy",
            items=[(policy.title(), policy) for policy in ("error", "warn", "ignore")],
            tooltip=(
                "Handles missing or unspecified color properties (_Transfer, _Primaries and _Matrix).\n\n"
                "– Error: Conversion fails if properties are missing.\n"  # ruff: ignore[ambiguous-unicode-character-string]
                "– Warn: No conversion is performed for missing properties. A warning is logged instead.\n"  # ruff: ignore[ambiguous-unicode-character-string]
                "– Ignore: Same as Warn but no warnings are emitted to the log."  # ruff: ignore[ambiguous-unicode-character-string]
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
            tooltip=(
                "The target transfer characteristics used when converting SDR content to RGB.\n"
                "Can be overridden on a per-clip basis via set_output() keyword arguments."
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
            tooltip=(
                "The target color primaries used when converting SDR content to RGB.\n"
                "Can be overridden on a per-clip basis via set_output() keyword arguments."
            ),
        ),
    ] = vs.ColorPrimaries.PRIMARIES_BT709

    zoom_factors: Annotated[
        list[float],
        AfterValidator(lambda v: sorted(x for x in v if _is_valid_zoom_factor(x)) or [1.0]),
        LineEdit(
            label="Zoom Factors",
            tooltip="Zoom factors for the views.\nSeparate factors with commas.",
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
            tooltip="The size of the checkerboard when displaying a clip with an alpha plane",
        ),
    ] = 16

    shade_opacity: Annotated[
        float,
        DoubleSpin(
            label="Shade Opacity",
            min=0.0,
            max=1.0,
            decimals=2,
            tooltip="Opacity of the darkened area outside the selection rect (0.0 to 1.0).",
        ),
    ] = 0.38

    selection_outline_color: Annotated[
        str,
        ColorPicker(
            label="Selection Outline Color",
            tooltip="Color of the selection rectangle outline",
        ),
    ] = "#FFD64F"

    selection_outline_width: Annotated[
        int,
        Spin(
            label="Selection Outline Width",
            min=1,
            max=20,
            suffix=" px",
            tooltip="Pen width of the selection rectangle outline in pixels",
        ),
    ] = 2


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
            tooltip="Directories to search for custom Qt plugins.",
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
            tooltip="Workspaces to open automatically on startup when no files or --workspace options are passed.",
        ),
    ] = Field(default_factory=_get_default_workspaces)

    autosave: Annotated[
        time,
        WidgetTimeEdit(
            label="Settings auto save interval",
            min=QTime(),
            max=QTime(0, 30, 0, 0),
            display_format="mm:ss",
            tooltip="The interval (mm:ss) of the auto save timer for local settings. "
            "Global settings are saved when the Settings dialog is applied and when the app closes.",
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
            tooltip="Duration of status messages",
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
            tooltip="How long a notification stays visible.\n"
            "0 keeps notifications until they are closed.\n"
            "Error notifications always stay until they are closed.",
        ),
    ] = 5000

    notification_max_visible: Annotated[
        int,
        Spin(
            label="Visible notifications",
            min=1,
            max=10,
            tooltip="Maximum number of notifications shown at the same time.\n"
            "Other notifications wait until a notification closes.",
        ),
    ] = 3

    chdir: Annotated[
        bool,
        Checkbox(
            label="Change directory",
            text="Change working directory on script load",
            tooltip="Change the current working directory to the script's directory upon loading.\n\n"
            "Note:\n"
            "The working directory is a process-level attribute.\n"
            "Changing it is not thread-safe and may cause unexpected behavior\n"
            "if background tasks attempt to access files using relative paths.\n"
            "Leave this disabled unless a script explicitly relies on the working directory.",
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
            tooltip=(
                "The duration in milliseconds to wait before disabling the page if a frame takes too long to render.\n"
                "Values of 500 ms or more will not disable the page at all."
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

    sync_playhead: Annotated[
        int,
        Checkbox(
            label="Sync Playhead",
            text="Sync playhead across outputs",
            tooltip="Sync playhead across outputs",
        ),
    ] = 1
    sync_zoom: Annotated[
        bool,
        Checkbox(
            label="Sync Zoom",
            text="Sync zoom level across outputs",
            tooltip="Sync zoom level across outputs",
        ),
    ] = True
    sync_scroll: Annotated[
        bool,
        Checkbox(
            label="Sync Scroll",
            text="Sync scroll position across outputs",
            tooltip="Sync scroll position across outputs",
        ),
    ] = True
    autofit_all_views: Annotated[
        bool,
        Checkbox(
            label="Auto fit",
            text="Enable autofit on all views",
            tooltip="Enable autofit on all views",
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
