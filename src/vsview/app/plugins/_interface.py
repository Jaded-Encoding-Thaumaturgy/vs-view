from __future__ import annotations

import math
import weakref
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from copy import Error as CopyError
from copy import deepcopy
from itertools import zip_longest
from logging import getLogger
from pathlib import Path
from types import MappingProxyType, get_original_bases
from typing import TYPE_CHECKING, Any, ClassVar, Literal, NamedTuple, Protocol, get_args, get_origin, override

import vapoursynth as vs
from jetpytools import MISSING
from pydantic import BaseModel
from PySide6.QtCore import QObject, Qt
from PySide6.QtGui import QAction, QShortcut
from PySide6.QtWidgets import QWidget
from shiboken6 import Shiboken

from vsview.app.settings import SecretsManager, SettingsManager
from vsview.app.settings.action import ActionDefinition, ShortcutEnum
from vsview.app.settings.models import GlobalSettings, LocalSettings
from vsview.app.utils import ObjectType, QObjectSet, has_overriding_method
from vsview.types import VPath

from .contracts import LocalSettingsModel

if TYPE_CHECKING:
    from vsview.app.views.timeline import Timeline
    from vsview.app.views.video import GraphicsView
    from vsview.app.workspace.playback import PlaybackManager

    from .api import PluginAPI, PluginGraphicsView, WidgetPluginBase
    from .api_wk import PluginWorkspace

    type _SettingsSubscriber = WidgetPluginBase[Any, Any] | PluginWorkspace[Any, Any]

logger = getLogger(__name__)


class _PluginLike(Protocol):
    identifier: ClassVar[str]
    api: PluginAPI


class _PluginKeyRegistry:
    def __init__(self) -> None:
        self._prefixes: weakref.WeakKeyDictionary[_PluginLike, str] = weakref.WeakKeyDictionary()
        self._owners: dict[str, weakref.ReferenceType[_PluginLike]] = {}
        self._counters = Counter[str]()

    def prefix(self, plugin: _PluginLike) -> str:
        if (prefix := self._prefixes.get(plugin)) is not None:
            return prefix

        n = self._counters.get(plugin.identifier, 0) + 1
        self._counters[plugin.identifier] = n
        self._prefixes[plugin] = prefix = f"{plugin.identifier}#{n}"
        self._owners[prefix] = weakref.ref(plugin)
        return prefix

    def key(self, plugin: _PluginLike, group: str = "") -> str:
        """Return the storage key for the plugin instance's sub-group."""
        prefix = self.prefix(plugin)
        return f"{prefix}.{group}" if group else prefix

    def matching_keys(self, plugin: _PluginLike, keys: Iterable[str], group: str | None = None) -> list[str]:
        """Return keys belonging to `plugin` in `group`, or across all groups when `group` is `None`."""
        if group is not None:
            return [self.key(plugin, group)]
        prefix = self.prefix(plugin)
        return [k for k in keys if k == prefix or k.startswith(f"{prefix}.")]

    def resolve(self, key: str) -> tuple[_PluginLike | None, str]:
        """Map a storage key back to its owning plugin instance and the plugin-relative sub-group."""
        for prefix, owner in self._owners.items():
            if key == prefix:
                return owner(), ""
            if key.startswith(f"{prefix}."):
                return owner(), key[len(prefix) + 1 :]
        return None, ""


class _SettingsProxy[T: BaseModel]:
    """
    Live settings view.

    Writes validate and update the model, falling back to defaults/global on None reads.
    """

    __slots__ = ("_fallback", "_model", "_writable")

    if TYPE_CHECKING:
        _fallback: BaseModel | None
        _model: T
        _writable: bool

    def __init__(self, model: T, fallback: BaseModel | None = None, *, writable: bool = True) -> None:
        object.__setattr__(self, "_model", model)
        object.__setattr__(self, "_fallback", fallback)
        object.__setattr__(self, "_writable", writable)

    def __getattr__(self, name: str) -> Any:
        # copy and pickle look up these names before __init__ has run
        if name in _SettingsProxy.__slots__:
            raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

        value = getattr(self._model, name)

        if self._fallback is None:
            return _SettingsProxy(value, writable=self._writable) if isinstance(value, BaseModel) else value

        fallback = getattr(self._fallback, name, None)

        if isinstance(value, BaseModel):
            return _SettingsProxy(value, fallback if isinstance(fallback, BaseModel) else None, writable=self._writable)

        if value is None and fallback is not None:
            # The global value is shown read-only or as a copy, so a write through it cannot change the global settings
            return _SettingsProxy(fallback, writable=False) if isinstance(fallback, BaseModel) else deepcopy(fallback)

        return value

    @override
    def __setattr__(self, name: str, value: Any) -> None:
        if name in _SettingsProxy.__slots__:
            object.__setattr__(self, name, value)
        elif name not in type(self._model).model_fields:  # pyrefly: ignore[missing-attribute]
            raise AttributeError(f"{type(self._model).__name__!r} object has no attribute {name!r}")
        elif not self._writable:
            raise TypeError(f"Cannot set {name!r}: the local value is None, so this shows the global value")
        else:
            self._model.__pydantic_validator__.validate_assignment(self._model, name, _unwrap(value))

    @override
    def __repr__(self) -> str:
        return repr(self._model)

    @override
    def __eq__(self, other: object) -> bool:
        return self._model == _unwrap(other)


