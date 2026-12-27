from __future__ import annotations

import threading
from collections.abc import Callable, Generator, Hashable, MutableMapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar, Literal, override
from unittest.mock import MagicMock
from weakref import WeakSet

from jetpytools import clamp, complex_hash
from PySide6.QtCore import QObject, QPoint, QPointF, QRect, Qt, Signal, Slot
from PySide6.QtGui import QAction, QColor, QCursor, QImage, QPixmap, QShortcut
from PySide6.QtWidgets import QWidget
from pytestqt.qtbot import QtBot
from vsengine import ManagedEnvironment
from vsengine.loops import get_loop

from vsview.api.scening import ScriptScene
from vsview.app.outputs.audio import AudioOutput
from vsview.app.outputs.video import VideoOutput
from vsview.app.plugins._controller import WorkspaceBlocker as WorkspaceBlockerImplementation
from vsview.app.plugins._controller import register_controller
from vsview.app.plugins._interface import _PluginKeyRegistry, _PluginLike, _PluginSettingsStore, _PluginSettingsTracker
from vsview.app.plugins.api import PluginAPI, WidgetPluginBase, WorkspaceBlocker
from vsview.app.plugins.contracts import AudioOutputProxy, VideoOutputProxy
from vsview.app.plugins.exceptions import NoCurrentVideoOutputError
from vsview.app.settings import SettingsManager
from vsview.app.settings.shortcuts import ShortcutManager
from vsview.app.views.video import CompMode
from vsview.app.workspace.callbacks import CallbackHandle, CallbackRegistry
from vsview.types import Frame, Time
from vsview.vsenv.loop import QtEventLoop, TaskScope


class MockQObject(QObject):
    """
    Dynamic mock adapter satisfying PySide6 C++ QObject pointer checks.

    Delegates non-Qt attribute lookups, assignments, and method invocations
    to an internal MagicMock while presenting a real QObject identity to PySide6.
    """

    def __init__(self, parent: QObject | None = None, **kwargs: Any) -> None:
        super().__init__(parent)
        super().__setattr__("_mock", MagicMock(**kwargs))

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._mock, name)

    @override
    def __setattr__(self, name: str, value: Any) -> None:
        if name.startswith("_"):
            super().__setattr__(name, value)
        else:
            setattr(self._mock, name, value)
            super().__setattr__(name, value)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self._mock(*args, **kwargs)


class HarnessTesting[T]:
    def __init__(self, harness: T, allowed_properties: Sequence[str]) -> None:
        self.harness = harness
        self.properties = allowed_properties

    def __getattr__(self, name: str) -> Any:
        assert name in self.properties
        return getattr(self.harness, name)


class HarnessViewportProxy:
    def __init__(self) -> None:
        self._cursor_pos = QPoint(0, 0)
        self._cursor: QCursor | Qt.CursorShape = Qt.CursorShape.OpenHandCursor
        self._cursor_threads = list[threading.Thread]()
        self.testing = HarnessTesting(self, ["_cursor", "_cursor_threads"])

    @property
    def cursor_pos(self) -> QPoint:
        return self._cursor_pos

    def set_cursor(self, cursor: QCursor | Qt.CursorShape) -> None:
        self._cursor = cursor
        self._cursor_threads.append(threading.current_thread())

    def map_from_global(self, point: QPoint) -> QPoint:
        return point


