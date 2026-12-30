from __future__ import annotations

import pytest
import vapoursynth as vs
import vsview_fftspectrum
from PySide6.QtWidgets import QApplication
from vsview_fftspectrum import FFTSpectrumPlugin

from vsview.testing import PluginTestHarness, assert_valid_plugin_module, make_video_output

pytestmark = [pytest.mark.unit, pytest.mark.qt, pytest.mark.vpy("no-core")]


def test_fftspectrum_module_contract(qapp: QApplication) -> None:
    assert assert_valid_plugin_module(vsview_fftspectrum) == [FFTSpectrumPlugin]


@pytest.mark.parametrize(
    ("fmt", "mode", "expected_size"),
    [
        (vs.GRAY8, "v", (192, 192)),
        (vs.GRAY8, "h", (192, 192)),
        (vs.YUV420P8, "v", (192, 288)),
        (vs.YUV420P8, "h", (288, 192)),
        (vs.RGB24, "v", (192, 576)),
        (vs.RGB24, "h", (576, 192)),
    ],
    ids=["gray8-v", "gray8-h", "yuv420-v", "yuv420-h", "rgb24-v", "rgb24-h"],
)
def test_fftspectrum_renders_spectrum_for_formats_and_modes(
    vsview_harness: PluginTestHarness,
    fmt: vs.PresetVideoFormat,
    mode: str,
    expected_size: tuple[int, int],
) -> None:
    plugin = vsview_harness.create_plugin(FFTSpectrumPlugin)
    plugin.update_global_settings(mode=mode, write_plane_name=False)

    with vsview_harness.vs_context():
        if not hasattr(vs.core, "fftspectrum_rs"):
            pytest.skip("fftspectrum_rs VapourSynth plugin is not available")
        vsview_harness.set_voutput(make_video_output(format=fmt, width=192, height=192, num_frames=4))

    node = plugin.view.outputs[0]
    pixmap = plugin.view.pixmap_item.pixmap()
    assert (node.width, node.height) == expected_size
    assert not pixmap.isNull()
    assert (pixmap.width(), pixmap.height()) == expected_size


def test_fftspectrum_computes_dc_peak_converts_high_bitdepth_and_renders_plane_names(
    vsview_harness: PluginTestHarness,
) -> None:
    with vsview_harness.vs_context():
        if not hasattr(vs.core, "fftspectrum_rs"):
            pytest.skip("fftspectrum_rs VapourSynth plugin is not available")
        clip = vs.core.std.BlankClip(
            width=128, height=128, length=2, format=vs.YUV420P10, color=[512, 512, 512], fpsnum=24, fpsden=1
        )
        clip = vs.core.std.SetFrameProps(
            clip, _Matrix=vs.MATRIX_BT709, _Primaries=vs.PRIMARIES_BT709, _Transfer=vs.TRANSFER_BT709
        )
        vsview_harness.set_clip(clip)

    plugin = vsview_harness.create_plugin(FFTSpectrumPlugin)
    plugin.update_global_settings(mode="h", write_plane_name=False)

    with vsview_harness.vs_context():
        raw_node = plugin.view.get_node(vsview_harness.current_voutput.vs_output.clip)
        assert raw_node.format.id == vs.GRAY8
        assert (raw_node.width, raw_node.height) == (192, 128)
        with raw_node.get_frame(0) as f_no_text:
            assert f_no_text.props.get("_Range") == vs.RANGE_FULL
            no_text_plane = bytes(memoryview(f_no_text[0]))
            plane_view = memoryview(f_no_text[0])
            # Constant non-zero signal concentrates energy at the centered DC bin (64, 64)
            assert plane_view[64, 64] > 200
            assert plane_view[4, 4] < 20

        plugin.update_global_settings(write_plane_name=True)
        labeled_node = plugin.view.get_node(vsview_harness.current_voutput.vs_output.clip)
        with labeled_node.get_frame(0) as f_text:
            text_plane = bytes(memoryview(f_text[0]))

    assert text_plane != no_text_plane


def test_fftspectrum_global_settings_update_autofit_and_mode(vsview_harness: PluginTestHarness) -> None:
    with vsview_harness.vs_context():
        if not hasattr(vs.core, "fftspectrum_rs"):
            pytest.skip("fftspectrum_rs VapourSynth plugin is not available")
        vsview_harness.set_voutput(make_video_output(format=vs.RGB24, width=64, height=64, num_frames=4))

    plugin = vsview_harness.create_plugin(FFTSpectrumPlugin)
    assert plugin.view.autofit
    assert (plugin.view.outputs[0].width, plugin.view.outputs[0].height) == (64, 192)

    plugin.update_global_settings(autofit=False, mode="h")
    vsview_harness.emit_global_settings_changed()

    assert not plugin.view.autofit
    assert (plugin.view.outputs[0].width, plugin.view.outputs[0].height) == (192, 64)
