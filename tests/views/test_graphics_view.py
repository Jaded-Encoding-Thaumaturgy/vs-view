from __future__ import annotations

import math
from typing import TYPE_CHECKING

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QImage,
    QMouseEvent,
    QNativeGestureEvent,
    QPainter,
    QPixmap,
    QPointingDevice,
    QTransform,
)
from PySide6.QtWidgets import QApplication
from pytest_mock import MockerFixture
from pytestqt.qtbot import QtBot

from vsview.app.views.video import GraphicsView, RectSelectionHandle, RectSelectionOverlay, ViewState

if TYPE_CHECKING:
    from vsview.vsenv.loop import QtEventLoop

pytestmark = [pytest.mark.unit, pytest.mark.qt]


def _view_pos_for_image_point(view: GraphicsView, point: QPointF) -> QPointF:
    return QPointF(view.mapFromScene(view.pixmap_item.mapToScene(point)))


def map_from_image(view: GraphicsView, point: QPointF) -> QPointF:
    """Helper mapping an image coordinate to viewport space."""
    return _view_pos_for_image_point(view, point)


def test_map_to_image_is_stable_with_sar(qtbot: QtBot) -> None:
    view = GraphicsView()
    qtbot.addWidget(view)
    view.resize(400, 300)
    view.show()

    pixmap = QPixmap(100, 80)
    pixmap.fill(Qt.GlobalColor.white)
    view.set_pixmap(pixmap)
    view.set_sar(2.0)
    view.sar_applied = True

    qtbot.waitUntil(view.isVisible, timeout=2000)

    image_point = QPointF(25, 30)
    mapped = view.map_to_image(_view_pos_for_image_point(view, image_point))

    assert mapped.toPoint() == image_point.toPoint()


SEL_GROUP = "test_selection"
SEL_ID = "sel"


def _first_rect(view: GraphicsView, group: str = SEL_GROUP) -> QRect:
    rects = view.rect_selections.get(group, [])
    return rects[0] if rects else QRect()


def test_rect_selection_drag_creates_pixel_rect(qtbot: QtBot) -> None:
    view = GraphicsView()
    qtbot.addWidget(view)
    view.resize(400, 300)
    view.show()

    pixmap = QPixmap(120, 90)
    pixmap.fill(Qt.GlobalColor.white)
    view.set_pixmap(pixmap)
    view.set_rect_selection_editable(SEL_GROUP, SEL_ID, True)

    qtbot.waitUntil(view.isVisible, timeout=2000)

    start = _view_pos_for_image_point(view, QPointF(10, 12)).toPoint()
    end = _view_pos_for_image_point(view, QPointF(42, 36)).toPoint()

    qtbot.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=start)
    qtbot.mouseMove(view.viewport(), pos=end)
    qtbot.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=end)

    assert _first_rect(view) == QRect(10, 12, 32, 24)


def test_pan_without_release_ends_on_the_next_move(qtbot: QtBot) -> None:
    view = GraphicsView()
    qtbot.addWidget(view)
    view.resize(400, 300)
    view.show()
    qtbot.waitExposed(view)

    pixmap = QPixmap(2000, 2000)
    pixmap.fill(Qt.GlobalColor.white)
    view.set_pixmap(pixmap)

    start = QPoint(150, 120)
    qtbot.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=start)
    qtbot.mouseMove(view.viewport(), pos=start + QPoint(-10, -10))
    scroll = (view.horizontalScrollBar().value(), view.verticalScrollBar().value())

    # The release went to another widget, so the next move arrives with no button held.
    pos = QPointF(start + QPoint(-50, -50))
    move = QMouseEvent(
        QEvent.Type.MouseMove,
        pos,
        view.viewport().mapToGlobal(pos),
        Qt.MouseButton.NoButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )
    QApplication.sendEvent(view.viewport(), move)

    assert (view.horizontalScrollBar().value(), view.verticalScrollBar().value()) == scroll
    assert view.is_panning is False


# Zoom & Slider Mapping
def test_zoom_to_slider_and_slider_to_zoom_conversions(qtbot: QtBot) -> None:
    view = GraphicsView()
    qtbot.addWidget(view)

    assert view.slider_to_zoom(0) == view.zoom_factors[0]
    assert view.slider_to_zoom(100) == view.zoom_factors[-1]

    # Every registered zoom factor must roundtrip accurately
    for factor in view.zoom_factors:
        slider_val = view.zoom_to_slider(factor)
        assert 0 <= slider_val <= 100
        roundtrip_zoom = view.slider_to_zoom(slider_val)
        assert math.isclose(roundtrip_zoom, factor, rel_tol=1e-5)

    # Intermediate / unlisted float zooms map to the closest factor
    mid_zoom = (view.zoom_factors[0] + view.zoom_factors[1]) / 2.0
    slider_val = view.zoom_to_slider(mid_zoom)
    assert 0 <= slider_val <= 100

    # Bounds clamping for out-of-range slider values
    assert view.slider_to_zoom(-50) == view.zoom_factors[0]
    assert view.slider_to_zoom(200) == view.zoom_factors[-1]

    # Edge case: single zoom factor
    original_factors = view.zoom_factors.copy()
    view.zoom_factors = [1.0]
    assert view.zoom_to_slider(1.0) == 50
    assert math.isclose(view.slider_to_zoom(50), 1.0)
    view.zoom_factors = original_factors


