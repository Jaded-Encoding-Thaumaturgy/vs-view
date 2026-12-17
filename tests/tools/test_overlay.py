from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pytest
import vapoursynth as vs
from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QComboBox, QSlider, QSpinBox, QToolButton, QWidget
from pytestqt.qtbot import QtBot

from vsview.app.packing import Packer
from vsview.app.tools.overlay.constants import DEFAULT_SELECTION_WIDTH, BlendMode
from vsview.app.tools.overlay.plugin import OverlayPlugin
from vsview.app.tools.overlay.settings import LayerSettings, Rect

if TYPE_CHECKING:
    from collections.abc import Callable

    from vsengine.policy import ManagedEnvironment

    from tests.harness import HarnessPluginController
    from vsview.app.outputs.video import VideoOutput

pytestmark = [pytest.mark.unit, pytest.mark.qt, pytest.mark.vpy("no-core")]


@pytest.fixture(autouse=True)
def _use_qt_event_loop(qt_event_loop: Any) -> Any:
    return qt_event_loop


@pytest.fixture
def plugin_controller(
    plugin_controller: HarnessPluginController,
    vpy_env_factory: Callable[[], ManagedEnvironment],
    create_test_video_output: Callable[[int], VideoOutput],
) -> HarnessPluginController:
    env = vpy_env_factory()
    with env.use():
        first = create_test_video_output(100)
        second = create_test_video_output(100)
        second.vs_index = 1
        second.vs_name = "Clip 1"
    plugin_controller.env = env
    # Register both outputs, with the first one (vs_index 0) active
    plugin_controller.set_current_voutput(second, tab_index=1)
    plugin_controller.set_current_voutput(first, tab_index=0)
    return plugin_controller


def _keys(controller: HarnessPluginController, plugin: OverlayPlugin, *groups: str) -> list[str]:
    return [controller.plugin_keys.key(plugin, group) for group in groups]


def _layer_key(controller: HarnessPluginController, plugin: OverlayPlugin, layer_id: int) -> str:
    return controller.plugin_keys.key(plugin, f"layer{layer_id}")


def _layer_row(plugin: OverlayPlugin, index: int) -> QWidget:
    item = plugin.layers_layout.itemAt(index)
    assert item is not None
    row = item.widget()
    assert row is not None
    return row


def _saved_layers(plugin: OverlayPlugin) -> list[LayerSettings]:
    layers = plugin.settings.local_.layers
    assert layers is not None
    return layers


def _layer_row(plugin: OverlayPlugin, index: int) -> QWidget:
    item = plugin.layers_layout.itemAt(index)
    assert item is not None
    row = item.widget()
    assert row is not None
    return row


def _saved_layers(plugin: OverlayPlugin) -> list[LayerSettings]:
    layers = plugin.settings.local_.layers
    assert layers is not None
    return layers


def _enable(qtbot: QtBot, plugin: OverlayPlugin) -> None:
    plugin.enable_btn.setChecked(True)


def test_compare_is_disabled_by_default_and_ignores_frame_changes(
    qtbot: QtBot, plugin_controller: HarnessPluginController
) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()

    view_proxy = plugin_controller.current_view_proxy
    assert plugin.enable_btn.isChecked() is False
    assert view_proxy.testing._overlay_layers == {}
    assert view_proxy.testing._rect_selections == {}

    plugin_controller.set_current_frame(5)

    assert view_proxy.testing._overlay_layers == {}
    assert view_proxy.testing._rect_selections == {}


