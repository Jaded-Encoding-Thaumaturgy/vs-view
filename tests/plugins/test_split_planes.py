from __future__ import annotations

import pytest
import vapoursynth as vs
import vsview_split_planes
from PySide6.QtWidgets import QApplication
from pytestqt.qtbot import QtBot
from vsview_split_planes import SplitPlanesPlugin

from vsview.testing import PluginTestHarness, assert_valid_plugin_module, make_video_output

pytestmark = [pytest.mark.unit, pytest.mark.qt, pytest.mark.vpy("no-core")]


def test_split_planes_module_contract(qapp: QApplication) -> None:
    assert assert_valid_plugin_module(vsview_split_planes) == [SplitPlanesPlugin]


@pytest.mark.parametrize(
    ("fmt", "mode", "expected_size"),
    [
        (vs.YUV420P8, "h", (192, 128)),
        (vs.YUV420P8, "v", (128, 192)),
        (vs.RGB24, "h", (384, 128)),
        (vs.RGB24, "v", (128, 384)),
        (vs.GRAY8, "h", (128, 128)),
        (vs.GRAY8, "v", (128, 128)),
    ],
    ids=["yuv420-h", "yuv420-v", "rgb24-h", "rgb24-v", "gray8-h", "gray8-v"],
)
def test_split_planes_renders_stacked_planes_for_formats_and_modes(
    vsview_harness: PluginTestHarness,
    fmt: vs.PresetVideoFormat,
    mode: str,
    expected_size: tuple[int, int],
) -> None:
    with vsview_harness.vs_context():
        vsview_harness.set_voutput(make_video_output(format=fmt, width=128, height=128, num_frames=5))

    plugin = vsview_harness.create_plugin(SplitPlanesPlugin)
    plugin.update_global_settings(mode=mode, write_plane_name=False)
    vsview_harness.emit_global_settings_changed()

    node = plugin.view.outputs[0]
    pixmap = plugin.view.pixmap_item.pixmap()
    assert (node.width, node.height) == expected_size
    assert not pixmap.isNull()
    assert (pixmap.width(), pixmap.height()) == expected_size


@pytest.mark.parametrize(
    ("shift_float_chroma", "range_prop", "expected_u", "expected_v"),
    [
        (True, vs.RANGE_FULL, -0.2 + 0.5, 0.1 + 0.5),
        (True, vs.RANGE_LIMITED, (-0.2 + 0.5) * 224 / 219, (0.1 + 0.5) * 224 / 219),
        (False, vs.RANGE_FULL, -0.2, 0.1),
        (False, vs.RANGE_LIMITED, -0.2, 0.1),
    ],
    ids=["shift-full", "shift-limited", "no-shift-full", "no-shift-limited"],
)
def test_split_planes_float_yuv_chroma_shift_respects_range(
    vsview_harness: PluginTestHarness,
    shift_float_chroma: bool,
    range_prop: int,
    expected_u: float,
    expected_v: float,
) -> None:
    with vsview_harness.vs_context():
        clip = vs.core.std.BlankClip(
            width=64, height=64, length=2, format=vs.YUV444PS, color=[0.25, -0.2, 0.1], fpsnum=24, fpsden=1
        )
        clip = vs.core.std.SetFrameProps(
            clip,
            _Matrix=vs.MATRIX_BT709,
            _Primaries=vs.PRIMARIES_BT709,
            _Transfer=vs.TRANSFER_BT709,
            _Range=range_prop,
        )
        vsview_harness.set_clip(clip)

    plugin = vsview_harness.create_plugin(SplitPlanesPlugin)
    plugin.update_global_settings(shift_float_chroma=shift_float_chroma, mode="h", write_plane_name=False)

    with vsview_harness.vs_context():
        stacked = plugin.view.get_node(vsview_harness.current_voutput.vs_output.clip)
        with stacked.get_frame(0) as frame:
            plane = memoryview(frame[0])
            # Horizontal layout places Y in [0, 64), U in [64, 128), V in [128, 192).
            y_sample = plane[32, 32]
            u_sample = plane[32, 96]
            v_sample = plane[32, 160]

    assert y_sample == pytest.approx(0.25, abs=1e-5)
    assert u_sample == pytest.approx(expected_u, abs=1e-5)
    assert v_sample == pytest.approx(expected_v, abs=1e-5)


