"""
Plugin API for VSView.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Generator, Hashable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import Future
from contextlib import contextmanager
from datetime import timedelta
from logging import getLogger
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import TYPE_CHECKING, Any, ClassVar, Generic, Literal, Protocol, Self, TypeVar, cast, runtime_checkable

import vapoursynth as vs
from jetpytools import copy_signature
from pydantic import BaseModel
from PySide6.QtCore import QObject, QPoint, QPointF, QRect, Qt, Signal
from PySide6.QtGui import (
    QAction,
    QColor,
    QContextMenuEvent,
    QCursor,
    QImage,
    QKeyEvent,
    QKeySequence,
    QMouseEvent,
    QPixmap,
    QRgba64,
    QShortcut,
)
from PySide6.QtWidgets import QGraphicsView, QWidget

from vsview.app.settings import SettingsManager, ShortcutManager
from vsview.app.settings.action import ActionDefinition
from vsview.app.views.notifications import Notification
from vsview.app.views.video import BaseGraphicsView, CompMode
from vsview.types import Frame, Time
from vsview.vsenv.loop import TaskScope, run_in_loop

from ._controller import get_controller as _get_controller
from ._interface import (
    _ACTION_SPEC_ATTR,
    _ActionSpec,
    _bind_plugin_shortcuts,
    _GraphicsViewProxy,
    _PlaybackProxy,
    _PluginBaseMeta,
    _PluginLike,
    _PluginSecrets,
    _TimelineProxy,
    _ViewportProxy,
)
from .contracts import AudioOutputProxy, VideoOutputProxy
from .exceptions import NoCurrentVideoOutputError

if TYPE_CHECKING:
    from vsview.api.scening import ScriptScene
    from vsview.app.workspace.callbacks import CallbackHandle

logger = getLogger(__name__)


class GraphicsViewProxy(_GraphicsViewProxy):
    """
    Proxy for a graphics view associated with an active video tab.

    Instances are transient and scoped to the currently active tab.
    Do not cache `api.current_view` across tab switches, always query it fresh.
    """

    @property
    def pixmap(self) -> QPixmap:
        """Return the pixmap (implicitly shared). Must be called on the main GUI thread."""
        return self.__view.pixmap_item.pixmap()

    @property
    def image(self) -> QImage:
        """
        Return a copy of the image.

        Must be called on the main GUI thread because it accesses the underlying QGraphicsPixmapItem.
        """
        return self.__view.pixmap_item.pixmap().toImage()

    @property
    def cursor_pos(self) -> QPointF:
        """
        Return the current cursor position in scene coordinates (floating-point).

        To map to source image pixel coordinates, use `map_to_image(self.viewport.cursor_pos)`.
        """
        return self.map_to_scene(self.viewport.cursor_pos)

    def add_rect_selection(
        self,
        plugin: _PluginLike,
        rect: QRect,
        group: str = "",
        color: Qt.GlobalColor | QColor | QRgba64 | str | int = "#FFD64F",
        width: int | None = None,
        rect_id: Hashable | None = None,
        editable: bool = False,
        finished: bool = False,
        shade: bool = True,
    ) -> Hashable:
        """
        Add (or replace) a rect selection overlay of the given plugin on the current view,
        in source image pixel coordinates.

        Must be called on the main GUI thread.

        Args:
            plugin: The plugin instance owning the selection.
            rect: The bounding QRect, clamped to the image bounds.
                An empty QRect removes the selection with the resulting ID instead.
            group: An optional sub-group name within the plugin's namespace.
            color: The outline color of the selection, or None to follow the overlay default outline color.
            width: The outline width in pixels, or None to follow the overlay default outline width.
            rect_id: An optional hashable ID to uniquely identify this selection within the sub-group.
                Defaults to a hash of the namespaced key and the clamped rect, so discarding with either
                the original or the clamped rect matches.
            editable: If True, make this selection the one enabled for mouse editing (create/move/resize).
                Only one selection can be enabled at a time; enabling this one disables the previous.
            finished: If True, also triggers the `on_view_rect_selection_finished` hook.
            shade: If True, darken the image area outside the selection.

        Returns:
            The ID of the selection, to pass to `discard_rect_selection` and `set_rect_selection_editable`.

        """
        key = _get_controller(plugin.api).plugin_keys.key(plugin, group)
        return self.__view.add_rect_selection(
            key,
            rect,
            color=color,
            width=width,
            rect_id=rect_id,
            editable=editable,
            finished=finished,
            shade=shade,
        )

    def set_rect_selection_editable(
        self,
        plugin: _PluginLike,
        rect_id: Hashable,
        editable: bool,
        group: str = "",
    ) -> None:
        """
        Enable or disable mouse editing (create/move/resize drags, handles) of one of the plugin's rect selections.

        Only one rect selection can be enabled at a time app-wide.
        Enabling one disables the previously enabled one.

        Must be called on the main GUI thread.

        Args:
            plugin: The plugin instance owning the selection.
            rect_id: The ID returned by `add_rect_selection`.
            editable: Whether to enable mouse editing of this selection.
            group: The sub-group the selection belongs to.
        """
        key = _get_controller(plugin.api).plugin_keys.key(plugin, group)
        self.__view.set_rect_selection_editable(key, rect_id, editable)

    def discard_rect_selection(
        self,
        plugin: _PluginLike,
        rect: QRect,
        rect_id: Hashable | None = None,
        group: str = "",
    ) -> None:
        """
        Remove a specific rect selection owned by the given plugin.

        Must be called on the main GUI thread.

        Args:
            plugin: The plugin instance owning the selection.
            rect: The rect passed to `add_rect_selection`.
            rect_id: The ID returned by `add_rect_selection`, if one was supplied there.
            group: The sub-group the selection belongs to.
        """
        key = _get_controller(plugin.api).plugin_keys.key(plugin, group)
        self.__view.discard_rect_selection(key, rect, rect_id)

    def clear_rect_selections(self, plugin: _PluginLike, group: str | None = None) -> None:
        """
        Clear rect selections owned by the given plugin.

        Must be called on the main GUI thread.

        Args:
            plugin: The plugin instance owning the selections.
            group: Clear only this sub-group, or all of the plugin's sub-groups when None.
        """
        registry = _get_controller(plugin.api).plugin_keys
        if group is not None:
            self.__view.clear_rect_selections(registry.key(plugin, group))
        else:
            prefix = registry.prefix(plugin)
            keys = [k for k in self.__view.rect_selections if k == prefix or k.startswith(f"{prefix}.")]
            self.__view.clear_rect_selections(keys)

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
        """
        Add (or replace) an overlay layer of the given plugin on the current view,
        drawn on top of the current frame.

        Must be called on the main GUI thread.

        Args:
            plugin: The plugin instance owning the layer.
            layer_id: A hashable ID uniquely identifying this layer within the sub-group.
            image: The overlay image. A null image removes the layer instead.
            rect: The clipping rect in **source image pixel coordinates**, clamped to the image bounds.
                An empty QRect removes the layer instead.
            opacity: The layer opacity, clamped to [0, 1].
            blend_mode: The composition mode used to blend the layer with the content below it.
            group: An optional sub-group name within the plugin's namespace.
            z_order: Stacking order of the layer. Higher values are painted on top; equal values
                keep their insertion order.
        """
        key = _get_controller(plugin.api).plugin_keys.key(plugin, group)
        pixmap = image if isinstance(image, QPixmap) else QPixmap.fromImage(image)
        self.__view.set_overlay_layer(key, layer_id, pixmap, rect, opacity, blend_mode, z_order)

    def remove_overlay_layer(self, plugin: _PluginLike, layer_id: Hashable, group: str = "") -> None:
        """
        Remove an overlay layer owned by the given plugin.

        Must be called on the main GUI thread.

        Args:
            plugin: The plugin instance owning the layer.
            layer_id: The ID supplied to `set_overlay_layer`.
            group: The sub-group the layer belongs to.
        """
        key = _get_controller(plugin.api).plugin_keys.key(plugin, group)
        self.__view.remove_overlay_layer(key, layer_id)

    def clear_overlay_layers(self, plugin: _PluginLike, *, group: str | None = None) -> None:
        """
        Clear overlay layers owned by the given plugin.

        Must be called on the main GUI thread.

        Args:
            plugin: The plugin instance owning the layers.
            group: Clear only this sub-group, or all of the plugin's sub-groups when None.
        """
        registry = _get_controller(plugin.api).plugin_keys
        if group is not None:
            self.__view.clear_overlay_layers(registry.key(plugin, group))
        else:
            prefix = registry.prefix(plugin)
            keys = [k for k in self.__view.overlay_layers if k == prefix or k.startswith(f"{prefix}.")]
            self.__view.clear_overlay_layers(keys)

    class ViewportProxy(_ViewportProxy):
        """Proxy for a viewport."""

        @property
        def cursor_pos(self) -> QPoint:
            """
            Return the current cursor position in viewport coordinates (integer pixels).
            """
            return self.map_from_global(QCursor.pos())

        @copy_signature(QWidget().mapFromGlobal if TYPE_CHECKING else lambda *args, **kwargs: cast(Any, None))
        def map_from_global(self, *args: Any, **kwargs: Any) -> Any:
            """
            Map global coordinates to the current view's local coordinates.
            """
            return self.__viewport.mapFromGlobal(*args, **kwargs)

        def set_cursor(self, cursor: QCursor | Qt.CursorShape) -> None:
            """
            Set the cursor for the current view's viewport.

            Note:
                The cursor automatically resets to `Qt.CursorShape.OpenHandCursor` when switching video tabs.
            """
            self.__viewport.setCursor(cursor)
            self.__cursor_reset.track(self.__viewport)

    @property
    def viewport(self) -> GraphicsViewProxy.ViewportProxy:
        """Return a proxy for the viewport."""
        return GraphicsViewProxy.ViewportProxy(self.__cursor_reset, self.__view.viewport())

    @copy_signature(QGraphicsView().mapToScene if TYPE_CHECKING else lambda *args, **kwargs: cast(Any, None))
    def map_to_scene(self, *args: Any, **kwargs: Any) -> Any:
        """
        Map coordinates to this view's scene.
        """
        return self.__view.mapToScene(*args, **kwargs)

    @copy_signature(QGraphicsView().mapFromScene if TYPE_CHECKING else lambda *args, **kwargs: cast(Any, None))
    def map_from_scene(self, *args: Any, **kwargs: Any) -> Any:
        """
        Map coordinates from view's scene.
        """
        return self.__view.mapFromScene(*args, **kwargs)

    def map_to_image(self, point: QPoint | QPointF) -> QPointF:
        """
        Map coordinates from viewport to the source image's pixel coordinate space.

        Args:
            point: The point in viewport or widget local coordinates
                (e.g. from `self.viewport.cursor_pos` or `QMouseEvent.position()`).
        """
        return self.__view.map_to_image(point)


class TimelineProxy(_TimelineProxy):
    """
    Proxy for the timeline.

    Notches added by a plugin survive a workspace reload.
    Clear them with `clear_notches` when they no longer apply.
    """

    @staticmethod
    def _norm_data(
        data: timedelta | int | Sequence[timedelta | int | tuple[timedelta | int, timedelta | int]],
    ) -> Iterator[tuple[Frame | Time, Frame | Time | None]]:
        data = [data] if isinstance(data, (timedelta, int)) else data

        for d in data:
            if isinstance(d, (timedelta, int)):
                start, end = d, None
            else:
                start, end = d

            start, end = (
                Frame(start) if isinstance(start, int) else Time(seconds=start.total_seconds()),
                Frame(end)
                if isinstance(end, int)
                else Time(seconds=end.total_seconds())
                if isinstance(end, timedelta)
                else None,
            )
            yield start, end

    @property
    def mode(self) -> Literal["frame", "time"]:
        """Returns the current timeline display mode."""
        return self.__timeline.mode

    def add_notch(
        self,
        plugin: _PluginLike,
        data: timedelta | int | Sequence[timedelta | int | tuple[timedelta | int, timedelta | int]],
        color: Qt.GlobalColor | QColor | QRgba64 | str | int = Qt.GlobalColor.black,
        label: str = "",
        notch_id: Hashable | None = None,
        *,
        group: str = "",
        seekable: bool = True,
        update: bool = True,
    ) -> None:
        """
        Add one or more notches or range spans of the given plugin to the timeline.

        Args:
            plugin: The plugin instance owning the notches.
            data: The position(s) or range(s) of the notch(es).
                Accepts a single frame/time, a sequence of positions, or `(start, end)` tuples for range spans.
                The `end` of a range is its last frame or the time of its last frame.
            color: The color of the notch markers. Defaults to black.
            label: An optional label to display with the notch.
            notch_id: An optional hashable ID to uniquely identify this specific notch within the sub-group.
            group: An optional sub-group name within the plugin's namespace.
            seekable: If True (default), the notch positions are targets of the seek to previous/next notch shortcuts.
            update: If True (default), triggers a visual update of the timeline.
        """
        key = _get_controller(plugin.api).plugin_keys.key(plugin, group)
        for start, end in self._norm_data(data):
            self.__timeline.add_notch(key, start, end, color=color, label=label, id=notch_id, seekable=seekable)

        if update:
            self.__timeline.update()

    def discard_notch(
        self,
        plugin: _PluginLike,
        data: timedelta | int | Sequence[timedelta | int | tuple[timedelta | int, timedelta | int]],
        notch_id: Hashable | None = None,
        *,
        group: str = "",
        update: bool = True,
    ) -> None:
        """
        Remove specific notch(es) owned by the given plugin that match the given criteria.

        Args:
            plugin: The plugin instance owning the notches.
            data: The position(s) or range(s) of the notch(es) to remove.
                Note that `data` must match the notch's position even when `notch_id` is supplied.
            notch_id: Optional hashable ID used when adding the notch.
            group: The sub-group the notches belong to.
            update: If True (default), triggers a visual update of the timeline.
        """
        key = _get_controller(plugin.api).plugin_keys.key(plugin, group)
        for start, end in self._norm_data(data):
            self.__timeline.discard_notch(key, start, end, notch_id)

        if update:
            self.__timeline.update()

    def clear_notches(self, plugin: _PluginLike, *, group: str | None = None, update: bool = True) -> None:
        """
        Clear notches owned by the given plugin.

        Args:
            plugin: The plugin instance owning the notches.
            group: Clear only this sub-group, or all of the plugin's sub-groups when None.
            update: If True (default), triggers a visual update of the timeline.
        """
        registry = _get_controller(plugin.api).plugin_keys
        if group is not None:
            keys = [registry.key(plugin, group)]
        else:
            prefix = registry.prefix(plugin)
            keys = [k for k in self.__timeline.custom_notches if k == prefix or k.startswith(f"{prefix}.")]

        for k in keys:
            self.__timeline.custom_notches.pop(k, None)

        if update:
            self.__timeline.update()

    def update(self) -> None:
        """
        Manually trigger a visual refresh of the timeline.
        """
        self.__timeline.update()


class PlaybackProxy(_PlaybackProxy):
    """Proxy for controlling playback position."""

    def seek(self, frame_or_time: int | timedelta, /) -> bool:
        """
        Seek to the given frame or time.

        Args:
            frame_or_time: The frame number or time to seek to.

        Returns:
            bool: True if the seek was initiated, False if playback is currently active,
                the workspace is busy/blocked by a WorkspaceBlocker, or the frame is out of bounds.

        Raises:
            NoCurrentVideoOutputError: If no video output is currently available in the active workspace.
        """
        if self.__playback_manager.state.is_playing:
            logger.debug("Video is playing, skipping seek request")
            return False

        if not (v := self.__playback_manager._outputs_manager.current_voutput):
            raise NoCurrentVideoOutputError("No video output is currently available in the active workspace.")

        frame = v.time_to_frame(frame_or_time) if isinstance(frame_or_time, timedelta) else frame_or_time

        if not 0 <= frame < v.vs_output.clip.num_frames:
            logger.warning("Requested frame is out of bounds")
            return False

        return self.__playback_manager.request_frame(frame)

    def refresh_nodes(self) -> None:
        """
        Restart active playback so the frame buffer re-queries `WidgetPluginBase.get_playback_nodes`.

        Does nothing if playback is not currently active.
        """
        if self.__playback_manager.state.is_playing:
            self.__playback_manager._restart_playback()


class PluginSecrets(_PluginSecrets):
    """
    Secure secret storage API for plugins, backed by the OS keyring.

    All stored secrets are automatically scoped and namespaced to the plugin's `identifier`.
    The `keyring` package is necessary for this API to work (`vsview[secrets]`).
    """

    if TYPE_CHECKING:
        from keyring.credentials import Credential

        def get(self, context: str, username: str) -> str | None:
            """
            Get a plaintext secret value for the given key.

            Args:
                context: A sub-category or context for the secret.
                username: The unique identifier or key for the secret.

            Returns:
                The secret string if found, otherwise None.
            """

        def set(self, context: str, username: str, password: str) -> None:
            """
            Set a plaintext secret value for the given key.

            Args:
                context: A sub-category or context for the secret.
                username: The unique identifier or key for the secret.
                password: The plaintext secret value to store.
            """

        def delete(self, context: str, username: str) -> None:
            """
            Delete a secret value for the given key.

            Args:
                context: A sub-category or context for the secret.
                username: The unique identifier or key for the secret.
            """

        def get_credential(self, context: str, username: str | None = None) -> Credential | None:
            """
            Get a credential (username/password pair) for the given key.

            Args:
                context: A sub-category or context for the secret.
                username: Optional filter for a specific username.

            Returns:
                A Credential object if found, otherwise None.
            """

        def set_credential(self, context: str, username: str, password: str) -> None:
            """
            Set a credential (username/password pair) for the given key.

            Args:
                context: A sub-category or context for the secret.
                username: The unique identifier or key for the secret.
                password: The plaintext secret value to store.
            """

        def delete_credential(self, context: str, username: str) -> None:
            """
            Delete a credential (username/password pair) for the given key.

            Args:
                context: A sub-category or context for the secret.
                username: The unique identifier or key for the secret.
            """

        def get_json(self, context: str, key: str) -> Any | None:
            """
            Get a JSON-decoded secret value for the given key.

            Args:
                context: A sub-category or context for the secret.
                key: The unique identifier for the secret.

            Returns:
                The decoded JSON data if found, otherwise None.
            """

        def set_json(self, context: str, key: str, value: Any) -> None:
            """
            Set a JSON-encoded secret value for the given key.

            Args:
                context: A sub-category or context for the secret.
                key: The unique identifier for the secret.
                value: Any JSON-serializable data to store.
            """

        def delete_json(self, context: str, key: str) -> None:
            """
            Delete a JSON-encoded secret value for the given key.

            Args:
                context: A sub-category or context for the secret.
                key: The unique identifier for the secret.
            """


class PluginAPI(QObject):
    """API for plugins to interact with the workspace."""

    statusMessage = Signal(str)  # message
    """
    Signal to show a message as an info notification in the main window.

    Use `notify` to choose a severity or to update a message in place.
    """

    notificationRequested = Signal(object)  # Notification
    """Signal emitted by `notify` with the notification to show."""

    globalSettingsChanged = Signal()
    """
    Signal emitted whenever any global settings are saved or invalidated (core or any plugin).

    Prefer `on_global_settings_changed` to react only to your own plugin's settings.
    """

    localSettingsChanged = Signal(str)
    """
    Signal emitted after any local settings are saved, passing the saved JSON file path.

    Prefer `on_local_settings_changed` to react only to your own plugin's settings for this workspace.
    """

    aboutToSaveGlobal = Signal()
    """Signal emitted immediately before global settings are saved to disk."""

    aboutToSaveLocal = Signal(str)  # path
    """
    Signal emitted immediately before local settings are saved to disk,
    passing the path of the local settings JSON file.

    It is emitted for the local settings of any script, not only the script of this workspace.
    """

    @property
    def file_path(self) -> Path | None:
        """Return the file path of the currently loaded file, or None if not a file."""
        return _get_controller(self).file_path

    @property
    def env_scope(self) -> TaskScope:
        """Task scope for plugin background tasks that use the workspace's VapourSynth environment."""
        return _get_controller(self).env_scope

    @property
    def ui_scope(self) -> TaskScope:
        """Task scope for plugin background tasks tied to workspace lifetime but not the VapourSynth environment."""
        return _get_controller(self).ui_scope

    @property
    def current_frame(self) -> Frame:
        """Return the current frame number."""
        return _get_controller(self).current_frame

    @property
    def current_time(self) -> Time:
        """
        Return the current playback time.

        Raises:
            NoCurrentVideoOutputError: If no video output is currently available in the active workspace.
        """
        return _get_controller(self).current_time

    @property
    def current_video_index(self) -> int:
        """Return the index of the currently selected tab."""
        return _get_controller(self).current_video_index

    @property
    def voutputs(self) -> list[VideoOutputProxy]:
        """Return a list of VideoOutputProxy objects for all tabs."""
        return _get_controller(self).voutputs

    @property
    def current_voutput(self) -> VideoOutputProxy:
        """
        Return the VideoOutputProxy for the currently selected tab.

        Raises:
            NoCurrentVideoOutputError: If no video output is currently available in the active workspace.
        """
        return _get_controller(self).current_voutput

    @property
    def aoutputs(self) -> list[AudioOutputProxy]:
        """Return a list of AudioOutputProxy objects."""
        return _get_controller(self).aoutputs

    @property
    def current_aoutput(self) -> AudioOutputProxy | None:
        """Return the AudioOutputProxy for the current audio stream, or None if no audio output exists."""
        return _get_controller(self).current_aoutput

    @property
    def is_playing(self) -> bool:
        """Return whether playback is currently active."""
        return _get_controller(self).is_playing

    @property
    def settings(self) -> SimpleNamespace:
        """
        Warning: Unstable API
            Return a read-only snapshot of the application's global and local settings
            as nested SimpleNamespace proxy objects (excluding plugin settings).

        Note:
            To access and persist your own plugin's settings, use `self.settings` on
            `WidgetPluginBase` or `NodeProcessor` instead of `api.settings`.
        """

        def recursive_ns(data: dict[str, Any]) -> SimpleNamespace:
            return SimpleNamespace(**{k: recursive_ns(v) if isinstance(v, dict) else v for k, v in data.items()})

        global_ = SettingsManager.global_settings.model_dump(exclude={"plugins"})
        local_ = SettingsManager.get_local_settings(p).model_dump(exclude={"plugins"}) if (p := self.file_path) else {}
        settings = SimpleNamespace()
        settings.global_ = recursive_ns(global_)
        settings.local_ = recursive_ns(local_)

        return settings

    @property
    def current_view(self) -> GraphicsViewProxy:
        """
        Return a transient proxy for the current tab's graphics view.

        Raises:
            NoCurrentViewError: If no graphics view is currently available in the active workspace.
        """
        return _get_controller(self).current_view_proxy

    @property
    def views(self) -> list[GraphicsViewProxy]:
        """Return transient proxies for all video tab graphics views in the active workspace."""
        return _get_controller(self).view_proxies

    @property
    def timeline(self) -> TimelineProxy:
        """Return a proxy for the timeline."""
        return _get_controller(self).timeline_proxy

    @property
    def playback(self) -> PlaybackProxy:
        """Return a proxy for the playback."""
        return _get_controller(self).playback_proxy

    @property
    def busy(self) -> bool:
        """Return whether any plugin currently holds an active WorkspaceBlocker."""
        return _get_controller(self).busy

    @property
    def generation(self) -> int:
        """
        Return the generation of the workspace content.

        It changes when a load or reload starts its new content, and when the workspace starts to close.
        """
        return _get_controller(self).generation

    @property
    def script_scenes(self) -> tuple[ScriptScene, ...]:
        """
        Return the scenes the script declared with `set_scening` in its last run.

        The tuple is empty when the workspace does not run a script.
        """
        return _get_controller(self).script_scenes

    def notify(
        self,
        message: str,
        severity: str = Notification.Severity.INFO,
        title: str = "",
        key: str | None = None,
        timeout_ms: int | None = None,
        log: bool | None = None,
        exc_info: bool | BaseException = False,
    ) -> None:
        """
        Show a notification in the bottom-right corner of the main window.

        Args:
            message: The text of the notification.
            severity: Sets the icon and the color of the notification.
            title: An optional bold title above the message.
            key: A new notification with the same key replaces the previous one instead of adding a new one,
                for example to show progress. All plugins share the keys, so start the key with your plugin
                identifier.
            timeout_ms: The delay in milliseconds before the notification closes by itself.
                `0` keeps it until the user closes it.
                `None` keeps error notifications until the user closes them,
                and uses the notification timeout setting for the other severities.
            log: Whether to also log the message. `None` logs errors and warnings only.
            exc_info: Passed to the logging call. The traceback is not shown in the notification.
        """
        sev = Notification.Severity(severity)
        Notification.log(message, sev, log=log, exc_info=exc_info, stacklevel=3)
        self.notificationRequested.emit(Notification(message, sev, title, key, timeout_ms))

    def get_local_storage(self, plugin: _PluginBase[Any, Any]) -> Path | None:
        """
        Return a directory path for persistent plugin storage next to the loaded script,
        or None if the current workspace has no file path.

        Note:
            The directory is automatically created on disk if it does not already exist.
        """
        return _get_controller(self).get_local_storage(plugin)

    def register_on_destroy(self, cb: Callable[[], Future[Any] | Iterable[Future[Any]] | Any]) -> CallbackHandle:
        """
        Register a persistent callback to clean up resources
        whenever the workspace releases its VapourSynth environment
        (before reload, after a failed load, or on destroy).

        The callback runs on the GUI thread inside the environment.
        If it returns a `Future` or an iterable of `Future`s,
        the workspace awaits them off the GUI thread before disposing the environment.

        Duplicate registrations are ignored, and bound `QObject` methods auto-unregister
        when the object is destroyed.

        Returns:
            A handle whose `remove()` method unregisters the callback,
            and returns whether the callback was still registered.
        """
        return _get_controller(self).register_on_destroy(cb)

    @contextmanager
    def vs_context(self) -> Generator[None]:
        """
        Context manager activating the workspace's managed VapourSynth environment.

        Required when creating clips, filtering, or evaluating frames outside standard callbacks
        such as `PluginGraphicsView.get_node` or `NodeProcessor.prepare`.

        Raises:
            NoEnvironmentError: The workspace holds no environment: nothing is loaded, the last load failed,
                a reload is between two environments, or the workspace is closing.
        """
        with _get_controller(self).vs_context():
            yield

    def blocker(self, caller: WidgetPluginBase[Any, Any] | None = None) -> WorkspaceBlocker:
        """
        Create a WorkspaceBlocker to mark the workspace as busy.

        The blocker cannot be acquired while a load or reload replaces the workspace's environment,
        or once the workspace is closing.

        Args:
            caller: Optional widget holding the blocker.
                When supplied, the lock is tracked against the caller's lifetime and released if destroyed.
        """
        return _get_controller(self).create_blocker(self, caller)

    def register_action(
        self,
        action_id: str,
        action: QAction,
        *,
        context: Qt.ShortcutContext = Qt.ShortcutContext.WidgetWithChildrenShortcut,
    ) -> None:
        """
        Register a QAction for shortcut management.

        Args:
            action_id: The namespaced identifier (e.g., "my_plugin.do_thing").
            action: The QAction to manage.
            context: The context in which the shortcut should be active.
        """
        ShortcutManager.register_action(action_id, action, context=context)

    def register_shortcut(
        self,
        action_id: str,
        callback: Callable[[], Any],
        parent: QWidget,
        *,
        context: Qt.ShortcutContext = Qt.ShortcutContext.WidgetWithChildrenShortcut,
    ) -> QShortcut:
        """
        Create and register a QShortcut for shortcut management.

        Args:
            action_id: The namespaced identifier (e.g., "my_plugin.do_thing").
            callback: The function to call when the shortcut is activated.
            parent: The parent widget that determines shortcut scope.
            context: The context in which the shortcut should be active.

        Returns:
            The created QShortcut instance.
        """
        return ShortcutManager.register_shortcut(action_id, callback, parent, context=context)

    def get_shortcut_key_sequence(self, action_id: str) -> QKeySequence:
        """
        Return the key sequence currently assigned to a registered action.

        Args:
            action_id: The namespaced identifier (e.g., "my_plugin.do_thing").

        Returns:
            The assigned QKeySequence, or an empty QKeySequence if no shortcut is assigned.
        """
        return ShortcutManager.get_key(action_id)

    def get_shortcut_label(self, action_id: str) -> str:
        """
        Return the current shortcut's native display string or an empty string if no shortcut is assigned.
        """
        key = ShortcutManager.get_key(action_id)
        return QKeySequence(key).toString(QKeySequence.SequenceFormat.NativeText) if key else ""