class HarnessGraphicsViewProxy:
    def __init__(self, harness: HarnessPluginController | None = None) -> None:
        self.testing = HarnessTesting(
            self,
            [
                "_rect_selections",
                "_rect_selection_styles",
                "_editable_selection",
                "_overlay_layers",
                "_overlay_layer_z_orders",
                "rect_selections",
                "rect_selection_styles",
                "overlay_layers",
                "overlay_layer_z_orders",
                "has_rect_selections",
                "has_overlay_layers",
                "editable_selection",
            ],
        )
        self.viewport = HarnessViewportProxy()
        self._rect_selections: dict[str, dict[Hashable, QRect]] = {}
        self._rect_selection_styles: dict[str, dict[Hashable, tuple[QColor | None, int | None, bool]]] = {}
        self._overlay_layers: dict[str, dict[Hashable, tuple[QPixmap, QRect, float, CompMode]]] = {}
        self._overlay_layer_z_orders: dict[str, dict[Hashable, int]] = {}
        self._editable_selection: tuple[str, Hashable] | None = None
        self._harness = harness
        self._cursor_pos = QPointF(0.0, 0.0)
        self._image = QImage(64, 64, QImage.Format.Format_RGB888)
        self._image.fill(Qt.GlobalColor.black)
        self._pixmap = QPixmap.fromImage(self._image)

    @property
    def pixmap(self) -> QPixmap:
        return self._pixmap

    @property
    def image(self) -> QImage:
        return self._image

    @property
    def cursor_pos(self) -> QPointF:
        return self._cursor_pos

    @property
    def editable_selection(self) -> tuple[_PluginLike | None, str, Hashable] | None:
        """The currently editable selection as (plugin, group, selection id), or None."""
        if self._editable_selection is None:
            return None
        key, sel_id = self._editable_selection
        if self._harness is not None:
            plugin, group = self._harness.plugin_keys.resolve(key)
            return plugin, group, sel_id
        return None, key, sel_id

    def rect_selections(self, plugin: _PluginLike, group: str = "") -> dict[Hashable, QRect]:
        """The plugin's registered rect selections for the group, keyed by selection id."""
        return self._rect_selections.get(self._key(plugin, group), {})

    def rect_selection_styles(
        self, plugin: _PluginLike, group: str = ""
    ) -> dict[Hashable, tuple[QColor | None, int | None, bool]]:
        """The outline styles of the plugin's rect selections for the group, keyed by selection id."""
        return self._rect_selection_styles.get(self._key(plugin, group), {})

    def overlay_layers(
        self, plugin: _PluginLike, group: str = ""
    ) -> dict[Hashable, tuple[QPixmap, QRect, float, CompMode]]:
        """The plugin's overlay layers for the group, keyed by layer id."""
        return self._overlay_layers.get(self._key(plugin, group), {})

    def overlay_layer_z_orders(self, plugin: _PluginLike, group: str = "") -> dict[Hashable, int]:
        """The stacking z_order of the plugin's overlay layers for the group, keyed by layer id."""
        return self._overlay_layer_z_orders.get(self._key(plugin, group), {})

    def has_rect_selections(self, plugin: _PluginLike) -> bool:
        """Whether the plugin has any rect selection registered in any group."""
        prefix = self._key(plugin)
        return any(key == prefix or key.startswith(f"{prefix}.") for key in self._rect_selections)

    def has_overlay_layers(self, plugin: _PluginLike) -> bool:
        """Whether the plugin has any overlay layer registered in any group."""
        prefix = self._key(plugin)
        return any(key == prefix or key.startswith(f"{prefix}.") for key in self._overlay_layers)

    def _key(self, plugin: _PluginLike, group: str = "") -> str:
        if self._harness is not None:
            return self._harness.plugin_keys.key(plugin, group)
        prefix = plugin.identifier
        return f"{prefix}.{group}" if group else prefix

    def add_rect_selection(
        self,
        plugin: _PluginLike,
        rect: QRect,
        group: str = "",
        color: object = None,
        width: int | None = None,
        rect_id: Hashable | None = None,
        editable: bool = False,
        finished: bool = False,
        shade: bool = True,
        from_user: bool = False,
    ) -> Hashable:
        key = self._key(plugin, group)
        sel_id = (
            rect_id if rect_id is not None else complex_hash.hash(key, rect.x(), rect.y(), rect.width(), rect.height())
        )
        if editable:
            self._editable_selection = (key, sel_id)
        if rect.isEmpty():
            self._remove_selection(key, sel_id, finished=finished, from_user=from_user)
        else:
            self._rect_selections.setdefault(key, {})[sel_id] = QRect(rect)
            self._rect_selection_styles.setdefault(key, {})[sel_id] = (
                QColor(color) if color is not None else None,
                max(width, 0) if width is not None else None,
                shade,
            )
            self._notify(key, QRect(rect), finished=finished, from_user=from_user)
        return sel_id

    def set_rect_selection_editable(
        self, plugin: _PluginLike, rect_id: Hashable, editable: bool, group: str = ""
    ) -> None:
        key = self._key(plugin, group)
        if editable:
            self._editable_selection = (key, rect_id)
        elif self._editable_selection == (key, rect_id):
            self._editable_selection = None

    def discard_rect_selection(
        self,
        plugin: _PluginLike,
        rect: QRect,
        rect_id: Hashable | None = None,
        group: str = "",
        from_user: bool = False,
    ) -> None:
        key = self._key(plugin, group)
        sel_id = (
            rect_id if rect_id is not None else complex_hash.hash(key, rect.x(), rect.y(), rect.width(), rect.height())
        )
        self._remove_selection(key, sel_id, from_user=from_user)

    def clear_rect_selections(self, plugin: _PluginLike, group: str | None = None, *, from_user: bool = False) -> None:
        if group is not None:
            keys = [self._key(plugin, group)]
        else:
            prefix = self._key(plugin)
            keys = [k for k in self._rect_selections if k == prefix or k.startswith(f"{prefix}.")]
        for key in keys:
            if self._rect_selections.pop(key, None):
                self._notify(key, QRect(), finished=False, from_user=from_user)
            self._rect_selection_styles.pop(key, None)

    def _remove_selection(self, key: str, sel_id: Hashable, *, finished: bool = False, from_user: bool = False) -> None:
        if (group := self._rect_selections.get(key)) is not None and group.pop(sel_id, None) is not None:
            if not group:
                self._rect_selections.pop(key, None)
            if (styles := self._rect_selection_styles.get(key)) is not None:
                styles.pop(sel_id, None)
                if not styles:
                    self._rect_selection_styles.pop(key, None)
            self._notify(key, QRect(), finished=finished, from_user=from_user)

    def set_overlay_layer(
        self,
        plugin: _PluginLike,
        layer_id: Hashable,
        image: QImage | QPixmap,
        rect: QRect,
        opacity: float = 1.0,
        blend_mode: CompMode = CompMode.CompositionMode_SourceOver,
        group: str = "",
        z_order: int = 0,
    ) -> None:
        key = self._key(plugin, group)
        pixmap = image if isinstance(image, QPixmap) else QPixmap.fromImage(image)
        if pixmap.isNull() or rect.isEmpty():
            self._remove_overlay(key, layer_id)
            return
        self._overlay_layers.setdefault(key, {})[layer_id] = (pixmap, QRect(rect), clamp(opacity, 0.0, 1.0), blend_mode)
        self._overlay_layer_z_orders.setdefault(key, {})[layer_id] = z_order

    def remove_overlay_layer(self, plugin: _PluginLike, layer_id: Hashable, group: str = "") -> None:
        self._remove_overlay(self._key(plugin, group), layer_id)

    def clear_overlay_layers(self, plugin: _PluginLike, group: str | None = None) -> None:
        if group is not None:
            keys = [self._key(plugin, group)]
        else:
            prefix = self._key(plugin)
            keys = [k for k in self._overlay_layers if k == prefix or k.startswith(f"{prefix}.")]
        for key in keys:
            self._overlay_layers.pop(key, None)
            self._overlay_layer_z_orders.pop(key, None)

    def _remove_overlay(self, key: str, layer_id: Hashable) -> None:
        if (group := self._overlay_layers.get(key)) is not None and group.pop(layer_id, None) is not None and not group:
            self._overlay_layers.pop(key, None)
        if (
            (z_orders := self._overlay_layer_z_orders.get(key)) is not None
            and z_orders.pop(layer_id, None) is not None
            and not z_orders
        ):
            self._overlay_layer_z_orders.pop(key, None)

    def _notify(self, key: str, rect: QRect, *, finished: bool, from_user: bool) -> None:
        if self._harness is None:
            return
        plugin, group = self._harness.plugin_keys.resolve(key)
        if not isinstance(plugin, WidgetPluginBase):
            return
        if from_user:
            plugin.on_view_rect_selection_changed(group, rect)
        if finished:
            plugin.on_view_rect_selection_finished(group, rect)

    def map_to_scene(self, point: QPoint | QPointF) -> QPointF:
        return QPointF(point)

    def map_to_image(self, point: QPoint | QPointF) -> QPointF:
        return QPointF(point)

    def _set_image(self, image: QImage) -> None:
        self._image = image
        self._pixmap = QPixmap.fromImage(image)