class _PluginSettingsStore:
    """Reads and writes uncached plugin models directly in `settings.plugins`."""

    def __init__(self, file_path: Callable[[], Path | None]) -> None:
        self._file_path = file_path
        # Used while the workspace has no file path. It is never saved.
        self._session_settings = LocalSettings()

    @property
    def file_path(self) -> Path | None:
        return self._file_path()

    def local_settings(self) -> LocalSettings:
        if (path := self._file_path()) is None:
            return self._session_settings

        settings = SettingsManager.get_local_settings(path)

        if self._session_settings.plugins:
            # The workspace got a path, for example when an unsaved editor tab is saved.
            # Plugin settings already stored for that file win over the session ones.
            with self._session_settings.materialize_lock:
                for identifier, model in self._session_settings.plugins.items():
                    settings.plugins.setdefault(identifier, model)
                self._session_settings.plugins.clear()

        return settings

    def get_model(self, plugin: _PluginLike, scope: str) -> BaseModel | None:
        if scope == "global":
            container: GlobalSettings | LocalSettings = SettingsManager.global_settings
        elif scope == "local":
            container = self.local_settings()
        else:
            raise ValueError(f"Invalid settings scope {scope!r}, must be 'global' or 'local'.")

        return (
            container.get_plugin_model(plugin.identifier, model_cls)
            if (model_cls := getattr(plugin, f"{scope}_settings_model", None))
            else None
        )

    def get_proxy(self, plugin: _PluginLike, scope: str) -> _SettingsProxy[BaseModel] | None:
        if (model := self.get_model(plugin, scope)) is None:
            return None

        fallback = self.get_model(plugin, "global") if isinstance(model, LocalSettingsModel) else None
        return _SettingsProxy(model, fallback)

    def update(self, plugin: _PluginLike, scope: str, **updates: Any) -> None:
        if (model := self.get_model(plugin, scope)) is None:
            raise ValueError(f"Plugin {plugin.identifier!r} has no {scope}_settings_model defined.")

        # One assignment is validated before it is stored. Several are first tried on a copy,
        # so a bad value in any of them leaves the model unchanged.
        if len(updates) > 1:
            _assign(model.model_copy(deep=True), updates)
        _assign(model, updates)


class _PluginSettingsTracker:
    """Tracks per-plugin settings snapshots and reports only changed dotted field paths."""

    def __init__(self, store: _PluginSettingsStore) -> None:
        self._store = store
        self._global_snapshots: weakref.WeakKeyDictionary[_SettingsSubscriber, dict[str, Any]] = (
            weakref.WeakKeyDictionary()
        )
        self._local_snapshots: weakref.WeakKeyDictionary[_SettingsSubscriber, dict[str, Any]] = (
            weakref.WeakKeyDictionary()
        )

    def register(self, plugin: _SettingsSubscriber) -> None:
        from .api import WidgetPluginBase
        from .api_wk import PluginWorkspace

        base_cls = WidgetPluginBase if isinstance(plugin, WidgetPluginBase) else PluginWorkspace

        if (
            plugin not in self._global_snapshots
            and has_overriding_method(base_cls, plugin, "on_global_settings_changed")
            and (model := self._store.get_model(plugin, "global")) is not None
        ):
            self._global_snapshots[plugin] = _snapshot_model(model)

        if (
            plugin not in self._local_snapshots
            and has_overriding_method(base_cls, plugin, "on_local_settings_changed")
            and (model := self._store.get_model(plugin, "local")) is not None
        ):
            self._local_snapshots[plugin] = _snapshot_model(model)

    def collect_global_changes(self) -> list[tuple[_SettingsSubscriber, frozenset[str]]]:
        return self._collect_changes(self._global_snapshots, "global")

    def collect_local_changes(self, saved_path: str) -> list[tuple[_SettingsSubscriber, frozenset[str]]]:
        if (file_path := self._store.file_path) is None:
            return []

        if VPath(saved_path).resolve() != SettingsManager.local_settings_path(file_path).resolve():
            return []

        return self._collect_changes(self._local_snapshots, "local")

    def _collect_changes(
        self,
        snapshots: weakref.WeakKeyDictionary[_SettingsSubscriber, dict[str, Any]],
        scope: str,
    ) -> list[tuple[_SettingsSubscriber, frozenset[str]]]:
        results: list[tuple[_SettingsSubscriber, frozenset[str]]] = []

        for plugin in list(snapshots):
            if not Shiboken.isValid(plugin):
                snapshots.pop(plugin, None)
                continue

            if (model := self._store.get_model(plugin, scope)) is None:
                continue

            current = _snapshot_model(model)
            previous = snapshots.get(plugin)
            # Update before dispatching so re-entrant saves see the new baseline.
            snapshots[plugin] = current

            if previous is not None and (changed := _diff_snapshots(previous, current)):
                results.append((plugin, changed))

        return results