@runtime_checkable
class WorkspaceBlocker(Protocol):
    """
    A lock-like context manager to block the workspace.

    When the blocker is acquired, mark the workspace as busy for the duration of the context.

    Specifically, a busy workspace will prevent:

    * Automatic or manual reloading.
    * Frame requests (via seeking, programmatic calls, or playback start).

    A held workspace does not delay its teardown.

    The workspace cannot be held while a load or reload replaces its environment, or once it is closing:
    `acquire()` returns False, and entering the context raises `BlockerRefusedError`.
    """

    def __enter__(self) -> None: ...
    def __exit__(self, *_: object) -> None: ...

    @property
    def locked(self) -> bool:
        """
        Return whether the lock is currently acquired.
        """
        ...

    def acquire(self, block: bool = True, timeout: float | None = None) -> bool:
        """
        Acquire the lock to block the workspace.

        Returns:
            False when the lock was not acquired in time, or when the workspace cannot be held.
        """
        ...

    def release(self) -> None:
        """
        Release the lock to unblock the workspace.
        """


if sys.version_info >= (3, 13):
    TGlobalSettings = TypeVar("TGlobalSettings", bound=BaseModel | None, default=None)
    TLocalSettings = TypeVar("TLocalSettings", bound=BaseModel | None, default=None)
    NodeT = TypeVar("NodeT", bound=vs.RawNode)