@pytest.mark.parametrize(
    ("offset_chroma", "expected_u"),
    [
        (0.25, 192),
        (-0.25, 64),
        ("min", 16),
        ("max", 240),
    ],
    ids=["pos-quarter", "neg-quarter", "min", "max"],
)
def test_split_planes_offset_chroma_shifts_chroma_pixels(
    vsview_harness: PluginTestHarness,
    offset_chroma: float | str,
    expected_u: int,
) -> None:
    with vsview_harness.vs_context():
        clip = vs.core.std.BlankClip(
            width=64, height=64, length=2, format=vs.YUV444P8, color=[100, 128, 128], fpsnum=24, fpsden=1
        )
        clip = vs.core.std.SetFrameProps(
            clip, _Matrix=vs.MATRIX_BT709, _Primaries=vs.PRIMARIES_BT709, _Transfer=vs.TRANSFER_BT709
        )
        vsview_harness.set_clip(clip)

    plugin = vsview_harness.create_plugin(SplitPlanesPlugin)
    plugin.update_global_settings(mode="h", write_plane_name=False)
    plugin.update_local_settings(offset_chroma=offset_chroma)

    with vsview_harness.vs_context():
        stacked = plugin.view.get_node(vsview_harness.current_voutput.vs_output.clip)
        with stacked.get_frame(0) as frame:
            plane = memoryview(frame[0])
            y_sample = plane[32, 32]
            u_sample = plane[32, 96]

    assert y_sample == 100
    assert u_sample == pytest.approx(expected_u, abs=1)


def test_split_planes_offset_controls_update_local_settings_and_refresh(
    vsview_harness: PluginTestHarness,
    qtbot: QtBot,
) -> None:
    with vsview_harness.vs_context():
        vsview_harness.set_voutput(make_video_output(format=vs.YUV420P8, width=128, height=128, num_frames=5))

    plugin = vsview_harness.create_plugin(SplitPlanesPlugin)
    initial_node = plugin.view.outputs[0]

    plugin.view.offset_segment.buttons[1].click()
    assert plugin.view.offset_segment.index == 1
    assert plugin.settings.local_.offset_chroma == "min"
    assert plugin.view.fixed_spinbox_container.isEnabled() is False
    assert plugin.view.outputs[0] is not initial_node

    plugin.view.offset_segment.buttons[2].click()
    assert plugin.view.offset_segment.index == 2
    assert plugin.settings.local_.offset_chroma == "max"
    assert plugin.view.fixed_spinbox_container.isEnabled() is False

    plugin.view.offset_segment.buttons[0].click()
    assert plugin.view.offset_segment.index == 0
    assert plugin.view.fixed_spinbox_container.isEnabled() is True

    # Debounced spinbox edits update local settings once the 300ms timer fires
    node_before_spin = plugin.view.outputs[0]
    plugin.view.offset_spinbox.setValue(0.25)
    qtbot.waitUntil(lambda: plugin.settings.local_.offset_chroma == pytest.approx(0.25), timeout=1500)
    assert plugin.view.outputs[0] is not node_before_spin


def test_split_planes_global_settings_update_autofit_layout_and_controls(vsview_harness: PluginTestHarness) -> None:
    with vsview_harness.vs_context():
        vsview_harness.set_voutput(make_video_output(format=vs.YUV420P8, width=128, height=128, num_frames=5))

    plugin = vsview_harness.create_plugin(SplitPlanesPlugin)
    assert not plugin.view.autofit
    assert (plugin.view.outputs[0].width, plugin.view.outputs[0].height) == (192, 128)

    plugin.update_global_settings(autofit=True, mode="v", offset_chroma="max")
    vsview_harness.emit_global_settings_changed()

    assert plugin.view.autofit
    assert (plugin.view.outputs[0].width, plugin.view.outputs[0].height) == (128, 192)
    assert plugin.view.offset_segment.index == 2
    assert plugin.view.fixed_spinbox_container.isEnabled() is False

    # Explicit local autofit override takes precedence over global autofit changes
    plugin.update_local_settings(autofit=False)
    plugin.update_global_settings(autofit=False)
    vsview_harness.emit_global_settings_changed()
    assert not plugin.view.autofit
    plugin.update_global_settings(autofit=True)
    vsview_harness.emit_global_settings_changed()
    assert not plugin.view.autofit
