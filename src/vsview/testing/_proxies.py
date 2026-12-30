from __future__ import annotations

import threading
import weakref
from collections.abc import Hashable, Iterable, Mapping, Sequence
from datetime import timedelta
from typing import TYPE_CHECKING, Literal, NamedTuple, overload

from jetpytools import clamp, complex_hash, fallback
from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QContextMenuEvent,
    QCursor,
    QImage,
    QKeyEvent,
    QMouseEvent,
    QPixmap,
    QPolygon,
    QPolygonF,
    QRgba64,
)

from vsview.app.plugins._interface import _PluginLike
from vsview.app.plugins.api import TimelineProxy
from vsview.app.views.video import CompMode, clamp_rect_to_bounds
from vsview.types import Frame, Time

if TYPE_CHECKING:
    from ._harness import PluginTestHarness


class TimelineNotch(NamedTuple):
    """Recorded notch added to `HarnessTimelineProxy`."""

    data: Frame | Time
    """Normalized start position (`Frame` or `Time`)."""
    end_data: Frame | Time | None = None
    """Optional normalized inclusive end position for range notches."""
    color: Qt.GlobalColor | QColor | QRgba64 | str | int | None = Qt.GlobalColor.black
    """Notch color supplied to `add_notch`."""
    label: str = ""
    """Display label supplied to `add_notch`."""
    notch_id: Hashable | None = None
    """Optional explicit notch ID supplied to `add_notch`."""
    seekable: bool = True
    """Whether keyboard notch navigation targets this notch."""


class HarnessViewportProxy:
    """Lightweight viewport fake exposed on `HarnessGraphicsViewProxy.viewport`."""

    def __init__(self) -> None:
        self._cursor_pos = QPoint(0, 0)
        self._cursor: QCursor | Qt.CursorShape = Qt.CursorShape.OpenHandCursor
        self._cursor_threads = list[threading.Thread]()

    @property
    def cursor_pos(self) -> QPoint:
        """Current simulated cursor position in viewport coordinates."""
        return self._cursor_pos

    @property
    def cursor(self) -> QCursor | Qt.CursorShape:
        """Most recently set cursor on this viewport."""
        return self._cursor

    @property
    def cursor_threads(self) -> list[threading.Thread]:
        """Threads from which `set_cursor` was called, in order."""
        return self._cursor_threads

    def set_cursor(self, cursor: QCursor | Qt.CursorShape) -> None:
        """Record the active viewport cursor and the calling thread."""
        self._cursor = cursor
        self._cursor_threads.append(threading.current_thread())

    @overload
    def map_from_global(self, point: QPoint) -> QPoint: ...
    @overload
    def map_from_global(self, point: QPointF) -> QPointF: ...
    def map_from_global(self, point: QPoint | QPointF) -> QPoint | QPointF:
        """Identity mapping from global coordinates to viewport coordinates."""
        return point

    def _set_cursor_pos(self, pos: QPoint) -> None:
        self._cursor_pos = QPoint(pos)

    def _reset_cursor(self) -> None:
        self._cursor = Qt.CursorShape.OpenHandCursor


class _HarnessProxyBase:
    def __init__(self, harness: PluginTestHarness | None = None) -> None:
        self._harness_ref: weakref.ReferenceType[PluginTestHarness] | None = (
            weakref.ref(harness) if harness is not None else None
        )

    @property
    def _harness(self) -> PluginTestHarness | None:
        return self._harness_ref() if self._harness_ref is not None else None

    @staticmethod
    def _pop_entry[V](store: dict[str, dict[Hashable, V]], key: str, item_id: Hashable) -> bool:
        if (bucket := store.get(key)) is None or bucket.pop(item_id, None) is None:
            return False
        if not bucket:
            store.pop(key, None)
        return True

    def _key(self, plugin: _PluginLike, group: str = "") -> str:
        if self._harness is not None:
            return self._harness.plugin_keys.key(plugin, group)
        prefix = plugin.identifier
        return f"{prefix}.{group}" if group else prefix

    def _matching_keys(self, keys: Iterable[str], plugin: _PluginLike, group: str | None = None) -> list[str]:
        if self._harness is not None:
            return self._harness.plugin_keys.matching_keys(plugin, keys, group)
        if group is not None:
            return [self._key(plugin, group)]
        prefix = self._key(plugin)
        return [k for k in keys if k == prefix or k.startswith(f"{prefix}.")]

    def _has_entries(self, store: Mapping[str, object], plugin: _PluginLike) -> bool:
        return bool(self._matching_keys(store, plugin))