else:
    import typing_extensions

    TGlobalSettings = typing_extensions.TypeVar("TGlobalSettings", bound=BaseModel | None, default=None)
    TLocalSettings = typing_extensions.TypeVar("TLocalSettings", bound=BaseModel | None, default=None)
    NodeT = typing_extensions.TypeVar("NodeT", bound=vs.RawNode)


class PluginSettings(Generic[TGlobalSettings, TLocalSettings]):
    """
    Settings wrapper providing lazy, live access to plugin configuration models.

    Direct attribute assignments (e.g., `self.settings.global_.key = value`)
    are automatically intercepted, validated and stored in the in-memory settings.

    They are written to disk the next time the host saves settings:
    local settings on autosave and when the workspace closes, global settings when the Settings dialog is applied,
    when a workspace is closed and when the app closes.

    Note:
        In-place mutations of mutable containers (e.g., `self.settings.global_.items.append(...)`)
        change the stored value without validation.
        Reassign the attribute or use `update_global_settings()` / `update_local_settings()` to validate the value.

        When local settings inherit from `LocalSettingsModel`, a `None` field of `self.settings.local_`
        reads the global value of the same name.
        Writes always set the local value.
        Returns None if no settings model is defined for the scope.
    """

    def __init__(self, plugin: _PluginLike) -> None:
        self._plugin = plugin

    @property
    def global_(self) -> TGlobalSettings:
        """Get the current global settings."""
        return _get_controller(self._plugin.api).get_settings_proxy(self._plugin, "global")  # type: ignore[pyrefly:bad-return,ty:invalid-explicit-return]

    @property
    def local_(self) -> TLocalSettings:
        """Get the current local settings (resolved with global fallbacks)."""
        return _get_controller(self._plugin.api).get_settings_proxy(self._plugin, "local")  # type: ignore[pyrefly:bad-return,ty:invalid-explicit-return]