def test_zoom_limits_and_gestures(qtbot: QtBot) -> None:
    view = GraphicsView()
    qtbot.addWidget(view)
    view.resize(400, 300)
    view.show()

    pixmap = QPixmap(100, 100)
    pixmap.fill(Qt.GlobalColor.white)
    view.set_pixmap(pixmap)
    qtbot.waitUntil(view.isVisible, timeout=2000)

    # Wheel scrolling limits at boundaries
    view.slider.setValue(100)
    view.wheelScrolled.emit(10)
    assert view.slider.value() == 100
    assert view.current_zoom == view.zoom_factors[-1]

    view.slider.setValue(0)
    view.wheelScrolled.emit(-10)
    assert view.slider.value() == 0
    assert view.current_zoom == view.zoom_factors[0]

    # Native gesture zoom respects min and max zoom bounds
    device = QPointingDevice.primaryPointingDevice()
    center_pt = QPointF(50, 50)

    # Exceedingly large zoom-in gesture clamps to max factor
    gesture_max = QNativeGestureEvent(
        Qt.NativeGestureType.ZoomNativeGesture,
        device,
        2,
        center_pt,
        center_pt,
        center_pt,
        200.0,
        QPointF(0, 0),
    )
    handled = view.viewportEvent(gesture_max)
    assert handled is True
    assert math.isclose(view.current_zoom, view.zoom_factors[-1], rel_tol=1e-5)

    # Exceedingly large zoom-out gesture clamps to min factor
    gesture_min = QNativeGestureEvent(
        Qt.NativeGestureType.ZoomNativeGesture,
        device,
        2,
        center_pt,
        center_pt,
        center_pt,
        -1.0,
        QPointF(0, 0),
    )
    handled = view.viewportEvent(gesture_min)
    assert handled is True
    assert math.isclose(view.current_zoom, view.zoom_factors[0], rel_tol=1e-5)

    # Zero/near-zero gesture delta returns False and does not alter zoom
    current = view.current_zoom
    gesture_zero = QNativeGestureEvent(
        Qt.NativeGestureType.ZoomNativeGesture,
        device,
        2,
        center_pt,
        center_pt,
        center_pt,
        0.0,
        QPointF(0, 0),
    )
    assert view.viewportEvent(gesture_zero) is False
    assert view.current_zoom == current

    # Direct set_zoom emits zoomChanged signal
    with qtbot.waitSignal(view.zoomChanged) as blocker:
        view.set_zoom(2.0)
    assert blocker.args == [2.0]
    assert math.isclose(view.transform().m11(), 2.0, rel_tol=1e-5)


def test_manual_zoom_disables_autofit_mode(qtbot: QtBot) -> None:
    view = GraphicsView()
    qtbot.addWidget(view)

    def is_autofit() -> bool:
        return view.autofit

    view.resize(400, 300)
    view.show()

    pixmap = QPixmap(200, 150)
    pixmap.fill(Qt.GlobalColor.white)
    view.set_pixmap(pixmap)
    qtbot.waitUntil(view.isVisible, timeout=2000)

    view.set_autofit(True)
    assert is_autofit() is True
    assert view.autofit_action.isChecked() is True
    assert view.slider_container.isEnabled() is False
    assert view.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
    assert view.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff

    # While autofit is active, native gestures and wheel zoom are suppressed
    device = QPointingDevice.primaryPointingDevice()
    gesture = QNativeGestureEvent(
        Qt.NativeGestureType.ZoomNativeGesture,
        device,
        2,
        QPointF(50, 50),
        QPointF(50, 50),
        QPointF(50, 50),
        0.5,
        QPointF(0, 0),
    )
    assert view.viewportEvent(gesture) is False

    # Disabling autofit manually breaks out of autofit and re-enables slider controls
    view.set_autofit(False)
    assert is_autofit() is False
    assert view.autofit_action.isChecked() is False
    assert view.slider_container.isEnabled() is True
    assert view.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAsNeeded
    assert view.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAsNeeded
    assert math.isclose(view.current_zoom, view.slider_to_zoom(view.slider.value()))


# Anamorphic Pixel Aspect Ratio (SAR)
def test_set_sar_and_sar_applied_state(qtbot: QtBot) -> None:
    view = GraphicsView()
    qtbot.addWidget(view)

    def is_sar_applied() -> bool:
        return view.sar_applied

    # 1.0 SAR defaults
    assert math.isclose(view.sar, 1.0)
    assert is_sar_applied() is False
    assert math.isclose(view.display_sar, 1.0)
    assert view.apply_sar_action.isEnabled() is False
    assert math.isclose(view.pixmap_item.transform().m11(), 1.0)

    # Setting non-1.0 SAR enables action but does not apply scaling until requested
    view.set_sar(1.5)
    assert math.isclose(view.sar, 1.5)
    assert view.apply_sar_action.isEnabled() is True
    assert is_sar_applied() is False
    assert math.isclose(view.display_sar, 1.0)
    assert math.isclose(view.pixmap_item.transform().m11(), 1.0)

    # Applying SAR updates display_sar, item transform m11, and action check state
    view.sar_applied = True
    assert is_sar_applied() is True
    assert view.apply_sar_action.isChecked() is True
    assert math.isclose(view.display_sar, 1.5)
    assert math.isclose(view.pixmap_item.transform().m11(), 1.5)

    # Toggling SAR off restores standard 1.0 item transform
    view.sar_applied = False
    assert is_sar_applied() is False
    assert view.apply_sar_action.isChecked() is False
    assert math.isclose(view.display_sar, 1.0)
    assert math.isclose(view.pixmap_item.transform().m11(), 1.0)

    # Re-enabling SAR and then resetting SAR to 1.0 automatically clears applied state
    view.sar_applied = True
    view.set_sar(1.0)
    assert view.apply_sar_action.isEnabled() is False
    assert is_sar_applied() is False
    assert math.isclose(view.pixmap_item.transform().m11(), 1.0)