class HarnessGraphicsViewProxy(_HarnessProxyBase):
    """In-memory graphics view fake backing `PluginAPI.current_view` and `PluginAPI.views`."""

    def __init__(self, harness: PluginTestHarness | None = None) -> None:
        super().__init__(harness)
        self.viewport = HarnessViewportProxy()
        self._rect_selections: dict[str, dict[Hashable, QRect]] = {}
        self._rect_selection_styles: dict[str, dict[Hashable, tuple[QColor | None, int | None, bool]]] = {}
        self._overlay_layers: dict[str, dict[Hashable, tuple[QPixmap, QRect, float, CompMode]]] = {}
        self._overlay_layer_z_orders: dict[str, dict[Hashable, int]] = {}
        self._editable_selection: tuple[str, Hashable] | None = None
        self._image = QImage()
        self._pixmap = QPixmap()

    @property
    def pixmap(self) -> QPixmap:
        """Currently displayed frame pixmap (null until an output frame or image is set)."""
        return self._pixmap

    @property
    def image(self) -> QImage:
        """Copy of the currently displayed frame image."""
        return self._image.copy()

    @property
    def cursor_pos(self) -> QPointF:
        """Current cursor position mapped into scene coordinates."""
        return self.map_to_scene(self.viewport.cursor_pos)

    @property
    def editable_selection(self) -> tuple[_PluginLike | None, str, Hashable] | None:
        """The currently editable selection as `(plugin, group, selection_id)`, or `None`."""
        if self._editable_selection is None:
            return None
        key, sel_id = self._editable_selection
        if self._harness is not None:
            plugin, group = self._harness.plugin_keys.resolve(key)
            return plugin, group, sel_id
        return None, key, sel_id

    def set_image(self, image: QImage) -> None:
        """Replace the displayed frame image and pixmap."""
        self._image = image.copy()
        self._pixmap = QPixmap() if self._image.isNull() else QPixmap.fromImage(self._image)

    def rect_selections(self, plugin: _PluginLike, group: str = "") -> dict[Hashable, QRect]:
        """Return the plugin's registered rect selections for `group`, keyed by selection ID."""
        return dict(self._rect_selections.get(self._key(plugin, group), {}))

    def rect_selection_styles(
        self, plugin: _PluginLike, group: str = ""
    ) -> dict[Hashable, tuple[QColor | None, int | None, bool]]:
        """Return `(color, width, shade)` styles of the plugin's rect selections for `group`."""
        return dict(self._rect_selection_styles.get(self._key(plugin, group), {}))

    def overlay_layers(
        self, plugin: _PluginLike, group: str = ""
    ) -> dict[Hashable, tuple[QPixmap, QRect, float, CompMode]]:
        """Return `(pixmap, rect, opacity, blend_mode)` for the plugin's overlay layers in `group`."""
        return dict(self._overlay_layers.get(self._key(plugin, group), {}))

    def overlay_layer_z_orders(self, plugin: _PluginLike, group: str = "") -> dict[Hashable, int]:
        """Return stacking `z_order` values of the plugin's overlay layers in `group`."""
        return dict(self._overlay_layer_z_orders.get(self._key(plugin, group), {}))

    def has_rect_selections(self, plugin: _PluginLike) -> bool:
        """Return whether `plugin` has any rect selection registered in any group."""
        return self._has_entries(self._rect_selections, plugin)

    def has_overlay_layers(self, plugin: _PluginLike) -> bool:
        """Return whether `plugin` has any overlay layer registered in any group."""
        return self._has_entries(self._overlay_layers, plugin)

    def add_rect_selection(
        self,
        plugin: _PluginLike,
        rect: QRect,
        group: str = "",
        color: Qt.GlobalColor | QColor | QRgba64 | str | int | None = "#FFD64F",
        width: int | None = None,
        rect_id: Hashable | None = None,
        editable: bool = False,
        finished: bool = False,
        shade: bool = True,
    ) -> Hashable:
        """Programmatically add or replace a clamped rect selection overlay owned by `plugin`."""
        return self._add_rect_selection(
            plugin,
            rect,
            group=group,
            color=color,
            width=width,
            rect_id=rect_id,
            editable=editable,
            finished=finished,
            shade=shade,
            from_user=False,
        )

    def simulate_rect_selection(
        self,
        plugin: _PluginLike,
        rect: QRect,
        *,
        group: str = "",
        color: Qt.GlobalColor | QColor | QRgba64 | str | int | None = "#FFD64F",
        width: int | None = None,
        rect_id: Hashable | None = None,
        editable: bool = False,
        finished: bool = False,
        shade: bool = True,
    ) -> Hashable:
        """
        Simulate the user drawing, resizing, or clearing one of `plugin`'s rect selections.

        Dispatches `on_view_rect_selection_changed` and, when `finished=True`,
        `on_view_rect_selection_finished`.
        """
        return self._add_rect_selection(
            plugin,
            rect,
            group=group,
            color=color,
            width=width,
            rect_id=rect_id,
            editable=editable,
            finished=finished,
            shade=shade,
            from_user=True,
        )

    def simulate_mouse_move(
        self,
        pos: QPoint | QPointF,
        *,
        buttons: Qt.MouseButton = Qt.MouseButton.NoButton,
        modifiers: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier,
    ) -> QMouseEvent:
        """
        Simulate a mouse move at `pos` in viewport coordinates.

        Updates `viewport.cursor_pos` and dispatches `on_view_mouse_moved` through the harness.
        """
        return self._simulate_mouse(
            QEvent.Type.MouseMove, pos, Qt.MouseButton.NoButton, buttons, modifiers, "on_view_mouse_moved"
        )

    def simulate_mouse_press(
        self,
        pos: QPoint | QPointF,
        *,
        button: Qt.MouseButton = Qt.MouseButton.LeftButton,
        buttons: Qt.MouseButton | None = None,
        modifiers: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier,
    ) -> QMouseEvent:
        """
        Simulate a mouse button press at `pos` in viewport coordinates.

        Updates `viewport.cursor_pos` and dispatches `on_view_mouse_pressed` through the harness.
        """
        return self._simulate_mouse(
            QEvent.Type.MouseButtonPress, pos, button, fallback(buttons, button), modifiers, "on_view_mouse_pressed"
        )

    def simulate_mouse_release(
        self,
        pos: QPoint | QPointF,
        *,
        button: Qt.MouseButton = Qt.MouseButton.LeftButton,
        buttons: Qt.MouseButton = Qt.MouseButton.NoButton,
        modifiers: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier,
    ) -> QMouseEvent:
        """
        Simulate a mouse button release at `pos` in viewport coordinates.

        Updates `viewport.cursor_pos` and dispatches `on_view_mouse_released` through the harness.
        """
        return self._simulate_mouse(
            QEvent.Type.MouseButtonRelease, pos, button, buttons, modifiers, "on_view_mouse_released"
        )

    def simulate_key_press(
        self,
        key: Qt.Key,
        *,
        modifiers: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier,
        text: str = "",
    ) -> QKeyEvent:
        """Simulate a key press on the view and dispatch `on_view_key_press` through the harness."""
        return self._simulate_key(QEvent.Type.KeyPress, key, modifiers, text, "on_view_key_press")

    def simulate_key_release(
        self,
        key: Qt.Key,
        *,
        modifiers: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier,
        text: str = "",
    ) -> QKeyEvent:
        """Simulate a key release on the view and dispatch `on_view_key_release` through the harness."""
        return self._simulate_key(QEvent.Type.KeyRelease, key, modifiers, text, "on_view_key_release")

    def simulate_context_menu(
        self,
        pos: QPoint | QPointF,
        *,
        reason: QContextMenuEvent.Reason = QContextMenuEvent.Reason.Mouse,
        modifiers: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier,
    ) -> QContextMenuEvent:
        """
        Simulate a context menu event at `pos` in viewport coordinates.

        Updates `viewport.cursor_pos` and dispatches `on_view_context_menu` through the harness.
        """
        pt = pos.toPoint() if isinstance(pos, QPointF) else QPoint(pos)
        self.viewport._set_cursor_pos(pt)
        event = QContextMenuEvent(reason, pt, pt, modifiers)
        if self._harness is not None:
            self._harness.on_view_context_menu(event)
        return event

    def set_rect_selection_editable(
        self, plugin: _PluginLike, rect_id: Hashable, editable: bool, group: str = ""
    ) -> None:
        """Enable or disable interactive editing on one of `plugin`'s rect selections."""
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
    ) -> None:
        """Remove a specific rect selection owned by `plugin`."""
        key = self._key(plugin, group)
        clamped = self._normalize_rect(rect)
        sel_id = (
            rect_id
            if rect_id is not None
            else complex_hash.hash(key, clamped.x(), clamped.y(), clamped.width(), clamped.height())
        )
        self._remove_selection(key, sel_id, from_user=False)

    def clear_rect_selections(self, plugin: _PluginLike, group: str | None = None) -> None:
        """Clear rect selections owned by `plugin` in `group` (or all groups when `None`)."""
        for key in self._matching_keys(self._rect_selections, plugin, group):
            if self._rect_selections.pop(key, None):
                self._notify(key, QRect(), finished=False, from_user=False)
            self._rect_selection_styles.pop(key, None)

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
        """Add or replace a clamped overlay layer owned by `plugin`, or remove it if null/empty."""
        key = self._key(plugin, group)
        pixmap = image if isinstance(image, QPixmap) else QPixmap.fromImage(image)
        clamped = self._normalize_rect(rect)
        if pixmap.isNull() or clamped.isEmpty():
            self._remove_overlay(key, layer_id)
            return
        self._overlay_layers.setdefault(key, {})[layer_id] = (
            pixmap,
            clamped,
            clamp(opacity, 0.0, 1.0),
            blend_mode,
        )
        self._overlay_layer_z_orders.setdefault(key, {})[layer_id] = z_order

    def remove_overlay_layer(self, plugin: _PluginLike, layer_id: Hashable, group: str = "") -> None:
        """Remove a specific overlay layer owned by `plugin`."""
        self._remove_overlay(self._key(plugin, group), layer_id)

    def clear_overlay_layers(self, plugin: _PluginLike, *, group: str | None = None) -> None:
        """Clear overlay layers owned by `plugin` in `group` (or all groups when `None`)."""
        for key in self._matching_keys(self._overlay_layers, plugin, group):
            self._overlay_layers.pop(key, None)
            self._overlay_layer_z_orders.pop(key, None)

    @overload
    def map_to_scene(self, point: QPoint | QPointF, /) -> QPointF: ...
    @overload
    def map_to_scene(self, x: int, y: int, /) -> QPointF: ...
    @overload
    def map_to_scene(self, rect: QRect, /) -> QPolygonF: ...
    def map_to_scene(self, first: QPoint | QPointF | QRect | int, y: int | None = None, /) -> QPointF | QPolygonF:
        """Map viewport coordinates or a `QRect` into 1:1 scene coordinates."""
        if isinstance(first, QRect):
            return QPolygonF(QRectF(first))
        if isinstance(first, int):
            if y is None:
                raise TypeError("map_to_scene(x, y) requires both x and y.")
            return QPointF(float(first), float(y))
        return QPointF(first)

    @overload
    def map_from_scene(self, point: QPoint | QPointF, /) -> QPoint: ...
    @overload
    def map_from_scene(self, x: float, y: float, /) -> QPoint: ...
    @overload
    def map_from_scene(self, rect: QRectF, /) -> QPolygon: ...
    def map_from_scene(self, first: QPoint | QPointF | QRectF | float, y: float | None = None, /) -> QPoint | QPolygon:
        """Map scene coordinates or a `QRectF` back into viewport coordinates."""
        if isinstance(first, QRectF):
            return QPolygon(first.toRect())
        if isinstance(first, (int, float)):
            if y is None:
                raise TypeError("map_from_scene(x, y) requires both x and y.")
            return QPoint(round(first), round(y))
        return QPoint(round(first.x()), round(first.y()))

    def map_to_image(self, point: QPoint | QPointF) -> QPointF:
        """Map viewport coordinates to source image pixel coordinates."""
        return QPointF(point)

    def _add_rect_selection(
        self,
        plugin: _PluginLike,
        rect: QRect,
        *,
        group: str = "",
        color: Qt.GlobalColor | QColor | QRgba64 | str | int | None = "#FFD64F",
        width: int | None = None,
        rect_id: Hashable | None = None,
        editable: bool = False,
        finished: bool = False,
        shade: bool = True,
        from_user: bool = False,
    ) -> Hashable:
        key = self._key(plugin, group)
        clamped = self._normalize_rect(rect)
        sel_id = (
            rect_id
            if rect_id is not None
            else complex_hash.hash(key, clamped.x(), clamped.y(), clamped.width(), clamped.height())
        )
        if editable:
            self._editable_selection = (key, sel_id)
        if clamped.isEmpty():
            self._remove_selection(key, sel_id, finished=finished, from_user=from_user)
        else:
            self._rect_selections.setdefault(key, {})[sel_id] = clamped
            self._rect_selection_styles.setdefault(key, {})[sel_id] = (
                QColor(color) if color is not None else None,
                max(width, 0) if width is not None else None,
                shade,
            )
            self._notify(key, clamped, finished=finished, from_user=from_user)
        return sel_id

    def _simulate_mouse(
        self,
        event_type: QEvent.Type,
        pos: QPoint | QPointF,
        button: Qt.MouseButton,
        buttons: Qt.MouseButton,
        modifiers: Qt.KeyboardModifier,
        hook: Literal["on_view_mouse_moved", "on_view_mouse_pressed", "on_view_mouse_released"],
    ) -> QMouseEvent:
        pos_f = QPointF(pos)
        self.viewport._set_cursor_pos(pos_f.toPoint())
        event = QMouseEvent(event_type, pos_f, pos_f, button, buttons, modifiers)
        if self._harness is not None:
            getattr(self._harness, hook)(event)
        return event

    def _simulate_key(
        self,
        event_type: QEvent.Type,
        key: Qt.Key,
        modifiers: Qt.KeyboardModifier,
        text: str,
        hook: Literal["on_view_key_press", "on_view_key_release"],
    ) -> QKeyEvent:
        event = QKeyEvent(event_type, key, modifiers, text)
        if self._harness is not None:
            getattr(self._harness, hook)(event)
        return event

    def _normalize_rect(self, rect: QRect) -> QRect:
        if self._pixmap.isNull():
            return QRect()
        return clamp_rect_to_bounds(rect, self._pixmap.width(), self._pixmap.height())

    def _remove_selection(self, key: str, sel_id: Hashable, *, finished: bool = False, from_user: bool = False) -> None:
        if self._pop_entry(self._rect_selections, key, sel_id):
            self._pop_entry(self._rect_selection_styles, key, sel_id)
            self._notify(key, QRect(), finished=finished, from_user=from_user)

    def _remove_overlay(self, key: str, layer_id: Hashable) -> None:
        self._pop_entry(self._overlay_layers, key, layer_id)
        self._pop_entry(self._overlay_layer_z_orders, key, layer_id)

    def _notify(self, key: str, rect: QRect, *, finished: bool, from_user: bool) -> None:
        if self._harness is None:
            return
        if from_user:
            self._harness.on_view_rect_selection_changed(key, rect, True)
        if finished:
            self._harness.on_view_rect_selection_finished(key, rect)