class _PluginBase(Generic[TGlobalSettings, TLocalSettings], metaclass=_PluginBaseMeta):
    __plugin_base__ = True

    identifier: ClassVar[str]
    """
    Unique identifier for the plugin.

    Must not contain "." or conflict with another third-party or built-in identifier.
    Otherwise, the plugin is not loaded.
    """

    display_name: ClassVar[str]
    """Display name for the plugin."""

    shortcuts: ClassVar[Iterable[ActionDefinition]] = ()
    """
    Keyboard shortcuts for this plugin.

    Each ActionDefinition ID must start with "{identifier}." prefix.
    """

    def __init__(self, api: PluginAPI, /) -> None:
        self.api = api

    @property
    def settings(self) -> PluginSettings[TGlobalSettings, TLocalSettings]:
        """Get the settings wrapper for lazy, always-fresh access."""
        return PluginSettings(self)

    @property
    def secrets(self) -> PluginSecrets:
        """Get a namespaced secure secrets API for this plugin."""
        return PluginSecrets(self)

    def update_global_settings(self, **updates: Any) -> None:
        """
        Update specific global settings fields and trigger persistence.

        Raises:
            pydantic.ValidationError: A value does not match its field type. Nothing is changed.
        """
        _get_controller(self.api).update_settings(self, "global", **updates)

    def update_local_settings(self, **updates: Any) -> None:
        """
        Update specific local settings fields and trigger persistence.

        Raises:
            pydantic.ValidationError: A value does not match its field type. Nothing is changed.
        """
        _get_controller(self.api).update_settings(self, "local", **updates)


