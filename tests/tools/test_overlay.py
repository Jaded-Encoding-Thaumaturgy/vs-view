from __future__ import annotations

import threading
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pytest
import vapoursynth as vs
from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QApplication, QToolButton
from pytestqt.qtbot import QtBot

from vsview.app.packing import Packer
from vsview.app.tools.overlay.constants import DEFAULT_SELECTION_WIDTH, BlendMode
from vsview.app.tools.overlay.plugin import OverlayPlugin
from vsview.app.tools.overlay.settings import LayerSettings, Rect
from vsview.app.tools.overlay.ui import LayerRow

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


def _row(plugin: OverlayPlugin, index: int) -> LayerRow:
    row = plugin.layer_row(plugin.layers[index].id)
    assert row is not None
    return row


def _saved_layers(plugin: OverlayPlugin) -> list[LayerSettings]:
    layers = plugin.settings.local_.layers
    assert layers is not None
    return layers


def _enable(plugin: OverlayPlugin) -> None:
    plugin.add_btn.click()


def test_overlay_is_disabled_by_default_and_ignores_frame_changes(
    qtbot: QtBot, plugin_controller: HarnessPluginController
) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()

    view_proxy = plugin_controller.current_view_proxy
    assert plugin.enable_btn.isChecked() is False
    assert plugin.add_btn.isEnabled() is True
    assert plugin.sync_btn.isEnabled() is True
    assert plugin.enable_btn.isEnabled() is False
    assert plugin.edit_btn.isEnabled() is False
    assert plugin.clear_btn.isEnabled() is False
    assert not view_proxy.testing.has_overlay_layers(plugin)
    assert not view_proxy.testing.has_rect_selections(plugin)

    plugin_controller.set_current_frame(5)

    assert not view_proxy.testing.has_overlay_layers(plugin)
    assert not view_proxy.testing.has_rect_selections(plugin)


