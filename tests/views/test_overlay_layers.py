from __future__ import annotations

import pytest
from PySide6.QtCore import QRect, QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPixmap
from pytestqt.qtbot import QtBot

from vsview.app.views.video import GraphicsView
from vsview.vsenv import QtEventLoop

pytestmark = [pytest.mark.unit, pytest.mark.qt]


@pytest.fixture(autouse=True)
def qt_event_loop(qt_event_loop: QtEventLoop) -> QtEventLoop:
    return qt_event_loop


BASE_W, BASE_H = 100, 80
RENDER_SCALE = 2


def _make_view(qtbot: QtBot, base_size: tuple[int, int] = (BASE_W, BASE_H)) -> GraphicsView:
    view = GraphicsView()
    qtbot.addWidget(view)
    view.resize(400, 300)
    pixmap = QPixmap(*base_size)
    pixmap.fill(Qt.GlobalColor.white)
    view.set_pixmap(pixmap)
    return view


def _render_scene(view: GraphicsView, fill: Qt.GlobalColor = Qt.GlobalColor.black) -> QImage:
    """Render the scene with the base image mapped 1:1 (scaled by RENDER_SCALE) into an image."""
    width, height = BASE_W * RENDER_SCALE, BASE_H * RENDER_SCALE
    image = QImage(width, height, QImage.Format.Format_ARGB32)
    image.fill(fill)
    painter = QPainter(image)
    source = view.pixmap_item.mapRectToScene(view.pixmap_item.boundingRect())
    view.graphics_scene.render(painter, QRectF(0, 0, width, height), source, Qt.AspectRatioMode.IgnoreAspectRatio)
    painter.end()
    return image


def _pixel(image: QImage, x: int, y: int) -> QColor:
    """Sample the rendered pixel of the base image pixel (x, y)."""
    return image.pixelColor(x * RENDER_SCALE + 1, y * RENDER_SCALE + 1)


def _solid_pixmap(width: int, height: int, color: Qt.GlobalColor) -> QPixmap:
    pixmap = QPixmap(width, height)
    pixmap.fill(color)
    return pixmap


def assert_color_approx(actual: QColor, expected: tuple[int, int, int], tolerance: int = 1) -> None:
    assert actual.red() == pytest.approx(expected[0], abs=tolerance)
    assert actual.green() == pytest.approx(expected[1], abs=tolerance)
    assert actual.blue() == pytest.approx(expected[2], abs=tolerance)


def test_overlay_layer_draws_clipped_to_its_rect(qtbot: QtBot) -> None:
    view = _make_view(qtbot)
    overlay = _solid_pixmap(50, 40, Qt.GlobalColor.red)

    view.set_overlay_layer("g", "l0", overlay, QRect(10, 10, 60, 50), 1.0)

    assert view.overlay_layers == {"g": [("l0", QRect(10, 10, 60, 50), 1.0)]}

    image = _render_scene(view)
    assert_color_approx(_pixel(image, 20, 20), (255, 0, 0))  # inside the rect: overlay
    assert_color_approx(_pixel(image, 69, 59), (255, 0, 0))  # inside, at the far corner
    assert_color_approx(_pixel(image, 5, 5), (255, 255, 255))  # outside the rect: base only
    assert_color_approx(_pixel(image, 80, 70), (255, 255, 255))


def test_overlay_layer_opacity_blends_with_the_base(qtbot: QtBot) -> None:
    view = _make_view(qtbot)
    overlay = _solid_pixmap(100, 80, Qt.GlobalColor.red)

    view.set_overlay_layer("g", "l0", overlay, QRect(0, 0, 100, 80), 0.5)

    image = _render_scene(view)
    # red at 50% over white: (255, 127.5, 127.5)
    assert_color_approx(_pixel(image, 50, 40), (255, 128, 128))


def test_overlay_layer_scales_to_base_resolution(qtbot: QtBot) -> None:
    view = _make_view(qtbot)
    # 25x20 overlay scaled by 4 covers the whole 100x80 base; pixel (0, 0) differs
    overlay = _solid_pixmap(25, 20, Qt.GlobalColor.red)
    with QPainter(overlay) as painter:
        painter.fillRect(0, 0, 1, 1, Qt.GlobalColor.blue)

    view.set_overlay_layer("g", "l0", overlay, QRect(0, 0, 100, 80), 1.0)

    image = _render_scene(view)
    assert_color_approx(_pixel(image, 0, 0), (0, 0, 255))  # overlay pixel (0, 0) maps to base pixel (0, 0)
    assert_color_approx(_pixel(image, 10, 10), (255, 0, 0))  # overlay pixel (2, 2)
    assert_color_approx(_pixel(image, 99, 79), (255, 0, 0))  # overlay pixel (24, 19) covers the far corner