def test_sar_display_transform_signal(qtbot: QtBot) -> None:
    view = GraphicsView()
    qtbot.addWidget(view)
    view.resize(400, 300)
    view.show()

    pixmap = QPixmap(100, 80)
    pixmap.fill(Qt.GlobalColor.white)
    view.set_pixmap(pixmap)
    view.set_sar(2.0)

    with qtbot.waitSignal(view.displayTransformChanged) as blocker:
        view.sar_applied = True

    assert blocker.args
    emitted_transform = blocker.args[0]
    assert isinstance(emitted_transform, QTransform)
    assert math.isclose(emitted_transform.m11(), 2.0)


def test_coordinate_mapping_under_various_sar_and_zoom(qtbot: QtBot) -> None:
    view = GraphicsView()
    qtbot.addWidget(view)
    view.resize(500, 400)
    view.show()

    pixmap = QPixmap(200, 150)
    pixmap.fill(Qt.GlobalColor.white)
    view.set_pixmap(pixmap)
    qtbot.waitUntil(view.isVisible, timeout=2000)

    test_points = [
        QPointF(0, 0),
        QPointF(50, 40),
        QPointF(100, 75),
        QPointF(199, 149),
    ]

    for sar in (0.5, 1.5, 2.0):
        view.set_sar(sar)
        view.sar_applied = True

        for zoom in (1.0, 2.0):
            view.set_zoom(zoom)

            for pt in test_points:
                view_pos = map_from_image(view, pt)
                mapped_back = view.map_to_image(view_pos)
                assert abs(mapped_back.x() - pt.x()) <= 1.0
                assert abs(mapped_back.y() - pt.y()) <= 1.0

    # Under integer SAR (2.0) and integer coordinates, mapping is exact
    view.set_sar(2.0)
    view.sar_applied = True
    view.set_zoom(1.0)
    for pt in (QPointF(0, 0), QPointF(50, 40), QPointF(100, 70)):
        view_pos = map_from_image(view, pt)
        mapped_back = view.map_to_image(view_pos)
        assert mapped_back.toPoint() == pt.toPoint()

    # Fractional SAR and sub-1.0 zoom (quantization within 1 pixel)
    view.set_sar(1.3333)
    view.sar_applied = True
    view.set_zoom(0.5)
    for pt in test_points:
        view_pos = map_from_image(view, pt)
        mapped_back = view.map_to_image(view_pos)
        assert abs(mapped_back.x() - pt.x()) <= 1.0
        assert abs(mapped_back.y() - pt.y()) <= 1.0


# Autofit Mode
def test_autofit_mode_fits_image_to_viewport(qtbot: QtBot) -> None:
    view = GraphicsView()
    qtbot.addWidget(view)
    view.resize(400, 300)
    view.show()

    pixmap = QPixmap(800, 400)
    pixmap.fill(Qt.GlobalColor.white)
    view.set_pixmap(pixmap)
    qtbot.waitUntil(view.isVisible, timeout=2000)

    view.set_autofit(True)

    expected_zoom = min(view.viewport().width() / 800.0, view.viewport().height() / 400.0)
    assert math.isclose(view.transform().m11(), expected_zoom, rel_tol=1e-3)

    # Loading a different aspect ratio image recalculates autofit target zoom
    portrait_pixmap = QPixmap(300, 900)
    portrait_pixmap.fill(Qt.GlobalColor.white)
    view.set_pixmap(portrait_pixmap)

    expected_portrait_zoom = min(view.viewport().width() / 300.0, view.viewport().height() / 900.0)
    assert math.isclose(view.transform().m11(), expected_portrait_zoom, rel_tol=1e-3)


def test_autofit_mode_recalculates_on_viewport_resize(qtbot: QtBot) -> None:
    view = GraphicsView()
    qtbot.addWidget(view)
    view.resize(400, 400)
    view.show()

    pixmap = QPixmap(500, 500)
    pixmap.fill(Qt.GlobalColor.white)
    view.set_pixmap(pixmap)
    qtbot.waitUntil(view.isVisible, timeout=2000)

    view.set_autofit(True)

    # Shrinking viewport recalculates zoom downward
    view.resize(250, 250)
    qtbot.waitUntil(
        lambda: math.isclose(
            view.transform().m11(),
            min(view.viewport().width() / 500.0, view.viewport().height() / 500.0),
            rel_tol=1e-2,
        ),
        timeout=2000,
    )

    # Expanding viewport recalculates zoom upward
    view.resize(800, 600)
    qtbot.waitUntil(
        lambda: math.isclose(
            view.transform().m11(),
            min(view.viewport().width() / 500.0, view.viewport().height() / 500.0),
            rel_tol=1e-2,
        ),
        timeout=2000,
    )


def test_autofit_signals_and_action_toggle(qtbot: QtBot) -> None:
    view = GraphicsView()
    qtbot.addWidget(view)

    def is_autofit() -> bool:
        return view.autofit

    view.resize(400, 300)
    view.show()

    with qtbot.waitSignal(view.autofitChanged) as blocker:
        view.autofit_action.trigger()
    assert blocker.args == [True]
    assert is_autofit() is True
    assert view.autofit_action.isChecked() is True

    with qtbot.waitSignal(view.autofitChanged) as blocker:
        view.autofit_action.trigger()
    assert blocker.args == [False]
    assert is_autofit() is False
    assert view.autofit_action.isChecked() is False


