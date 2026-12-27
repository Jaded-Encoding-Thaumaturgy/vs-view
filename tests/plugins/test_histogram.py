from __future__ import annotations

from collections.abc import Callable, Generator

import numpy as np
import pytest
import vapoursynth as vs
from PySide6.QtCore import QEvent, QPoint, QPointF
from PySide6.QtGui import QImage
from pytestqt.qtbot import QtBot
from vsengine.policy import ManagedEnvironment
from vsview_histogram.plugin import HistogramPlugin
from vsview_histogram.settings import CieMode, RenderMode
from vsview_histogram.utils import CustomQImage

from tests.harness import HarnessPluginController
from vsview.app.outputs.video import VideoOutput
from vsview.app.packing import Packer
from vsview.vsenv.loop import QtEventLoop

pytestmark = [pytest.mark.unit, pytest.mark.qt, pytest.mark.vpy("no-core")]


@pytest.fixture(autouse=True)
def qt_event_loop(qt_event_loop: QtEventLoop) -> QtEventLoop:
    return qt_event_loop


def make_video_output(
    fmt: vs.PresetVideoFormat = vs.RGB24,
    *,
    matrix: int | None = None,
    primaries: int = vs.PRIMARIES_BT709,
    transfer: int = vs.TRANSFER_BT709,
    width: int = 64,
    height: int = 64,
    num_frames: int = 10,
) -> VideoOutput:
    """Helper to construct a fully prepared VideoOutput with specific format and frame properties."""
    if matrix is None:
        matrix = vs.MATRIX_RGB if fmt in (vs.RGB24, vs.RGB27, vs.RGB30, vs.RGB48, vs.RGBS, vs.RGBH) else vs.MATRIX_BT709

    clip = vs.core.std.BlankClip(
        length=num_frames,
        width=width,
        height=height,
        format=fmt,
        fpsnum=24,
        fpsden=1,
    )
    clip = vs.core.std.SetFrameProps(clip, _Matrix=matrix, _Primaries=primaries, _Transfer=transfer)
    packer = Packer()
    voutput = VideoOutput(vs.VideoOutputTuple(clip, None, 0), 0, packer)
    if primaries == vs.PRIMARIES_UNSPECIFIED or transfer == vs.TRANSFER_UNSPECIFIED:
        dummy = vs.core.std.BlankClip(format=vs.RGB24, length=num_frames, width=width, height=height)
        dummy = vs.core.std.SetFrameProps(
            dummy, _Matrix=vs.MATRIX_RGB, _Primaries=vs.PRIMARIES_BT709, _Transfer=vs.TRANSFER_BT709
        )
        voutput.prepared_clip = packer.pack_clip(dummy, None)
    else:
        voutput.prepared_clip = packer.pack_clip(clip, None)
    return voutput


@pytest.fixture
def populated_controller(
    plugin_controller: HarnessPluginController, vpy_env_factory: Callable[[], ManagedEnvironment]
) -> Generator[HarnessPluginController]:
    """Fixture providing a HarnessPluginController loaded with a valid RGB24 test VideoOutput."""
    plugin_controller.env = vpy_env_factory()

    with plugin_controller.env.use():
        voutput = make_video_output(vs.RGB24)
        plugin_controller.set_current_voutput(voutput)
        yield plugin_controller


# Levels Tab
def test_levels_float_to_int16_transition(populated_controller: HarnessPluginController, qtbot: QtBot) -> None:
    populated_controller.set_current_voutput(make_video_output(vs.RGBS))

    plugin = populated_controller.create_plugin(HistogramPlugin)
    qtbot.addWidget(plugin)
    plugin.show()

    plugin.tab_widget.setCurrentIndex(0)
    qtbot.waitUntil(plugin.update_histogram(0).done, timeout=5000)

    populated_controller.set_current_voutput(make_video_output(vs.RGB48))
    qtbot.waitUntil(plugin.update_histogram(0).done, timeout=5000)

    chart = plugin.levels_container.charts[0]
    assert chart.axis_x.max() == pytest.approx(65535.0)