def test_enable_creates_an_undrawn_layer_ready_to_draw(
    qtbot: QtBot, plugin_controller: HarnessPluginController
) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy
    key = _layer_key(plugin_controller, plugin, 0)

    _enable(qtbot, plugin)

    # The new layer has no region yet: nothing is drawn, but it is the editable selection to draw on
    assert view_proxy.testing._rect_selections == {}
    assert view_proxy.testing._overlay_layers == {}
    assert view_proxy.testing._editable_selection == (key, 0)
    assert len(plugin.layers) == 1
    assert plugin.layers[0].source.vs_index == 0
    assert plugin.layers[0].undrawn
    assert not _saved_layers(plugin)[0].drawn
    assert _saved_layers(plugin)[0].rect is None

    # Simulate the user drawing the layer's region in the view
    view_proxy.add_rect_selection(
        plugin, QRect(0, 0, 32, 32), group="layer0", rect_id=0, editable=True, finished=True, from_user=True
    )

    assert plugin.layers[0].rect == QRect(0, 0, 32, 32)
    assert not plugin.layers[0].undrawn
    assert view_proxy.testing._rect_selections[key] == {0: QRect(0, 0, 32, 32)}
    # The drawn selection picks up the layer's outline style
    assert view_proxy.testing._rect_selection_styles[key][0] == (plugin.layers[0].color, DEFAULT_SELECTION_WIDTH, False)
    assert _saved_layers(plugin)[0].rect == Rect(0, 0, 32, 32)
    assert _saved_layers(plugin)[0].drawn

    qtbot.waitUntil(lambda: key in view_proxy.testing._overlay_layers, timeout=2000)
    pixmap, rect, opacity, _blend_mode = view_proxy.testing._overlay_layers[key][0]
    assert not pixmap.isNull()
    assert rect == QRect(0, 0, 32, 32)
    assert opacity == pytest.approx(1.0)


def test_undrawn_layer_is_restored_undrawn_after_workspace_load(
    qtbot: QtBot, plugin_controller: HarnessPluginController
) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy
    key = _layer_key(plugin_controller, plugin, 0)

    _enable(qtbot, plugin)
    assert plugin.layers[0].undrawn
    assert not _saved_layers(plugin)[0].drawn
    assert _saved_layers(plugin)[0].rect is None

    # Simulate a workspace reload: the undrawn layer is rebuilt as an empty editable selection
    plugin_controller.on_workspace_loaded()

    assert len(plugin.layers) == 1
    assert plugin.layers[0].undrawn
    assert view_proxy.testing._rect_selections == {}
    assert view_proxy.testing._editable_selection == (key, 0)

    # Drawing after the reload works and renders the overlay
    view_proxy.add_rect_selection(
        plugin, QRect(4, 4, 16, 16), group="layer0", rect_id=0, editable=True, finished=True, from_user=True
    )
    assert plugin.layers[0].rect == QRect(4, 4, 16, 16)
    assert view_proxy.testing._rect_selections[key] == {0: QRect(4, 4, 16, 16)}
    qtbot.waitUntil(lambda: key in view_proxy.testing._overlay_layers, timeout=2000)
    assert view_proxy.testing._overlay_layers[key][0][1] == QRect(4, 4, 16, 16)