class HarnessTimelineProxy(_HarnessProxyBase):
    """In-memory timeline fake backing `PluginAPI.timeline`."""

    def __init__(self, harness: PluginTestHarness | None = None) -> None:
        super().__init__(harness)
        self._frame_count = 100
        self._mode: Literal["frame", "time"] = "frame"
        self._notches = dict[str, dict[Hashable, TimelineNotch]]()

    @property
    def mode(self) -> Literal["frame", "time"]:
        """Active timeline display mode (`"frame"` or `"time"`)."""
        return self._mode

    def notches(self, plugin: _PluginLike, group: str = "") -> list[TimelineNotch]:
        """Return recorded notches owned by `plugin` in `group`."""
        return list(self._notches.get(self._key(plugin, group), {}).values())

    def all_notches(self, plugin: _PluginLike) -> dict[str, list[TimelineNotch]]:
        """Return all notches owned by `plugin`, keyed by plugin-relative group name."""
        prefix = self._key(plugin)
        result = dict[str, list[TimelineNotch]]()
        for key in self._matching_keys(self._notches, plugin):
            if items := self._notches[key]:
                group = "" if key == prefix else key[len(prefix) + 1 :]
                result[group] = list(items.values())
        return result

    def add_notch(
        self,
        plugin: _PluginLike,
        data: timedelta | int | Sequence[timedelta | int | tuple[timedelta | int, timedelta | int]],
        color: Qt.GlobalColor | QColor | QRgba64 | str | int | None = Qt.GlobalColor.black,
        label: str = "",
        notch_id: Hashable | None = None,
        *,
        group: str = "",
        seekable: bool = True,
        update: bool = True,
    ) -> None:
        """Add one or more normalized notches or range spans owned by `plugin`."""
        key = self._key(plugin, group)
        bucket = self._notches.setdefault(key, {})
        for start, end in TimelineProxy._norm_data(data):
            effective_id = notch_id if notch_id is not None else complex_hash.hash(key, start, end)
            bucket[effective_id] = TimelineNotch(
                data=start,
                end_data=end,
                color=color,
                label=label,
                notch_id=notch_id,
                seekable=seekable,
            )

    def discard_notch(
        self,
        plugin: _PluginLike,
        data: timedelta | int | Sequence[timedelta | int | tuple[timedelta | int, timedelta | int]],
        notch_id: Hashable | None = None,
        *,
        group: str = "",
        update: bool = True,
    ) -> None:
        """Remove specific notch(es) owned by `plugin` matching `(data, notch_id)`."""
        key = self._key(plugin, group)
        for start, end in TimelineProxy._norm_data(data):
            effective_id = notch_id if notch_id is not None else complex_hash.hash(key, start, end)
            self._pop_entry(self._notches, key, effective_id)

    def clear_notches(self, plugin: _PluginLike, *, group: str | None = None, update: bool = True) -> None:
        """Clear notches owned by `plugin` in `group` (or all groups when `None`)."""
        for key in self._matching_keys(self._notches, plugin, group):
            self._notches.pop(key, None)

    def update(self) -> None:
        """No-op matching `TimelineProxy.update()`."""

    def _set_mode(self, value: Literal["frame", "time"]) -> None:
        self._mode = value


class HarnessPlaybackProxy(_HarnessProxyBase):
    """In-memory playback fake backing `PluginAPI.playback`."""

    refresh_nodes_count: int
    """Number of times `refresh_nodes()` was triggered while playback was active."""

    def __init__(self, harness: PluginTestHarness | None = None) -> None:
        super().__init__(harness)
        self.refresh_nodes_count = 0

    def seek(self, frame_or_time: int | timedelta, /) -> bool:
        """
        Seek to `frame_or_time` when paused, unblocked, and within clip bounds.

        Raises `NoCurrentVideoOutputError` when no video output is loaded.
        """
        if self._harness is None or self._harness.is_playing:
            return False

        voutput = self._harness.current_voutput
        frame = int(voutput.time_to_frame(frame_or_time)) if isinstance(frame_or_time, timedelta) else frame_or_time
        if not (0 <= frame < voutput.vs_output.clip.num_frames):
            return False
        if self._harness.busy:
            return False

        self._harness.set_frame(frame)
        return True

    def refresh_nodes(self) -> None:
        """Restart active playback so the harness re-queries `get_playback_nodes()`."""
        if self._harness is not None and self._harness.is_playing:
            self.refresh_nodes_count += 1
            self._harness.stop_playback()
            self._harness.start_playback()