def _snapshot_model(model: BaseModel) -> dict[str, Any]:
    out = dict[str, Any]()
    _flatten_model(model, model.model_dump(), "", out)
    return out


def _flatten_model(model: BaseModel, dumped: Mapping[str, Any], prefix: str, out: dict[str, Any]) -> None:
    for field_name in type(model).model_fields:
        if field_name not in dumped:
            continue

        key = f"{prefix}{field_name}"
        raw_val = getattr(model, field_name)
        dumped_val = dumped[field_name]

        if isinstance(raw_val, BaseModel) and isinstance(dumped_val, Mapping):
            _flatten_model(raw_val, dumped_val, f"{key}.", out)
        else:
            out[key] = _safe_copy(dumped_val)


def _safe_copy(value: Any) -> Any:
    if isinstance(value, (dict, list, set, bytearray)):
        try:
            return deepcopy(value)
        except (CopyError, TypeError):
            return value.copy()
    return value


def _diff_snapshots(old: Mapping[str, Any], new: Mapping[str, Any]) -> frozenset[str]:
    return frozenset(
        key for key in old.keys() | new.keys() if _values_differ(old.get(key, MISSING), new.get(key, MISSING))
    )


def _values_differ(old: Any, new: Any) -> bool:
    return (
        False
        if isinstance(old, float) and isinstance(new, float) and math.isnan(old) and math.isnan(new)
        else old != new
    )


def _assign(model: BaseModel, updates: dict[str, Any]) -> None:
    for key, value in updates.items():
        *parents, field = key.split(".")

        target: Any = model
        for part in parents:
            target = getattr(target, part)

        if not isinstance(target, BaseModel):
            raise TypeError(f"Cannot set {key!r}: {'.'.join(parents)!r} is {target!r}")

        target.__pydantic_validator__.validate_assignment(target, field, _unwrap(value))


def _unwrap(value: Any) -> Any:
    return value._model if isinstance(value, _SettingsProxy) else value


_ACTION_SPEC_ATTR = "__vsview_action_spec__"


class _ActionSpec(NamedTuple):
    kind: Literal["action", "shortcut"]
    name: str
    label: str
    default_key: str
    context: Qt.ShortcutContext
    tooltip: str | None = None
    checkable: bool = False


def _bind_plugin_shortcuts(
    plugin: WidgetPluginBase[Any, Any] | PluginWorkspace[Any, Any],
) -> tuple[MappingProxyType[str, QAction], MappingProxyType[str, QShortcut]]:
    specs: Mapping[str, _ActionSpec] = getattr(type(plugin), "_plugin_action_specs", {})
    actions = dict[str, QAction]()
    shortcuts = dict[str, QShortcut]()

    for method_name, spec in specs.items():
        action_id = f"{plugin.identifier}.{spec.name}"
        callback = getattr(plugin, method_name)

        if spec.kind == "action":
            act = QAction(spec.label, plugin)
            act.setCheckable(spec.checkable)
            if spec.tooltip is not None:
                act.setToolTip(spec.tooltip)
            act.triggered.connect(callback)
            plugin.addAction(act)
            plugin.api.register_action(action_id, act, context=spec.context)
            actions[spec.name] = act
        else:
            sc = plugin.api.register_shortcut(action_id, callback, plugin, context=spec.context)
            shortcuts[spec.name] = sc

    return MappingProxyType(actions), MappingProxyType(shortcuts)