class HarnessTimelineProxy:
    def __init__(self, harness: HarnessPluginController | None = None) -> None:
        self.testing = HarnessTesting(self, ["_notches"])
        self._harness = harness
        self._frame_count = 100
        self._mode: Literal["frame", "time"] = "frame"
        self._notches = dict[str, list[tuple[Any, ...]]]()

    @property
    def mode(self) -> Literal["frame", "time"]:
        return self._mode

    def add_notch(
        self,
        plugin: _PluginLike,
        data: Any,
        color: Any = Qt.GlobalColor.black,
        label: str = "",
        notch_id: Any = None,
        *,
        group: str = "",
        seekable: bool = True,
        update: bool = True,
    ) -> None:
        self._notches.setdefault(self._key(plugin, group), []).append((data, color, label, notch_id))

    def discard_notch(
        self, plugin: _PluginLike, data: Any, notch_id: Any = None, *, group: str = "", update: bool = True
    ) -> None:
        key = self._key(plugin, group)
        if key in self._notches:
            self._notches[key] = [n for n in self._notches[key] if (notch_id is not None and n[3] != notch_id)]

    def clear_notches(self, plugin: _PluginLike, *, group: str | None = None, update: bool = True) -> None:
        if group is not None:
            keys = [self._key(plugin, group)]
        else:
            prefix = self._key(plugin)
            keys = [k for k in self._notches if k == prefix or k.startswith(f"{prefix}.")]
        for key in keys:
            self._notches.pop(key, None)

    def _key(self, plugin: _PluginLike, group: str = "") -> str:
        if self._harness is not None:
            return self._harness.plugin_keys.key(plugin, group)
        prefix = plugin.identifier
        return f"{prefix}.{group}" if group else prefix

    def update(self) -> None: ...


