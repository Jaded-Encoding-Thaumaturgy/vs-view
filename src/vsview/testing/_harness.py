from __future__ import annotations

from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from logging import getLogger
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import TYPE_CHECKING, Any, ClassVar, Literal, override
from weakref import WeakSet

import vapoursynth as vs
from jetpytools import KwargsNotNone
from PySide6.QtCore import QEvent, QObject, QPoint, QRect, Qt, Signal, Slot
from PySide6.QtGui import QAction, QContextMenuEvent, QImage, QKeyEvent, QKeySequence, QMouseEvent, QShortcut
from PySide6.QtWidgets import QStackedWidget, QVBoxLayout, QWidget
from shiboken6 import Shiboken
from vsengine import ManagedEnvironment
from vsengine.loops import get_loop

from vsview.api.scening import ScriptScene
from vsview.app.outputs.audio import AudioOutput
from vsview.app.outputs.video import VideoOutput, parse_sar
from vsview.app.packing import Packer
from vsview.app.plugins._controller import WorkspaceBlocker as WorkspaceBlockerImplementation
from vsview.app.plugins._controller import register_controller
from vsview.app.plugins._interface import (
    _find_plugin_for_widget,
    _playback_node_key,
    _plugin_local_storage,
    _PluginFrameTarget,
    _PluginKeyRegistry,
    _PluginLike,
    _PluginSettingsStore,
    _PluginSettingsTracker,
    _view_frame_key,
    _ViewFrameTarget,
)
from vsview.app.plugins.api import NodeProcessor, PluginAPI, PluginGraphicsView, WidgetPluginBase, WorkspaceBlocker
from vsview.app.plugins.contracts import AudioOutputProxy, VideoOutputProxy
from vsview.app.plugins.exceptions import NoCurrentVideoOutputError, NoCurrentViewError, NoEnvironmentError
from vsview.app.settings import SettingsManager
from vsview.app.settings.shortcuts import ShortcutManager
from vsview.app.utils import has_overriding_method
from vsview.app.views.notifications import Notification
from vsview.app.workspace.callbacks import CallbackHandle, CallbackRegistry
from vsview.app.workspace.lifecycle import WorkspaceLifecycle
from vsview.types import Frame, Time
from vsview.vsenv.loop import QtEventLoop, TaskScope

from ._outputs import make_video_output
from ._proxies import HarnessGraphicsViewProxy, HarnessPlaybackProxy, HarnessTimelineProxy

logger = getLogger(__name__)

if TYPE_CHECKING:
    from pytestqt.qtbot import QtBot

    from vsview.app.outputs.buffer import FrameBuffer