class _PluginBaseMeta(ObjectType):
    global_settings_model: type[BaseModel] | None
    local_settings_model: type[BaseModel] | None
    _manual_shortcuts: tuple[ActionDefinition, ...]
    _plugin_action_specs: Mapping[str, _ActionSpec]

    def __new__[MetaSelf: _PluginBaseMeta](  # ruff: ignore[custom-type-var-for-self]
        mcls: type[MetaSelf],
        name: str,
        bases: tuple[type, ...],
        namespace: dict[str, Any],
        /,
        **kwargs: Any,
    ) -> MetaSelf:
        cls = super().__new__(mcls, name, bases, namespace, **kwargs)

        # Skip processing for base classes that set __plugin_base__ = True
        if namespace.get("__plugin_base__"):
            return cls

        from vsview.app.icon import IconName

        # Deferred until WidgetPluginBase, PluginBaseWorkspace, and NodeProcessor are defined
        from .api import NodeProcessor, WidgetPluginBase
        from .api_wk import PluginBaseWorkspace

        # Inspect `namespace` directly so only the class declaring/overriding an attribute is validated
        if "identifier" in namespace:
            identifier_val = namespace["identifier"]
            if not isinstance(identifier_val, str) or not identifier_val.strip():
                raise ValueError(f"Plugin {cls.__name__!r} must define a non-empty string 'identifier'.")
            # Dots are reserved as the separator in `<identifier>.<action_name>` IDs
            if "." in identifier_val:
                raise ValueError(f"Plugin {cls.__name__!r} identifier {identifier_val!r} must not contain '.'.")

        if "display_name" in namespace:
            display_name_val = namespace["display_name"]
            if not isinstance(display_name_val, str) or not display_name_val.strip():
                raise ValueError(f"Plugin {cls.__name__!r} must define a non-empty string 'display_name'.")

        if issubclass(cls, PluginBaseWorkspace):
            if "title" in namespace:
                title_val = namespace["title"]
                if not isinstance(title_val, str) or not title_val.strip():
                    raise ValueError(f"Workspace plugin {cls.__name__!r} must define a non-empty string 'title'.")
            if "icon" in namespace:
                icon_val = namespace["icon"]
                if not isinstance(icon_val, IconName):
                    raise TypeError(
                        f"Workspace plugin {cls.__name__!r} must define an IconName 'icon', got {icon_val!r}."
                    )

        # Use `get_original_bases` because runtime `__bases__` drops generic type arguments
        for base in get_original_bases(cls):
            if not (origin := get_origin(base)):
                continue

            args = get_args(base)

            if issubclass(origin, (WidgetPluginBase, PluginBaseWorkspace)):
                scope = ["global", "local"]
            elif issubclass(origin, NodeProcessor):
                # Skip NodeProcessor's leading NodeT type parameter
                scope = [None, "global", "local"]
            else:
                continue

            for n, arg in zip_longest(scope, args, fillvalue=None):
                if n is None:
                    continue
                if arg is None or not isinstance(arg, type):
                    setattr(cls, f"{n}_settings_model", None)
                    continue

                # Also accept parameterized generic subclasses of BaseModel
                origin = get_origin(arg)
                is_basemodel = (origin is None and issubclass(arg, BaseModel)) or (
                    origin is not None and issubclass(origin, BaseModel)
                )
                setattr(cls, f"{n}_settings_model", arg if is_basemodel else None)
            break
        else:
            # No parameterized plugin base on this class; preserve inherited models (or default to None)
            cls.global_settings_model = getattr(cls, "global_settings_model", None)
            cls.local_settings_model = getattr(cls, "local_settings_model", None)

        if (action_specs := _collect_action_specs(cls)) and issubclass(cls, NodeProcessor):
            raise TypeError(f"NodeProcessor {cls.__name__!r} cannot use @action or @shortcut decorators.")

        # Track manually declared shortcuts separately from the merged `cls.shortcuts`
        # so subclasses don't treat inherited decorated definitions as manual ones
        manual_shortcuts: tuple[ShortcutEnum, ...]
        if "shortcuts" in namespace:
            manual_shortcuts = tuple(namespace["shortcuts"])
        else:
            manual_shortcuts = next(
                (b._manual_shortcuts for b in cls.__mro__[1:] if hasattr(b, "_manual_shortcuts")), ()
            )

        cls._manual_shortcuts = manual_shortcuts
        cls._plugin_action_specs = MappingProxyType(action_specs)

        if not manual_shortcuts and not action_specs:
            return cls

        if not (identifier := getattr(cls, "identifier", None)):
            raise ValueError(f"Plugin {cls.__name__!r} defines shortcuts without setting 'identifier'.")

        expected_prefix = f"{identifier}."
        for definition in manual_shortcuts:
            if not definition.startswith(expected_prefix):
                raise ValueError(
                    f"Plugin {identifier!r} has shortcut {str(definition)!r} "
                    f"without expected prefix {expected_prefix!r}."
                )

        decorated_definitions = tuple(
            ActionDefinition(f"{identifier}.{spec.name}", spec.label, spec.default_key)
            for spec in action_specs.values()
        )

        # Merge manual and decorated definitions into `cls.shortcuts`, rejecting duplicates
        seen = set[str]()
        merged = list[ActionDefinition]()
        for definition in (*manual_shortcuts, *decorated_definitions):
            if definition in seen:
                raise ValueError(f"Plugin {identifier!r} defines duplicate shortcut {str(definition)!r}.")
            seen.add(definition)
            merged.append(definition)

        setattr(cls, "shortcuts", tuple(merged))
        return cls