class WidgetPluginBase(_PluginBase[TGlobalSettings, TLocalSettings], QWidget, metaclass=_PluginBaseMeta):
    """
    Base class for all widget plugins (tool panels and tool docks).

    Note: Visibility Gating
        Lifecycle and interaction hooks are only called when the widget is truly visible
        (not hidden, collapsed in a splitter, or placed on an inactive dock tab).

        When a hidden plugin becomes visible again, `on_current_voutput_changed` is invoked automatically.
    """

    default_visible_as_panel: ClassVar[bool] = True
    """
    Whether the plugin is visible by default when shown as a tool panel.

    Used as the initial value in the View menu when no saved setting exists for this plugin.
    """

    default_visible_as_dock: ClassVar[bool] = True
    """
    Whether the plugin is visible by default when shown as a tool dock.

    Used as the initial value in the View menu when no saved setting exists for this plugin.
    """

    __plugin_base__ = True

    def __init__(self, parent: QWidget, api: PluginAPI) -> None:
        QWidget.__init__(self, parent)
        self.api = api
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._registered_actions, self._registered_shortcuts = _bind_plugin_shortcuts(self)

    @property
    def registered_actions(self) -> MappingProxyType[str, QAction]:
        """Read-only mapping of `@action`-decorated QActions keyed by local name."""
        return self._registered_actions

    @property
    def registered_shortcuts(self) -> MappingProxyType[str, QShortcut]:
        """Read-only mapping of `@shortcut`-decorated QShortcuts keyed by local name."""
        return self._registered_shortcuts

    def on_workspace_loaded(self) -> None:
        """
        Called when the workspace has loaded or reloaded content.

        Execution Thread: **Unspecified**. It may change between versions.

        Any UI updates MUST use the `@run_in_loop` decorator.
        """

    def on_workspace_destroy(self) -> None:
        """
        Called when the workspace is being destroyed.

        Execution Thread: **Unspecified**. It may change between versions.

        Any UI updates MUST use the `@run_in_loop` decorator.
        """

    def on_current_voutput_changed(self, voutput: VideoOutputProxy, tab_index: int) -> None:
        """
        Called when the active video output tab changes, or when the plugin becomes visible.

        Execution Thread: **Unspecified**. It may change between versions.

        Any UI updates MUST use the `@run_in_loop` decorator.
        """
        self.on_current_frame_changed(self.api.current_frame)

    def on_current_frame_changed(self, n: int) -> None:
        """
        Called when the current playback/scrub frame changes while the plugin is visible.

        Execution Thread: **Main or Background**.

        Any UI updates MUST use the `@run_in_loop` decorator

        Warning:
            On a seek, this runs before frame `n` is on screen, and `self.api.current_frame`
            may still return the previous frame.

            Use `n`, or `on_frame_displayed` to read the shown frame.
        """

    def on_frame_displayed(self, n: int) -> None:
        """
        Called after a seek, once frame `n` is on screen and `self.api.current_frame` returns `n`.

        Not called for each frame during playback, and not called when the output tab changes
        (`on_current_voutput_changed` is called then).

        Execution Thread: **Main**.
        """

    def on_playback_started(self) -> None:
        """
        Called when playback starts.

        Execution Thread: **Main**.
        """

    def on_playback_stopped(self) -> None:
        """
        Called when playback stops.

        Execution Thread: **Main**.
        """

    def get_playback_nodes(self) -> Mapping[str, vs.VideoNode]:
        """
        Return VapourSynth video nodes to prefetch in `FrameBuffer` alongside the main clip during playback.

        Keys are plugin-local identifiers passed back in `on_playback_frame`.
        Returned nodes may be shorter than the main clip.
        Frames at or past a node's `num_frames` are omitted from the `frames` mapping passed to `on_playback_frame`.

        Execution Thread: **Main**.
        """
        return {}

    def on_playback_frame(self, n: int, frames: Mapping[str, vs.VideoFrame]) -> None:
        """
        Called during playback instead of `on_current_frame_changed` when `get_playback_nodes`
        returned one or more nodes for the current playback session.

        Execution Thread: **Background**.

        Any UI updates MUST use the `@run_in_loop` decorator.
        All `VideoFrame` instances in `frames` are closed immediately after this method returns.

        Args:
            n: Frame number.
            frames: Prefetched frames keyed by the identifiers returned from `get_playback_nodes`.
                Keys whose node is shorter than `n + 1` or failed to render are omitted.
        """

    def on_view_context_menu(self, event: QContextMenuEvent) -> None:
        """
        Called when a context menu in the active video view is requested.

        Forwarded BEFORE the view processes it. Call `event.ignore()` to suppress the view's default context menu
        and display a custom menu.

        Execution Thread: **Main**.
        """

    def on_view_mouse_moved(self, event: QMouseEvent) -> None:
        """
        Called when the mouse moves over the active video view.

        Coordinates in `event.position()` are in **viewport coordinates**.
        To map to source image pixel coordinates, use `self.api.current_view.map_to_image(event.position().toPoint())`.

        Execution Thread: **Main**.
        """

    def on_view_mouse_pressed(self, event: QMouseEvent) -> None:
        """
        Called when a mouse button is pressed in the active video view.

        Coordinates in `event.position()` are in **viewport coordinates**.
        To map to source image pixel coordinates, use `self.api.current_view.map_to_image(event.position().toPoint())`.

        Execution Thread: **Main**.
        """

    def on_view_mouse_released(self, event: QMouseEvent) -> None:
        """
        Called when a mouse button is released in the active video view.

        Coordinates in `event.position()` are in **viewport coordinates**.
        To map to source image pixel coordinates, use `self.api.current_view.map_to_image(event.position().toPoint())`.

        Execution Thread: **Main**.
        """

    def on_view_rect_selection_changed(self, group: str, rect: QRect) -> None:
        """
        Called when the user alters one of this plugin's rect selection overlays in the view (mouse drag).

        Changes made programmatically through the view API do not trigger this hook.

        Execution Thread: **Main**.

        Args:
            group: The plugin-relative sub-group passed as `group` to `add_rect_selection`.
            rect: Selection rectangle in **source image pixel coordinates**.
                An empty QRect indicates that the selection was removed or cleared.
        """

    def on_view_rect_selection_finished(self, group: str, rect: QRect) -> None:
        """
        Called when interaction with one of this plugin's rect selections completes
        (mouse released, Escape, or `finished=True`).

        Execution Thread: **Main**.

        Args:
            group: The plugin-relative sub-group passed as `group` to `add_rect_selection`.
            rect: Final selection rectangle in **source image pixel coordinates**.
                An empty QRect indicates that the selection was cleared.
        """

    def on_view_key_press(self, event: QKeyEvent) -> None:
        """
        Called when a key is pressed in the current view.

        The event is forwarded AFTER the view processes it.

        Execution Thread: **Main**.
        """

    def on_view_key_release(self, event: QKeyEvent) -> None:
        """
        Called when a key is released in the current view.

        The event is forwarded AFTER the view processes it.

        Execution Thread: **Main**.
        """

    def on_hide(self) -> None:
        """
        Called when the plugin widget is hidden, dock tab backgrounded, or pane collapsed.

        Execution Thread: **Main**.
        """

    def on_global_settings_changed(self, changed: frozenset[str]) -> None:
        """
        Called when one or more fields of this plugin's global settings change.

        Fires immediately even when the plugin is hidden,
        provided it defines a global settings model and at least one field changed.

        Execution Thread: **Main**.

        Args:
            changed: Dotted field paths that changed
                (e.g. `frozenset({"mode"})` or `frozenset({"options.theme"})` for nested `BaseModel` fields).
        """

    def on_local_settings_changed(self, changed: frozenset[str]) -> None:
        """
        Called when one or more fields of this plugin's local settings change for the active script.

        Fires immediately even when the plugin is hidden,
        provided it defines a local settings model and at least one field changed for this workspace's script.
        Changes to global fallback values only trigger `on_global_settings_changed`.

        Execution Thread: **Main**.

        Args:
            changed: Dotted field paths that changed (e.g. `frozenset({"step"})`).
        """