# Viewport Panning & Centering
def test_update_center_coordinates_and_reference_view(qtbot: QtBot) -> None:
    view = GraphicsView()
    qtbot.addWidget(view)
    view.resize(200, 200)
    view.show()

    pixmap = QPixmap(600, 600)
    pixmap.fill(Qt.GlobalColor.white)
    view.set_pixmap(pixmap)
    view.set_zoom(2.0)
    qtbot.waitUntil(view.isVisible, timeout=2000)

    # Center on specific scene coordinates
    view.update_center((200.0, 200.0))
    center = view.mapToScene(view.viewport().rect().center())
    assert abs(center.x() - 200.0) <= 2.0
    assert abs(center.y() - 200.0) <= 2.0

    # Center using a reference GraphicsView
    view2 = GraphicsView()
    qtbot.addWidget(view2)
    view2.resize(200, 200)
    view2.show()
    view2.set_pixmap(pixmap)
    view2.set_zoom(2.0)
    qtbot.waitUntil(view2.isVisible, timeout=2000)

    view2.update_center(view)
    center2 = view2.mapToScene(view2.viewport().rect().center())
    assert abs(center2.x() - center.x()) <= 2.0
    assert abs(center2.y() - center.y()) <= 2.0


def test_panning_and_centering_bounds_clamping(qtbot: QtBot) -> None:
    view = GraphicsView()
    qtbot.addWidget(view)
    view.resize(200, 200)
    view.show()

    pixmap = QPixmap(300, 300)
    pixmap.fill(Qt.GlobalColor.white)
    view.set_pixmap(pixmap)
    view.set_zoom(2.0)
    qtbot.waitUntil(view.isVisible, timeout=2000)

    # Attempting to pan far beyond positive bounds clamps scrollbars and scene center
    view.update_center((999999.0, 999999.0))
    assert view.horizontalScrollBar().value() == view.horizontalScrollBar().maximum()
    assert view.verticalScrollBar().value() == view.verticalScrollBar().maximum()
    center_pos = view.mapToScene(view.viewport().rect().center())
    assert center_pos.x() < 1000.0
    assert center_pos.y() < 1000.0

    # Attempting to pan far beyond negative bounds clamps scrollbars and scene center
    view.update_center((-999999.0, -999999.0))
    assert view.horizontalScrollBar().value() == view.horizontalScrollBar().minimum()
    assert view.verticalScrollBar().value() == view.verticalScrollBar().minimum()
    center_neg = view.mapToScene(view.viewport().rect().center())
    assert center_neg.x() > -1000.0
    assert center_neg.y() > -1000.0


# RectSelectionOverlay & RectSelectionHandle
def test_rect_selection_handle_positions_and_priority() -> None:
    rect = QRect(10, 20, 100, 80)
    handles = RectSelectionHandle.compute_handle_pos(rect)

    assert len(handles) == 8
    assert handles[RectSelectionHandle.NORTH_WEST] == QPointF(10, 20)
    assert handles[RectSelectionHandle.NORTH_EAST] == QPointF(110, 20)
    assert handles[RectSelectionHandle.SOUTH_WEST] == QPointF(10, 100)
    assert handles[RectSelectionHandle.SOUTH_EAST] == QPointF(110, 100)
    assert handles[RectSelectionHandle.NORTH] == QPointF(60, 20)
    assert handles[RectSelectionHandle.SOUTH] == QPointF(60, 100)
    assert handles[RectSelectionHandle.WEST] == QPointF(10, 60)
    assert handles[RectSelectionHandle.EAST] == QPointF(110, 60)

    # Corner handles must precede edge handles in dict iteration for hit-test priority
    handle_order = list(handles.keys())
    assert handle_order[:4] == [
        RectSelectionHandle.NORTH_WEST,
        RectSelectionHandle.NORTH_EAST,
        RectSelectionHandle.SOUTH_WEST,
        RectSelectionHandle.SOUTH_EAST,
    ]


def test_rect_selection_handle_cursor_shapes() -> None:
    assert RectSelectionHandle.NORTH.cursor == Qt.CursorShape.SizeVerCursor
    assert RectSelectionHandle.SOUTH.cursor == Qt.CursorShape.SizeVerCursor
    assert RectSelectionHandle.EAST.cursor == Qt.CursorShape.SizeHorCursor
    assert RectSelectionHandle.WEST.cursor == Qt.CursorShape.SizeHorCursor
    assert RectSelectionHandle.NORTH_WEST.cursor == Qt.CursorShape.SizeFDiagCursor
    assert RectSelectionHandle.SOUTH_EAST.cursor == Qt.CursorShape.SizeFDiagCursor
    assert RectSelectionHandle.NORTH_EAST.cursor == Qt.CursorShape.SizeBDiagCursor
    assert RectSelectionHandle.SOUTH_WEST.cursor == Qt.CursorShape.SizeBDiagCursor