class PluginTestHarness(QObject):
    """Lightweight test harness implementing the workspace controller behind `PluginAPI`."""

    instances: ClassVar[WeakSet[PluginTestHarness]] = WeakSet()
    api: PluginAPI
    """The `PluginAPI` instance backed by this harness."""
    visibility_gating: bool
    """When `True`, hooks only dispatch to visible plugins (matching production)."""
    notifications: list[Notification]
    """Recorded notifications emitted through `api.notify(...)`."""
    status_messages: list[str]
    """Recorded status bar messages emitted through `api.statusMessage`."""

    statusMessage = Signal(str)
    notificationRequested = Signal(object)  # Notification
    globalSettingsChanged = Signal()
    localSettingsChanged = Signal(str)
    aboutToSaveGlobal = Signal()
    aboutToSaveLocal = Signal(str)

    def __init__(
        self,
        qtbot: QtBot,
        tmp_path: Path | None = None,
        *,
        env: ManagedEnvironment | None = None,
        env_factory: Callable[[], ManagedEnvironment] | None = None,
        visibility_gating: bool = False,
    ) -> None:
        super().__init__()
        self._qtbot = qtbot
        self._tmp_path = tmp_path
        self._file_path: Path | None = (tmp_path / "test_script.vpy") if tmp_path else None
        self._env: ManagedEnvironment | None = env
        self._env_factory: Callable[[], ManagedEnvironment] | None = env_factory
        self.visibility_gating = visibility_gating

        self._task_scope = TaskScope("harness")
        self._env_scope = self._task_scope.child("env").child("plugins")
        self._ui_scope = self._task_scope.child("ui").child("plugins")

        self._current_frame = Frame(0)
        self._current_tab_index = 0
        self._current_voutput: VideoOutputProxy | None = None
        self._voutputs_by_tab = dict[int, VideoOutputProxy]()
        self._props_by_tab = dict[int, dict[int, Mapping[str, Any]]]()
        self._packed_clips = dict[int, vs.VideoNode | None]()
        self._aoutputs = list[AudioOutputProxy]()
        self._current_aoutput: AudioOutputProxy | None = None
        self._is_playing = False
        self._lifecycle = WorkspaceLifecycle()
        self.refused_holds = 0
        self.script_scenes = tuple[ScriptScene, ...]()

        self.notifications = list[Notification]()
        self.status_messages = list[str]()

        self.destroy_callbacks = CallbackRegistry()
        self.managed_plugins = list[WidgetPluginBase[Any, Any]]()
        self._plugin_containers = list[_PluginHostContainer]()
        self._missed_while_hidden = set[WidgetPluginBase[Any, Any]]()
        self._missed_refresh = set[WidgetPluginBase[Any, Any]]()
        self._playback_nodes = dict[int, dict[str, vs.VideoNode]]()
        self._playback_node_keys = dict[int, dict[str, str]]()

        self.plugin_keys = _PluginKeyRegistry()
        self._views = dict[int, HarnessGraphicsViewProxy]()
        self.timeline_proxy = HarnessTimelineProxy(self)
        self.playback_proxy = HarnessPlaybackProxy(self)

        self._settings_store = _PluginSettingsStore(lambda: self._file_path)
        self._settings_tracker = _PluginSettingsTracker(self._settings_store)
        self.api = PluginAPI(self)
        register_controller(self.api, self)

        self.globalSettingsChanged.connect(self.api.globalSettingsChanged)
        self.localSettingsChanged.connect(self.api.localSettingsChanged)
        self.globalSettingsChanged.connect(self._dispatch_global_settings_changed)
        self.localSettingsChanged.connect(self._dispatch_local_settings_changed)
        self.aboutToSaveGlobal.connect(self.api.aboutToSaveGlobal)
        self.aboutToSaveLocal.connect(self.api.aboutToSaveLocal)
        self.api.statusMessage.connect(self.statusMessage)
        self.api.notificationRequested.connect(self.notificationRequested)
        self.api.statusMessage.connect(self.status_messages.append)
        self.api.notificationRequested.connect(self.notifications.append)

        SettingsManager.signals.connect_global_weak(self._on_global_settings_changed)
        SettingsManager.signals.connect_local_weak(self._on_local_settings_changed)
        SettingsManager.signals.connect_about_global_weak(self._on_about_to_save_global)
        SettingsManager.signals.connect_about_local_weak(self._on_about_to_save_local)

        PluginTestHarness.instances.add(self)

    @property
    def env(self) -> ManagedEnvironment | None:
        """Active VapourSynth `ManagedEnvironment`, lazily created from `env_factory` when available."""
        if self._env is None and self._env_factory is not None:
            self._env = self._env_factory()
        return self._env

    @env.setter
    def env(self, value: ManagedEnvironment | None) -> None:
        self._env = value

    @property
    def file_path(self) -> Path | None:
        """Simulated workspace script path, or `None` for an unsaved workspace."""
        return self._file_path

    @property
    def env_scope(self) -> TaskScope:
        return self._env_scope

    @property
    def ui_scope(self) -> TaskScope:
        return self._ui_scope

    @property
    def current_frame(self) -> Frame:
        """Active frame index of the simulated workspace."""
        return self._current_frame

    @property
    def current_time(self) -> Time:
        """Active timestamp computed from `current_frame` on `current_voutput`."""
        if self._current_voutput is not None:
            return self._current_voutput.frame_to_time(self._current_frame)
        raise NoCurrentVideoOutputError("No video output is currently available in the test harness.")

    @property
    def current_video_index(self) -> int:
        """Active output tab index."""
        return self._current_tab_index

    @property
    def current_view_proxy(self) -> HarnessGraphicsViewProxy:
        if (view := self._views.get(self._current_tab_index)) is None:
            raise NoCurrentViewError("No current view is currently available in the test harness.")
        return view

    @property
    def view_proxies(self) -> list[HarnessGraphicsViewProxy]:
        return list(self._views.values())

    @property
    def busy(self) -> bool:
        """Whether at least one `WorkspaceBlocker` currently holds the workspace."""
        return self._lifecycle.busy

    @property
    def generation(self) -> int:
        """Monotonic workspace generation counter incremented on teardown."""
        return self._lifecycle.generation

    @property
    def voutputs(self) -> list[VideoOutputProxy]:
        """Registered video outputs ordered by tab index."""
        return [self._voutputs_by_tab[k] for k in sorted(self._voutputs_by_tab)]

    @property
    def current_voutput(self) -> VideoOutputProxy:
        """Active video output proxy, or raises `NoCurrentVideoOutputError` when none is loaded."""
        if self._current_voutput is not None:
            return replace(self._current_voutput)
        raise NoCurrentVideoOutputError("No video output is currently available in the test harness.")

    @property
    def aoutputs(self) -> list[AudioOutputProxy]:
        """Registered audio outputs."""
        return list(self._aoutputs)

    @property
    def current_aoutput(self) -> AudioOutputProxy | None:
        """Active audio output proxy, or `None` if no audio output is loaded."""
        return self._current_aoutput

    @property
    def is_playing(self) -> bool:
        """Whether playback mode is currently active."""
        return self._is_playing

    @property
    def settings(self) -> SimpleNamespace:
        return self.api.settings

    def create_blocker(self, api: PluginAPI, caller: WidgetPluginBase[Any, Any] | None = None) -> WorkspaceBlocker:
        target: QObject = caller if caller is not None else api

        def hold() -> bool:
            if self.refused_holds > 0:
                self.refused_holds -= 1
                return False
            return self._lifecycle.try_hold(target)

        return WorkspaceBlockerImplementation(hold, lambda: self._lifecycle.release_hold(target))

    def refuse_next_blocker(self, count: int = 1) -> None:
        """Cause the next `count` `api.blocker().acquire()` / `with api.blocker():` calls to fail."""
        self.refused_holds += count

    @contextmanager
    def vs_context(self) -> Generator[None]:
        """Enter the active VapourSynth environment, raising `NoEnvironmentError` if unavailable."""
        env = self.env
        if env is None or env.disposed:
            raise NoEnvironmentError("PluginTestHarness has no active, undisposed ManagedEnvironment.")
        with env.use():
            yield

    def register_on_destroy(self, cb: Callable[[], Any]) -> CallbackHandle:
        """Register a callback to execute during `destroy()` inside `vs_context()`."""
        return self.destroy_callbacks.add(cb)

    def get_local_storage(self, plugin: WidgetPluginBase[Any, Any] | _PluginLike) -> Path | None:
        """Return the sandboxed per-script storage directory for `plugin`, or `None` if unsaved."""
        return _plugin_local_storage(self._file_path, plugin)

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

    def get_shortcut_key_sequence(self, action_id: str) -> QKeySequence:
        return self.api.get_shortcut_key_sequence(action_id)

    def get_shortcut_label(self, action_id: str) -> str:
        return self.api.get_shortcut_label(action_id)

    def get_settings_proxy(self, plugin: _PluginLike, scope: str) -> Any:
        return self._settings_store.get_proxy(plugin, scope)

    def update_settings(self, plugin: _PluginLike, scope: str, **updates: Any) -> None:
        self._settings_store.update(plugin, scope, **updates)

    def set_file_path(self, path: Path | None) -> None:
        """Set the script path of the simulated workspace. `None` simulates an unsaved workspace."""
        self._file_path = path

    def set_script_scenes(self, scenes: Sequence[ScriptScene]) -> None:
        """Populate `api.script_scenes` for the simulated workspace."""
        self.script_scenes = tuple(scenes)

    def ensure_view(self, tab_index: int = 0, *, size: tuple[int, int] | None = (64, 64)) -> HarnessGraphicsViewProxy:
        """
        Ensure a `HarnessGraphicsViewProxy` exists for `tab_index` without loading a VapourSynth clip.

        Useful for pure-UI tests that exercise view overlays, rect selections, or cursors in VS-free mode.
        When `size` is provided and the view has a null pixmap, initializes a black `QImage` of that size.
        """
        view = self._views.setdefault(tab_index, HarnessGraphicsViewProxy(self))
        if size is not None and view.pixmap.isNull():
            img = QImage(size[0], size[1], QImage.Format.Format_RGB888)
            img.fill(Qt.GlobalColor.black)
            view.set_image(img)
        return view

    def set_playing(self, playing: bool) -> None:
        """Set the harness playback flag directly without emitting playback hooks."""
        self._is_playing = playing

    def set_timeline_mode(self, mode: Literal["frame", "time"]) -> None:
        """Set the timeline display mode (`"frame"` or `"time"`)."""
        self.timeline_proxy._set_mode(mode)

    def set_cursor_pos(self, pos: QPoint) -> None:
        """Set the active view's viewport cursor position in viewport coordinates."""
        self.current_view_proxy.viewport._set_cursor_pos(pos)

    def create_plugin[T: WidgetPluginBase[Any, Any]](
        self,
        plugin_cls: type[T],
        *,
        show: bool = False,
        parent: QWidget | None = None,
    ) -> T:
        """
        Instantiate a `WidgetPluginBase` subclass wired to this harness and managed by `qtbot`.

        Registers `plugin_cls.shortcuts` before instantiation and enters `vs_context` when an
        active VapourSynth environment is available. When `show=True`, displays the widget
        before delivering the initial output.
        """
        if hasattr(plugin_cls, "shortcuts"):
            ShortcutManager.register_definitions(plugin_cls.shortcuts)

        owns_container = parent is None
        host: QWidget
        if owns_container:
            container = _PluginHostContainer()
            self._plugin_containers.append(container)
            self._qtbot.addWidget(container, before_close_func=lambda _: self._wait_for_background_tasks())
            host = container
        else:
            host = parent

        with self._optional_vs_context():
            plugin = plugin_cls(host, self.api)

        if owns_container and isinstance(host, _PluginHostContainer):
            host.attach(plugin)

        if show:
            plugin.show()
            if owns_container:
                host.show()
        else:
            plugin.hide()

        self.managed_plugins.append(plugin)
        self._settings_tracker.register(plugin)

        if self._current_voutput is not None:
            self._init_plugin(plugin)

        return plugin

    def create_node_processor[T: NodeProcessor[Any, Any, Any]](self, processor_cls: type[T]) -> T:
        """Instantiate a `NodeProcessor` subclass wired to this harness's `PluginAPI`."""
        if hasattr(processor_cls, "shortcuts"):
            ShortcutManager.register_definitions(processor_cls.shortcuts)
        with self._optional_vs_context():
            return processor_cls(self.api)

    def show_plugin(self, plugin: WidgetPluginBase[Any, Any]) -> None:
        """Show `plugin` and replay `on_current_voutput_changed` / `init_view` when an output is loaded."""
        if not Shiboken.isValid(plugin):
            return
        if (
            (parent := plugin.parentWidget()) is not None
            and isinstance(parent, _PluginHostContainer)
            and not parent.isVisible()
        ):
            parent.show()
        plugin.show()
        if self._current_voutput is not None:
            refresh = plugin in self._missed_refresh
            self._missed_while_hidden.discard(plugin)
            self._missed_refresh.discard(plugin)
            self._init_plugin(plugin, refresh=refresh)

    def hide_plugin(self, plugin: WidgetPluginBase[Any, Any]) -> None:
        """Hide `plugin`, mark it for replay on show, and invoke `plugin.on_hide()`."""
        if not Shiboken.isValid(plugin):
            return
        was_visible = plugin.isVisible()
        plugin.hide()
        self._missed_while_hidden.add(plugin)
        if not self.visibility_gating or was_visible:
            plugin.on_hide()

    def set_clip(
        self,
        clip: vs.VideoNode,
        *,
        index: int = 0,
        tab_index: int | None = None,
        name: str | None = None,
        framedurs: Sequence[float] | None = None,
        kwargs: Mapping[str, Any] | None = None,
        packer: Packer | None = None,
    ) -> VideoOutputProxy:
        """Wrap `clip` into a `VideoOutputProxy` and set it as the active video output."""
        with self._optional_vs_context():
            proxy = make_video_output(
                clip,
                index=index,
                name=name,
                framedurs=framedurs,
                kwargs=kwargs,
                packer=packer,
            )
        return self.set_voutput(proxy, tab_index=index if tab_index is None else tab_index)

    def set_voutput(self, voutput: VideoOutput | VideoOutputProxy, tab_index: int = 0) -> VideoOutputProxy:
        """Update the active video output and notify all managed plugins and `PluginGraphicsView`s."""
        packed_clip: vs.VideoNode | None = None
        if isinstance(voutput, VideoOutput):
            proxy = voutput.to_proxy()
            packed_clip = getattr(voutput, "prepared_clip", None)
        elif isinstance(voutput, VideoOutputProxy):
            proxy = voutput
        else:
            raise TypeError(f"Expected VideoOutput or VideoOutputProxy, got {type(voutput).__name__}")

        props_cache: dict[int, Mapping[str, Any]] = {
            frame: (frame_props if isinstance(frame_props, MappingProxyType) else MappingProxyType(frame_props))
            for frame, frame_props in proxy.props.items()
        }
        proxy = replace(proxy, props=MappingProxyType(props_cache))

        if packed_clip is None:
            packed_clip = self._try_pack_clip(proxy)

        return self._activate_output(
            tab_index, proxy, 0, props_cache=props_cache, packed_clip=packed_clip, replace_tab=True
        )

    def switch_output(self, tab_index: int) -> VideoOutputProxy:
        """Switch to a previously registered output tab, reusing cached nodes and clamping the active frame."""
        if tab_index not in self._voutputs_by_tab:
            raise KeyError(f"No video output registered at tab index {tab_index}")

        proxy = self._voutputs_by_tab[tab_index]
        target_frame = min(int(self._current_frame), max(proxy.vs_output.clip.num_frames - 1, 0))
        return self._activate_output(tab_index, proxy, target_frame)

    def set_aoutput(self, aoutput: AudioOutput | AudioOutputProxy) -> AudioOutputProxy:
        """Update the active audio output and track it in `aoutputs`."""
        if isinstance(aoutput, AudioOutput):
            proxy = aoutput.to_proxy()
        elif isinstance(aoutput, AudioOutputProxy):
            proxy = aoutput
        else:
            raise TypeError(f"Expected AudioOutput or AudioOutputProxy, got {type(aoutput).__name__}")

        self._current_aoutput = proxy
        for i, existing in enumerate(self._aoutputs):
            if existing.vs_index == proxy.vs_index:
                self._aoutputs[i] = proxy
                break
        else:
            self._aoutputs.append(proxy)
        return proxy

    def set_frame(self, frame: int) -> None:
        """Seek to `frame`, update frame props and view image, and notify plugins and `PluginGraphicsView`s."""
        self._update_frame_state(frame)
        self._current_frame = Frame(frame)
        self.on_current_frame_changed(frame)
        self.on_frame_displayed(frame)

    def start_playback(self) -> None:
        """Enter playback mode, collect `get_playback_nodes()`, and invoke `on_playback_started`."""
        self._is_playing = True
        self._collect_all_playback_nodes()
        for plugin in self._dispatchable_plugins():
            plugin.on_playback_started()

    def stop_playback(self) -> None:
        """Leave playback mode, clear collected playback nodes, and invoke `on_playback_stopped`."""
        self._is_playing = False
        self._playback_nodes.clear()
        self._playback_node_keys.clear()
        for plugin in self._dispatchable_plugins():
            plugin.on_playback_stopped()

    def step_playback_frame(self, frame: int) -> None:
        """
        Advance one playback frame: evaluate collected `get_playback_nodes()` and `PluginGraphicsView`
        nodes for `frame`, dispatch `on_playback_frame` / `on_current_frame_changed`, and close all frames.
        """
        self._update_frame_state(frame)
        self._current_frame = Frame(frame)

        targets = self.snapshot_frame_targets()
        plugin_frames = dict[str, vs.VideoFrame]()

        def add_frames(key_map: dict[str, str], node: vs.VideoNode) -> None:
            try:
                vf = node.get_frame(frame)
            except vs.Error:
                logger.warning(
                    "Playback node %r for plugin %r failed at frame %d",
                    user_key,
                    plugin.identifier,
                    frame,
                )
                return
            frame_stack.push(vf)
            plugin_frames[key_map[user_key]] = vf

        with ExitStack() as frame_stack:
            for plugin in self._dispatchable_plugins():
                key_map = self._playback_node_keys.get(id(plugin))
                nodes = self._playback_nodes.get(id(plugin))
                if key_map and nodes:
                    for user_key, node in nodes.items():
                        if 0 <= frame < node.num_frames:
                            add_frames(key_map, node)
                for view in self._dispatchable_views(plugin):
                    if (
                        view.current_tab != -1
                        and (node := view.outputs.get(view.current_tab)) is not None
                        and 0 <= frame < node.num_frames
                    ):
                        vf = node.get_frame(frame)
                        frame_stack.push(vf)
                        plugin_frames[_view_frame_key(plugin, view)] = vf

            self.dispatch_frame_changed(frame, targets, plugin_frames)

    def emit_global_settings_changed(self) -> None:
        """Trigger `SettingsManager.signals.globalChanged` to notify plugins of global setting edits."""
        SettingsManager.signals.globalChanged.emit()

    def emit_local_settings_changed(self, path: str | Path | None = None) -> None:
        """Trigger `SettingsManager.signals.localChanged` for the active script (or `path`)."""
        if path is not None:
            resolved = str(path)
        elif self._file_path is not None:
            resolved = str(SettingsManager.local_settings_path(self._file_path))
        else:
            raise ValueError("Cannot emit local settings changed without a file path.")
        SettingsManager.signals.localChanged.emit(resolved)

    def init_view(
        self,
        view: PluginGraphicsView,
        plugin: WidgetPluginBase[Any, Any] | None = None,
        refresh: bool = False,
    ) -> None:
        """Initialize or refresh a `PluginGraphicsView` synchronously with deterministic frame rendering."""
        if not Shiboken.isValid(view):
            return
        if plugin is None and (plugin := _find_plugin_for_widget(view)) is None:
            return
        if self._current_voutput is None:
            return
        if not self._is_dispatchable(plugin):
            if refresh:
                self._missed_refresh.add(plugin)
            return

        tab_index = self._current_tab_index
        current_frame = int(self._current_frame)
        image_changed = view.current_tab != tab_index or view.last_frame != current_frame
        view.current_tab = tab_index
        view.last_frame = current_frame

        if refresh:
            view.outputs.clear()

        with self._optional_vs_context():
            if tab_index not in view.outputs:
                node = view.get_node(self.current_voutput.vs_output.clip)
                view.outputs[tab_index] = self.current_voutput.packer_sdr.pack_clip(node)

        view.on_current_voutput_changed(self.current_voutput, tab_index)

        if view.pixmap_item.pixmap().isNull() or image_changed or refresh:
            with view.outputs[tab_index].get_frame(current_frame) as frame:
                view.on_current_frame_changed(current_frame, frame)

        view.update_scene_rect()
        view.set_autofit(view.autofit)

    def reset_viewport_cursor(self) -> None:
        for view in self._views.values():
            view.viewport._reset_cursor()

    def on_workspace_loaded(self) -> None:
        """Forward `on_workspace_loaded` lifecycle event to managed plugins."""
        for plugin in self._alive_plugins():
            plugin.on_workspace_loaded()

    def on_workspace_destroy(self) -> None:
        """Forward `on_workspace_destroy` lifecycle event to managed plugins."""
        for plugin in self._alive_plugins():
            plugin.on_workspace_destroy()

    def on_playback_started(self) -> None:
        self.start_playback()

    def on_playback_stopped(self) -> None:
        self.stop_playback()

    def register_plugin_nodes_to_buffer(self, buffer: FrameBuffer) -> None:
        self._collect_all_playback_nodes()

        for plugin in self._dispatchable_plugins():
            for view in self._dispatchable_views(plugin):
                if view.current_tab in view.outputs:
                    buffer.register_plugin_node(_view_frame_key(plugin, view), view.outputs[view.current_tab])

            if (nodes := self._playback_nodes.get(id(plugin))) and (
                key_map := self._playback_node_keys.get(id(plugin))
            ):
                for key, node in nodes.items():
                    buffer.register_plugin_node(key_map[key], node, allow_shorter=True)

    def snapshot_frame_targets(self) -> tuple[_PluginFrameTarget, ...]:
        targets = list[_PluginFrameTarget]()
        for plugin in self._dispatchable_plugins():
            views = list[_ViewFrameTarget]()
            for view in self._dispatchable_views(plugin):
                if view.current_tab != -1 and (node := view.outputs.get(view.current_tab)) is not None:
                    views.append(_ViewFrameTarget(_view_frame_key(plugin, view), view, node))

            key_map = self._playback_node_keys.get(id(plugin))
            targets.append(
                _PluginFrameTarget(
                    plugin=plugin,
                    playback_key_map=dict(key_map) if key_map is not None else None,
                    views=tuple(views),
                )
            )
        return tuple(targets)

    def dispatch_frame_changed(
        self,
        n: int,
        targets: tuple[_PluginFrameTarget, ...],
        plugin_frames: dict[str, vs.VideoFrame] | None = None,
    ) -> None:
        for target in targets:
            plugin = target.plugin
            if not Shiboken.isValid(plugin):
                continue
            if plugin_frames is not None and target.playback_key_map is not None:
                scoped = {
                    user_key: plugin_frames[buf_key]
                    for user_key, buf_key in target.playback_key_map.items()
                    if buf_key in plugin_frames
                }
                plugin.on_playback_frame(n, scoped)
            else:
                plugin.on_current_frame_changed(n)

            for view_target in target.views:
                if not Shiboken.isValid(view_target.view):
                    continue
                if plugin_frames is not None:
                    if (view_frame := plugin_frames.get(view_target.view_key)) is not None:
                        view_target.view.last_frame = n
                        view_target.view.on_current_frame_changed(n, view_frame)
                else:
                    view_target.view.last_frame = n
                    with view_target.node.get_frame(n) as frame:
                        view_target.view.on_current_frame_changed(n, frame)

    def on_current_frame_changed(self, n: int, plugin_frames: dict[str, vs.VideoFrame] | None = None) -> None:
        self.dispatch_frame_changed(n, self.snapshot_frame_targets(), plugin_frames)

    def on_frame_displayed(self, n: int) -> None:
        for plugin in self._dispatchable_plugins():
            plugin.on_frame_displayed(n)

    @Slot(QContextMenuEvent)
    def on_view_context_menu(self, event: QContextMenuEvent) -> None:
        self._dispatch_view_event("on_view_context_menu", event)

    @Slot(QMouseEvent)
    def on_view_mouse_moved(self, event: QMouseEvent) -> None:
        self._dispatch_view_event("on_view_mouse_moved", event)

    @Slot(QMouseEvent)
    def on_view_mouse_pressed(self, event: QMouseEvent) -> None:
        self._dispatch_view_event("on_view_mouse_pressed", event)

    @Slot(QMouseEvent)
    def on_view_mouse_released(self, event: QMouseEvent) -> None:
        self._dispatch_view_event("on_view_mouse_released", event)

    @Slot(str, QRect, bool)
    def on_view_rect_selection_changed(self, identifier: str, rect: QRect, from_user: bool) -> None:
        if from_user:
            self._dispatch_rect_selection("on_view_rect_selection_changed", identifier, rect)

    @Slot(str, QRect)
    def on_view_rect_selection_finished(self, identifier: str, rect: QRect) -> None:
        self._dispatch_rect_selection("on_view_rect_selection_finished", identifier, rect)

    @Slot(QKeyEvent)
    def on_view_key_press(self, event: QKeyEvent) -> None:
        self._dispatch_view_event("on_view_key_press", event)

    @Slot(QKeyEvent)
    def on_view_key_release(self, event: QKeyEvent) -> None:
        self._dispatch_view_event("on_view_key_release", event)

    def destroy(self) -> None:
        """
        Idempotently tear down the harness: stop playback, wait for background tasks, notify plugins,
        run registered destroy callbacks inside `vs_context` (awaiting any returned futures), and release VS outputs.
        """
        if self._lifecycle.begin_close() is None:
            return

        first_exc: BaseException | None = None
        try:
            if self._is_playing:
                self.stop_playback()

            self._wait_for_background_tasks()
            self.on_workspace_destroy()

            pending_futures = list[Future[Any]]()
            with self._optional_vs_context():
                for cb in self.destroy_callbacks.take_all():
                    try:
                        res = cb()
                    except Exception as exc:
                        if first_exc is None:
                            first_exc = exc
                        logger.exception("Error in harness destroy callback %r", cb)
                        continue
                    if isinstance(res, Future):
                        pending_futures.append(res)
                    elif isinstance(res, Iterable):
                        pending_futures.extend(f for f in res if isinstance(f, Future))

            for fut in pending_futures:
                try:
                    fut.result(timeout=5.0)
                except Exception as exc:
                    if first_exc is None:
                        first_exc = exc
                    logger.exception("Error awaiting harness destroy future")
        finally:
            self._playback_nodes.clear()
            self._playback_node_keys.clear()
            self._current_voutput = None
            self._voutputs_by_tab.clear()
            self._props_by_tab.clear()
            self._packed_clips.clear()
            self._aoutputs.clear()
            self._current_aoutput = None
            self._lifecycle.mark_closed()

        if first_exc is not None:
            raise first_exc

    def _activate_output(
        self,
        tab_index: int,
        proxy: VideoOutputProxy,
        target_frame: int,
        *,
        props_cache: dict[int, Mapping[str, Any]] | None = None,
        packed_clip: vs.VideoNode | None = None,
        replace_tab: bool = False,
    ) -> VideoOutputProxy:
        if self._is_playing:
            self.stop_playback()

        self.reset_viewport_cursor()

        self._current_tab_index = tab_index
        self._views.setdefault(tab_index, HarnessGraphicsViewProxy(self))
        self._current_voutput = proxy
        if replace_tab:
            self._voutputs_by_tab[tab_index] = proxy
            if props_cache is not None:
                self._props_by_tab[tab_index] = props_cache
            self._packed_clips[tab_index] = packed_clip

        self.timeline_proxy._frame_count = proxy.vs_output.clip.num_frames
        self._current_frame = Frame(target_frame)

        self._update_frame_state(target_frame)

        for plugin in self._alive_plugins():
            if replace_tab:
                for view in plugin.findChildren(PluginGraphicsView):
                    if Shiboken.isValid(view):
                        view.outputs.pop(tab_index, None)
                        if view.current_tab == tab_index:
                            view.current_tab = -1
            self._init_plugin(plugin, refresh=False)

        return self._voutputs_by_tab[tab_index]

    def _dispatch_view_event(self, method_name: str, event: QEvent) -> None:
        for plugin in self._dispatchable_plugins():
            if has_overriding_method(WidgetPluginBase, plugin, method_name):
                getattr(plugin, method_name)(event)

    def _dispatch_rect_selection(self, method_name: str, identifier: str, rect: QRect) -> None:
        plugin, group = self.plugin_keys.resolve(identifier)
        if not isinstance(plugin, WidgetPluginBase) or not self._is_dispatchable(plugin):
            return
        if has_overriding_method(WidgetPluginBase, plugin, method_name):
            getattr(plugin, method_name)(group, rect)

    def _init_plugin(self, plugin: WidgetPluginBase[Any, Any], *, refresh: bool = False) -> None:
        if self._current_voutput is None:
            return
        if not self._is_dispatchable(plugin):
            self._missed_while_hidden.add(plugin)
            if refresh:
                self._missed_refresh.add(plugin)
            return

        plugin.on_current_voutput_changed(self.current_voutput, self._current_tab_index)

        for view in self._dispatchable_views(plugin):
            self.init_view(view, plugin, refresh=refresh)

    def _dispatchable_plugins(self) -> list[WidgetPluginBase[Any, Any]]:
        return [p for p in self._alive_plugins() if self._is_dispatchable(p)]

    def _alive_plugins(self) -> list[WidgetPluginBase[Any, Any]]:
        self.managed_plugins = [p for p in self.managed_plugins if Shiboken.isValid(p)]
        return list(self.managed_plugins)

    def _is_dispatchable(self, plugin: WidgetPluginBase[Any, Any]) -> bool:
        if not Shiboken.isValid(plugin):
            return False
        if not self.visibility_gating:
            return True
        return plugin.isVisible()

    def _dispatchable_views(self, plugin: WidgetPluginBase[Any, Any]) -> list[PluginGraphicsView]:
        views = plugin.findChildren(PluginGraphicsView)
        if self.visibility_gating or plugin.isVisible():
            return [v for v in views if v.isVisible()]
        return [v for v in views if self._is_view_active_within_plugin(v, plugin)]

    @staticmethod
    def _is_view_active_within_plugin(view: PluginGraphicsView, plugin: WidgetPluginBase[Any, Any]) -> bool:
        current: QObject | None = view
        while current is not None and current is not plugin:
            if isinstance(current, QWidget) and current.isHidden():
                return False
            parent = current.parent()
            # QTabWidget hosts its pages inside an internal QStackedWidget (qt_tabwidget_stackedwidget),
            # so checking QStackedWidget gates both plain stacked widgets and tab widgets.
            if isinstance(parent, QStackedWidget) and parent.currentWidget() is not current:
                return False
            current = parent
        return True

    def _collect_all_playback_nodes(self) -> None:
        self._playback_nodes.clear()
        self._playback_node_keys.clear()
        for plugin in self._dispatchable_plugins():
            if nodes := dict(plugin.get_playback_nodes()):
                self._playback_nodes[id(plugin)] = nodes
                self._playback_node_keys[id(plugin)] = {key: _playback_node_key(plugin, key) for key in nodes}

    def _try_pack_clip(self, proxy: VideoOutputProxy) -> vs.VideoNode | None:
        clip = proxy.vs_output.clip
        if clip.format.id == vs.GRAY32:
            return clip
        try:
            with self._optional_vs_context():
                return proxy.packer.pack_clip(
                    clip,
                    proxy.vs_output.alpha,
                    **KwargsNotNone(transfer=proxy.kwargs.get("transfer"), primaries=proxy.kwargs.get("primaries")),
                )
        except vs.Error as exc:
            logger.warning("Failed to pack clip %r in PluginTestHarness: %s", proxy.vs_name, exc)
            return None

    def _update_frame_state(self, frame: int) -> None:
        if self._current_voutput is None:
            return

        props = self._props_by_tab[self._current_tab_index]

        if frame not in props:
            with self._current_voutput.vs_output.clip.get_frame(frame) as f:
                props[frame] = MappingProxyType(f.props.copy())

        frame_props = props.get(frame)
        if frame_props:
            sar = parse_sar(frame_props)
            if self._current_voutput.info.sar != sar:
                updated = replace(self._current_voutput, info=self._current_voutput.info._replace(sar=sar))
                self._current_voutput = updated
                self._voutputs_by_tab[self._current_tab_index] = updated

        packed_clip = self._packed_clips.get(self._current_tab_index)
        if packed_clip is not None:
            try:
                with packed_clip.get_frame(frame) as pf:
                    qimg = self._current_voutput.packer.frame_to_qimage(pf)
                    self.current_view_proxy.set_image(qimg)
            except vs.Error as exc:
                logger.warning(
                    "Failed to render packed frame %d for %r in PluginTestHarness: %s",
                    frame,
                    self._current_voutput.vs_name,
                    exc,
                )
                self._packed_clips[self._current_tab_index] = None
                self.current_view_proxy.set_image(QImage())

    @contextmanager
    def _optional_vs_context(self) -> Generator[None]:
        env = self.env
        if env is not None and not env.disposed:
            with env.use():
                yield
        else:
            yield

    def _wait_for_background_tasks(self) -> None:
        if isinstance(loop := get_loop(), QtEventLoop):
            loop.wait_for_threads(5000)

    def _on_global_settings_changed(self) -> None:
        self.globalSettingsChanged.emit()

    def _on_local_settings_changed(self, path: str) -> None:
        self.localSettingsChanged.emit(path)

    @Slot()
    def _dispatch_global_settings_changed(self) -> None:
        if self._lifecycle.closing:
            return
        for plugin, changed in self._settings_tracker.collect_global_changes():
            plugin.on_global_settings_changed(changed)

    @Slot(str)
    def _dispatch_local_settings_changed(self, path: str) -> None:
        if self._lifecycle.closing:
            return
        for plugin, changed in self._settings_tracker.collect_local_changes(path):
            plugin.on_local_settings_changed(changed)

    def _on_about_to_save_global(self) -> None:
        self.aboutToSaveGlobal.emit()

    def _on_about_to_save_local(self, path: str) -> None:
        self.aboutToSaveLocal.emit(path)


class _PluginHostContainer(QWidget):
    """Host parent widget for `create_plugin` that mirrors direct `plugin.show()` calls."""

    def __init__(self) -> None:
        super().__init__()
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

    def attach(self, plugin: QWidget) -> None:
        if (layout := self.layout()) is not None:
            layout.addWidget(plugin)
        plugin.installEventFilter(self)

    @override
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.ShowToParent and not self.isVisible():
            self.show()
        return super().eventFilter(watched, event)