def test_levels_crosshair(populated_controller: HarnessPluginController, qtbot: QtBot) -> None:
    populated_controller.set_current_voutput(make_video_output(vs.YUV420P8))

    plugin = populated_controller.create_plugin(HistogramPlugin)
    qtbot.addWidget(plugin)
    plugin.show()

    plugin.tab_widget.setCurrentIndex(0)
    qtbot.waitUntil(plugin.update_histogram(0).done, timeout=5000)

    chart = plugin.levels_container.charts[0]
    assert chart.v_line.isVisible() is False
    assert chart.h_line.isVisible() is False
    assert chart.label.isVisible() is False

    area = chart.chart().plotArea()
    viewport = chart.viewport()
    center = area.center().toPoint()

    qtbot.mouseMove(viewport, center)
    assert chart.v_line.isVisible() is True
    assert chart.h_line.isVisible() is True
    assert chart.label.isVisible() is True
    assert "Y:" in chart.label.toHtml()
    assert "Weight:" in chart.label.toHtml()

    unsafe_x = round(chart.chart().mapToPosition(QPointF(5.0, 0.0), chart.area_series).x())
    qtbot.mouseMove(viewport, QPoint(unsafe_x, center.y()))
    assert "Unsafe Broadcast Range" in chart.label.toHtml()

    qtbot.mouseMove(viewport, QPoint(round(area.left()) - 20, round(area.top()) - 20))
    assert chart.v_line.isVisible() is False

    qtbot.mouseMove(viewport, center)
    assert chart.v_line.isVisible() is True
    chart.leaveEvent(QEvent(QEvent.Type.Leave))
    assert chart.v_line.isVisible() is False
    assert chart.h_line.isVisible() is False
    assert chart.label.isVisible() is False


# CIE Chromaticity Tab & Error State Handling
def test_cie_tab_valid_rgb(populated_controller: HarnessPluginController, qtbot: QtBot) -> None:
    # Arrange: Populated controller contains valid RGB24 with BT.709 primaries and transfer
    plugin = populated_controller.create_plugin(HistogramPlugin)
    qtbot.addWidget(plugin)
    plugin.show()

    # Act
    plugin.tab_widget.setCurrentIndex(4)
    qtbot.waitUntil(plugin.update_histogram(0).done, timeout=5000)

    # Assert no error displayed
    assert plugin.cie_container.cie_diagram.error_reason is None

    # CIE Mode
    plugin.cie_mode_combo.setCurrentIndex(plugin.cie_mode_combo.findData(CieMode.CIE_1976))
    assert plugin.settings.global_.cie.mode == CieMode.CIE_1976

    # Render mode & luma spinbox state verification (audit LOW-02 fix)
    # Density mode -> luma spinbox disabled
    plugin.cie_render_mode_combo.setCurrentIndex(plugin.cie_render_mode_combo.findData(RenderMode.DENSITY))
    assert plugin.settings.global_.cie.render_mode == RenderMode.DENSITY
    assert plugin.cie_luma_spin.isEnabled() is False

    # Chroma Wheel mode -> luma spinbox enabled
    plugin.cie_render_mode_combo.setCurrentIndex(plugin.cie_render_mode_combo.findData(RenderMode.CHROMA_WHEEL))
    assert plugin.settings.global_.cie.render_mode == RenderMode.CHROMA_WHEEL
    assert plugin.cie_luma_spin.isEnabled() is True

    # Pixel Color mode -> luma spinbox enabled
    plugin.cie_render_mode_combo.setCurrentIndex(plugin.cie_render_mode_combo.findData(RenderMode.PIXEL_COLOR))
    assert plugin.settings.global_.cie.render_mode == RenderMode.PIXEL_COLOR
    assert plugin.cie_luma_spin.isEnabled() is True

    # Gamut checkboxes
    plugin.cie_rec709_checkbox.setChecked(False)
    assert plugin.settings.global_.cie.show_rec709 is False

    plugin.cie_rec601_checkbox.setChecked(True)
    assert plugin.settings.global_.cie.show_rec601 is True

    plugin.cie_rec2020_checkbox.setChecked(False)
    assert plugin.settings.global_.cie.show_rec2020 is False

    plugin.cie_dcip3_checkbox.setChecked(False)
    assert plugin.settings.global_.cie.show_dcip3 is False