def test_rect_selection_overlay_properties_and_visibility(qtbot: QtBot) -> None:
    overlay = RectSelectionOverlay()

    # Shade opacity
    overlay.shade_opacity = 0.65
    assert math.isclose(overlay.shade_opacity, 0.65, rel_tol=1e-4)

    # Selection color via hex string and QColor
    overlay.selection_color = "#00ff00"
    assert overlay.selection_color == QColor(0, 255, 0)
    overlay.selection_color = QColor(255, 0, 0)
    assert overlay.selection_color == QColor(255, 0, 0)

    # Selection outline width
    overlay.selection_width = 5
    assert overlay.selection_width == 5

    # Visibility requires both non-empty image_rect and at least one non-empty selection
    assert overlay.isVisible() is False
    overlay.image_rect = QRectF(0, 0, 200, 100)
    assert overlay.isVisible() is False
    overlay.selections = [RectSelectionOverlay.Selection(QRectF(10, 10, 50, 50), None, None, editable=True)]
    assert overlay.isVisible() is True
    assert overlay.selections[0].editable is True
    overlay.selections = [RectSelectionOverlay.Selection(QRectF(), None, None)]
    assert overlay.isVisible() is False
    overlay.selections = []
    assert overlay.isVisible() is False

    # Bounding rect matches image_rect
    overlay.image_rect = QRectF(0, 0, 300, 200)
    assert overlay.boundingRect() == QRectF(0, 0, 300, 200)


def test_rect_selection_normalization_and_clipping(qtbot: QtBot) -> None:
    view = GraphicsView()
    qtbot.addWidget(view)
    view.resize(300, 200)
    view.show()

    pixmap = QPixmap(100, 80)
    pixmap.fill(Qt.GlobalColor.white)
    view.set_pixmap(pixmap)
    view.set_rect_selection_editable(SEL_GROUP, SEL_ID, True)
    qtbot.waitUntil(view.isVisible, timeout=2000)

    # Partial top-left overlap gets clipped to (0, 0); programmatic calls report from_user=False
    with qtbot.waitSignal(view.rectSelectionChanged) as blocker:
        view.add_rect_selection(SEL_GROUP, QRect(-20, -10, 50, 40), rect_id=SEL_ID)
    assert blocker.args == [SEL_GROUP, QRect(0, 0, 30, 30), False]
    assert _first_rect(view) == QRect(0, 0, 30, 30)

    # Partial bottom-right overlap gets clamped to image width/height
    with qtbot.waitSignal(view.rectSelectionFinished) as blocker:
        view.add_rect_selection(SEL_GROUP, QRect(80, 60, 50, 50), rect_id=SEL_ID, finished=True)
    assert blocker.args == [SEL_GROUP, QRect(80, 60, 20, 20)]
    assert _first_rect(view) == QRect(80, 60, 20, 20)

    # Completely disjoint rect outside the image normalizes to empty
    view.add_rect_selection(SEL_GROUP, QRect(200, 200, 50, 50), rect_id=SEL_ID)
    assert _first_rect(view).isEmpty()

    # Inverted / negative-dimension rect normalizes to empty
    view.add_rect_selection(SEL_GROUP, QRect(10, 10, -5, 20), rect_id=SEL_ID)
    assert _first_rect(view).isEmpty()

    # Clearing rect selection
    view.add_rect_selection(SEL_GROUP, QRect(10, 10, 20, 20), rect_id=SEL_ID)
    with qtbot.waitSignal(view.rectSelectionFinished) as blocker:
        view.add_rect_selection(SEL_GROUP, QRect(), rect_id=SEL_ID, finished=True)
    assert blocker.args == [SEL_GROUP, QRect()]
    assert _first_rect(view).isEmpty()


def test_rect_selection_move_drag(qtbot: QtBot) -> None:
    view = GraphicsView()
    qtbot.addWidget(view)
    view.resize(400, 300)
    view.show()

    pixmap = QPixmap(100, 100)
    pixmap.fill(Qt.GlobalColor.white)
    view.set_pixmap(pixmap)
    view.set_rect_selection_editable(SEL_GROUP, SEL_ID, True)
    view.add_rect_selection(SEL_GROUP, QRect(10, 10, 30, 30), rect_id=SEL_ID)
    qtbot.waitUntil(view.isVisible, timeout=2000)

    # Click inside selection interior (at 20, 20) and drag to 35, 35
    start = _view_pos_for_image_point(view, QPointF(20, 20)).toPoint()
    end = _view_pos_for_image_point(view, QPointF(35, 35)).toPoint()

    qtbot.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=start)
    qtbot.mouseMove(view.viewport(), pos=end)
    qtbot.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=end)

    assert _first_rect(view) == QRect(25, 25, 30, 30)


def test_rect_selection_resize_and_escape_cancel(qtbot: QtBot) -> None:
    view = GraphicsView()
    qtbot.addWidget(view)
    view.resize(400, 300)
    view.show()

    pixmap = QPixmap(100, 100)
    pixmap.fill(Qt.GlobalColor.white)
    view.set_pixmap(pixmap)
    view.set_rect_selection_editable(SEL_GROUP, SEL_ID, True)
    view.add_rect_selection(SEL_GROUP, QRect(10, 10, 30, 30), rect_id=SEL_ID)
    qtbot.waitUntil(view.isVisible, timeout=2000)

    # SOUTH_EAST resize handle is at (40, 40)
    handle_pos = _view_pos_for_image_point(view, QPointF(40, 40)).toPoint()
    resized_pos = _view_pos_for_image_point(view, QPointF(55, 60)).toPoint()

    qtbot.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=handle_pos)
    qtbot.mouseMove(view.viewport(), pos=resized_pos)
    qtbot.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=resized_pos)

    assert _first_rect(view) == QRect(10, 10, 45, 50)

    # Starting a drag and pressing Escape restores the initial rect
    cancel_target = _view_pos_for_image_point(view, QPointF(80, 80)).toPoint()
    qtbot.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=resized_pos)
    qtbot.mouseMove(view.viewport(), pos=cancel_target)
    qtbot.keyPress(view, Qt.Key.Key_Escape)

    assert _first_rect(view) == QRect(10, 10, 45, 50)