def test_frame_change_rerenders_the_overlay(qtbot: QtBot, plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy
    key = _layer_key(plugin_controller, plugin, 0)

    _enable(qtbot, plugin)
    view_proxy.add_rect_selection(plugin, QRect(0, 0, 64, 64), group="layer0", rect_id=0, editable=True, from_user=True)
    qtbot.waitUntil(lambda: key in view_proxy.testing._overlay_layers, timeout=2000)
    before = view_proxy.testing._overlay_layers[key][0][0]

    plugin_controller.set_current_frame(10)

    qtbot.waitUntil(
        lambda: (
            key in view_proxy.testing._overlay_layers and view_proxy.testing._overlay_layers[key][0][0] is not before
        ),
        timeout=2000,
    )


def test_rect_change_in_the_view_updates_the_layer_and_overlay(
    qtbot: QtBot, plugin_controller: HarnessPluginController
) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy
    key = _layer_key(plugin_controller, plugin, 0)

    _enable(qtbot, plugin)

    # Simulates the user drawing the layer's rect in the view: the harness notifies the owner plugin
    view_proxy.add_rect_selection(plugin, QRect(0, 0, 32, 32), group="layer0", rect_id=0, editable=True, from_user=True)

    assert plugin.layers[0].rect == QRect(0, 0, 32, 32)
    assert not plugin.layers[0].undrawn
    qtbot.waitUntil(lambda: key in view_proxy.testing._overlay_layers, timeout=2000)
    assert view_proxy.testing._overlay_layers[key][0][1] == QRect(0, 0, 32, 32)

    # An empty rect (e.g. click without drag) removes the overlay but keeps the layer undrawn
    view_proxy.add_rect_selection(plugin, QRect(), group="layer0", rect_id=0, from_user=True)
    assert plugin.layers[0].rect.isEmpty()
    assert plugin.layers[0].undrawn
    assert key not in view_proxy.testing._overlay_layers
    assert len(plugin.layers) == 1


def test_add_and_remove_layer(qtbot: QtBot, plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy

    _enable(qtbot, plugin)
    key0 = _layer_key(plugin_controller, plugin, 0)
    assert view_proxy.testing._editable_selection == (key0, 0)

    qtbot.mouseClick(plugin.add_btn, Qt.MouseButton.LeftButton)

    assert len(plugin.layers) == 2
    key1 = _layer_key(plugin_controller, plugin, 1)
    # The newly added layer is undrawn: no rect yet, but it becomes the selected (and only editable) one
    assert plugin.selected_id == 1
    assert view_proxy.testing._editable_selection == (key1, 1)
    assert key1 not in view_proxy.testing._rect_selections
    assert not _saved_layers(plugin)[1].drawn

    # The user draws the new layer's region in the view
    view_proxy.add_rect_selection(
        plugin, QRect(8, 8, 24, 24), group="layer1", rect_id=1, editable=True, finished=True, from_user=True
    )
    assert view_proxy.testing._rect_selections[key1] == {1: QRect(8, 8, 24, 24)}

    # Remove the first layer through its row button
    remove_btn = _layer_row(plugin, 0).findChild(QToolButton)
    assert remove_btn is not None
    qtbot.mouseClick(remove_btn, Qt.MouseButton.LeftButton)

    assert len(plugin.layers) == 1
    assert plugin.layers[0].id == 1
    assert key0 not in view_proxy.testing._rect_selections
    assert key0 not in view_proxy.testing._overlay_layers
    assert plugin.selected_id == 1


def test_opacity_slider_updates_overlay_and_settings(qtbot: QtBot, plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy
    key = _layer_key(plugin_controller, plugin, 0)

    _enable(qtbot, plugin)
    view_proxy.add_rect_selection(plugin, QRect(0, 0, 64, 64), group="layer0", rect_id=0, editable=True, from_user=True)
    qtbot.waitUntil(lambda: key in view_proxy.testing._overlay_layers, timeout=2000)

    slider = _layer_row(plugin, 0).findChild(QSlider)
    assert slider is not None
    slider.setValue(50)

    assert plugin.layers[0].opacity == pytest.approx(0.5)
    assert view_proxy.testing._overlay_layers[key][0][2] == pytest.approx(0.5)
    assert _saved_layers(plugin)[0].opacity == pytest.approx(0.5)


def test_blend_mode_combo_updates_overlay_and_settings(
    qtbot: QtBot, plugin_controller: HarnessPluginController
) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy
    key = _layer_key(plugin_controller, plugin, 0)

    _enable(qtbot, plugin)
    view_proxy.add_rect_selection(plugin, QRect(0, 0, 64, 64), group="layer0", rect_id=0, editable=True, from_user=True)
    qtbot.waitUntil(lambda: key in view_proxy.testing._overlay_layers, timeout=2000)

    combo = _layer_row(plugin, 0).findChild(QComboBox, "blendModeCombo")
    assert combo is not None
    assert combo.currentData() == BlendMode.NORMAL
    assert view_proxy.testing._overlay_layers[key][0][3] == QPainter.CompositionMode.CompositionMode_SourceOver

    index = combo.findData(BlendMode.DIFFERENCE.value)
    assert index >= 0
    combo.setCurrentIndex(index)

    assert plugin.layers[0].blend_mode is BlendMode.DIFFERENCE
    assert view_proxy.testing._overlay_layers[key][0][3] == QPainter.CompositionMode.CompositionMode_Difference
    assert _saved_layers(plugin)[0].blend_mode is BlendMode.DIFFERENCE


def test_source_picker_switches_the_layer_output(qtbot: QtBot, plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()

    _enable(qtbot, plugin)
    qtbot.waitUntil(lambda: len(plugin.layers) == 1, timeout=2000)

    combo = _layer_row(plugin, 0).findChild(QComboBox, "sourceCombo")
    assert combo is not None
    assert combo.count() == 2
    assert combo.itemData(0) == 1  # vs_index 1 registered first
    assert combo.itemData(1) == 0

    combo.setCurrentIndex(0)

    assert plugin.layers[0].source.vs_index == 1
    assert _saved_layers(plugin)[0].vs_index == 1


def test_layers_and_enabled_state_are_restored_on_workspace_load(
    qtbot: QtBot, plugin_controller: HarnessPluginController
) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy
    key0 = _layer_key(plugin_controller, plugin, 0)

    _enable(qtbot, plugin)
    qtbot.waitUntil(lambda: len(plugin.layers) == 1, timeout=2000)

    slider = _layer_row(plugin, 0).findChild(QSlider)
    assert slider is not None
    slider.setValue(25)
    qtbot.mouseClick(plugin.add_btn, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: len(plugin.layers) == 2, timeout=2000)
    assert [layer.undrawn for layer in plugin.layers] == [True, True]

    # Simulate a workspace reload: layers are rebuilt from the persisted settings
    plugin_controller.on_workspace_loaded()

    assert plugin.enable_btn.isChecked() is True
    assert len(plugin.layers) == 2
    assert [layer.opacity for layer in plugin.layers] == pytest.approx([0.25, 1.0])
    assert [layer.undrawn for layer in plugin.layers] == [True, True]

    key0 = _layer_key(plugin_controller, plugin, 0)
    # Undrawn layers are restored as empty editable selections, not as full-frame rects
    assert view_proxy.testing._rect_selections == {}
    assert view_proxy.testing._overlay_layers == {}
    assert view_proxy.testing._editable_selection == (key0, 0)


def test_rect_survives_toggling_off_and_on(qtbot: QtBot, plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy
    key = _layer_key(plugin_controller, plugin, 0)

    _enable(qtbot, plugin)

    view_proxy.add_rect_selection(
        plugin, QRect(0, 0, 32, 32), group="layer0", rect_id=0, editable=True, finished=True, from_user=True
    )
    assert plugin.layers[0].rect == QRect(0, 0, 32, 32)

    plugin.enable_btn.setChecked(False)
    assert view_proxy.testing._overlay_layers == {}
    assert view_proxy.testing._rect_selections == {}
    # The rect is kept in memory while the tool is off
    assert plugin.layers[0].rect == QRect(0, 0, 32, 32)

    plugin.enable_btn.setChecked(True)
    # Re-enabled with the same rect, not the full-frame default
    assert view_proxy.testing._rect_selections[key] == {0: QRect(0, 0, 32, 32)}


def test_rect_is_persisted_and_restored_on_workspace_load(
    qtbot: QtBot, plugin_controller: HarnessPluginController
) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy
    key = _layer_key(plugin_controller, plugin, 0)

    _enable(qtbot, plugin)

    view_proxy.add_rect_selection(
        plugin, QRect(8, 8, 24, 24), group="layer0", rect_id=0, editable=True, finished=True, from_user=True
    )
    assert _saved_layers(plugin)[0].rect == Rect(8, 8, 24, 24)
    assert _saved_layers(plugin)[0].drawn

    # Simulate a workspace reload: the layer is rebuilt with its persisted rect
    plugin_controller.on_workspace_loaded()

    assert len(plugin.layers) == 1
    assert plugin.layers[0].rect == QRect(8, 8, 24, 24)
    assert not plugin.layers[0].undrawn
    assert view_proxy.testing._rect_selections[key] == {0: QRect(8, 8, 24, 24)}


def test_edit_toggle_disables_editing_but_keeps_the_displayed_rects(
    qtbot: QtBot, plugin_controller: HarnessPluginController
) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy
    key = _layer_key(plugin_controller, plugin, 0)

    _enable(qtbot, plugin)
    view_proxy.add_rect_selection(plugin, QRect(0, 0, 32, 32), group="layer0", rect_id=0, editable=True, from_user=True)
    assert view_proxy.testing._editable_selection == (key, 0)

    # Disabling editable mode keeps the rect displayed, only the editing stops
    plugin.edit_btn.setChecked(False)
    assert view_proxy.testing._editable_selection is None
    assert view_proxy.testing._rect_selections[key] == {0: QRect(0, 0, 32, 32)}

    plugin.edit_btn.setChecked(True)
    assert view_proxy.testing._editable_selection == (key, 0)


def test_clear_button_resets_layer_rects_to_the_full_frame(
    qtbot: QtBot, plugin_controller: HarnessPluginController
) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy
    key = _layer_key(plugin_controller, plugin, 0)

    _enable(qtbot, plugin)

    view_proxy.add_rect_selection(
        plugin, QRect(8, 8, 24, 24), group="layer0", rect_id=0, editable=True, finished=True, from_user=True
    )
    assert plugin.layers[0].rect == QRect(8, 8, 24, 24)

    qtbot.mouseClick(plugin.clear_btn, Qt.MouseButton.LeftButton)

    assert plugin.layers[0].rect == QRect(0, 0, 64, 64)
    assert not plugin.layers[0].undrawn
    assert view_proxy.testing._rect_selections[key] == {0: QRect(0, 0, 64, 64)}
    qtbot.waitUntil(lambda: key in view_proxy.testing._overlay_layers, timeout=2000)
    assert view_proxy.testing._overlay_layers[key][0][1] == QRect(0, 0, 64, 64)
    assert _saved_layers(plugin)[0].rect == Rect(0, 0, 64, 64)
    assert _saved_layers(plugin)[0].drawn


def test_hdr_output_disables_the_tool_and_clears_the_view(
    qtbot: QtBot, plugin_controller: HarnessPluginController
) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy
    key = _layer_key(plugin_controller, plugin, 0)

    _enable(qtbot, plugin)
    view_proxy.add_rect_selection(plugin, QRect(0, 0, 32, 32), group="layer0", rect_id=0, editable=True, from_user=True)
    qtbot.waitUntil(lambda: key in view_proxy.testing._overlay_layers, timeout=2000)

    current = plugin_controller.current_voutput
    hdr = replace(current, packer=Packer(16, vs.SampleType.FLOAT, hdr=True))
    plugin_controller.set_current_voutput(hdr)

    assert plugin.isEnabled() is False
    assert view_proxy.testing._overlay_layers == {}
    assert view_proxy.testing._rect_selections == {}
    # The in-memory rect survives the view being cleared
    assert plugin.layers[0].rect == QRect(0, 0, 32, 32)

    # Switching back to an SDR output re-enables the tool and re-applies the layers
    plugin_controller.set_current_voutput(current)

    assert plugin.isEnabled() is True
    assert view_proxy.testing._rect_selections[key] == {0: QRect(0, 0, 32, 32)}
    qtbot.waitUntil(lambda: key in view_proxy.testing._overlay_layers, timeout=2000)


def test_width_spin_updates_layer_view_and_settings(qtbot: QtBot, plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy
    key = _layer_key(plugin_controller, plugin, 0)

    _enable(qtbot, plugin)
    view_proxy.add_rect_selection(plugin, QRect(0, 0, 32, 32), group="layer0", rect_id=0, editable=True, from_user=True)

    spin = _layer_row(plugin, 0).findChild(QSpinBox)
    assert spin is not None
    assert spin.value() == DEFAULT_SELECTION_WIDTH
    assert view_proxy.testing._rect_selection_styles[key][0][1] == DEFAULT_SELECTION_WIDTH

    spin.setValue(7)

    assert plugin.layers[0].width == 7
    assert view_proxy.testing._rect_selection_styles[key][0][1] == 7
    assert _saved_layers(plugin)[0].width == 7