class PluginGraphicsView(BaseGraphicsView):
    """
    Graphics view for plugins designed to display custom VapourSynth output.

    Note:
        Instances parented within a `WidgetPluginBase` hierarchy are automatically discovered
        and managed by the controller. Ensure views are properly parented and set to visible to receive frame updates.
    """

    def __init__(self, parent: QWidget, api: PluginAPI) -> None:
        super().__init__(parent)
        self.api = api

        self.outputs = dict[int, vs.VideoNode]()
        self.current_tab = -1
        self.last_frame = -1

        self.api.register_on_destroy(self.outputs.clear)

    @run_in_loop(return_future=False)
    def update_display(self, image: QImage) -> None:
        """Update the UI with the new image on the main thread."""
        self.set_pixmap(QPixmap.fromImage(image))

    def refresh(self) -> None:
        """
        Refresh the view.

        Execution Thread: call it from the **Main** thread. It updates widgets directly.
        Use the `@run_in_loop` decorator when calling it from a background callback.
        """
        _get_controller(self.api).init_view(self, refresh=True)

    def on_current_voutput_changed(self, voutput: VideoOutputProxy, tab_index: int) -> None:
        """
        Called when the current video output changes.

        Execution Thread: **Main or Background**.

        Any UI updates MUST use the `@run_in_loop` decorator

        Warning:
            - Do not call `self.refresh()` here, as it will cause an infinite loop.
            - If you need to update the display manually, use `self.update_display()`.

        """

    def on_current_frame_changed(self, n: int, f: vs.VideoFrame) -> None:
        """
        Called when the current frame changes.

        Execution Thread: **Main or Background**.

        If you need to update the display manually, use `self.update_display()` or `@run_in_loop`.

        Warning:
            - Do not call `self.refresh()` here, as it will cause an infinite loop.
            - The `f` VideoFrame is closed immediately after this method exits.

        Args:
            n: Frame number.
            f: Packed VideoFrame in GRAY32 / packed format.
        """
        self.update_display(self.api.current_voutput.packer_sdr.frame_to_qimage(f))

    def get_node(self, clip: vs.VideoNode) -> vs.VideoNode:
        """
        Override this to transform the clip before it is displayed.
        By default, it returns the clip as-is.
        """
        return clip