def _make_rect_view(qtbot: QtBot, width: int = 100, height: int = 80) -> GraphicsView:
    view = GraphicsView()
    qtbot.addWidget(view)
    view.resize(300, 200)
    view.show()

    pixmap = QPixmap(width, height)
    pixmap.fill(Qt.GlobalColor.white)
    view.set_pixmap(pixmap)
    qtbot.waitUntil(view.isVisible, timeout=2000)
    return view


def test_add_rect_selection_clamps_to_image_and_is_readable(qtbot: QtBot) -> None:
    view = _make_rect_view(qtbot)

    sel_id = view.add_rect_selection("group_a", QRect(-10, -5, 40, 30))
    assert view.rect_selections == {"group_a": [QRect(0, 0, 30, 25)]}

    # Re-adding with the same ID replaces the rect
    view.add_rect_selection("group_a", QRect(10, 10, 20, 20), rect_id=sel_id)
    assert view.rect_selections == {"group_a": [QRect(10, 10, 20, 20)]}

    # A second group is clamped independently to the 100x80 image
    view.add_rect_selection("group_b", QRect(50, 50, 60, 60))
    assert view.rect_selections == {"group_a": [QRect(10, 10, 20, 20)], "group_b": [QRect(50, 50, 50, 30)]}


def test_add_rect_selection_with_empty_rect_removes_the_id(qtbot: QtBot) -> None:
    view = _make_rect_view(qtbot)

    sel_id = view.add_rect_selection("group_a", QRect(5, 5, 10, 10))
    assert view.rect_selections == {"group_a": [QRect(5, 5, 10, 10)]}

    returned = view.add_rect_selection("group_a", QRect(), rect_id=sel_id)
    assert returned == sel_id
    assert view.rect_selections == {}


def test_discard_and_clear_rect_selections(qtbot: QtBot) -> None:
    view = _make_rect_view(qtbot)

    rect1, rect2, rect3 = QRect(5, 5, 10, 10), QRect(20, 20, 10, 10), QRect(40, 40, 10, 10)
    id1 = view.add_rect_selection("a", rect1, rect_id="one")
    id2 = view.add_rect_selection("a", rect2, rect_id="two")
    view.add_rect_selection("b", rect3)

    view.discard_rect_selection("a", rect1, rect_id=id1)
    assert view.rect_selections == {"a": [rect2], "b": [rect3]}

    view.discard_rect_selection("a", rect2, rect_id=id2)
    assert view.rect_selections == {"b": [rect3]}

    view.clear_rect_selections("b")
    assert view.rect_selections == {}

    view.add_rect_selection("c", rect1)
    view.add_rect_selection("d", rect2)
    view.clear_rect_selections(["c", "d"])
    assert view.rect_selections == {}


def test_named_rect_selections_emit_identifier_signals_and_survive_reset_scene(qtbot: QtBot) -> None:
    view = _make_rect_view(qtbot)

    emitted = list[tuple[str, QRect, bool]]()
    view.rectSelectionChanged.connect(lambda identifier, rect, from_user: emitted.append((identifier, rect, from_user)))

    with qtbot.waitSignal(view.rectSelectionChanged) as blocker:
        sel_id = view.add_rect_selection("group_a", QRect(5, 5, 10, 10))
    assert blocker.args == ["group_a", QRect(5, 5, 10, 10), False]

    with qtbot.waitSignal(view.rectSelectionChanged) as blocker:
        view.discard_rect_selection("group_a", QRect(5, 5, 10, 10), rect_id=sel_id)
    assert blocker.args == ["group_a", QRect(), False]

    view.add_rect_selection("group_a", QRect(5, 5, 10, 10), rect_id=sel_id)
    assert emitted == [
        ("group_a", QRect(5, 5, 10, 10), False),
        ("group_a", QRect(), False),
        ("group_a", QRect(5, 5, 10, 10), False),
    ]

    view.reset_scene()
    assert view.rect_selections == {"group_a": [QRect(5, 5, 10, 10)]}


def test_any_named_rect_can_be_dragged_when_enabled(qtbot: QtBot) -> None:
    view = _make_rect_view(qtbot)

    sel_id = view.add_rect_selection("plugin", QRect(10, 10, 20, 20), rect_id="r1", editable=True)
    assert view.editable_rect_selection == ("plugin", sel_id)

    changed = list[tuple[str, QRect, bool]]()
    view.rectSelectionChanged.connect(lambda identifier, rect, from_user: changed.append((identifier, rect, from_user)))

    # Drag inside the plugin rect moves it, and the signals carry the plugin's identifier
    start = _view_pos_for_image_point(view, QPointF(15, 15)).toPoint()
    end = _view_pos_for_image_point(view, QPointF(25, 25)).toPoint()

    with qtbot.waitSignal(view.rectSelectionFinished) as blocker:
        qtbot.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=start)
        qtbot.mouseMove(view.viewport(), pos=end)
        qtbot.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=end)

    assert blocker.args == ["plugin", QRect(20, 20, 20, 20)]
    assert view.rect_selections == {"plugin": [QRect(20, 20, 20, 20)]}
    # Mouse-drag edits are reported with from_user=True
    assert changed
    assert all(from_user for _, _, from_user in changed)
    assert changed[-1] == ("plugin", QRect(20, 20, 20, 20), True)


