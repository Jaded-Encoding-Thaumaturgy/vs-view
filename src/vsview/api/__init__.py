"""API for vsview"""

from typing import TYPE_CHECKING, Any

from ..app.icon import IconName, IconReloadMixin, load_icon
from ..app.packing import Packer
from ..app.plugins import (
    AudioOutputProxy,
    BlockerRefusedError,
    GraphicsViewProxy,
    LocalSettingsModel,
    NoCurrentVideoOutputError,
    NoCurrentViewError,
    NodeProcessor,
    NoEnvironmentError,
    PlaybackProxy,
    PluginAPI,
    PluginError,
    PluginGraphicsView,
    PluginSecrets,
    PluginSettings,
    TimelineProxy,
    VideoOutputProxy,
    WidgetPluginBase,
    WorkspaceBlocker,
    hookimpl,
)
from ..app.settings.action import ActionDefinition
from ..app.settings.metadata import (
    Checkbox,
    ColorPicker,
    DoubleSpin,
    Dropdown,
    FilePicker,
    LineEdit,
    ListEdit,
    Login,
    PathListEdit,
    PlainTextEdit,
    SecretLineEdit,
    Spin,
    WidgetMetadata,
    WidgetTimeEdit,
)
from ..app.settings.secrets import SecretsError
from ..app.settings.widgets import (
    ColorPickerInput,
    CustomSpinBox,
    FilePickerWidget,
    ListEditWidget,
    LoginCredentialsInput,
    PathListEditWidget,
)
from ..app.utils import (
    ColorGenerator,
    ObjectType,
    QObjectCounter,
    QObjectSet,
    cache_clip,
    path_to_hash,
    safe_delete_later,
    stop_and_delete_timer,
)
from ..app.views import NotificationSeverity, OutputInfo
from ..app.views.components import (
    AbstractTableModel,
    Accordion,
    AnimatedToggle,
    FrameEdit,
    NonClosingMenu,
    SegmentedControl,
    TimeEdit,
)
from ..app.views.video import BaseGraphicsView
from ..app.whats_this import DOCS_BASE_URL, docs_url, format_whats_this
from ..app.workspace.callbacks import CallbackHandle
from ..assets import app_icon, get_monospace_font, loading_icon
from ..logging import get_console_level, setup_web_logger
from ..types import Frame, PathLike, Time, is_callable
from ..vsenv import (
    QtFuture,
    TaskLane,
    TaskScope,
    assert_main_thread,
    assert_not_main_thread,
    current_task_scope,
    from_thread,
    is_main_thread,
    run_in_background,
    run_in_loop,
    to_thread,
    to_thread_in_lane,
    to_thread_named,
    to_thread_scoped,
    wait_for_threads,
)
from .info import (
    Context,
    get_cached,
    get_reload_count,
    get_state,
    is_preview,
    is_reload,
    register_on_unload,
    register_on_workspace_destroy,
)
from .output import catch_output, get_output, get_outputs, set_output
from .scening import ScriptRange, ScriptScene, set_scening

if TYPE_CHECKING:
    from ..app.views.web import (
        BaseWebChannelBridge,
        BaseWebEnginePage,
        BaseWebEngineView,
        DefaultWebChannelScript,
        SafeSlot,
        VSViewEnInjectionScript,
        WebEngineScript,
    )

__all__ = [
    "DOCS_BASE_URL",
    "AbstractTableModel",
    "Accordion",
    "ActionDefinition",
    "AnimatedToggle",
    "AudioOutputProxy",
    "BaseGraphicsView",
    "BaseWebChannelBridge",
    "BaseWebEnginePage",
    "BaseWebEngineView",
    "BlockerRefusedError",
    "CallbackHandle",
    "Checkbox",
    "ColorGenerator",
    "ColorPicker",
    "ColorPickerInput",
    "Context",
    "CustomSpinBox",
    "DefaultWebChannelScript",
    "DoubleSpin",
    "Dropdown",
    "FilePicker",
    "FilePickerWidget",
    "Frame",
    "FrameEdit",
    "GraphicsViewProxy",
    "IconName",
    "IconReloadMixin",
    "LineEdit",
    "ListEdit",
    "ListEditWidget",
    "LocalSettingsModel",
    "Login",
    "LoginCredentialsInput",
    "NoCurrentVideoOutputError",
    "NoCurrentViewError",
    "NoEnvironmentError",
    "NodeProcessor",
    "NonClosingMenu",
    "NotificationSeverity",
    "ObjectType",
    "OutputInfo",
    "Packer",
    "PathLike",
    "PathListEdit",
    "PathListEditWidget",
    "PlainTextEdit",
    "PlaybackProxy",
    "PluginAPI",
    "PluginError",
    "PluginGraphicsView",
    "PluginSecrets",
    "PluginSettings",
    "QObjectCounter",
    "QObjectSet",
    "QtFuture",
    "SafeSlot",
    "ScriptRange",
    "ScriptScene",
    "SecretLineEdit",
    "SecretsError",
    "SegmentedControl",
    "Spin",
    "TaskLane",
    "TaskScope",
    "Time",
    "TimeEdit",
    "TimelineProxy",
    "VSViewEnInjectionScript",
    "VideoOutputProxy",
    "WebEngineScript",
    "WidgetMetadata",
    "WidgetPluginBase",
    "WidgetTimeEdit",
    "WorkspaceBlocker",
    "app_icon",
    "assert_main_thread",
    "assert_not_main_thread",
    "cache_clip",
    "catch_output",
    "current_task_scope",
    "docs_url",
    "format_whats_this",
    "from_thread",
    "get_cached",
    "get_console_level",
    "get_monospace_font",
    "get_output",
    "get_outputs",
    "get_reload_count",
    "get_state",
    "hookimpl",
    "is_callable",
    "is_main_thread",
    "is_preview",
    "is_reload",
    "load_icon",
    "loading_icon",
    "path_to_hash",
    "register_on_unload",
    "register_on_workspace_destroy",
    "run_in_background",
    "run_in_loop",
    "safe_delete_later",
    "set_output",
    "set_scening",
    "setup_web_logger",
    "stop_and_delete_timer",
    "to_thread",
    "to_thread_in_lane",
    "to_thread_named",
    "to_thread_scoped",
    "wait_for_threads",
]

if not TYPE_CHECKING:

    def __getattr__(name: str) -> Any:
        import importlib

        if name in [
            "BaseWebChannelBridge",
            "BaseWebEnginePage",
            "BaseWebEngineView",
            "DefaultWebChannelScript",
            "SafeSlot",
            "VSViewEnInjectionScript",
            "WebEngineScript",
        ]:
            mod = importlib.import_module("vsview.app.views.web")
            return getattr(mod, name)

        raise AttributeError