def test_cie_tab_rejects_non_rgb(populated_controller: HarnessPluginController, qtbot: QtBot) -> None:
    # Arrange: YUV clip provided
    voutput = make_video_output(vs.YUV420P8)
    populated_controller.set_current_voutput(voutput)

    plugin = populated_controller.create_plugin(HistogramPlugin)
    qtbot.addWidget(plugin)
    plugin.show()

    # Act
    plugin.tab_widget.setCurrentIndex(4)
    qtbot.waitUntil(plugin.update_histogram(0).done, timeout=5000)

    # Assert explicit domain error
    assert plugin.cie_container.cie_diagram.error_reason == "CIE Chromaticity Diagram requires RGB input."


@pytest.mark.parametrize(
    ("primaries", "transfer"),
    [
        (vs.PRIMARIES_UNSPECIFIED, vs.TRANSFER_BT709),
        (vs.PRIMARIES_BT709, vs.TRANSFER_UNSPECIFIED),
        (vs.PRIMARIES_UNSPECIFIED, vs.TRANSFER_UNSPECIFIED),
    ],
)
def test_cie_tab_rejects_unspecified_primaries_or_transfer(
    populated_controller: HarnessPluginController, qtbot: QtBot, primaries: int, transfer: int
) -> None:
    # Arrange: RGB clip with invalid / unspecified color properties
    voutput = make_video_output(vs.RGB24, matrix=vs.MATRIX_RGB, primaries=primaries, transfer=transfer)
    populated_controller.set_current_voutput(voutput)

    plugin = populated_controller.create_plugin(HistogramPlugin)
    qtbot.addWidget(plugin)
    plugin.show()

    # Act
    plugin.tab_widget.setCurrentIndex(4)
    qtbot.waitUntil(plugin.update_histogram(0).done, timeout=5000)

    # Assert explicit domain error
    assert (
        plugin.cie_container.cie_diagram.error_reason
        == "CIE Chromaticity Diagram requires valid primaries and transfer frame properties."
    )


# CustomQImage Unit Tests
@pytest.mark.vpy("no-core")
def test_custom_qimage_properties_and_write_to() -> None:
    # Null image has ptr 0
    null_img = CustomQImage()
    assert null_img.isNull() is True
    assert null_img.ptr == 0

    # Valid image has non-zero pointer
    img = CustomQImage(32, 32, QImage.Format.Format_RGBX8888)
    assert img.isNull() is False
    assert img.ptr > 0

    # 2D grayscale data write
    data_2d = np.full((32, 32), 128, dtype=np.uint8)
    img_indexed = CustomQImage(32, 32, QImage.Format.Format_Indexed8)
    written_indexed = img_indexed.write_to(data_2d, QImage.Format.Format_Indexed8)
    assert written_indexed.width() == 32
    assert written_indexed.height() == 32
    assert written_indexed.format() == QImage.Format.Format_Indexed8

    # 4-channel RGBA data write
    data_4d = np.full((32, 32, 4), 255, dtype=np.uint8)
    written_rgba = img.write_to(data_4d, QImage.Format.Format_RGBX8888)
    assert written_rgba.width() == 32
    assert written_rgba.height() == 32
    assert written_rgba.format() == QImage.Format.Format_RGBX8888

    # Dimension resize on write_to
    larger_data = np.zeros((64, 64, 4), dtype=np.uint8)
    resized_img = img.write_to(larger_data, QImage.Format.Format_RGBX8888)
    assert resized_img.width() == 64
    assert resized_img.height() == 64