def test_enabled_rect_can_be_created_by_drag_in_any_group(qtbot: QtBot) -> None:
    view = _make_rect_view(qtbot)

    view.set_rect_selection_editable("plugin", "new", True)
    assert view.editable_rect_selection == ("plugin", "new")

    start = _view_pos_for_image_point(view, QPointF(30, 30)).toPoint()
    end = _view_pos_for_image_point(view, QPointF(50, 50)).toPoint()

    with qtbot.waitSignal(view.rectSelectionFinished) as blocker:
        qtbot.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=start)
        qtbot.mouseMove(view.viewport(), pos=end)
        qtbot.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=end)

    assert blocker.args == ["plugin", QRect(30, 30, 20, 20)]
    assert view.rect_selections == {"plugin": [QRect(30, 30, 20, 20)]}


def test_only_one_rect_is_enabled_for_editing_at_a_time(qtbot: QtBot) -> None:
    view = _make_rect_view(qtbot)

    view.add_rect_selection("a", QRect(10, 10, 20, 20), rect_id="ra", editable=True)
    assert view.editable_rect_selection == ("a", "ra")

    # The SE handle of a's rect is at image (30, 30): resize cursor while a is enabled
    handle_pos = _view_pos_for_image_point(view, QPointF(30, 30)).toPoint()
    qtbot.mouseMove(view.viewport(), pos=handle_pos)
    assert view.viewport().cursor().shape() == Qt.CursorShape.SizeFDiagCursor

    # Enabling another rect disarms a: the handle is no longer hit
    view.set_rect_selection_editable("b", "rb", True)
    assert view.editable_rect_selection == ("b", "rb")
    qtbot.mouseMove(view.viewport(), pos=handle_pos)
    assert view.viewport().cursor().shape() == Qt.CursorShape.CrossCursor

    # Disarming everything restores the open-hand cursor
    view.set_rect_selection_editable("b", "rb", False)
    assert view.editable_rect_selection is None
    qtbot.mouseMove(view.viewport(), pos=handle_pos)
    assert view.viewport().cursor().shape() == Qt.CursorShape.OpenHandCursor


def test_rect_selection_overlay_shades_outside_the_union_of_all_rects(qtbot: QtBot) -> None:
    view = _make_rect_view(qtbot, 100, 80)
    view.add_rect_selection("a", QRect(10, 10, 20, 20), color=Qt.GlobalColor.red, width=1)
    view.add_rect_selection("b", QRect(50, 50, 30, 20))
    view.add_rect_selection("active", QRect(0, 0, 5, 5))

    image = QImage(100, 80, QImage.Format.Format_RGB32)
    image.fill(Qt.GlobalColor.white)
    with QPainter(image) as painter:
        view.graphics_scene.render(painter)

    # The interior of every selection (named and interactive) is left untouched
    assert image.pixelColor(20, 20) == QColor(255, 255, 255)
    assert image.pixelColor(65, 60) == QColor(255, 255, 255)
    assert image.pixelColor(2, 2) == QColor(255, 255, 255)

    # Everything outside the union of all rects is darkened with the overlay-level shade opacity (0.38)
    outside = image.pixelColor(40, 40)
    assert outside == QColor(outside.red(), outside.red(), outside.red())
    assert abs(outside.red() - round(255 * (1 - 0.38))) <= 1

    # A named selection keeps its own outline color
    outline = image.pixelColor(10, 20)
    assert outline.red() > 200
    assert outline.green() < 60


def test_default_rect_id_is_derived_from_the_clamped_rect(qtbot: QtBot) -> None:
    view = _make_rect_view(qtbot)

    # Added out of bounds, so the stored rect is clamped to (0, 0, 30, 25)
    view.add_rect_selection("g", QRect(-10, -5, 40, 30))
    assert view.rect_selections == {"g": [QRect(0, 0, 30, 25)]}

    # Discarding with the clamped rect (no explicit ID) matches the default ID
    view.discard_rect_selection("g", QRect(0, 0, 30, 25))
    assert view.rect_selections == {}

    # Discarding with the original out-of-bounds rect matches too
    view.add_rect_selection("g", QRect(-10, -5, 40, 30))
    view.discard_rect_selection("g", QRect(-10, -5, 40, 30))
    assert view.rect_selections == {}


def test_rect_selections_keep_insertion_order(qtbot: QtBot) -> None:
    view = _make_rect_view(qtbot)

    view.add_rect_selection("b", QRect(1, 1, 5, 5))
    view.add_rect_selection("a", QRect(2, 2, 5, 5), rect_id="two")
    view.add_rect_selection("a", QRect(3, 3, 5, 5), rect_id="one")

    assert list(view.rect_selections) == ["b", "a"]
    assert view.rect_selections["a"] == [QRect(2, 2, 5, 5), QRect(3, 3, 5, 5)]
    assert [sel.rect.toRect() for sel in view._rect_selection_overlay.selections] == [
        QRect(1, 1, 5, 5),
        QRect(2, 2, 5, 5),
        QRect(3, 3, 5, 5),
    ]


def test_recreated_rect_keeps_its_last_style(qtbot: QtBot) -> None:
    view = _make_rect_view(qtbot)

    view.add_rect_selection("plugin", QRect(10, 10, 20, 20), color="#00FF00", width=7, rect_id="r1", editable=True)
    assert view.editable_rect_selection == ("plugin", "r1")

    # Remove the rect (empty add); the target stays armed
    view.add_rect_selection("plugin", QRect(), rect_id="r1")
    assert view.rect_selections == {}
    assert view.editable_rect_selection == ("plugin", "r1")

    # Drag-create a new rect: it keeps the last style instead of falling back to defaults
    start = _view_pos_for_image_point(view, QPointF(30, 30)).toPoint()
    end = _view_pos_for_image_point(view, QPointF(50, 50)).toPoint()
    qtbot.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=start)
    qtbot.mouseMove(view.viewport(), pos=end)
    qtbot.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=end)

    assert view.rect_selections == {"plugin": [QRect(30, 30, 20, 20)]}
    sel = view._rect_selections["plugin"]["r1"]
    assert sel.color == QColor("#00FF00")
    assert sel.width == 7


