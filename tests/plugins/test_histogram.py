from __future__ import annotations

from collections.abc import Generator

import numpy as np
import pytest
import vapoursynth as vs
import vsview_histogram
from PySide6.QtCore import QEvent, QPoint, QPointF
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication
from pytestqt.qtbot import QtBot
from vsview_histogram.plugin import HistogramPlugin
from vsview_histogram.settings import CieMode, RenderMode
from vsview_histogram.utils import CustomQImage

from vsview.testing import PluginTestHarness, assert_valid_plugin_module, make_video_output

pytestmark = [pytest.mark.unit, pytest.mark.qt, pytest.mark.vpy("no-core")]


def test_histogram_module_contract(qapp: QApplication) -> None:
    assert assert_valid_plugin_module(vsview_histogram) == [HistogramPlugin]


@pytest.fixture
def populated_harness(vsview_harness: PluginTestHarness) -> Generator[PluginTestHarness]:
    """Fixture providing a PluginTestHarness loaded with a valid RGB24 test output."""
    with vsview_harness.vs_context():
        vsview_harness.set_voutput(make_video_output(format=vs.RGB24))
        yield vsview_harness


# Levels Tab
def test_levels_float_to_int16_transition(populated_harness: PluginTestHarness, qtbot: QtBot) -> None:
    populated_harness.set_voutput(make_video_output(format=vs.RGBS))

    plugin = populated_harness.create_plugin(HistogramPlugin, show=True)

    plugin.tab_widget.setCurrentIndex(0)
    qtbot.waitUntil(plugin.update_histogram(0).done, timeout=5000)

    populated_harness.set_voutput(make_video_output(format=vs.RGB48))
    qtbot.waitUntil(plugin.update_histogram(0).done, timeout=5000)

    chart = plugin.levels_container.charts[0]
    assert chart.axis_x.max() == pytest.approx(65535.0)


def test_levels_crosshair(populated_harness: PluginTestHarness, qtbot: QtBot) -> None:
    populated_harness.set_voutput(make_video_output(format=vs.YUV420P8))

    plugin = populated_harness.create_plugin(HistogramPlugin, show=True)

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
def test_cie_tab_valid_rgb(populated_harness: PluginTestHarness, qtbot: QtBot) -> None:
    # Arrange: Populated harness contains valid RGB24 with BT.709 primaries and transfer
    plugin = populated_harness.create_plugin(HistogramPlugin, show=True)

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


def test_cie_tab_rejects_non_rgb(populated_harness: PluginTestHarness, qtbot: QtBot) -> None:
    # Arrange: YUV clip provided
    voutput = make_video_output(format=vs.YUV420P8)
    populated_harness.set_voutput(voutput)

    plugin = populated_harness.create_plugin(HistogramPlugin, show=True)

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
    populated_harness: PluginTestHarness, qtbot: QtBot, primaries: int, transfer: int
) -> None:
    # Arrange: RGB clip with invalid / unspecified color properties
    voutput = make_video_output(format=vs.RGB24, matrix=vs.MATRIX_RGB, primaries=primaries, transfer=transfer)
    populated_harness.set_voutput(voutput)

    plugin = populated_harness.create_plugin(HistogramPlugin, show=True)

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