# Node Processing Hooks
class NodeProcessor(
    _PluginBase[TGlobalSettings, TLocalSettings],
    Generic[NodeT, TGlobalSettings, TLocalSettings],
    metaclass=_PluginBaseMeta,
):
    """
    Interface for plugins that intercept and transform raw VapourSynth video or audio output nodes.

    Note:
        Registered via `vsview_get_video_processor` or `vsview_get_audio_processor`.

        Only **one** video processor and **one** audio processor can be active application-wide.

        When several plugins return one, the plugin registered last takes precedence.
        A third-party audio processor always takes precedence over the built-in one, so a plugin can replace it.
    """

    __plugin_base__ = True

    def __new__(cls, *args: Any, **kwargs: Any) -> Self:
        if cls.prepare is NodeProcessor.prepare:
            raise TypeError(f"Can't instantiate NodeProcessor {cls.__name__} without overriding prepare().")
        return super().__new__(cls)

    def prepare(self, node: NodeT, /) -> NodeT:
        """
        Process the input node and return a modified node of the same type.

        Called during output initialization within the VapourSynth environment before
        packing or playback pipeline setup.
        The returned node must preserve clip length and stream compatibility.

        Args:
            node: The raw input node (VideoNode or AudioNode).

        Returns:
            The processed node compatible with the player's output requirements.
        """
        raise NotImplementedError