def test_overlay_layer_rect_is_clamped_and_opacity_limited(qtbot: QtBot) -> None:
    view = _make_view(qtbot)
    overlay = _solid_pixmap(50, 40, Qt.GlobalColor.red)

    view.set_overlay_layer("g", "l0", overlay, QRect(-10, -10, 500, 500), 2.0)

    assert view.overlay_layers == {"g": [("l0", QRect(0, 0, 100, 80), 1.0)]}


@pytest.mark.parametrize("removal", ["null-pixmap", "empty-rect"])
def test_overlay_layer_removed_by_null_pixmap_or_empty_rect(qtbot: QtBot, removal: str) -> None:
    view = _make_view(qtbot)
    overlay = _solid_pixmap(50, 40, Qt.GlobalColor.red)
    view.set_overlay_layer("g", "l0", overlay, QRect(10, 10, 20, 20), 0.5)
    assert view.overlay_layers != {}

    pixmap = QPixmap() if removal == "null-pixmap" else overlay
    rect = QRect(0, 0, 10, 10) if removal == "null-pixmap" else QRect()
    view.set_overlay_layer("g", "l0", pixmap, rect, 0.5)

    assert view.overlay_layers == {}


def test_remove_and_clear_overlay_layers(qtbot: QtBot) -> None:
    view = _make_view(qtbot)
    overlay = _solid_pixmap(50, 40, Qt.GlobalColor.red)
    view.set_overlay_layer("g1", "a", overlay, QRect(0, 0, 10, 10), 1.0)
    view.set_overlay_layer("g1", "b", overlay, QRect(20, 20, 10, 10), 0.5)
    view.set_overlay_layer("g2", "c", overlay, QRect(40, 40, 10, 10), 0.25)

    view.remove_overlay_layer("g1", "a")
    assert view.overlay_layers == {
        "g1": [("b", QRect(20, 20, 10, 10), 0.5)],
        "g2": [("c", QRect(40, 40, 10, 10), 0.25)],
    }

    view.clear_overlay_layers("g2")
    assert view.overlay_layers == {"g1": [("b", QRect(20, 20, 10, 10), 0.5)]}

    view.set_overlay_layer("g2", "c", overlay, QRect(40, 40, 10, 10), 0.25)
    view.clear_overlay_layers(["g1", "g2"])
    assert view.overlay_layers == {}

    # Clearing an unknown identifier is a no-op
    view.clear_overlay_layers("missing")
    assert view.overlay_layers == {}


def test_overlay_layer_hidden_while_hdr_enabled(qtbot: QtBot) -> None:
    view = _make_view(qtbot)
    overlay = _solid_pixmap(100, 80, Qt.GlobalColor.red)
    view.set_overlay_layer("g", "l0", overlay, QRect(0, 0, 100, 80), 1.0)

    sdr_image = _render_scene(view, fill=Qt.GlobalColor.black)
    assert_color_approx(_pixel(sdr_image, 50, 40), (255, 0, 0))

    view.set_hdr_enabled(True)
    hdr_image = _render_scene(view, fill=Qt.GlobalColor.black)
    assert_color_approx(_pixel(hdr_image, 50, 40), (0, 0, 0))  # nothing drawn: base and layers hidden

    view.set_hdr_enabled(False)
    sdr_again = _render_scene(view, fill=Qt.GlobalColor.black)
    assert_color_approx(_pixel(sdr_again, 50, 40), (255, 0, 0))


def test_overlay_layer_stacks_below_the_rect_selection_overlay(qtbot: QtBot) -> None:
    view = _make_view(qtbot)
    overlay = _solid_pixmap(100, 80, Qt.GlobalColor.red)
    rect = QRect(10, 10, 60, 50)
    view.set_overlay_layer("g", "l0", overlay, rect, 1.0)
    view.add_rect_selection("sel", rect, color="#00FF00", width=2)

    image = _render_scene(view)
    assert_color_approx(_pixel(image, 40, 30), (255, 0, 0))  # inside: layer above the base, no shade
    # on the border (the cosmetic 2px pen is 1 image pixel wide at this render scale): rect overlay above the layer
    assert_color_approx(image.pixelColor(10 * RENDER_SCALE, 30 * RENDER_SCALE), (0, 255, 0))
    # outside the selection: base darkened by the shade (white * (1 - 0.38))
    assert_color_approx(_pixel(image, 5, 5), (158, 158, 158))