def test_add_creates_an_undrawn_layer_ready_to_draw(qtbot: QtBot, plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy

    _enable(plugin)

    layer = plugin.layers[0]
    group = layer.group

    # The new layer has no region yet: nothing is drawn, but it is the editable selection to draw on
    assert not view_proxy.testing.has_rect_selections(plugin)
    assert not view_proxy.testing.has_overlay_layers(plugin)
    assert view_proxy.testing.editable_selection == (plugin, group, layer.id)
    assert len(plugin.layers) == 1
    assert layer.source.vs_index == 1
    assert layer.undrawn
    assert not _saved_layers(plugin)[0].drawn
    assert _saved_layers(plugin)[0].rect is None

    # Simulate the user drawing the layer's region in the view
    view_proxy.add_rect_selection(
        plugin, QRect(0, 0, 32, 32), group=group, rect_id=layer.id, editable=True, finished=True, from_user=True
    )

    assert layer.rect == QRect(0, 0, 32, 32)
    assert not layer.undrawn
    assert view_proxy.testing.rect_selections(plugin, group) == {layer.id: QRect(0, 0, 32, 32)}
    # The drawn selection picks up the layer's outline style
    style = view_proxy.testing.rect_selection_styles(plugin, group)[layer.id]
    assert style == (layer.color, DEFAULT_SELECTION_WIDTH, False)
    assert _saved_layers(plugin)[0].rect == Rect(0, 0, 32, 32)
    assert _saved_layers(plugin)[0].drawn

    qtbot.waitUntil(lambda: layer.id in view_proxy.testing.overlay_layers(plugin, group), timeout=2000)
    pixmap, rect, opacity, _blend_mode = view_proxy.testing.overlay_layers(plugin, group)[layer.id]
    assert not pixmap.isNull()
    assert rect == QRect(0, 0, 32, 32)
    assert opacity == pytest.approx(1.0)


def test_undrawn_layer_is_restored_undrawn_after_workspace_load(
    qtbot: QtBot, plugin_controller: HarnessPluginController
) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy

    _enable(plugin)
    assert plugin.layers[0].undrawn
    assert not _saved_layers(plugin)[0].drawn
    assert _saved_layers(plugin)[0].rect is None

    # Simulate a workspace reload: the undrawn layer is rebuilt as an empty editable selection
    plugin_controller.on_workspace_loaded()

    assert len(plugin.layers) == 1
    layer = plugin.layers[0]
    group = layer.group
    assert layer.undrawn
    assert not view_proxy.testing.has_rect_selections(plugin)
    assert view_proxy.testing.editable_selection == (plugin, group, layer.id)

    # Drawing after the reload works and renders the overlay
    view_proxy.add_rect_selection(
        plugin, QRect(4, 4, 16, 16), group=group, rect_id=layer.id, editable=True, finished=True, from_user=True
    )
    assert plugin.layers[0].rect == QRect(4, 4, 16, 16)
    assert view_proxy.testing.rect_selections(plugin, group) == {layer.id: QRect(4, 4, 16, 16)}
    qtbot.waitUntil(lambda: layer.id in view_proxy.testing.overlay_layers(plugin, group), timeout=2000)
    assert view_proxy.testing.overlay_layers(plugin, group)[layer.id][1] == QRect(4, 4, 16, 16)


def test_frame_change_rerenders_the_overlay(qtbot: QtBot, plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy

    _enable(plugin)
    layer = plugin.layers[0]
    group = layer.group
    view_proxy.add_rect_selection(
        plugin, QRect(0, 0, 64, 64), group=group, rect_id=layer.id, editable=True, from_user=True
    )
    qtbot.waitUntil(lambda: layer.id in view_proxy.testing.overlay_layers(plugin, group), timeout=2000)
    before = view_proxy.testing.overlay_layers(plugin, group)[layer.id][0]

    plugin_controller.set_current_frame(10)

    def rerendered() -> bool:
        layers = view_proxy.testing.overlay_layers(plugin, group)
        return layer.id in layers and layers[layer.id][0] is not before

    qtbot.waitUntil(rerendered, timeout=2000)


def test_rect_change_in_the_view_updates_the_layer_and_overlay(
    qtbot: QtBot, plugin_controller: HarnessPluginController
) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy

    _enable(plugin)
    layer = plugin.layers[0]
    group = layer.group

    # Simulates the user drawing the layer's rect in the view: the harness notifies the owner plugin
    view_proxy.add_rect_selection(
        plugin, QRect(0, 0, 32, 32), group=group, rect_id=layer.id, editable=True, from_user=True
    )

    assert layer.rect == QRect(0, 0, 32, 32)
    assert not layer.undrawn
    qtbot.waitUntil(lambda: layer.id in view_proxy.testing.overlay_layers(plugin, group), timeout=2000)
    assert view_proxy.testing.overlay_layers(plugin, group)[layer.id][1] == QRect(0, 0, 32, 32)

    # An empty rect (e.g. click without drag) removes the overlay but keeps the layer undrawn
    view_proxy.add_rect_selection(plugin, QRect(), group=group, rect_id=layer.id, from_user=True)
    assert layer.rect.isEmpty()
    assert layer.undrawn
    assert view_proxy.testing.overlay_layers(plugin, group) == {}
    assert len(plugin.layers) == 1


def test_add_and_remove_layer(qtbot: QtBot, plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy

    _enable(plugin)
    first = plugin.layers[0]
    assert view_proxy.testing.editable_selection == (plugin, first.group, first.id)

    qtbot.mouseClick(plugin.add_btn, Qt.MouseButton.LeftButton)

    assert len(plugin.layers) == 2
    second = plugin.layers[1]
    # The newly added layer is undrawn: no rect yet, but it becomes the selected (and only editable) one
    assert plugin.selected_id == second.id
    assert view_proxy.testing.editable_selection == (plugin, second.group, second.id)
    assert view_proxy.testing.rect_selections(plugin, second.group) == {}
    assert not _saved_layers(plugin)[1].drawn

    # The user draws the new layer's region in the view
    view_proxy.add_rect_selection(
        plugin, QRect(8, 8, 24, 24), group=second.group, rect_id=second.id, editable=True, finished=True, from_user=True
    )
    assert view_proxy.testing.rect_selections(plugin, second.group) == {second.id: QRect(8, 8, 24, 24)}

    # Remove the first layer through its row button
    qtbot.mouseClick(_row(plugin, 0).remove_btn, Qt.MouseButton.LeftButton)

    assert len(plugin.layers) == 1
    assert plugin.layers[0].id == second.id
    assert view_proxy.testing.rect_selections(plugin, first.group) == {}
    assert view_proxy.testing.overlay_layers(plugin, first.group) == {}
    assert plugin.selected_id == second.id


def test_only_add_creates_first_layer_and_toolbar_actions_turn_overlays_on(
    qtbot: QtBot, plugin_controller: HarnessPluginController
) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()

    assert plugin.enable_btn.isChecked() is False
    assert plugin.enable_btn.isEnabled() is False
    assert plugin.edit_btn.isEnabled() is False
    assert plugin.clear_btn.isEnabled() is False

    # None of the other buttons create a layer when there are no layers
    qtbot.mouseClick(plugin.enable_btn, Qt.MouseButton.LeftButton)
    qtbot.mouseClick(plugin.edit_btn, Qt.MouseButton.LeftButton)
    qtbot.mouseClick(plugin.clear_btn, Qt.MouseButton.LeftButton)
    assert plugin.layers == []
    assert plugin.enable_btn.isChecked() is False
    assert plugin.edit_btn.isChecked() is False

    # Only + creates the first layer, enabling the rest of the toolbar
    qtbot.mouseClick(plugin.add_btn, Qt.MouseButton.LeftButton)

    assert plugin.enable_btn.isEnabled()
    assert plugin.edit_btn.isEnabled()
    assert plugin.clear_btn.isEnabled()
    assert plugin.enable_btn.isChecked()
    assert plugin.edit_btn.isChecked()
    assert len(plugin.layers) == 1

    plugin.enable_btn.setChecked(False)
    plugin.edit_btn.setChecked(False)

    # Clearing regions while disabled keeps overlays off
    qtbot.mouseClick(plugin.clear_btn, Qt.MouseButton.LeftButton)

    assert plugin.enable_btn.isChecked() is False
    assert len(plugin.layers) == 1

    # Toggling edit mode turns overlays back on without adding a layer
    qtbot.mouseClick(plugin.edit_btn, Qt.MouseButton.LeftButton)

    assert plugin.enable_btn.isChecked()
    assert len(plugin.layers) == 1


def test_removing_the_last_layer_disarms_the_view_and_the_toggle(
    qtbot: QtBot, plugin_controller: HarnessPluginController
) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy

    _enable(plugin)
    layer = plugin.layers[0]
    assert view_proxy.testing.editable_selection == (plugin, layer.group, layer.id)

    qtbot.mouseClick(_row(plugin, 0).remove_btn, Qt.MouseButton.LeftButton)

    assert plugin.layers == []
    assert plugin.enable_btn.isChecked() is False
    assert plugin.enable_btn.isEnabled() is False
    assert plugin.edit_btn.isEnabled() is False
    assert plugin.clear_btn.isEnabled() is False
    assert plugin.settings.local_.enabled is False
    assert view_proxy.testing.editable_selection is None
    assert not view_proxy.testing.has_rect_selections(plugin)
    assert _saved_layers(plugin) == []


def test_row_selection_and_removal_update_the_editable_layer(
    qtbot: QtBot, plugin_controller: HarnessPluginController
) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy

    _enable(plugin)
    qtbot.mouseClick(plugin.add_btn, Qt.MouseButton.LeftButton)
    first, second = plugin.layers
    assert plugin.selected_id == second.id

    radio = _row(plugin, 0).select_radio
    qtbot.waitUntil(
        lambda: QApplication.widgetAt(radio.mapToGlobal(radio.rect().center())) is radio,
        timeout=1000,
    )
    qtbot.mouseClick(radio, Qt.MouseButton.LeftButton)

    assert plugin.selected_id == first.id
    assert view_proxy.testing.editable_selection == (plugin, first.group, first.id)

    qtbot.mouseClick(_row(plugin, 0).remove_btn, Qt.MouseButton.LeftButton)

    assert plugin.selected_id == second.id
    assert view_proxy.testing.editable_selection == (plugin, second.group, second.id)


def test_removing_a_middle_layer_selects_its_neighbour(
    qtbot: QtBot, plugin_controller: HarnessPluginController
) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()

    _enable(plugin)
    qtbot.mouseClick(plugin.add_btn, Qt.MouseButton.LeftButton)
    qtbot.mouseClick(plugin.add_btn, Qt.MouseButton.LeftButton)
    _first, second, third = plugin.layers

    _row(plugin, 1).select_radio.setChecked(True)
    assert plugin.selected_id == second.id

    qtbot.mouseClick(_row(plugin, 1).remove_btn, Qt.MouseButton.LeftButton)

    # The layer that took the removed one's place is selected, not the first layer
    assert plugin.selected_id == third.id


def test_opacity_slider_updates_overlay_and_settings(qtbot: QtBot, plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy

    _enable(plugin)
    layer = plugin.layers[0]
    group = layer.group
    view_proxy.add_rect_selection(
        plugin, QRect(0, 0, 64, 64), group=group, rect_id=layer.id, editable=True, from_user=True
    )
    qtbot.waitUntil(lambda: layer.id in view_proxy.testing.overlay_layers(plugin, group), timeout=2000)

    _row(plugin, 0).opacity_slider.setValue(50)

    assert layer.opacity == pytest.approx(0.5)
    assert view_proxy.testing.overlay_layers(plugin, group)[layer.id][2] == pytest.approx(0.5)
    assert _saved_layers(plugin)[0].opacity == pytest.approx(0.5)


def test_blend_mode_combo_updates_overlay_and_settings(
    qtbot: QtBot, plugin_controller: HarnessPluginController
) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy

    _enable(plugin)
    layer = plugin.layers[0]
    group = layer.group
    view_proxy.add_rect_selection(
        plugin, QRect(0, 0, 64, 64), group=group, rect_id=layer.id, editable=True, from_user=True
    )
    qtbot.waitUntil(lambda: layer.id in view_proxy.testing.overlay_layers(plugin, group), timeout=2000)

    combo = _row(plugin, 0).blend_mode_combo
    assert combo.currentData() == BlendMode.NORMAL
    overlays = view_proxy.testing.overlay_layers(plugin, group)
    assert overlays[layer.id][3] == QPainter.CompositionMode.CompositionMode_SourceOver

    index = combo.findData(BlendMode.DIFFERENCE.value)
    assert index >= 0
    combo.setCurrentIndex(index)

    assert layer.blend_mode is BlendMode.DIFFERENCE
    blend = view_proxy.testing.overlay_layers(plugin, group)[layer.id][3]
    assert blend == QPainter.CompositionMode.CompositionMode_Difference
    assert _saved_layers(plugin)[0].blend_mode is BlendMode.DIFFERENCE


def test_source_picker_switches_the_layer_output(qtbot: QtBot, plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()

    _enable(plugin)
    qtbot.waitUntil(lambda: len(plugin.layers) == 1, timeout=2000)

    combo = _row(plugin, 0).source_combo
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

    _enable(plugin)
    qtbot.waitUntil(lambda: len(plugin.layers) == 1, timeout=2000)

    _row(plugin, 0).opacity_slider.setValue(25)
    qtbot.mouseClick(plugin.add_btn, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: len(plugin.layers) == 2, timeout=2000)
    assert [layer.undrawn for layer in plugin.layers] == [True, True]

    # Simulate a workspace reload: layers are rebuilt from the persisted settings
    plugin_controller.on_workspace_loaded()

    assert plugin.enable_btn.isChecked() is True
    assert len(plugin.layers) == 2
    assert [layer.opacity for layer in plugin.layers] == pytest.approx([0.25, 1.0])
    assert [layer.undrawn for layer in plugin.layers] == [True, True]

    restored = plugin.layers[0]
    # Undrawn layers are restored as empty editable selections, not as full-frame rects
    assert not view_proxy.testing.has_rect_selections(plugin)
    assert not view_proxy.testing.has_overlay_layers(plugin)
    assert view_proxy.testing.editable_selection == (plugin, restored.group, restored.id)


def test_rect_survives_toggling_off_and_on(qtbot: QtBot, plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy

    _enable(plugin)
    layer = plugin.layers[0]
    group = layer.group

    view_proxy.add_rect_selection(
        plugin, QRect(0, 0, 32, 32), group=group, rect_id=layer.id, editable=True, finished=True, from_user=True
    )
    assert layer.rect == QRect(0, 0, 32, 32)

    plugin.enable_btn.setChecked(False)
    assert not view_proxy.testing.has_overlay_layers(plugin)
    assert not view_proxy.testing.has_rect_selections(plugin)
    # The rect is kept in memory while the tool is off
    assert layer.rect == QRect(0, 0, 32, 32)

    plugin.enable_btn.setChecked(True)
    # Re-enabled with the same rect, not the full-frame default
    assert view_proxy.testing.rect_selections(plugin, group) == {layer.id: QRect(0, 0, 32, 32)}


def test_rect_is_persisted_and_restored_on_workspace_load(
    qtbot: QtBot, plugin_controller: HarnessPluginController
) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy

    _enable(plugin)
    layer = plugin.layers[0]
    group = layer.group

    view_proxy.add_rect_selection(
        plugin, QRect(8, 8, 24, 24), group=group, rect_id=layer.id, editable=True, finished=True, from_user=True
    )
    assert _saved_layers(plugin)[0].rect == Rect(8, 8, 24, 24)
    assert _saved_layers(plugin)[0].drawn

    # Simulate a workspace reload: the layer is rebuilt with its persisted rect
    plugin_controller.on_workspace_loaded()

    assert len(plugin.layers) == 1
    restored = plugin.layers[0]
    assert restored.rect == QRect(8, 8, 24, 24)
    assert not restored.undrawn
    assert view_proxy.testing.rect_selections(plugin, restored.group) == {restored.id: QRect(8, 8, 24, 24)}


def test_edit_toggle_disables_editing_but_keeps_the_displayed_rects(
    qtbot: QtBot, plugin_controller: HarnessPluginController
) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy

    _enable(plugin)
    layer = plugin.layers[0]
    group = layer.group
    view_proxy.add_rect_selection(
        plugin, QRect(0, 0, 32, 32), group=group, rect_id=layer.id, editable=True, from_user=True
    )
    assert view_proxy.testing.editable_selection == (plugin, group, layer.id)

    # Disabling editable mode keeps the rect displayed, only the editing stops
    plugin.edit_btn.setChecked(False)
    assert view_proxy.testing.editable_selection is None
    assert view_proxy.testing.rect_selections(plugin, group) == {layer.id: QRect(0, 0, 32, 32)}

    plugin.edit_btn.setChecked(True)
    assert view_proxy.testing.editable_selection == (plugin, group, layer.id)


def test_clear_button_clears_layer_rects(qtbot: QtBot, plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy

    _enable(plugin)
    layer = plugin.layers[0]
    group = layer.group

    view_proxy.add_rect_selection(
        plugin, QRect(8, 8, 24, 24), group=group, rect_id=layer.id, editable=True, finished=True, from_user=True
    )
    assert layer.rect == QRect(8, 8, 24, 24)
    qtbot.waitUntil(lambda: layer.id in view_proxy.testing.overlay_layers(plugin, group), timeout=2000)

    qtbot.mouseClick(plugin.clear_btn, Qt.MouseButton.LeftButton)

    assert layer.rect == QRect()
    assert layer.undrawn
    assert view_proxy.testing.rect_selections(plugin, group) == {}
    assert layer.id not in view_proxy.testing.overlay_layers(plugin, group)

    assert view_proxy.testing.editable_selection == (plugin, group, layer.id)
    assert _saved_layers(plugin)[0].rect is None
    assert not _saved_layers(plugin)[0].drawn


def test_hdr_output_disables_the_tool_and_clears_the_view(
    qtbot: QtBot, plugin_controller: HarnessPluginController
) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy

    _enable(plugin)
    layer = plugin.layers[0]
    group = layer.group
    view_proxy.add_rect_selection(
        plugin, QRect(0, 0, 32, 32), group=group, rect_id=layer.id, editable=True, from_user=True
    )
    qtbot.waitUntil(lambda: layer.id in view_proxy.testing.overlay_layers(plugin, group), timeout=2000)

    current = plugin_controller.current_voutput
    hdr = replace(current, packer=Packer(16, vs.SampleType.FLOAT, hdr=True))
    plugin_controller.set_current_voutput(hdr)

    assert plugin.isEnabled() is False
    assert not view_proxy.testing.has_overlay_layers(plugin)
    assert not view_proxy.testing.has_rect_selections(plugin)
    # The in-memory rect survives the view being cleared
    assert layer.rect == QRect(0, 0, 32, 32)

    # Switching back to an SDR output re-enables the tool and re-applies the layers
    plugin_controller.set_current_voutput(current)

    assert plugin.isEnabled() is True
    assert view_proxy.testing.rect_selections(plugin, group) == {layer.id: QRect(0, 0, 32, 32)}
    qtbot.waitUntil(lambda: layer.id in view_proxy.testing.overlay_layers(plugin, group), timeout=2000)


def test_width_spin_updates_layer_view_and_settings(qtbot: QtBot, plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy

    _enable(plugin)
    layer = plugin.layers[0]
    group = layer.group
    view_proxy.add_rect_selection(
        plugin, QRect(0, 0, 32, 32), group=group, rect_id=layer.id, editable=True, from_user=True
    )

    spin = _row(plugin, 0).width_spin
    assert spin.value() == DEFAULT_SELECTION_WIDTH
    styles = view_proxy.testing.rect_selection_styles(plugin, group)
    assert styles[layer.id][1] == DEFAULT_SELECTION_WIDTH

    spin.setValue(7)

    assert layer.width == 7
    assert view_proxy.testing.rect_selection_styles(plugin, group)[layer.id][1] == 7
    assert _saved_layers(plugin)[0].width == 7


def test_disabling_after_switching_tabs_clears_previous_tab(
    qtbot: QtBot, plugin_controller: HarnessPluginController
) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    tab0_view = plugin_controller.current_view_proxy
    second_voutput = plugin_controller.voutputs[0]
    first_voutput = plugin_controller.voutputs[1]

    _enable(plugin)
    layer = plugin.layers[0]
    group = layer.group
    tab0_view.add_rect_selection(
        plugin, QRect(0, 0, 32, 32), group=group, rect_id=layer.id, editable=True, finished=True, from_user=True
    )
    qtbot.waitUntil(lambda: layer.id in tab0_view.testing.overlay_layers(plugin, group), timeout=2000)

    plugin_controller.set_current_voutput(second_voutput, tab_index=1)
    tab1_view = plugin_controller.current_view_proxy
    assert tab1_view is not tab0_view
    qtbot.waitUntil(lambda: layer.id in tab1_view.testing.overlay_layers(plugin, group), timeout=2000)

    plugin.enable_btn.setChecked(False)

    assert not tab0_view.testing.has_overlay_layers(plugin)
    assert not tab0_view.testing.has_rect_selections(plugin)
    assert tab0_view.testing.editable_selection is None
    assert not tab1_view.testing.has_overlay_layers(plugin)
    assert not tab1_view.testing.has_rect_selections(plugin)

    plugin_controller.set_current_voutput(first_voutput, tab_index=0)
    assert not tab0_view.testing.has_overlay_layers(plugin)
    assert not tab0_view.testing.has_rect_selections(plugin)


def test_hiding_and_layer_removal_clear_all_tabs(qtbot: QtBot, plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    tab0_view = plugin_controller.current_view_proxy
    second_voutput = plugin_controller.voutputs[0]

    _enable(plugin)
    layer = plugin.layers[0]
    group = layer.group
    tab0_view.add_rect_selection(
        plugin, QRect(0, 0, 32, 32), group=group, rect_id=layer.id, editable=True, finished=True, from_user=True
    )
    qtbot.waitUntil(lambda: layer.id in tab0_view.testing.overlay_layers(plugin, group), timeout=2000)

    plugin_controller.set_current_voutput(second_voutput, tab_index=1)
    tab1_view = plugin_controller.current_view_proxy
    qtbot.waitUntil(lambda: layer.id in tab1_view.testing.overlay_layers(plugin, group), timeout=2000)

    plugin.on_hide()
    assert not tab0_view.testing.has_overlay_layers(plugin)
    assert not tab0_view.testing.has_rect_selections(plugin)
    assert not tab1_view.testing.has_overlay_layers(plugin)
    assert not tab1_view.testing.has_rect_selections(plugin)

    # Re-apply on both tabs, then remove the layer from tab 1
    plugin_controller.set_current_voutput(plugin_controller.voutputs[1], tab_index=0)
    qtbot.waitUntil(lambda: layer.id in tab0_view.testing.overlay_layers(plugin, group), timeout=2000)
    plugin_controller.set_current_voutput(second_voutput, tab_index=1)
    qtbot.waitUntil(lambda: layer.id in tab1_view.testing.overlay_layers(plugin, group), timeout=2000)

    qtbot.mouseClick(_row(plugin, 0).remove_btn, Qt.MouseButton.LeftButton)
    assert not tab0_view.testing.has_overlay_layers(plugin)
    assert not tab0_view.testing.has_rect_selections(plugin)
    assert not tab1_view.testing.has_overlay_layers(plugin)
    assert not tab1_view.testing.has_rect_selections(plugin)


def test_shorter_overlay_clip_hides_cleanly_out_of_bounds_without_errors(
    qtbot: QtBot,
    plugin_controller: HarnessPluginController,
    create_test_video_output: Callable[[int], VideoOutput],
) -> None:
    assert plugin_controller.env is not None
    with plugin_controller.env.use():
        short = create_test_video_output(10)
        short.vs_index = 2
        short.vs_name = "Short Clip"
    plugin_controller.set_current_voutput(short, tab_index=2)
    plugin_controller.set_current_voutput(plugin_controller.voutputs[1], tab_index=0)

    notifications = list[Any]()
    plugin_controller.notificationRequested.connect(notifications.append)

    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy

    _enable(plugin)
    layer = plugin.layers[0]
    group = layer.group
    combo = _row(plugin, 0).source_combo
    short_idx = combo.findData(2)
    assert short_idx >= 0
    combo.setCurrentIndex(short_idx)

    view_proxy.add_rect_selection(
        plugin, QRect(0, 0, 32, 32), group=group, rect_id=layer.id, editable=True, finished=True, from_user=True
    )
    qtbot.waitUntil(lambda: layer.id in view_proxy.testing.overlay_layers(plugin, group), timeout=2000)

    # Seek beyond the shorter overlay clip's length: hides cleanly with no error notification
    plugin_controller.set_current_frame(20)
    assert view_proxy.testing.overlay_layers(plugin, group) == {}
    assert notifications == []

    # Tweaking opacity while out of bounds must not resurrect the stale frame
    _row(plugin, 0).opacity_slider.setValue(50)
    assert view_proxy.testing.overlay_layers(plugin, group) == {}

    # Seeking back in bounds renders the overlay again
    plugin_controller.set_current_frame(5)
    qtbot.waitUntil(lambda: layer.id in view_proxy.testing.overlay_layers(plugin, group), timeout=2000)
    assert notifications == []


def test_destroy_disarms_editable_selection_and_clears_rows(
    qtbot: QtBot, plugin_controller: HarnessPluginController
) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy

    _enable(plugin)
    layer = plugin.layers[0]
    layer_id = layer.id
    assert view_proxy.testing.editable_selection == (plugin, layer.group, layer_id)
    assert plugin.layer_row(layer_id) is not None

    plugin_controller.destroy()

    assert plugin.layers == []
    assert plugin.layer_row(layer_id) is None
    assert view_proxy.testing.editable_selection is None
    assert not view_proxy.testing.has_overlay_layers(plugin)
    assert not view_proxy.testing.has_rect_selections(plugin)


def test_layer_row_pending_paint_handles_tiny_size(qtbot: QtBot) -> None:
    row = LayerRow(QToolButton())
    qtbot.addWidget(row)
    row.pending = True
    row.resize(2, 2)
    row.show()

    with qtbot.captureExceptions() as exceptions:
        row.grab()

    assert exceptions == []


def test_get_playback_nodes_deduplicates_active_layers_and_respects_state(
    qtbot: QtBot, plugin_controller: HarnessPluginController
) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy

    # Disabled / unsynced -> no nodes
    assert plugin.get_playback_nodes() == {}

    _enable(plugin)
    layer0 = plugin.layers[0]
    # Undrawn layer + sync off -> no nodes
    assert plugin.get_playback_nodes() == {}

    view_proxy.add_rect_selection(
        plugin, QRect(0, 0, 32, 32), group=layer0.group, rect_id=layer0.id, editable=True, finished=True, from_user=True
    )
    # Still sync off -> no nodes
    assert plugin.get_playback_nodes() == {}

    # Turn sync on -> layer0's source (vs_index 1) is returned
    qtbot.mouseClick(plugin.sync_btn, Qt.MouseButton.LeftButton)
    nodes = plugin.get_playback_nodes()
    assert list(nodes) == ["1"]

    # Adding a second drawn layer using the same source deduplicates by vs_index
    qtbot.mouseClick(plugin.add_btn, Qt.MouseButton.LeftButton)
    layer1 = plugin.layers[1]
    combo1 = _row(plugin, 1).source_combo
    combo1.setCurrentIndex(combo1.findData(1))
    view_proxy.add_rect_selection(
        plugin, QRect(8, 8, 16, 16), group=layer1.group, rect_id=layer1.id, editable=True, finished=True, from_user=True
    )
    assert list(plugin.get_playback_nodes()) == ["1"]

    # Hidden -> no nodes
    plugin.hide()
    assert plugin.get_playback_nodes() == {}


def test_on_playback_frame_updates_layers_and_hides_out_of_range_sources(
    qtbot: QtBot, plugin_controller: HarnessPluginController
) -> None:
    assert plugin_controller.env is not None
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy

    _enable(plugin)
    layer = plugin.layers[0]
    view_proxy.add_rect_selection(
        plugin, QRect(0, 0, 32, 32), group=layer.group, rect_id=layer.id, editable=True, finished=True, from_user=True
    )
    qtbot.waitUntil(lambda: layer.id in view_proxy.testing.overlay_layers(plugin, layer.group), timeout=2000)

    qtbot.mouseClick(plugin.sync_btn, Qt.MouseButton.LeftButton)
    nodes = plugin.get_playback_nodes()
    assert list(nodes) == ["1"]

    with plugin_controller.env.use(), nodes["1"].get_frame(5) as frame:
        plugin.on_playback_frame(5, {"1": frame})

    assert layer.id in view_proxy.testing.overlay_layers(plugin, layer.group)
    pixmap, rect, opacity, _blend = view_proxy.testing.overlay_layers(plugin, layer.group)[layer.id]
    assert not pixmap.isNull()
    assert rect == QRect(0, 0, 32, 32)
    assert opacity == pytest.approx(1.0)

    # Missing key (shorter clip past its end) removes the overlay cleanly
    plugin.on_playback_frame(20, {})
    assert view_proxy.testing.overlay_layers(plugin, layer.group) == {}


def test_mid_playback_changes_refresh_playback_nodes(qtbot: QtBot, plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy
    playback = plugin_controller.playback_proxy

    _enable(plugin)
    layer = plugin.layers[0]
    view_proxy.add_rect_selection(
        plugin, QRect(0, 0, 32, 32), group=layer.group, rect_id=layer.id, editable=True, finished=True, from_user=True
    )
    qtbot.waitUntil(lambda: layer.id in view_proxy.testing.overlay_layers(plugin, layer.group), timeout=2000)

    # While paused, toggling sync does not trigger a playback refresh
    qtbot.mouseClick(plugin.sync_btn, Qt.MouseButton.LeftButton)
    assert playback.refresh_nodes_count == 0

    # While playing, changing source or toggling sync refreshes playback nodes
    playback.testing._state.is_playing = True
    combo = _row(plugin, 0).source_combo
    combo.setCurrentIndex(combo.findData(0))
    assert playback.refresh_nodes_count == 1

    qtbot.mouseClick(plugin.sync_btn, Qt.MouseButton.LeftButton)
    assert playback.refresh_nodes_count == 2

    # With sync off, changing source while playing does not restart playback
    combo.setCurrentIndex(combo.findData(1))
    assert playback.refresh_nodes_count == 2


def test_async_playback_keeps_pending_render_alive_and_refreshes_on_stop(
    qtbot: QtBot,
    plugin_controller: HarnessPluginController,
    create_test_video_output: Callable[[int], VideoOutput],
) -> None:
    assert plugin_controller.env is not None
    gate = threading.Event()
    requested = list[int]()

    with plugin_controller.env.use():
        slow = create_test_video_output(20)
        base = slow.source_clip

        def gated_select(n: int) -> vs.VideoNode:
            requested.append(n)
            if n == 1:
                gate.wait(5)
            return base

        gated = base.std.FrameEval(gated_select)
        slow.vs_index = 2
        slow.vs_name = "Slow Clip"
        slow.vs_output = vs.VideoOutputTuple(gated, None, 2)
        slow.source_clip = gated
        slow.prepared_clip = slow.packer.pack_clip(gated, None)

    plugin_controller.set_current_voutput(slow, tab_index=2)
    plugin_controller.set_current_voutput(plugin_controller.voutputs[1], tab_index=0)

    plugin = plugin_controller.create_plugin(OverlayPlugin)
    plugin.show()
    view_proxy = plugin_controller.current_view_proxy

    _enable(plugin)
    layer = plugin.layers[0]
    combo = _row(plugin, 0).source_combo
    combo.setCurrentIndex(combo.findData(2))
    view_proxy.add_rect_selection(
        plugin, QRect(0, 0, 32, 32), group=layer.group, rect_id=layer.id, editable=True, finished=True, from_user=True
    )
    qtbot.waitUntil(lambda: layer.id in view_proxy.testing.overlay_layers(plugin, layer.group), timeout=2000)
    requested.clear()

    # During async playback, a second frame arriving while frame 1 is in flight does not drop frame 1
    plugin_controller.playback_proxy.testing._state.is_playing = True
    plugin_controller.set_current_frame(1)
    qtbot.waitUntil(lambda: 1 in requested, timeout=2000)

    plugin_controller.set_current_frame(2)
    assert 2 not in requested

    gate.set()
    qtbot.waitUntil(lambda: not layer.pending, timeout=2000)
    assert layer.id in view_proxy.testing.overlay_layers(plugin, layer.group)

    # Stopping playback renders the exact paused frame (2)
    plugin_controller.playback_proxy.testing._state.is_playing = False
    plugin.on_playback_stopped()
    qtbot.waitUntil(lambda: 2 in requested and not layer.pending, timeout=2000)