class _HarnessPlaybackState:
    def __init__(self) -> None:
        self.current_frame = Frame(0)
        self.is_playing = False


class HarnessPlaybackProxy:
    def __init__(self, harness: HarnessPluginController | None = None) -> None:
        self._harness = harness
        self.fps = Fraction(24, 1)
        self.testing = HarnessTesting(self, ["_state"])
        self._state = _HarnessPlaybackState()
        self.refresh_nodes_count = 0

    def seek(self, frame_or_time: int | timedelta, /) -> bool:
        if self._harness is None:
            return False
        if isinstance(frame_or_time, timedelta):
            frame = self._harness.current_voutput.time_to_frame(frame_or_time)
        else:
            frame = frame_or_time
        self._harness.set_current_frame(int(frame))
        return True

    def refresh_nodes(self) -> None:
        if self._state.is_playing:
            self.refresh_nodes_count += 1


class HarnessPluginController(QObject):
    """
    Formalized test harness satisfying PluginWorkspaceController for testing plugins
    and dock widgets without requiring a heavyweight LoaderWorkspace.
    """

    instances: ClassVar[WeakSet[HarnessPluginController]] = WeakSet()

    statusMessage = Signal(str)
    notificationRequested = Signal(object)  # Notification
    globalSettingsChanged = Signal()
    localSettingsChanged = Signal(str)
    aboutToSaveGlobal = Signal()
    aboutToSaveLocal = Signal(str)

    def __init__(self, qtbot: QtBot, tmp_path: Path | None = None, env: ManagedEnvironment | None = None) -> None:
        super().__init__()
        self._qtbot = qtbot
        self._tmp_path = tmp_path
        self._file_path: Path | None = (tmp_path / "test_script.vpy") if tmp_path else None
        self.env: ManagedEnvironment | None = env
        self._task_scope = TaskScope("harness")
        self._env_scope = self._task_scope.child("env").child("plugins")
        self._ui_scope = self._task_scope.child("ui").child("plugins")

        self._current_frame = Frame(0)
        self._current_tab_index = 0
        self._current_raw_voutput: VideoOutput | None = None
        self._current_voutput: VideoOutputProxy | None = None
        self._voutputs = list[VideoOutputProxy]()
        self._aoutputs = list[AudioOutputProxy]()
        self._current_aoutput: AudioOutputProxy | None = None
        self._busy = False
        self._generation = 0
        self.refused_holds = 0
        self.script_scenes = tuple[ScriptScene, ...]()

        self.destroy_callbacks = CallbackRegistry()
        self.managed_plugins = list[WidgetPluginBase[Any, Any]]()

        self.plugin_keys = _PluginKeyRegistry()
        self._views: dict[int, HarnessGraphicsViewProxy] = {0: HarnessGraphicsViewProxy(self)}
        self.timeline_proxy = HarnessTimelineProxy(self)
        self.playback_proxy = HarnessPlaybackProxy(self)

        self._settings_store = _PluginSettingsStore(lambda: self._file_path)
        self._settings_tracker = _PluginSettingsTracker(self._settings_store)
        self.api = PluginAPI(self)
        # pyrefly: ignore[bad-argument-type]
        register_controller(self.api, self)

        # Wire signals between controller and API
        self.globalSettingsChanged.connect(self.api.globalSettingsChanged)
        self.localSettingsChanged.connect(self.api.localSettingsChanged)
        self.globalSettingsChanged.connect(self._dispatch_global_settings_changed)
        self.localSettingsChanged.connect(self._dispatch_local_settings_changed)
        self.aboutToSaveGlobal.connect(self.api.aboutToSaveGlobal)
        self.aboutToSaveLocal.connect(self.api.aboutToSaveLocal)
        self.api.statusMessage.connect(self.statusMessage)
        self.api.notificationRequested.connect(self.notificationRequested)

        SettingsManager.signals.connect_global_weak(self._on_global_settings_changed)
        SettingsManager.signals.connect_local_weak(self._on_local_settings_changed)
        SettingsManager.signals.connect_about_global_weak(self._on_about_to_save_global)
        SettingsManager.signals.connect_about_local_weak(self._on_about_to_save_local)

        HarnessPluginController.instances.add(self)

    # PluginWorkspaceController properties

    @property
    def file_path(self) -> Path | None:
        return self._file_path

    @property
    def env_scope(self) -> TaskScope:
        return self._env_scope

    @property
    def ui_scope(self) -> TaskScope:
        return self._ui_scope

    @property
    def current_frame(self) -> Frame:
        return self._current_frame

    @property
    def current_time(self) -> Time:
        if self._current_voutput is not None:
            return self._current_voutput.frame_to_time(self._current_frame)
        raise NoCurrentVideoOutputError("No video output is currently available in the test harness.")

    @property
    def current_video_index(self) -> int:
        return self._current_tab_index

    @property
    def current_view_proxy(self) -> HarnessGraphicsViewProxy:
        return self._views.setdefault(self._current_tab_index, HarnessGraphicsViewProxy(self))

    @property
    def view_proxies(self) -> list[HarnessGraphicsViewProxy]:
        return list(self._views.values())

    @property
    def busy(self) -> bool:
        return self._busy

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def voutputs(self) -> list[VideoOutputProxy]:
        return self._voutputs

    @property
    def current_voutput(self) -> VideoOutputProxy:
        if self._current_voutput is not None:
            return replace(self._current_voutput)
        raise NoCurrentVideoOutputError("No video output is currently available in the test harness.")

    @property
    def aoutputs(self) -> list[AudioOutputProxy]:
        return self._aoutputs

    @property
    def current_aoutput(self) -> AudioOutputProxy | None:
        return self._current_aoutput

    @property
    def is_playing(self) -> bool:
        return self.playback_proxy._state.is_playing

    @property
    def settings(self) -> SimpleNamespace:
        return self.api.settings

    # PluginWorkspaceController methods
    def blocker(self, caller: Any = None) -> WorkspaceBlocker:
        return self.api.blocker(caller)

    def create_blocker(self, api: PluginAPI, caller: Any = None) -> WorkspaceBlocker:
        def hold() -> bool:
            if self.refused_holds > 0:
                self.refused_holds -= 1
                return False
            self._busy = True
            return True

        return WorkspaceBlockerImplementation(hold, lambda: setattr(self, "_busy", False))

    def init_view(self, view: Any, plugin: Any = None, refresh: bool = False) -> None: ...

    @contextmanager
    def vs_context(self) -> Generator[None]:
        if self.env is None or self.env.disposed:
            raise RuntimeError("HarnessPluginController requires an active, undisposed ManagedEnvironment.")
        with self.env.use():
            yield

    def register_on_destroy(self, cb: Callable[[], Any]) -> CallbackHandle:
        return self.destroy_callbacks.add(cb)

    def get_local_storage(self, plugin: WidgetPluginBase[Any, Any] | _PluginLike) -> Path | None:
        if self._file_path is None:
            return None
        storage = self._file_path.parent / ".vsview_storage" / plugin.identifier
        storage.mkdir(parents=True, exist_ok=True)
        return storage

    def register_action(
        self,
        action_id: str,
        action: QAction,
        *,
        context: Qt.ShortcutContext = Qt.ShortcutContext.WidgetWithChildrenShortcut,
    ) -> None:
        self.api.register_action(action_id, action, context=context)

    def register_shortcut(
        self,
        action_id: str,
        callback: Callable[[], Any],
        parent: QWidget,
        *,
        context: Qt.ShortcutContext = Qt.ShortcutContext.WidgetWithChildrenShortcut,
    ) -> QShortcut:
        return self.api.register_shortcut(action_id, callback, parent, context=context)

    def get_shortcut_label(self, action_id: str) -> str:
        return self.api.get_shortcut_label(action_id)

    # Settings Delegation to Production _PluginSettingsStore
    def get_settings_proxy(self, plugin: _PluginLike, scope: str) -> Any:
        return self._settings_store.get_proxy(plugin, scope)

    def update_settings(self, plugin: _PluginLike, scope: str, **updates: Any) -> None:
        self._settings_store.update(plugin, scope, **updates)

    # Harness Helpers & State Drivers
    def set_file_path(self, path: Path | None) -> None:
        """Set the script path of the simulated workspace. None simulates a workspace without a file."""
        self._file_path = path

    def create_plugin[T: WidgetPluginBase[Any, Any]](self, plugin_cls: type[T]) -> T:
        """Instantiate a plugin widget, wire it to the harness API, and register it with qtbot."""
        # pyrefly: ignore[bad-argument-type]
        plugin = plugin_cls(None, self.api)
        self._qtbot.addWidget(plugin, before_close_func=lambda _: self._wait_for_background_tasks())

        if hasattr(plugin_cls, "shortcuts"):
            ShortcutManager.register_definitions(plugin_cls.shortcuts)

        self.managed_plugins.append(plugin)
        self._settings_tracker.register(plugin)
        if self._current_voutput is not None:
            with self.vs_context():
                plugin.on_current_voutput_changed(self._current_voutput, self.current_video_index)
        return plugin

    def set_current_voutput(self, voutput: VideoOutput | VideoOutputProxy, tab_index: int = 0) -> VideoOutputProxy:
        """Update active video output and notify all managed plugins."""
        if isinstance(voutput, VideoOutput):
            self._current_raw_voutput = voutput
            proxy = VideoOutputProxy(
                voutput.vs_index,
                voutput.vs_name,
                voutput.vs_output,
                voutput.source_clip,
                voutput.props,
                voutput.framedurs,
                voutput.cum_durations,
                voutput.midpoints,
                voutput.kwargs,
                voutput.info,
                voutput.packer,
            )
        elif isinstance(voutput, VideoOutputProxy):
            self._current_raw_voutput = None
            proxy = voutput
        else:
            raise TypeError(f"Expected VideoOutput or VideoOutputProxy, got {type(voutput).__name__}")

        self._current_tab_index = tab_index
        self._views.setdefault(tab_index, HarnessGraphicsViewProxy(self))
        self._current_voutput = proxy
        if proxy not in self._voutputs:
            self._voutputs.append(proxy)
        self.timeline_proxy._frame_count = proxy.vs_output.clip.num_frames
        self.playback_proxy.fps = proxy.vs_output.clip.fps

        self._update_frame_state(0)

        for plugin in self.managed_plugins:
            plugin.on_current_voutput_changed(proxy, tab_index)
        return proxy

    def set_current_aoutput(self, aoutput: AudioOutput | AudioOutputProxy) -> AudioOutputProxy:
        """Update active audio output and track in harness outputs."""
        if isinstance(aoutput, AudioOutput):
            proxy = AudioOutputProxy(aoutput.vs_index, aoutput.vs_name, aoutput.vs_output, aoutput.kwargs)
        elif isinstance(aoutput, AudioOutputProxy):
            proxy = aoutput
        else:
            raise TypeError(f"Expected AudioOutput or AudioOutputProxy, got {type(aoutput).__name__}")

        self._current_aoutput = proxy
        if proxy not in self._aoutputs:
            self._aoutputs.append(proxy)
        return proxy

    def set_current_frame(self, frame: int) -> None:
        """Update active frame and notify all managed plugins."""
        self._current_frame = Frame(frame)
        self.playback_proxy._state.current_frame = self._current_frame
        self._update_frame_state(frame)
        for plugin in self.managed_plugins:
            plugin.on_current_frame_changed(frame)
        for plugin in self.managed_plugins:
            plugin.on_frame_displayed(frame)

    def on_workspace_loaded(self) -> None:
        """Forward on_workspace_loaded lifecycle event to managed plugins."""
        for plugin in self.managed_plugins:
            plugin.on_workspace_loaded()

    def on_workspace_destroy(self) -> None:
        """Forward on_workspace_destroy lifecycle event to managed plugins."""
        for plugin in self.managed_plugins:
            plugin.on_workspace_destroy()

    on_playback_started = MagicMock()
    on_playback_stopped = MagicMock()
    on_current_frame_changed = MagicMock()
    on_frame_displayed = MagicMock()
    register_plugin_nodes_to_buffer = MagicMock()

    def snapshot_frame_targets(self) -> None:
        return None

    def dispatch_frame_changed(self, n: int, snapshot: Any, plugin_frames: Any = None) -> None:
        self.on_current_frame_changed(n, plugin_frames)

    def destroy(self) -> None:
        """Notify managed plugins and execute all registered destroy callbacks."""
        self._generation += 1
        self.on_workspace_destroy()
        for cb in self.destroy_callbacks.take_all():
            cb()

    def _update_frame_state(self, frame: int) -> None:
        if self._current_voutput is None:
            return

        if frame not in self._current_voutput.props:
            if not isinstance(self._current_voutput.props, MutableMapping):
                raise TypeError(
                    f"current_voutput.props must be a MutableMapping to cache frame properties, "
                    f"got {type(self._current_voutput.props).__name__}"
                )
            f = self._current_voutput.vs_output.clip.get_frame(frame)
            self._current_voutput.props[frame] = dict(f.props)

        if self._current_raw_voutput is not None:
            prepared_clip = getattr(self._current_raw_voutput, "prepared_clip", None)
            if prepared_clip is not None:
                pf = prepared_clip.get_frame(frame)
                qimg = self._current_raw_voutput.packer.frame_to_qimage(pf)
                self.current_view_proxy._set_image(qimg)

    def _wait_for_background_tasks(self) -> None:
        if isinstance(loop := get_loop(), QtEventLoop):
            loop.wait_for_threads(5000)

    def _on_global_settings_changed(self) -> None:
        self.globalSettingsChanged.emit()

    def _on_local_settings_changed(self, path: str) -> None:
        self.localSettingsChanged.emit(path)

    @Slot()
    def _dispatch_global_settings_changed(self) -> None:
        for plugin, changed in self._settings_tracker.collect_global_changes():
            plugin.on_global_settings_changed(changed)

    @Slot(str)
    def _dispatch_local_settings_changed(self, path: str) -> None:
        for plugin, changed in self._settings_tracker.collect_local_changes(path):
            plugin.on_local_settings_changed(changed)

    def _on_about_to_save_global(self) -> None:
        self.aboutToSaveGlobal.emit()

    def _on_about_to_save_local(self, path: str) -> None:
        self.aboutToSaveLocal.emit(path)