def test_rect_selection_without_shade_draws_only_the_border(qtbot: QtBot) -> None:
    view = _make_view(qtbot)
    rect = QRect(10, 10, 60, 50)
    view.add_rect_selection("sel", rect, color="#00FF00", width=2, shade=False)

    image = _render_scene(view)
    # No shade: outside the selection the base stays untouched
    assert_color_approx(_pixel(image, 5, 5), (255, 255, 255))
    assert_color_approx(_pixel(image, 40, 30), (255, 255, 255))
    # The border is still drawn
    assert_color_approx(image.pixelColor(10 * RENDER_SCALE, 30 * RENDER_SCALE), (0, 255, 0))


def test_view_tolerates_selection_and_layer_calls_after_clear_scene(qtbot: QtBot) -> None:
    view = _make_view(qtbot)
    overlay = _solid_pixmap(50, 40, Qt.GlobalColor.red)
    view.set_overlay_layer("g", "l0", overlay, QRect(10, 10, 20, 20), 1.0)
    view.add_rect_selection("sel", QRect(10, 10, 20, 20), rect_id="r0", editable=True)

    # Simulates a reload: the scene is cleared, deleting pixmap_item and its children
    view.clear_scene()

    # None of these may touch the deleted C++ items
    view.set_rect_selection_editable("sel", "r0", True)
    view.set_rect_selection_editable("sel", "r0", False)
    view.add_rect_selection("sel", QRect(1, 1, 5, 5), rect_id="r1")
    view.discard_rect_selection("sel", QRect(1, 1, 5, 5), rect_id="r1")
    view.clear_rect_selections("sel")
    view.set_overlay_layer("g", "l0", overlay, QRect(10, 10, 20, 20), 1.0)
    view.remove_overlay_layer("g", "l0")
    view.clear_overlay_layers(["g"])
    view.update_scene_rect()
    view.set_sar(2.0)

    assert view.overlay_layers == {}
    assert view.rect_selections == {}


def test_overlay_layer_resyncs_when_the_base_pixmap_changes(qtbot: QtBot) -> None:
    view = _make_view(qtbot)
    overlay = _solid_pixmap(50, 40, Qt.GlobalColor.red)
    view.set_overlay_layer("g", "l0", overlay, QRect(0, 0, 100, 80), 1.0)

    smaller = QPixmap(50, 40)
    smaller.fill(Qt.GlobalColor.white)
    view.set_pixmap(smaller)

    # The stored rect is re-clamped to the new, smaller image bounds
    assert view.overlay_layers == {"g": [("l0", QRect(0, 0, 50, 40), 1.0)]}


def test_overlay_layers_survive_a_scene_reset(qtbot: QtBot) -> None:
    view = _make_view(qtbot)
    overlay = _solid_pixmap(50, 40, Qt.GlobalColor.red)
    view.set_overlay_layer("g", "l0", overlay, QRect(10, 10, 20, 20), 1.0)

    view.reset_scene()
    assert view.overlay_layers == {"g": [("l0", QRect(10, 10, 20, 20), 1.0)]}

    pixmap = QPixmap(BASE_W, BASE_H)
    pixmap.fill(Qt.GlobalColor.white)
    view.set_pixmap(pixmap)

    image = _render_scene(view)
    assert_color_approx(_pixel(image, 15, 15), (255, 0, 0))
    assert_color_approx(_pixel(image, 50, 50), (255, 255, 255))


def test_overlay_layer_follows_the_base_sar_transform(qtbot: QtBot) -> None:
    view = _make_view(qtbot)
    overlay = _solid_pixmap(100, 80, Qt.GlobalColor.red)
    view.set_overlay_layer("g", "l0", overlay, QRect(10, 10, 60, 50), 1.0)

    view.set_sar(2.0)
    view.sar_applied = True

    # The base scene rect is now 200x80 (SAR 2.0); the layer item inherits the pixmap item's
    # transform, so base pixel (x, y) still maps to render pixel (2x + 1, 2y + 1)
    image = _render_scene(view)
    assert_color_approx(_pixel(image, 40, 30), (255, 0, 0))  # inside the layer rect
    assert_color_approx(_pixel(image, 5, 5), (255, 255, 255))  # outside: base only