def action[F: Callable[..., Any]](
    name: str,
    label: str,
    default_key: str = "",
    *,
    tooltip: str | None = None,
    context: Qt.ShortcutContext = Qt.ShortcutContext.WidgetWithChildrenShortcut,
    checkable: bool = False,
) -> Callable[[F], F]:
    """
    Decorate a `WidgetPluginBase` or `PluginWorkspace` method to register a managed `QAction`.

    The action is namespaced under `{identifier}.{name}`, added to the widget via `addAction()`,
    registered with `ShortcutManager`, and exposed in `self.registered_actions[name]`.
    """
    if not name or "." in name:
        raise ValueError(f"Action name {name!r} must be a non-empty local identifier without '.'.")

    spec = _ActionSpec("action", name, label, default_key, context, tooltip, checkable)

    def decorator(func: F) -> F:
        if hasattr(func, _ACTION_SPEC_ATTR):
            raise TypeError(f"{func.__qualname__!r} is already decorated with @action or @shortcut.")
        setattr(func, _ACTION_SPEC_ATTR, spec)
        return func

    return decorator


def shortcut[F: Callable[..., Any]](
    name: str,
    label: str,
    default_key: str = "",
    *,
    context: Qt.ShortcutContext = Qt.ShortcutContext.WidgetWithChildrenShortcut,
) -> Callable[[F], F]:
    """
    Decorate a `WidgetPluginBase` or `PluginWorkspace` method to register a managed `QShortcut`.

    The shortcut is namespaced under `{identifier}.{name}`, parented to `self`,
    registered with `ShortcutManager`, and exposed in `self.registered_shortcuts[name]`.
    """
    if not name or "." in name:
        raise ValueError(f"Shortcut name {name!r} must be a non-empty local identifier without '.'.")

    spec = _ActionSpec("shortcut", name, label, default_key, context)

    def decorator(func: F) -> F:
        if hasattr(func, _ACTION_SPEC_ATTR):
            raise TypeError(f"{func.__qualname__!r} is already decorated with @action or @shortcut.")
        setattr(func, _ACTION_SPEC_ATTR, spec)
        return func

    return decorator
