"""
Graphics view widget for displaying video frames.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Hashable, Iterable
from dataclasses import dataclass, field, replace
from enum import Flag, auto
from logging import getLogger
from typing import TYPE_CHECKING, Any, ClassVar, Literal, NamedTuple, override

from jetpytools import cachedproperty, clamp, complex_hash, copy_signature, cround, fallback, to_arr
from PySide6.QtCore import (
    QEvent,
    QObject,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSignalBlocker,
    Qt,
    Signal,
    Slot,
)
from PySide6.QtGui import (
    QBrush,
    QColor,
    QContextMenuEvent,
    QCursor,
    QImage,
    QKeyEvent,
    QMouseEvent,
    QNativeGestureEvent,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QPixmap,
    QResizeEvent,
    QRgba64,
    QTransform,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QGraphicsItem,
    QGraphicsObject,
    QGraphicsPixmapItem,
    QGraphicsScene,
    QGraphicsView,
    QHBoxLayout,
    QLabel,
    QMenu,
    QSizePolicy,
    QSlider,
    QStyleOptionGraphicsItem,
    QToolTip,
    QWidget,
    QWidgetAction,
)
from shiboken6 import Shiboken

from ...vsenv import run_in_background, run_in_loop
from ..settings import ActionID, SettingsManager, ShortcutManager
from ..themes import AppearanceManager
from ..whats_this import format_whats_this

if TYPE_CHECKING:
    from .hdr import HDRViewport

CompMode = QPainter.CompositionMode

logger = getLogger(__name__)


class ViewState(NamedTuple):
    pixmap: QPixmap
    zoom: float
    autofit: bool
    scene_x: float
    scene_y: float
    slider_value: int
    sar: float = 1.0
    sar_applied: bool = False

    @run_in_loop(return_future=False)
    def apply_pixmap(self, view: GraphicsView, target_size: tuple[int, int] | None = None) -> None:
        pixmap = self.pixmap

        if target_size is not None and (pixmap.width(), pixmap.height()) != target_size:
            pixmap = pixmap.scaled(
                *target_size,
                Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.FastTransformation,
            )

        view.set_pixmap(pixmap)

    @run_in_loop(return_future=False)
    def apply_frozen_state(self, view: GraphicsView) -> None:
        if self.autofit:
            view.set_autofit(True)
        else:
            with QSignalBlocker(view.slider):
                view.slider.setValue(self.slider_value)

            view.set_zoom(self.zoom)
            self.restore_view_state(view)

        if self.sar_applied:
            view.set_sar(self.sar)
            view.sar_applied = True
        else:
            view.sar_applied = False

    def restore_view_state(self, view: GraphicsView) -> None:
        if not self.autofit:
            view.update_center((self.scene_x, self.scene_y))


class RectSelectionHandle(Flag):
    """The eight directional resize handles of a rectangular selection."""

    NORTH = auto()
    SOUTH = auto()
    EAST = auto()
    WEST = auto()
    NORTH_WEST = NORTH | WEST
    NORTH_EAST = NORTH | EAST
    SOUTH_WEST = SOUTH | WEST
    SOUTH_EAST = SOUTH | EAST

    @cachedproperty
    def cursor(self) -> Qt.CursorShape:
        return {
            RectSelectionHandle.NORTH: Qt.CursorShape.SizeVerCursor,
            RectSelectionHandle.SOUTH: Qt.CursorShape.SizeVerCursor,
            RectSelectionHandle.EAST: Qt.CursorShape.SizeHorCursor,
            RectSelectionHandle.WEST: Qt.CursorShape.SizeHorCursor,
            RectSelectionHandle.NORTH_WEST: Qt.CursorShape.SizeFDiagCursor,
            RectSelectionHandle.NORTH_EAST: Qt.CursorShape.SizeBDiagCursor,
            RectSelectionHandle.SOUTH_WEST: Qt.CursorShape.SizeBDiagCursor,
            RectSelectionHandle.SOUTH_EAST: Qt.CursorShape.SizeFDiagCursor,
        }[self]

    @staticmethod
    def compute_handle_pos(rect: QRect | QRectF) -> dict[RectSelectionHandle, QPointF]:
        """
        Compute the center positions for all eight resize handles of a selection rect.

        Corner handles are listed before edge handles so that iterating in order
        gives corners priority during hit-testing.
        """
        if isinstance(rect, QRect):
            rect = rect.toRectF()
        return {
            RectSelectionHandle.NORTH_WEST: rect.topLeft(),
            RectSelectionHandle.NORTH_EAST: rect.topRight(),
            RectSelectionHandle.SOUTH_WEST: rect.bottomLeft(),
            RectSelectionHandle.SOUTH_EAST: rect.bottomRight(),
            RectSelectionHandle.NORTH: QPointF(rect.center().x(), rect.top()),
            RectSelectionHandle.SOUTH: QPointF(rect.center().x(), rect.bottom()),
            RectSelectionHandle.WEST: QPointF(rect.left(), rect.center().y()),
            RectSelectionHandle.EAST: QPointF(rect.right(), rect.center().y()),
        }


@dataclass(slots=True)
class RectSelectionDragState:
    """Transient state tracked while the user is actively dragging a rect selection."""

    mode: Literal["create", "move", "resize"]
    origin: tuple[float, float]
    initial_rect: QRect
    restore_rect: QRect
    target: _KeyId
    handle: RectSelectionHandle | None = None
    did_update: bool = False


@dataclass(frozen=True, slots=True)
class RectSelection:
    id: Hashable
    rect: QRect = field(hash=False, compare=False)
    color: QColor | None = field(default=None, hash=False, compare=False)
    width: int | None = field(default=None, hash=False, compare=False)
    shade: bool = field(default=True, hash=False, compare=False)


@dataclass(frozen=True, slots=True)
class OverlayLayer:
    id: Hashable
    pixmap: QPixmap = field(hash=False, compare=False)
    rect: QRect = field(hash=False, compare=False)
    opacity: float = field(hash=False, compare=False)
    blend_mode: CompMode = field(default=CompMode.CompositionMode_SourceOver, hash=False, compare=False)
    z_order: int = field(default=0, hash=False, compare=False)


class OverlayLayerItem(QGraphicsPixmapItem):
    def __init__(self, parent: QGraphicsItem | None = None) -> None:
        super().__init__(parent)
        self.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self.setTransformationMode(Qt.TransformationMode.FastTransformation)
        self._clip_path = QPainterPath()
        self._composition_mode = CompMode.CompositionMode_SourceOver

    @override
    def paint(self, painter: QPainter, option: QStyleOptionGraphicsItem, widget: QWidget) -> None:
        # save/restore so the blend mode can't leak into items painted after this one
        painter.save()
        painter.setCompositionMode(self._composition_mode)
        if not self._clip_path.isEmpty():
            painter.setClipPath(self._clip_path)
        super().paint(painter, option, widget)
        painter.restore()

    def set_clip_path(self, path: QPainterPath) -> None:
        if self._clip_path != path:
            self._clip_path = path
            self.update()

    def set_composition_mode(self, mode: CompMode) -> None:
        if self._composition_mode != mode:
            self._composition_mode = mode
            self.update()


class RectSelectionOverlay(QGraphicsObject):
    """Semi-transparent overlay drawn on top of the pixmap item to visualise rectangular selection regions."""

    class Selection(NamedTuple):
        """One painted selection rect in item coordinates. `None` style fields follow the overlay defaults."""

        rect: QRectF
        color: QColor | None
        width: int | None
        editable: bool = False
        shaded: bool = True

    DEFAULT_SHADE_COLOR: ClassVar[QColor] = QColor.fromRgbF(0.0, 0.0, 0.0, 0.38)
    DEFAULT_SELECTION_COLOR: ClassVar[QColor] = QColor("#FFD64F")
    DEFAULT_SELECTION_WIDTH: ClassVar[int] = 2
    HANDLE_SIZE: ClassVar[float] = 8.0

    def __init__(self, parent: QGraphicsItem | None = None) -> None:
        super().__init__(parent)
        self.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self.setVisible(False)
        self.setZValue(1)
        self._image_rect = QRectF()
        self._selections: list[RectSelectionOverlay.Selection] = []

        self._shade_color = QColor(self.DEFAULT_SHADE_COLOR)
        self._selection_color = QColor(self.DEFAULT_SELECTION_COLOR)
        self._selection_width = self.DEFAULT_SELECTION_WIDTH

    @property
    def image_rect(self) -> QRectF:
        return self._image_rect

    @image_rect.setter
    def image_rect(self, rect: QRectF) -> None:
        """Update the image bounding rect used to paint the darkened shade region."""
        if self._image_rect != rect:
            self.prepareGeometryChange()
            self._image_rect = rect

        self._update_visibility()
        self.update()

    @property
    def selections(self) -> list[Selection]:
        return self._selections.copy()

    @selections.setter
    def selections(self, selections: Iterable[Selection]) -> None:
        """Replace all painted selections. The overlay is hidden when no selection is non-empty."""
        selections = list(selections)
        if selections != self._selections:
            self.prepareGeometryChange()
            self._selections = selections

        self._update_visibility()
        self.update()

    @property
    def shade_opacity(self) -> float:
        return self._shade_color.alphaF()

    @shade_opacity.setter
    def shade_opacity(self, opacity: float) -> None:
        if self._shade_color.alphaF() != opacity:
            self._shade_color.setAlphaF(opacity)
            self.update()

    @property
    def selection_color(self) -> QColor:
        return self._selection_color

    @selection_color.setter
    def selection_color(self, color: QColor | str) -> None:
        new_color = QColor(color)
        if self._selection_color != new_color:
            self._selection_color = new_color
            self.update()

    @property
    def selection_width(self) -> int:
        return self._selection_width

    @selection_width.setter
    def selection_width(self, width: int) -> None:
        if self._selection_width != width:
            self.prepareGeometryChange()
            self._selection_width = width
            self.update()

    @override
    def boundingRect(self) -> QRectF:
        if (r := self._image_rect).isEmpty() or not self._selections:
            return r

        scale_x, scale_y = self._viewport_scale()
        margin_x = margin_y = 0.0
        for sel in self._selections:
            if sel.rect.isEmpty():
                continue
            overhang = max(fallback(sel.width, self._selection_width), 1) / 2.0
            if sel.editable:
                overhang = max(overhang, self.HANDLE_SIZE / 2.0 + 0.5)
            margin_x = max(margin_x, overhang / scale_x)
            margin_y = max(margin_y, overhang / scale_y)

        return r.adjusted(-margin_x, -margin_y, margin_x, margin_y)

    @override
    def paint(self, painter: QPainter, option: QStyleOptionGraphicsItem, widget: QWidget | None = None) -> None:
        if self._image_rect.isEmpty():
            return

        entries = ((sel, sel.rect.intersected(self._image_rect)) for sel in self._selections)
        entries = [(sel, rect) for sel, rect in entries if not rect.isEmpty()]

        if not entries:
            return

        if shaded := [rect for sel, rect in entries if sel.shaded]:
            shade_path = QPainterPath()
            shade_path.addRect(self._image_rect)
            for rect in shaded:
                rect_path = QPainterPath()
                rect_path.addRect(rect)
                shade_path = shade_path.subtracted(rect_path)

            painter.fillPath(shade_path, self._shade_color)

        scale_x = max(abs(painter.worldTransform().m11()), 1e-6)
        scale_y = max(abs(painter.worldTransform().m22()), 1e-6)
        handle_width = self.HANDLE_SIZE / scale_x
        handle_height = self.HANDLE_SIZE / scale_y

        handle_pen = QPen(QColor(20, 20, 20))
        handle_pen.setCosmetic(True)
        handle_pen.setWidth(1)

        for sel, rect in entries:
            color = sel.color if sel.color is not None else self._selection_color
            width = sel.width if sel.width is not None else self._selection_width

            pen = QPen(color)
            pen.setCosmetic(True)
            pen.setStyle(Qt.PenStyle.NoPen if width <= 0 else Qt.PenStyle.SolidLine)
            pen.setWidth(max(width, 1))
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(rect)

            if not sel.editable:
                continue

            painter.setPen(handle_pen)
            painter.setBrush(color)

            for center in RectSelectionHandle.compute_handle_pos(rect).values():
                painter.drawRect(
                    QRectF(
                        center.x() - handle_width / 2.0,
                        center.y() - handle_height / 2.0,
                        handle_width,
                        handle_height,
                    )
                )

    def _viewport_scale(self) -> tuple[float, float]:
        base_x = abs(self.sceneTransform().m11()) or 1.0
        base_y = abs(self.sceneTransform().m22()) or 1.0

        if not (views := self.scene().views()):
            return base_x, base_y

        scale_x = min(base_x * (abs(view.transform().m11()) or 1.0) for view in views)
        scale_y = min(base_y * (abs(view.transform().m22()) or 1.0) for view in views)
        return max(scale_x, 1e-6), max(scale_y, 1e-6)

    def _update_visibility(self) -> None:
        self.setVisible(not self._image_rect.isEmpty() and any(not sel.rect.isEmpty() for sel in self._selections))


class BaseGraphicsView(QGraphicsView):
    WHEEL_STEP = 15 * 8  # degrees

    wheelScrolled = Signal(int)

    # Status bar signals
    statusSavingImageStarted = Signal(str)  # message
    statusSavingImageFinished = Signal(str)  # completed message
    statusSavingImageErrored = Signal(str)  # error message

    displayTransformChanged = Signal(QTransform)
    contextMenuRequested = Signal(QContextMenuEvent)
    rectSelectionChanged = Signal(str, QRect, bool)  # identifier, rect (empty rect = removed), from_user
    rectSelectionFinished = Signal(str, QRect)  # identifier, rect

    @copy_signature(QGraphicsView.__init__)
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)

        self.angle_remainder = 0
        self.current_zoom = 1.0
        self.autofit = False

        self._sar = 1.0
        self._sar_applied = False

        self.zoom_factors = SettingsManager.global_settings.view.zoom_factors.copy()
        SettingsManager.signals.connect_global_weak(self._on_settings_changed)

        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
        self.setFrameShape(QGraphicsView.Shape.NoFrame)
        self.setBackgroundRole(QPalette.ColorRole.Button)
        self.setWhatsThis(
            format_whats_this(
                "Displays the active VapourSynth video output."
                "<ul>"
                "<li><b>Drag</b> to pan and use the <b>mouse wheel</b> to zoom around the cursor.</li>"
                "<li><b>Right-click</b> for the zoom slider, Autofit, SAR toggle, and PNG save/clipboard actions.</li>"
                "</ul>",
                title="Frame Viewer",
                doc_path="usage/workspaces/workspace/#2-frame-viewer",
            )
        )

        # HDR Support
        self._hdr_viewport: HDRViewport | None = None
        self._hdr_enabled = False

        self.graphics_scene = QGraphicsScene(self)

        self._checkerboard = self._create_checkerboard_pixmap()

        self.pixmap_item = self.graphics_scene.addPixmap(QPixmap())
        self.pixmap_item.setTransformationMode(Qt.TransformationMode.FastTransformation)
        self.setScene(self.graphics_scene)

        self._rect_selections = defaultdict[str, dict[Hashable, RectSelection]](dict)
        self._selection_styles = dict[_KeyId, tuple[QColor | None, int | None, bool]]()
        self._editable_selection: _KeyId | None = None
        self._rect_selection_drag: RectSelectionDragState | None = None
        self._init_rect_selection_overlay()

        self._overlay_layers = defaultdict[str, dict[Hashable, OverlayLayer]](dict)
        self._overlay_layer_items = dict[_KeyId, OverlayLayerItem]()

        self.wheelScrolled.connect(self._on_wheel_scrolled)

        self.context_menu = QMenu(self)

        self.slider_container = QWidget(self)
        self.slider = QSlider(Qt.Orientation.Horizontal, self.slider_container)
        self.slider.setRange(0, 100)
        self.slider.setValue(self.zoom_to_slider(1.0))
        self.slider.setMinimumWidth(100)
        self.slider.setToolTip("1.00x")
        self.slider.valueChanged.connect(self._on_slider_value_changed)

        self.slider_layout = QHBoxLayout(self.slider_container)
        self.slider_layout.addWidget(QLabel("Zoom", self.slider_container))
        self.slider_layout.addWidget(self.slider)

        self.slider_container.setLayout(self.slider_layout)

        self.slider_action = QWidgetAction(self.context_menu)
        self.slider_action.setDefaultWidget(self.slider_container)

        self.context_menu.addAction(self.slider_action)
        self.context_menu.addSeparator()

        self.autofit_action = self.context_menu.addAction("Autofit")
        self.autofit_action.setCheckable(True)
        self.autofit_action.setChecked(self.autofit)
        self.autofit_action.triggered.connect(self._on_autofit_action)

        self.apply_sar_action = self.context_menu.addAction("Toggle SAR")
        self.apply_sar_action.setCheckable(True)
        self.apply_sar_action.setChecked(self._sar_applied)
        self.apply_sar_action.setEnabled(False)  # Disabled until SAR != 1.0
        self.apply_sar_action.triggered.connect(self._set_sar_applied)

        self.save_image_action = self.context_menu.addAction("Save Current Image")
        self.save_image_action.triggered.connect(self._on_save_image_action)

        self.copy_image_action = self.context_menu.addAction("Copy Image to Clipboard")
        self.copy_image_action.triggered.connect(self._copy_image_to_clipboard)

        self._setup_shortcuts()

        AppearanceManager.signals.connect_appearance_weak(self._update_background_role)

    def _setup_shortcuts(self) -> None:
        sm = ShortcutManager()
        sm.register_shortcut(ActionID.RESET_ZOOM, lambda: self.slider.setValue(self.zoom_to_slider(1.0)), self)

        sm.register_action(ActionID.TOGGLE_SAR, self.apply_sar_action)
        sm.register_action(ActionID.AUTOFIT, self.autofit_action)
        sm.register_action(ActionID.SAVE_CURRENT_IMAGE, self.save_image_action)
        sm.register_action(ActionID.COPY_IMAGE_TO_CLIPBOARD, self.copy_image_action)

        # Add actions to the widget so shortcuts work even when context menu is hidden
        self.addActions([self.autofit_action, self.apply_sar_action, self.save_image_action, self.copy_image_action])

    @property
    def state(self) -> ViewState:
        center = self.mapToScene(self.viewport().rect().center())

        return ViewState(
            self.pixmap_item.pixmap().copy() if Shiboken.isValid(self.pixmap_item) else QPixmap(),
            self.current_zoom,
            self.autofit,
            center.x(),
            center.y(),
            self.slider.value(),
            self._sar,
            self._sar_applied,
        )

    @property
    def sar(self) -> float:
        return self._sar

    @property
    def sar_applied(self) -> bool:
        return self._sar_applied

    @sar_applied.setter
    def sar_applied(self, applied: bool) -> None:
        self._set_sar_applied(applied)

    @property
    def display_sar(self) -> float:
        return self._sar if self._sar_applied else 1.0

    @property
    def rect_selections(self) -> dict[str, list[QRect]]:
        """
        Return a snapshot of all rect selection overlays in source image pixel coordinates,
        keyed by their group identifier.
        """
        return {
            identifier: [QRect(sel.rect) for sel in group.values()]
            for identifier, group in self._rect_selections.items()
            if group
        }

    @property
    def overlay_layers(self) -> dict[str, list[tuple[Hashable, QRect, float]]]:
        """
        Return a snapshot of all overlay layers, keyed by their group identifier,
        as `(layer_id, rect, opacity)` tuples with the rect in source image pixel coordinates.
        """
        return {
            identifier: [(layer.id, QRect(layer.rect), layer.opacity) for layer in group.values()]
            for identifier, group in self._overlay_layers.items()
            if group
        }

    @property
    def editable_rect_selection(self) -> _KeyId | None:
        """
        Return the `(identifier, rect_id)` of the rect selection currently enabled for mouse editing, or None.
        Only one rect selection can be enabled at a time.
        """
        return self._editable_selection

    @override
    def contextMenuEvent(self, event: QContextMenuEvent) -> None:
        self.contextMenuRequested.emit(event)

        if not event.isAccepted():
            return

        self.context_menu.exec(event.globalPos())

    @override
    def drawBackground(self, painter: QPainter, rect: QRectF | QRect) -> None:
        if self._hdr_enabled:
            # Let the HDR background shine through
            return None

        if not Shiboken.isValid(self.pixmap_item) or self.pixmap_item.pixmap().isNull():
            return super().drawBackground(painter, rect)

        pixmap_rect = self.pixmap_item.mapRectToScene(self.pixmap_item.boundingRect())

        if (visible_rect := QRectF(rect).intersected(pixmap_rect)).isEmpty() or (zoom := self.transform().m11()) <= 0:
            return super().drawBackground(painter, rect)

        # Create brush with inverse zoom so the pattern stays fixed size on screen
        brush = QBrush(self._checkerboard)
        brush.setTransform(QTransform.fromScale(1.0 / zoom, 1.0 / zoom))

        painter.fillRect(visible_rect, brush)

        return None

    @override
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if (
            watched == self.viewport()
            and event.type() == QEvent.Type.Resize
            and self._hdr_enabled
            and self._hdr_viewport
        ):
            self._hdr_viewport.setGeometry(self.viewport().rect())
            self._sync_hdr_transform()
        return super().eventFilter(watched, event)

    @override
    def viewportEvent(self, event: QEvent) -> bool:
        if not isinstance(event, QNativeGestureEvent) or event.gestureType() != Qt.NativeGestureType.ZoomNativeGesture:
            return super().viewportEvent(event)

        delta = event.value()
        if math.isclose(delta, 0, rel_tol=1e-6) or self.autofit:
            return False

        new_zoom = self.current_zoom * (1.0 + delta)
        new_zoom = clamp(new_zoom, self.zoom_factors[0], self.zoom_factors[-1])

        if math.isclose(new_zoom, self.current_zoom, rel_tol=1e-6):
            return True

        self.set_zoom(new_zoom)

        with QSignalBlocker(self.slider):
            self.slider.setValue(self.zoom_to_slider(new_zoom))

        return True

    @override
    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        if event.type() == QResizeEvent.Type.Resize and self.autofit:
            self.set_zoom(0)

    @override
    def scrollContentsBy(self, dx: int, dy: int) -> None:
        super().scrollContentsBy(dx, dy)
        if self._hdr_enabled and self._hdr_viewport:
            # Re-align the child viewport widget to prevent scrolling translation
            self._hdr_viewport.setGeometry(self.viewport().rect())
            self._sync_hdr_transform()

    @override
    def wheelEvent(self, event: QWheelEvent) -> None:
        if self.autofit:
            return event.ignore()

        modifier = event.modifiers()

        if modifier == Qt.KeyboardModifier.ControlModifier:
            angle_delta_y = event.angleDelta().y()

            # check if wheel wasn't rotated the other way since last rotation
            if self.angle_remainder * angle_delta_y < 0:
                self.angle_remainder = 0

            self.angle_remainder += angle_delta_y

            if abs(self.angle_remainder) >= self.WHEEL_STEP:
                self.wheelScrolled.emit(math.trunc(self.angle_remainder / self.WHEEL_STEP))
                self.angle_remainder = int(math.fmod(self.angle_remainder, self.WHEEL_STEP))
            return None

        if modifier == Qt.KeyboardModifier.ShiftModifier:
            # Translate vertical scroll to horizontal scroll
            delta = event.angleDelta().y()
            self.horizontalScrollBar().setValue(self.horizontalScrollBar().value() - delta)
            return None

        return super().wheelEvent(event)

    def slider_to_zoom(self, slider_val: int) -> float:
        num_factors = len(self.zoom_factors)
        index = cround(slider_val / 100.0 * (num_factors - 1))
        index = clamp(index, 0, num_factors - 1)
        return self.zoom_factors[index]

    def zoom_to_slider(self, zoom: float) -> int:
        # Find the index of this zoom factor (or closest)
        try:
            index = self.zoom_factors.index(zoom)
        except ValueError:
            index = min(range(len(self.zoom_factors)), key=lambda i: abs(self.zoom_factors[i] - zoom))

        if (num_factors := len(self.zoom_factors)) <= 1:
            return 50

        return cround(index / (num_factors - 1) * 100)

    def set_zoom(self, value: float) -> None:
        target_zoom = value

        if value:
            self.current_zoom = value

        if value == 0:
            if not Shiboken.isValid(self.pixmap_item) or self.pixmap_item.pixmap().isNull():
                return

            viewport = self.viewport()
            rect = self.pixmap_item.mapRectToScene(self.pixmap_item.boundingRect())
            target_zoom = min(viewport.width() / rect.width(), viewport.height() / rect.height())

        current_scale = self.transform().m11()

        if math.isclose(current_scale, target_zoom, abs_tol=1e-6):
            return

        self._apply_zoom_value(target_zoom)

    def set_autofit(self, enabled: bool) -> None:
        self.autofit = enabled
        self.autofit_action.setChecked(self.autofit)

        if self.autofit:
            self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self.slider_container.setDisabled(True)
            self.set_zoom(0)
        else:
            self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            self.slider_container.setDisabled(False)
            self.set_zoom(self.slider_to_zoom(self.slider.value()))

    def clear_scene(self) -> None:
        self.graphics_scene.clear()

    def reset_scene(self) -> None:
        self.clear_scene()

        self.pixmap_item = self.graphics_scene.addPixmap(QPixmap())
        self.pixmap_item.setTransformationMode(Qt.TransformationMode.FastTransformation)
        self._init_rect_selection_overlay()
        self._sync_overlay_layers()

        # Re-apply SAR transform if it was enabled
        self._update_sar_transform()

        self.setScene(self.graphics_scene)

    def set_pixmap(self, pixmap: QPixmap, hdr_image: QImage | None = None) -> None:
        """
        Set the current frame.
        If hdr_image is provided and HDR is enabled, it will use the HDR viewport.
        """
        if not Shiboken.isValid(self.pixmap_item):
            return

        pixmap.setDevicePixelRatio(self.devicePixelRatio())
        old_size = self.pixmap_item.pixmap().deviceIndependentSize()
        self.pixmap_item.setPixmap(pixmap)

        if self._hdr_enabled and hdr_image and self._hdr_viewport:
            # Hide the 8-bit pixmap so the HDR viewport behind it is visible
            self.pixmap_item.setVisible(False)
            self._hdr_viewport.set_image(hdr_image)
        else:
            self.pixmap_item.setVisible(True)

        self._update_rect_selection_overlay()
        self._sync_overlay_layers()

        if old_size != pixmap.deviceIndependentSize():
            self.update_scene_rect()

            if self.autofit:
                self.set_zoom(0)

        if self._hdr_enabled and self._hdr_viewport:
            self._sync_hdr_transform()

    def set_hdr_enabled(self, enabled: bool) -> None:
        from .hdr import HDRViewport

        if self._hdr_enabled == enabled:
            return

        self._hdr_enabled = enabled

        if enabled:
            v = self.viewport()

            if not self._hdr_viewport:
                # Parent to the viewport so it draws on top of viewport background
                self._hdr_viewport = HDRViewport(v)
                v.installEventFilter(self)

            self._hdr_viewport.setGeometry(v.rect())
            self._hdr_viewport.show()
            self.pixmap_item.setVisible(False)
            self._sync_hdr_transform()
        else:
            if self._hdr_viewport:
                self._hdr_viewport.hide()

            self.pixmap_item.setVisible(True)

        self._sync_overlay_layers()
        self.update()

    def update_scene_rect(self) -> None:
        if not Shiboken.isValid(self.pixmap_item):
            return
        self.setSceneRect(self.pixmap_item.mapRectToScene(self.pixmap_item.boundingRect()))
        self.viewport().updateGeometry()
        self._update_rect_selection_overlay()

    def update_center(self, ref: QGraphicsView | tuple[float, float], /) -> None:
        if isinstance(ref, QGraphicsView):
            center = ref.mapToScene(ref.viewport().rect().center())
            center_x, center_y = center.x(), center.y()
        else:
            center_x, center_y = ref

        # Compensate for centerOn's 1-pixel rounding drift
        zoom = self.transform().m11() or 1.0
        half_pixel = 0.5 / zoom
        self.centerOn(center_x + half_pixel, center_y + half_pixel)

    def set_sar(self, sar: float) -> None:
        if not math.isfinite(sar) or sar <= 0:
            sar = 1.0

        if self._sar == sar:
            return

        self._sar = sar
        has_sar = not math.isclose(sar, 1.0)

        if self.apply_sar_action.isEnabled() != has_sar:
            self.apply_sar_action.setEnabled(has_sar)

        if not has_sar:
            self._set_sar_applied(False)
        else:
            self._update_sar_transform()

    def map_to_image(self, point: QPoint | QPointF) -> QPointF:
        """
        Map a point from view coordinates to the source image's pixel coordinate space.

        Args:
            point: The point in viewport or widget local coordinates.

        Returns:
            The corresponding point in the source image's pixel coordinates,
            or (-1, -1) when the scene has been cleared.
        """
        if not Shiboken.isValid(self.pixmap_item):
            return QPointF(-1, -1)

        # PySide6 has no QPointF overload of mapToScene,
        # and rounding to QPoint loses sub-pixel positions at fractional device pixel ratios.
        view_to_scene, _ = self.viewportTransform().inverted()
        item_pos = self.pixmap_item.mapFromScene(view_to_scene.map(QPointF(point)))

        scale_x, scale_y = self._image_scale_factors

        return QPointF(item_pos.x() * scale_x, item_pos.y() * scale_y)

    def add_rect_selection(
        self,
        identifier: str,
        rect: QRect,
        color: Qt.GlobalColor | QColor | QRgba64 | str | int = "#FFD64F",
        width: int | None = None,
        rect_id: Hashable | None = None,
        editable: bool = False,
        finished: bool = False,
        shade: bool = True,
    ) -> Hashable:
        """
        Add (or replace) a rect selection overlay in source image pixel coordinates.

        Args:
            identifier: The group identifier of the selection.
            rect: The bounding QRect, clamped to the image bounds.
                An empty QRect removes the selection with the resulting ID instead.
            color: The outline color, or None to follow the overlay default outline color.
            width: The outline width in pixels, or None to follow the overlay default outline width.
            rect_id: An optional hashable ID to uniquely identify this selection within the group.
                Defaults to a hash of the identifier and the clamped rect.
            editable: If True, make this selection the one enabled for mouse editing.
                Only one selection can be enabled at a time.
            finished: If True, emits rectSelectionFinished signal as well.
            shade: If True, darken the image area outside the selection.

        Returns:
            The ID of the selection, to pass to `discard_rect_selection` and `set_rect_selection_editable`.
        """
        nrect = self._normalize_rect_selection(rect)
        sel_id = rect_id if rect_id is not None else self._default_selection_id(identifier, nrect)
        keyid = _KeyId(identifier, sel_id)

        editable_changed = False
        if editable and self._editable_selection != keyid:
            self._editable_selection = keyid
            editable_changed = True

        if nrect.isEmpty():
            if self._remove_selection(*keyid):
                self._after_selection_mutated(
                    identifier, QRect(), emit_changed=True, emit_finished=finished, from_user=False
                )
            elif editable_changed:
                self._update_rect_selection_overlay()
                self._update_rect_selection_cursor()
        else:
            color_value = QColor(color) if color is not None else None
            width_value = max(width, 0) if width is not None else None
            self._rect_selections[identifier][sel_id] = RectSelection(sel_id, nrect, color_value, width_value, shade)
            self._selection_styles[keyid] = (color_value, width_value, shade)
            self._after_selection_mutated(
                identifier, QRect(nrect), emit_changed=True, emit_finished=finished, from_user=False
            )

        return sel_id

    def set_rect_selection_editable(self, identifier: str, rect_id: Hashable, editable: bool) -> None:
        """
        Enable or disable mouse editing (create/move/resize drags, handles) of a rect selection.

        Only one rect selection can be enabled at a time.

        Args:
            identifier: The group identifier of the selection.
            rect_id: The ID returned by `add_rect_selection`.
            editable: Whether to enable mouse editing of this selection.
        """
        keyid = _KeyId(identifier, rect_id)
        if editable:
            self._editable_selection = keyid
        elif self._editable_selection == keyid:
            self._editable_selection = None
            self._rect_selection_drag = None

        self._update_rect_selection_overlay()
        self._update_rect_selection_cursor()

    def discard_rect_selection(self, identifier: str, rect: QRect, rect_id: Hashable | None = None) -> None:
        """
        Remove a specific rect selection from the given group.

        Args:
            identifier: The group identifier of the selection to remove.
            rect: The rect passed to `add_rect_selection`.
            rect_id: The ID returned by `add_rect_selection`, if one was supplied there.
        """
        sel_id = (
            rect_id
            if rect_id is not None
            else self._default_selection_id(identifier, self._normalize_rect_selection(rect))
        )

        if self._remove_selection(identifier, sel_id):
            self._after_selection_mutated(identifier, QRect(), emit_changed=True, emit_finished=False, from_user=False)

    def clear_rect_selections(self, identifier: str | Iterable[str]) -> None:
        """
        Clear all rect selections of the given group identifier(s).

        Args:
            identifier: A single identifier or an iterable of identifiers to clear.
        """
        for ident in to_arr(identifier):
            if self._rect_selections.pop(ident, None):
                self._after_selection_mutated(ident, QRect(), emit_changed=True, emit_finished=False, from_user=False)

    def set_overlay_layer(
        self,
        identifier: str,
        layer_id: Hashable,
        pixmap: QPixmap,
        rect: QRect,
        opacity: float = 1.0,
        blend_mode: CompMode = CompMode.CompositionMode_SourceOver,
        z_order: int = 0,
    ) -> None:
        """
        Add (or replace) an overlay layer drawn on top of the current frame.

        The pixmap is drawn in base-image coordinate space — scaled by
        `base_size / pixmap_size` when its resolution differs from the base image —
        and clipped to `rect`. Layers are hidden while HDR mode is enabled.

        Args:
            identifier: The group identifier of the layer.
            layer_id: A hashable ID uniquely identifying this layer within the group.
            pixmap: The overlay image. A null pixmap removes the layer instead.
            rect: The clipping rect in source image pixel coordinates, clamped to the image bounds.
                An empty rect removes the layer instead.
            opacity: The layer opacity, clamped to [0, 1].
            blend_mode: The composition mode used to blend the layer with the content below it.
            z_order: Stacking order of the layer. Higher values are painted on top; equal values
                keep their insertion order.
        """
        normalized = self._normalize_rect_selection(rect)

        if pixmap.isNull() or normalized.isEmpty():
            self.remove_overlay_layer(identifier, layer_id)
            return

        pixmap.setDevicePixelRatio(self.devicePixelRatio())
        self._overlay_layers[identifier][layer_id] = OverlayLayer(
            layer_id,
            pixmap,
            normalized,
            clamp(opacity, 0.0, 1.0),
            blend_mode,
            z_order,
        )
        self._sync_overlay_layers()

    def remove_overlay_layer(self, identifier: str, layer_id: Hashable) -> None:
        """
        Remove an overlay layer from the given group.

        Args:
            identifier: The group identifier of the layer.
            layer_id: The ID supplied to `set_overlay_layer`.
        """
        if (group := self._overlay_layers.get(identifier)) is None or layer_id not in group:
            return

        del group[layer_id]
        if not group:
            self._overlay_layers.pop(identifier, None)

        self._sync_overlay_layers()

    def clear_overlay_layers(self, identifier: str | Iterable[str]) -> None:
        """
        Clear all overlay layers of the given group identifier(s).

        Args:
            identifier: A single identifier or an iterable of identifiers to clear.
        """
        removed = False
        for ident in to_arr(identifier):
            if self._overlay_layers.pop(ident, None):
                removed = True

        if removed:
            self._sync_overlay_layers()

    def _sync_hdr_transform(self) -> None:
        if not self._hdr_enabled or not self._hdr_viewport:
            return
        # Combine the GraphicsView transform (zoom/pan) with the Item transform (SAR)
        self._hdr_viewport.set_video_transform(self.pixmap_item.sceneTransform() * self.viewportTransform())

    @staticmethod
    def _create_checkerboard_pixmap() -> QPixmap:
        size = SettingsManager.global_settings.view.checkerboard_size
        pixmap = QPixmap(size * 2, size * 2)
        pixmap.fill(Qt.GlobalColor.white)

        with QPainter(pixmap) as painter:
            painter.fillRect(0, 0, size, size, Qt.GlobalColor.lightGray)
            painter.fillRect(size, size, size, size, Qt.GlobalColor.lightGray)
        return pixmap

    def _update_background_role(self) -> None:
        self.viewport().setBackgroundRole(QPalette.ColorRole.Button)
        self.viewport().setAutoFillBackground(True)
        self.viewport().update()

    @Slot(bool)
    def _set_sar_applied(self, applied: bool) -> None:
        if self._sar_applied == applied:
            return

        self._sar_applied = applied

        if self.apply_sar_action.isChecked() != applied:
            self.apply_sar_action.setChecked(applied)

        self._update_sar_transform()

    def _update_sar_transform(self) -> None:
        if not Shiboken.isValid(self.pixmap_item):
            return
        scale = self._sar if self._sar_applied else 1.0
        transform = QTransform().scale(scale, 1.0)

        if self.pixmap_item.transform() != transform:
            self.pixmap_item.setTransform(transform)
            self.displayTransformChanged.emit(transform)
            self.update_scene_rect()
            self.set_zoom(0 if self.autofit else self.current_zoom)
            self._sync_hdr_transform()

    def _init_rect_selection_overlay(self) -> None:
        self._rect_selection_overlay = RectSelectionOverlay(self.pixmap_item)
        self._update_rect_selection_overlay()

    def _update_rect_selection_overlay(self) -> None:
        if not Shiboken.isValid(self.pixmap_item) or not Shiboken.isValid(self._rect_selection_overlay):
            return
        self._rect_selection_overlay.image_rect = self.pixmap_item.boundingRect()

        # Convert image rects to item rects
        scale_x, scale_y = self._image_scale_factors

        def to_item_rect(rect: QRect) -> QRectF:
            rectf = rect.toRectF()
            return QRectF(rectf.x() / scale_x, rectf.y() / scale_y, rectf.width() / scale_x, rectf.height() / scale_y)

        selections = [
            RectSelectionOverlay.Selection(
                to_item_rect(sel.rect),
                sel.color,
                sel.width,
                editable=self._editable_selection == (identifier, sel.id),
                shaded=sel.shade,
            )
            for identifier, group in self._rect_selections.items()
            for sel in group.values()
        ]

        self._rect_selection_overlay.selections = selections

    def _sync_overlay_layers(self) -> None:
        if not Shiboken.isValid(self.pixmap_item):
            return

        base = self.pixmap_item.pixmap()
        dpr_x, dpr_y = self._image_scale_factors

        for key, item in self._overlay_layer_items.copy().items():
            if (
                self._overlay_layers.get(key.identifier, {}).get(key.id) is None
                or not Shiboken.isValid(item)
                or item.parentItem() is not self.pixmap_item
            ):
                if Shiboken.isValid(item):
                    self.graphics_scene.removeItem(item)
                del self._overlay_layer_items[key]

        for identifier, group in self._overlay_layers.items():
            for layer_id in group:
                if (keyid := _KeyId(identifier, layer_id)) not in self._overlay_layer_items:
                    self._overlay_layer_items[keyid] = OverlayLayerItem(self.pixmap_item)

        ordered = sorted(
            (
                (identifier, group, layer_id, layer)
                for identifier, group in self._overlay_layers.items()
                for layer_id, layer in group.items()
            ),
            key=lambda entry: entry[3].z_order,
        )
        total = len(ordered)

        for index, (identifier, group, layer_id, layer) in enumerate(ordered):
            item = self._overlay_layer_items[_KeyId(identifier, layer_id)]
            pixmap = layer.pixmap

            if base.isNull() or pixmap.isNull():
                item.setVisible(False)
                continue

            rect = self._normalize_rect_selection(layer.rect)
            if layer.rect != rect:
                layer = replace(layer, rect=rect)
                group[layer_id] = layer

            if rect.isEmpty():
                item.setVisible(False)
                continue

            item.setPixmap(pixmap)
            scale_x = base.width() / pixmap.width()
            scale_y = base.height() / pixmap.height()
            item.setTransform(QTransform.fromScale(scale_x, scale_y))

            clip = QRectF(
                rect.x() / dpr_x / scale_x,
                rect.y() / dpr_y / scale_y,
                rect.width() / dpr_x / scale_x,
                rect.height() / dpr_y / scale_y,
            )
            clip_path = QPainterPath()
            clip_path.addRect(clip)
            item.set_clip_path(clip_path)

            item.setOpacity(layer.opacity)
            item.set_composition_mode(layer.blend_mode)
            item.setZValue(0.5 if total <= 1 else 0.5 + 0.49 * index / (total - 1))
            item.setVisible(not self._hdr_enabled)

    def _default_selection_id(self, identifier: str, norm_rect: QRect) -> Hashable:
        return complex_hash.hash(identifier, norm_rect.x(), norm_rect.y(), norm_rect.width(), norm_rect.height())

    def _get_selection_rect(self, identifier: str, sel_id: Hashable) -> QRect:
        if (group := self._rect_selections.get(identifier)) is None:
            return QRect()
        if (sel := group.get(sel_id)) is not None:
            return QRect(sel.rect)
        return QRect()

    def _set_selection(
        self,
        identifier: str,
        sel_id: Hashable,
        rect: QRect,
        emit_changed: bool,
        emit_finished: bool,
    ) -> None:
        rect = self._normalize_rect_selection(rect)
        group = self._rect_selections.get(identifier)
        existing = group.get(sel_id) if group is not None else None

        if existing is not None and existing.rect == rect:
            if emit_finished:
                self.rectSelectionFinished.emit(identifier, QRect(rect))
            return

        if rect.isEmpty():
            if existing is None:
                if emit_finished:
                    self.rectSelectionFinished.emit(identifier, QRect())
                return
            self._remove_selection(identifier, sel_id)
            changed_rect = QRect()
        else:
            keyid = _KeyId(identifier, sel_id)
            if existing is not None:
                color, width, shade = existing.color, existing.width, existing.shade
                self._rect_selections[identifier][sel_id] = replace(existing, rect=QRect(rect))
            else:
                color, width, shade = self._selection_styles.get(keyid, (None, None, True))
                self._rect_selections[identifier][sel_id] = RectSelection(sel_id, QRect(rect), color, width, shade)
            self._selection_styles[keyid] = (color, width, shade)
            changed_rect = QRect(rect)

        self._after_selection_mutated(
            identifier,
            changed_rect,
            emit_changed=emit_changed,
            emit_finished=emit_finished,
            from_user=True,
        )

    def _remove_selection(self, identifier: str, sel_id: Hashable) -> bool:
        if (group := self._rect_selections.get(identifier)) is None or sel_id not in group:
            return False

        del group[sel_id]
        if not group:
            self._rect_selections.pop(identifier, None)

        return True

    def _after_selection_mutated(
        self,
        identifier: str,
        rect: QRect,
        emit_changed: bool,
        emit_finished: bool,
        from_user: bool,
    ) -> None:
        self._update_rect_selection_overlay()

        if emit_changed:
            self.rectSelectionChanged.emit(identifier, rect, from_user)
        if emit_finished:
            self.rectSelectionFinished.emit(identifier, rect)

    def _normalize_rect_selection(self, rect: QRect) -> QRect:
        """
        Clamp a rect to image bounds.
        Return an empty QRect if the result is degenerate.
        """
        if rect.isEmpty() or not Shiboken.isValid(self.pixmap_item) or (pixmap := self.pixmap_item.pixmap()).isNull():
            return QRect()

        return clamp_rect_to_bounds(rect, pixmap.width(), pixmap.height())

    @property
    def _image_rect(self) -> QRectF:
        if not Shiboken.isValid(self.pixmap_item):
            return QRectF()
        pixmap = self.pixmap_item.pixmap()
        return QRectF(0.0, 0.0, pixmap.width(), pixmap.height())

    @property
    def _image_scale_factors(self) -> tuple[float, float]:
        if (
            not Shiboken.isValid(self.pixmap_item)
            or (pixmap := self.pixmap_item.pixmap()).isNull()
            or (bounds := self.pixmap_item.boundingRect()).isEmpty()
        ):
            return 1.0, 1.0

        return pixmap.width() / bounds.width(), pixmap.height() / bounds.height()

    def _clamp_image_pos(self, pos: QPointF) -> QPointF:
        image_rect = self._image_rect
        return QPointF(
            clamp(pos.x(), image_rect.left(), image_rect.right()),
            clamp(pos.y(), image_rect.top(), image_rect.bottom()),
        )

    @staticmethod
    def _rect_selection_edges(rect: QRect) -> tuple[int, int, int, int]:
        """Return (x0, y0, x1, y1) using exclusive-end convention (not Qt's right/bottom)."""
        return rect.x(), rect.y(), rect.x() + rect.width(), rect.y() + rect.height()

    @property
    def _editable_rect(self) -> QRect:
        """Return the rect of the selection currently enabled for editing (empty if none)."""
        return QRect() if self._editable_selection is None else self._get_selection_rect(*self._editable_selection)

    def _rect_selection_handle_at(self, pos: QPointF, rect: QRect) -> RectSelectionHandle | None:
        """Hit-test which resize handle of the given rect the image-space position falls on, or None."""
        if rect.isEmpty():
            return None

        item_transform = self.pixmap_item.transform()
        scale_x, scale_y = (
            max(abs(self.transform().m11() * item_transform.m11()), 1e-6),
            max(abs(self.transform().m22() * item_transform.m22()), 1e-6),
        )
        tolerance_x = 8.0 / scale_x
        tolerance_y = 8.0 / scale_y

        # Corners are tested before edges (iteration order of compute_handle_pos)
        for handle, center in RectSelectionHandle.compute_handle_pos(rect).items():
            handle_rect = QRectF(
                center.x() - tolerance_x / 2.0,
                center.y() - tolerance_y / 2.0,
                tolerance_x,
                tolerance_y,
            )
            if handle_rect.contains(pos):
                return handle

        return None

    def _update_rect_selection_cursor(self, pos: QPoint | QPointF | None = None) -> None:
        if self._editable_selection is None or not Shiboken.isValid(self.pixmap_item):
            self.viewport().setCursor(Qt.CursorShape.OpenHandCursor)
            return

        if pos is None:
            pos = self.viewport().mapFromGlobal(QCursor.pos())

        image_pos = self.map_to_image(pos)
        if not self._image_rect.contains(image_pos):
            self.viewport().setCursor(Qt.CursorShape.CrossCursor)
            return

        target = self._editable_rect
        handle = self._rect_selection_handle_at(image_pos, target)

        if handle is not None:
            self.viewport().setCursor(handle.cursor)
        elif not target.isEmpty() and QRectF(target).contains(image_pos):
            self.viewport().setCursor(Qt.CursorShape.SizeAllCursor)
        else:
            self.viewport().setCursor(Qt.CursorShape.CrossCursor)

    def _start_rect_selection_drag(self, event: QMouseEvent) -> bool:
        if (
            self._editable_selection is None
            or not Shiboken.isValid(self.pixmap_item)
            or self.pixmap_item.pixmap().isNull()
            or event.button() != Qt.MouseButton.LeftButton
        ):
            return False

        image_pos = self.map_to_image(event.position())
        if not self._image_rect.contains(image_pos):
            return False

        image_pos = self._clamp_image_pos(image_pos)
        target = self._editable_rect
        handle = self._rect_selection_handle_at(image_pos, target)
        mode: Literal["create", "move", "resize"]

        if handle is not None and not target.isEmpty():
            mode = "resize"
        elif handle is None and not target.isEmpty() and QRectF(target).contains(image_pos):
            mode = "move"
        else:
            mode = "create"

        self._rect_selection_drag = RectSelectionDragState(
            mode=mode,
            origin=(image_pos.x(), image_pos.y()),
            initial_rect=target,
            restore_rect=target,
            target=self._editable_selection,
            handle=handle,
        )

        if mode == "move":
            self.viewport().setCursor(Qt.CursorShape.SizeAllCursor)
        elif mode == "resize" and handle is not None:
            self.viewport().setCursor(handle.cursor)
        else:
            self.viewport().setCursor(Qt.CursorShape.CrossCursor)

        event.accept()
        return True

    def _update_rect_selection_drag(self, event: QMouseEvent) -> bool:
        if self._rect_selection_drag is None:
            return False

        image_pos = self._clamp_image_pos(self.map_to_image(event.position()))
        drag = self._rect_selection_drag

        if drag.mode == "create":
            rect = self._rect_from_points(QPointF(*drag.origin), image_pos)
        elif drag.mode == "move" and not drag.initial_rect.isEmpty():
            rect = self._move_rect_selection(drag.initial_rect, QPointF(*drag.origin), image_pos)
        elif drag.mode == "resize" and not drag.initial_rect.isEmpty() and drag.handle is not None:
            rect = self._resize_rect_selection(drag.initial_rect, image_pos, drag.handle)
        else:
            rect = QRect()

        if not rect.isEmpty():
            self._set_selection(*drag.target, rect, emit_changed=True, emit_finished=False)
            drag.did_update = True

        event.accept()
        return True

    def _finish_rect_selection_drag(self, event: QMouseEvent) -> bool:
        if self._rect_selection_drag is None or event.button() != Qt.MouseButton.LeftButton:
            return False

        drag = self._rect_selection_drag
        self._rect_selection_drag = None

        if not drag.did_update:
            # Click without drag in create mode clears the selection
            # Click without drag on a handle/interior preserves the selection
            rect = QRect() if drag.mode == "create" else drag.restore_rect
            self._set_selection(*drag.target, rect, emit_changed=True, emit_finished=True)
        else:
            self.rectSelectionFinished.emit(drag.target[0], self._get_selection_rect(*drag.target))

        self._update_rect_selection_cursor(event.position())
        event.accept()
        return True

    def _cancel_rect_selection_drag(self, event: QKeyEvent) -> bool:
        if self._rect_selection_drag is None or event.key() != Qt.Key.Key_Escape:
            return False

        drag = self._rect_selection_drag
        self._rect_selection_drag = None
        self._set_selection(*drag.target, drag.restore_rect, emit_changed=True, emit_finished=True)
        self._update_rect_selection_cursor()

        event.accept()
        return True

    def _rect_from_points(self, start: QPointF, end: QPointF) -> QRect:
        """Build a normalized rect from two corner points."""
        x0 = cround(min(start.x(), end.x()))
        y0 = cround(min(start.y(), end.y()))
        x1 = cround(max(start.x(), end.x()))
        y1 = cround(max(start.y(), end.y()))
        return self._normalize_rect_selection(QRect(x0, y0, x1 - x0, y1 - y0))

    def _move_rect_selection(self, rect: QRect, start: QPointF, end: QPointF) -> QRect:
        """Translate the selection rect by the drag delta, clamping to image bounds."""
        pixmap = self.pixmap_item.pixmap()

        image_w, image_h = pixmap.width(), pixmap.height()
        dx = cround(end.x() - start.x())
        dy = cround(end.y() - start.y())

        x0 = clamp(rect.x() + dx, 0, max(image_w - rect.width(), 0))
        y0 = clamp(rect.y() + dy, 0, max(image_h - rect.height(), 0))
        return QRect(x0, y0, rect.width(), rect.height())

    def _resize_rect_selection(self, rect: QRect, pos: QPointF, handle: RectSelectionHandle) -> QRect:
        """Resize the selection by moving the edge(s) corresponding to the active handle."""
        pixmap = self.pixmap_item.pixmap()

        image_w, image_h = pixmap.width(), pixmap.height()
        x0, y0, x1, y1 = self._rect_selection_edges(rect)
        px = cround(pos.x())
        py = cround(pos.y())

        if handle & RectSelectionHandle.WEST:
            x0 = clamp(px, 0, x1 - 1)
        if handle & RectSelectionHandle.EAST:
            x1 = clamp(px, x0 + 1, image_w)
        if handle & RectSelectionHandle.NORTH:
            y0 = clamp(py, 0, y1 - 1)
        if handle & RectSelectionHandle.SOUTH:
            y1 = clamp(py, y0 + 1, image_h)

        return self._normalize_rect_selection(QRect(x0, y0, x1 - x0, y1 - y0))

    def _on_settings_changed(self) -> None:
        settings = SettingsManager.global_settings.view
        new_factors = settings.zoom_factors.copy()

        if new_factors != self.zoom_factors:
            current_zoom = self.slider_to_zoom(self.slider.value())
            self.zoom_factors = new_factors
            self.slider.setValue(self.zoom_to_slider(current_zoom))

    @Slot(float)
    def _apply_zoom_value(self, value: float) -> None:
        self.setTransform(QTransform().scale(value, value))
        self._sync_hdr_transform()

    @Slot()
    def _on_autofit_action(self) -> None:
        self.set_autofit(not self.autofit)

    @Slot(int)
    def _on_slider_value_changed(self, value: int) -> None:
        zoom = self.slider_to_zoom(value)
        zoom_text = f"{zoom:.2f}x"
        self.slider.setToolTip(zoom_text)

        if self.slider.isVisible() or self.isVisible():
            QToolTip.showText(QCursor.pos(), zoom_text, self.slider)

        self.set_zoom(zoom)

    @Slot(int)
    def _on_wheel_scrolled(self, steps: int) -> None:
        # Calculate step size based on number of zoom factors
        num_factors = len(self.zoom_factors)
        step_size = 100 / (num_factors - 1) if num_factors > 1 else 100
        new_value = clamp(self.slider.value() + cround(steps * step_size), 0, 100)
        self.slider.setValue(new_value)

    @Slot()
    def _on_save_image_action(self) -> None:
        if (pixmap := self.pixmap_item.pixmap()).isNull():
            return

        file_path, _ = QFileDialog.getSaveFileName(
            self,
            "Save Image",
            "",
            "PNG Files (*.png);;All Files (*)",
        )

        if file_path:
            logger.debug("Saving image to %s", file_path)
            self._save_image(pixmap.toImage(), file_path)

    @run_in_background(name="SaveImage")
    def _save_image(self, image: QImage, file_path: str, fmt: str = "PNG") -> None:
        self.statusSavingImageStarted.emit("Saving image...")

        if image.format() == QImage.Format.Format_RGB30:
            image = image.convertToFormat(QImage.Format.Format_RGBA64)
        try:
            # The stubs are actually wrong here
            saved = image.save(file_path, fmt, SettingsManager.global_settings.view.png_compression_level)  # type: ignore[pyrefly:no-matching-overload,ty:no-matching-overload]
        except Exception:
            logger.exception("Error saving image:")
            self.statusSavingImageErrored.emit("Failed to save image")
            return

        if not saved:
            logger.error("Failed to save image to %r", file_path)
            self.statusSavingImageErrored.emit("Failed to save image")
            return

        logger.info("Saved image to %r", file_path)
        self.statusSavingImageFinished.emit("Saved")

    @Slot()
    def _copy_image_to_clipboard(self) -> None:
        if (pixmap := self.pixmap_item.pixmap()).isNull():
            logger.error("No image to copy")
            return

        QApplication.clipboard().setPixmap(pixmap)
        logger.info("Copied image to clipboard")
        self.statusSavingImageFinished.emit("Copied image to clipboard")


class GraphicsView(BaseGraphicsView):
    zoomChanged = Signal(float)
    autofitChanged = Signal(bool)

    mouseMoved = Signal(QMouseEvent)
    mousePressed = Signal(QMouseEvent)
    mouseReleased = Signal(QMouseEvent)
    keyPressed = Signal(QKeyEvent)
    keyReleased = Signal(QKeyEvent)

    @copy_signature(QGraphicsView.__init__)
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.setMouseTracking(True)
        self._panning = False

    @property
    def is_panning(self) -> bool:
        """Whether a left-button drag is scrolling the view."""
        return self._panning

    @override
    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._panning and not event.buttons() & Qt.MouseButton.LeftButton:
            self.end_pan()

        if self._update_rect_selection_drag(event):
            if self.isVisible():
                self.mouseMoved.emit(event)
            return

        super().mouseMoveEvent(event)

        if self._editable_selection is not None:
            self._update_rect_selection_cursor(event.position())

        if self.hasMouseTracking() and self.isVisible():
            self.mouseMoved.emit(event)

    @override
    def mousePressEvent(self, event: QMouseEvent) -> None:
        if self._start_rect_selection_drag(event):
            if self.isVisible():
                self.mousePressed.emit(event)
            return

        super().mousePressEvent(event)

        if event.button() == Qt.MouseButton.LeftButton:
            self._panning = True

        if self.isVisible():
            self.mousePressed.emit(event)

    @override
    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._finish_rect_selection_drag(event):
            if self.isVisible():
                self.mouseReleased.emit(event)
            return

        super().mouseReleaseEvent(event)

        if event.button() == Qt.MouseButton.LeftButton:
            self._panning = False
            self.viewport().releaseMouse()

        if self.isVisible():
            self.mouseReleased.emit(event)

    @override
    def keyPressEvent(self, event: QKeyEvent) -> None:
        if self._cancel_rect_selection_drag(event):
            if self.isVisible():
                self.keyPressed.emit(event)
            return

        super().keyPressEvent(event)

        if self.isVisible():
            self.keyPressed.emit(event)

    @override
    def keyReleaseEvent(self, event: QKeyEvent) -> None:
        super().keyReleaseEvent(event)

        if self.isVisible():
            self.keyReleased.emit(event)

    @override
    def set_zoom(self, value: float) -> None:
        super().set_zoom(value)

        if value:
            self.zoomChanged.emit(self.current_zoom)

    def start_pan(self) -> None:
        """
        Continue at the cursor a pan that started in another view.

        Plugins are not notified, because the button was pressed only once.
        """
        self._panning = True
        super().mousePressEvent(self._make_pan_event(QEvent.Type.MouseButtonPress, Qt.MouseButton.LeftButton))
        self.viewport().grabMouse()

    def end_pan(self) -> None:
        """End the current pan without a mouse release. Plugins are not notified."""
        if not self._panning:
            return

        self._panning = False
        self.viewport().releaseMouse()
        super().mouseReleaseEvent(self._make_pan_event(QEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton))

    @Slot()
    @override
    def _on_autofit_action(self) -> None:
        super()._on_autofit_action()

        self.autofitChanged.emit(self.autofit)

    def _make_pan_event(self, kind: QEvent.Type, buttons: Qt.MouseButton) -> QMouseEvent:
        global_pos = QCursor.pos().toPointF()

        return QMouseEvent(
            kind,
            self.viewport().mapFromGlobal(global_pos),
            global_pos,
            Qt.MouseButton.LeftButton,
            buttons,
            QApplication.keyboardModifiers(),
        )


def clamp_rect_to_bounds(rect: QRect, width: int, height: int) -> QRect:
    """Clamp a rect to `(0, 0, width, height)`, returning an empty `QRect` if degenerate."""
    if rect.isEmpty() or width <= 0 or height <= 0:
        return QRect()

    x0, y0 = rect.x(), rect.y()
    x1, y1 = x0 + rect.width(), y0 + rect.height()
    if x0 > x1:
        x0, x1 = x1, x0
    if y0 > y1:
        y0, y1 = y1, y0

    x0, x1 = clamp(x0, 0, width), clamp(x1, 0, width)
    y0, y1 = clamp(y0, 0, height), clamp(y1, 0, height)
    if x1 <= x0 or y1 <= y0:
        return QRect()

    return QRect(x0, y0, x1 - x0, y1 - y0)


class _KeyId(NamedTuple):
    identifier: str
    id: Hashable