def test_reset_scene_keeps_the_sar_and_clear_scene_removes_every_item(qtbot: QtBot) -> None:
    view = GraphicsView()
    qtbot.addWidget(view)
    view.resize(300, 300)
    view.show()
    pixmap = QPixmap(100, 100)
    pixmap.fill(Qt.GlobalColor.white)
    view.set_pixmap(pixmap)
    view.set_sar(2.0)
    view.sar_applied = True

    view.reset_scene()

    assert view.sar_applied is True
    assert math.isclose(view.pixmap_item.transform().m11(), 2.0)

    view.clear_scene()

    assert view.graphics_scene.items() == []


# ViewState
def test_view_state_capture_and_restore(qt_event_loop: QtEventLoop, qtbot: QtBot) -> None:
    view = GraphicsView()
    qtbot.addWidget(view)
    view.resize(300, 300)
    view.show()

    pixmap = QPixmap(200, 200)
    pixmap.fill(Qt.GlobalColor.white)
    view.set_pixmap(pixmap)
    view.set_zoom(2.0)
    view.set_sar(1.5)
    view.sar_applied = True
    view.update_center((100.0, 100.0))
    qtbot.waitUntil(view.isVisible, timeout=2000)

    state = view.state
    assert isinstance(state, ViewState)
    assert math.isclose(state.zoom, 2.0)
    assert math.isclose(state.sar, 1.5)
    assert state.sar_applied is True
    assert state.autofit is False

    # Apply captured state to a separate view
    view2 = GraphicsView()
    qtbot.addWidget(view2)
    view2.resize(300, 300)
    view2.show()
    qtbot.waitUntil(view2.isVisible, timeout=2000)

    state.apply_pixmap(view2)
    state.apply_frozen_state(view2)

    assert view2.pixmap_item.pixmap().size() == view.pixmap_item.pixmap().size()
    assert math.isclose(view2.current_zoom, 2.0)
    assert math.isclose(view2.sar, 1.5)
    assert view2.sar_applied is True
    assert view2.slider.value() == state.slider_value


def test_view_state_apply_pixmap_with_rescaling(qt_event_loop: QtEventLoop, qtbot: QtBot) -> None:
    view = GraphicsView()
    qtbot.addWidget(view)
    pixmap = QPixmap(100, 80)
    pixmap.fill(Qt.GlobalColor.white)
    view.set_pixmap(pixmap)

    state = view.state

    view2 = GraphicsView()
    qtbot.addWidget(view2)
    state.apply_pixmap(view2, target_size=(50, 40))

    pm = view2.pixmap_item.pixmap()
    assert (pm.width(), pm.height()) == (50, 40)


def test_view_state_apply_frozen_state_with_sar_and_autofit(qt_event_loop: QtEventLoop, qtbot: QtBot) -> None:
    view = GraphicsView()
    qtbot.addWidget(view)
    view.resize(300, 300)
    view.show()

    pixmap = QPixmap(150, 150)
    pixmap.fill(Qt.GlobalColor.white)
    view.set_pixmap(pixmap)
    view.set_autofit(True)
    view.set_sar(1.25)
    view.sar_applied = False
    qtbot.waitUntil(view.isVisible, timeout=2000)

    state = view.state
    assert state.autofit is True
    assert state.sar_applied is False

    view2 = GraphicsView()
    qtbot.addWidget(view2)
    view2.resize(300, 300)
    view2.show()
    qtbot.waitUntil(view2.isVisible, timeout=2000)

    state.apply_frozen_state(view2)
    assert view2.autofit is True
    assert view2.sar_applied is False
    assert view2.slider_container.isEnabled() is False


def test_dpr_change_with_the_same_pixel_size_updates_the_scene_rect(qtbot: QtBot, mocker: MockerFixture) -> None:
    view = GraphicsView()
    qtbot.addWidget(view)
    view.resize(400, 300)
    view.show()
    pixmap = QPixmap(100, 80)
    pixmap.fill(Qt.GlobalColor.white)
    view.set_pixmap(pixmap)
    assert view.sceneRect() == QRectF(0, 0, 100, 80)
    # The offscreen platform has one screen, so moving to a 2x monitor is simulated here.
    mocker.patch.object(view, "devicePixelRatio", return_value=2.0)

    same_size = QPixmap(100, 80)
    same_size.fill(Qt.GlobalColor.white)
    view.set_pixmap(same_size)

    assert view.sceneRect() == QRectF(0, 0, 50, 40)


def test_view_tolerates_a_cleared_scene(qtbot: QtBot) -> None:
    view = GraphicsView()
    qtbot.addWidget(view)
    view.resize(200, 200)
    view.show()
    pixmap = QPixmap(50, 40)
    pixmap.fill(Qt.GlobalColor.white)
    view.set_pixmap(pixmap)
    view.clear_scene()

    view.set_pixmap(pixmap)
    mapped = view.map_to_image(QPointF(10, 10))
    state = view.state

    assert mapped == QPointF(-1, -1)
    assert state.pixmap.isNull() is True