@pytest.mark.parametrize(
    ("blend_mode", "expected"),
    [
        (QPainter.CompositionMode.CompositionMode_SourceOver, (255, 0, 0)),
        (QPainter.CompositionMode.CompositionMode_Difference, (0, 255, 255)),
        (QPainter.CompositionMode.CompositionMode_Plus, (255, 255, 255)),
        (QPainter.CompositionMode.CompositionMode_Multiply, (255, 0, 0)),
        (QPainter.CompositionMode.CompositionMode_Screen, (255, 255, 255)),
    ],
)
def test_overlay_layer_blend_mode_renders_against_the_base(
    qtbot: QtBot, blend_mode: QPainter.CompositionMode, expected: tuple[int, int, int]
) -> None:
    view = _make_view(qtbot)  # white base
    overlay = _solid_pixmap(100, 80, Qt.GlobalColor.red)

    view.set_overlay_layer("g", "l0", overlay, QRect(0, 0, 100, 80), 1.0, blend_mode=blend_mode)

    image = _render_scene(view)
    assert_color_approx(_pixel(image, 50, 40), expected)


def test_overlay_layer_blend_mode_defaults_to_source_over(qtbot: QtBot) -> None:
    view = _make_view(qtbot)
    overlay = _solid_pixmap(100, 80, Qt.GlobalColor.red)

    view.set_overlay_layer("g", "l0", overlay, QRect(0, 0, 100, 80), 1.0)

    image = _render_scene(view)
    assert_color_approx(_pixel(image, 50, 40), (255, 0, 0))


def test_overlay_layer_blend_mode_updates_when_the_layer_is_replaced(qtbot: QtBot) -> None:
    view = _make_view(qtbot)
    overlay = _solid_pixmap(100, 80, Qt.GlobalColor.red)
    view.set_overlay_layer("g", "l0", overlay, QRect(0, 0, 100, 80), 1.0)
    assert_color_approx(_pixel(_render_scene(view), 50, 40), (255, 0, 0))

    view.set_overlay_layer(
        "g",
        "l0",
        overlay,
        QRect(0, 0, 100, 80),
        1.0,
        blend_mode=QPainter.CompositionMode.CompositionMode_Difference,
    )
    assert_color_approx(_pixel(_render_scene(view), 50, 40), (0, 255, 255))


def test_overlay_layer_blend_mode_does_not_leak_into_other_layers(qtbot: QtBot) -> None:
    view = _make_view(qtbot)
    red = _solid_pixmap(100, 80, Qt.GlobalColor.red)
    blue = _solid_pixmap(100, 80, Qt.GlobalColor.blue)
    view.set_overlay_layer(
        "g", "diff", red, QRect(0, 0, 100, 80), 1.0, blend_mode=QPainter.CompositionMode.CompositionMode_Difference
    )
    # painted after "diff", so on top: drawn with SourceOver, covering the difference result entirely
    view.set_overlay_layer("g", "normal", blue, QRect(0, 0, 100, 80), 1.0)

    image = _render_scene(view)
    # blue as-is proves the difference mode of the layer below didn't leak into this one
    assert_color_approx(_pixel(image, 50, 40), (0, 0, 255))


def test_overlay_layer_z_order_controls_stacking_regardless_of_insertion_order(qtbot: QtBot) -> None:
    view = _make_view(qtbot)
    red = _solid_pixmap(100, 80, Qt.GlobalColor.red)
    blue = _solid_pixmap(100, 80, Qt.GlobalColor.blue)

    # Inserted first with a higher z_order, so red must render above blue even though blue is added later
    view.set_overlay_layer("top", "l1", red, QRect(0, 0, 100, 80), 1.0, z_order=10)
    view.set_overlay_layer("bottom", "l0", blue, QRect(0, 0, 100, 80), 1.0, z_order=1)

    image = _render_scene(view)
    assert_color_approx(_pixel(image, 50, 40), (255, 0, 0))

    # Updating z_order re-orders the stack without needing to remove and re-add
    view.set_overlay_layer("bottom", "l0", blue, QRect(0, 0, 100, 80), 1.0, z_order=20)
    image = _render_scene(view)
    assert_color_approx(_pixel(image, 50, 40), (0, 0, 255))


def test_adding_empty_editable_selection_clears_previous_selection_handles(qtbot: QtBot) -> None:
    view = _make_view(qtbot)
    view.add_rect_selection(
        "g0", QRect(20, 20, 40, 30), color="#00FF00", width=2, rect_id=0, editable=True, shade=False
    )
    before = _render_scene(view)

    # Switching editable focus to a new, still-empty selection must repaint the overlay to drop old handles
    view.add_rect_selection("g1", QRect(), color="#FF0000", width=2, rect_id=1, editable=True, shade=False)
    after = _render_scene(view)

    assert view.editable_rect_selection == ("g1", 1)
    assert before != after