def _collect_action_specs(cls: type) -> dict[str, _ActionSpec]:
    specs = dict[str, _ActionSpec]()
    for base in reversed(cls.__mro__):
        for attr_name, attr_value in base.__dict__.items():
            if (spec := getattr(attr_value, _ACTION_SPEC_ATTR, None)) is not None:
                specs[attr_name] = spec
    return specs


class _GraphicsViewProxy(QObject):
    def __init__(self, cursor_reset: _ViewportCursorReset, view: GraphicsView) -> None:
        super().__init__()
        self.__cursor_reset = cursor_reset
        self.__view = view


class _ViewportProxy(QObject):
    def __init__(self, cursor_reset: _ViewportCursorReset, viewport: QWidget) -> None:
        super().__init__()
        self.__cursor_reset = cursor_reset
        self.__viewport = viewport


class _TimelineProxy(QObject):
    def __init__(self, timeline: Timeline) -> None:
        super().__init__()
        self.__timeline = timeline


class _PlaybackProxy(QObject):
    def __init__(self, playback_manager: PlaybackManager) -> None:
        super().__init__()
        self.__playback_manager = playback_manager


class _ViewportCursorReset:
    def __init__(self) -> None:
        self._viewports = QObjectSet[QWidget]()

    def track(self, viewport: QWidget) -> None:
        self._viewports.add(viewport)

    def reset(self) -> None:
        viewports = list(self._viewports)
        self._viewports.clear()

        for viewport in viewports:
            if Shiboken.isValid(viewport):
                viewport.setCursor(Qt.CursorShape.OpenHandCursor)


class _ViewFrameTarget(NamedTuple):
    view_key: str
    view: PluginGraphicsView
    node: vs.VideoNode


class _PluginFrameTarget(NamedTuple):
    plugin: WidgetPluginBase[Any, Any]
    playback_key_map: dict[str, str] | None
    views: tuple[_ViewFrameTarget, ...]


def _view_frame_key(plugin: _PluginLike, view: PluginGraphicsView) -> str:
    return f"{plugin.identifier}:{id(view)}"


def _playback_node_key(plugin: _PluginLike, key: str) -> str:
    return f"{plugin.identifier}:{id(plugin)}:{key}"


def _plugin_local_storage(file_path: Path | None, plugin: _PluginLike) -> Path | None:
    if file_path is None:
        return None

    settings_path = SettingsManager.local_settings_path(file_path)
    local_storage = settings_path.with_suffix("").with_stem(settings_path.stem.upper()) / plugin.identifier
    local_storage.mkdir(parents=True, exist_ok=True)
    return local_storage


def _find_plugin_for_widget(widget: QWidget) -> WidgetPluginBase[Any, Any] | None:
    from .api import WidgetPluginBase

    current: QObject | None = widget.parent()
    while current is not None:
        if isinstance(current, WidgetPluginBase):
            return current
        current = current.parent()
    return None


class _PluginSecrets:
    def __init__(self, plugin: _PluginLike) -> None:
        self.__namespace = plugin.identifier

    def __getattr__(self, name: str) -> Any:
        if name in dir(SecretsManager) and not name.startswith("_"):
            return lambda *args, **kwargs: getattr(SecretsManager, name)(self.__namespace, *args, **kwargs)

        raise AttributeError
