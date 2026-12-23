from __future__ import annotations

from pathlib import Path
from typing import Any, override

import pytest
from PySide6.QtCore import SIGNAL, QRect, Qt
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import QWidget
from pytestqt.qtbot import QtBot

from tests.scripts import dual_output_script, script_source
from vsview.api import VideoOutputProxy
from vsview.app.plugins.api import WidgetPluginBase
from vsview.app.plugins.manager import PluginManager
from vsview.app.workspace.loader import VSEngineWorkspace
from vsview.assets import IconName
from vsview.vsenv.loop import QtEventLoop

pytestmark = [pytest.mark.unit, pytest.mark.qt, pytest.mark.vpy("no-core")]

TAB_CHANGED = SIGNAL("tabChanged(int)")

DUAL_OUTPUT_SCRIPT = script_source(dual_output_script, length=10)


class ScriptWorkspace(VSEngineWorkspace[Path]):
    title = "Test Script"
    icon = IconName.FILE_TEXT
    content_type = "script"


@pytest.fixture
def workspace(
    qtbot: QtBot,
    qt_event_loop: QtEventLoop,
    init_plugin_manager: PluginManager,
    tmp_path: Path,
) -> ScriptWorkspace:
    script_file = tmp_path / "dual_output.vpy"
    script_file.write_text(DUAL_OUTPUT_SCRIPT, encoding="utf-8")

    ws = ScriptWorkspace()
    qtbot.addWidget(ws)

    fut = ws.load_content(script_file)
    qtbot.waitUntil(lambda: fut.done() and ws.stack.currentWidget() is ws.loaded_page, timeout=3000)
    assert fut.result() == 0

    return ws


def _switch_tab(qtbot: QtBot, ws: ScriptWorkspace, index: int) -> None:
    ws.tab_manager.switch_tab(index)
    qtbot.waitUntil(
        lambda: ws.outputs_manager.current_video_index == index and ws.playback.is_idle,
        timeout=3000,
    )


def test_set_cursor_does_not_add_tab_changed_receivers(workspace: ScriptWorkspace) -> None:
    receivers_before = workspace.tab_manager.receivers(TAB_CHANGED)

    for _ in range(50):
        workspace.plugin_controller.api.current_view.viewport.set_cursor(Qt.CursorShape.CrossCursor)

    assert workspace.tab_manager.receivers(TAB_CHANGED) == receivers_before


def test_tab_change_resets_the_viewport_cursor(qtbot: QtBot, workspace: ScriptWorkspace) -> None:
    viewport = workspace.tab_manager.tabs.view(0).viewport()
    workspace.plugin_controller.api.current_view.viewport.set_cursor(Qt.CursorShape.CrossCursor)
    assert viewport.cursor().shape() == Qt.CursorShape.CrossCursor

    _switch_tab(qtbot, workspace, 1)

    assert viewport.cursor().shape() == Qt.CursorShape.OpenHandCursor


def test_tab_change_resets_all_modified_viewports(qtbot: QtBot, workspace: ScriptWorkspace) -> None:
    viewports = [workspace.tab_manager.tabs.view(i).viewport() for i in range(2)]
    for view_proxy in workspace.plugin_controller.api.views:
        view_proxy.viewport.set_cursor(Qt.CursorShape.CrossCursor)

    _switch_tab(qtbot, workspace, 1)

    assert [vp.cursor().shape() for vp in viewports] == [Qt.CursorShape.OpenHandCursor, Qt.CursorShape.OpenHandCursor]


def test_tab_change_keeps_cursor_set_in_on_current_voutput_changed(qtbot: QtBot, workspace: ScriptWorkspace) -> None:
    class _CursorPlugin(WidgetPluginBase[Any, Any]):
        identifier = "cursor_test_plugin"
        display_name = "Cursor Test Plugin"

        @override
        def on_current_voutput_changed(self, voutput: VideoOutputProxy, tab_index: int) -> None:
            self.api.current_view.viewport.set_cursor(Qt.CursorShape.CrossCursor)

    # Pre-load tab 1 so switching back and forth takes the synchronous cached tab-change path.
    _switch_tab(qtbot, workspace, 1)
    _switch_tab(qtbot, workspace, 0)

    workspace.show()
    plugin = _CursorPlugin(None, workspace.plugin_controller.api)  # pyrefly: ignore[bad-argument-type]
    qtbot.addWidget(plugin)
    plugin.show()
    workspace.plugins.append(plugin)

    viewport_0 = workspace.tab_manager.tabs.view(0).viewport()
    viewport_1 = workspace.tab_manager.tabs.view(1).viewport()
    workspace.plugin_controller.api.current_view.viewport.set_cursor(Qt.CursorShape.CrossCursor)

    _switch_tab(qtbot, workspace, 1)

    assert viewport_0.cursor().shape() == Qt.CursorShape.OpenHandCursor
    assert viewport_1.cursor().shape() == Qt.CursorShape.CrossCursor


def test_tab_change_resets_again_after_a_new_set_cursor(qtbot: QtBot, workspace: ScriptWorkspace) -> None:
    viewport = workspace.tab_manager.tabs.view(0).viewport()
    workspace.plugin_controller.api.current_view.viewport.set_cursor(Qt.CursorShape.CrossCursor)
    _switch_tab(qtbot, workspace, 1)
    _switch_tab(qtbot, workspace, 0)
    workspace.plugin_controller.api.current_view.viewport.set_cursor(Qt.CursorShape.CrossCursor)

    _switch_tab(qtbot, workspace, 1)

    assert viewport.cursor().shape() == Qt.CursorShape.OpenHandCursor


def test_tab_change_after_the_viewport_is_destroyed_does_not_raise(qtbot: QtBot, workspace: ScriptWorkspace) -> None:
    view = workspace.tab_manager.tabs.view(0)
    workspace.plugin_controller.api.current_view.viewport.set_cursor(Qt.CursorShape.CrossCursor)
    # QAbstractScrollArea.setViewport deletes the previous viewport widget.
    view.setViewport(QWidget())

    with qtbot.captureExceptions() as exceptions:
        _switch_tab(qtbot, workspace, 1)

    assert exceptions == []


class RectPlugin(WidgetPluginBase[Any, Any]):
    identifier = "rect_test_plugin"
    display_name = "Rect Test Plugin"


def test_rect_selections_are_namespaced_per_plugin_instance(qtbot: QtBot, workspace: ScriptWorkspace) -> None:
    api = workspace.plugin_controller.api
    view_proxy = api.current_view
    # Two instances with the same identifier, like a plugin registered as both tool panel and tool dock
    plugin_a = RectPlugin(None, api)  # pyrefly: ignore[bad-argument-type]
    plugin_b = RectPlugin(None, api)  # pyrefly: ignore[bad-argument-type]
    qtbot.addWidget(plugin_a)
    qtbot.addWidget(plugin_b)

    view = workspace.tab_manager.tabs.view(0)

    id_a = view_proxy.add_rect_selection(plugin_a, QRect(2, 2, 20, 20), group="g", color="#FF0000", rect_id="r1")
    view_proxy.add_rect_selection(plugin_b, QRect(30, 30, 10, 10), rect_id="r1")

    # Stored under per-instance prefixes, so panel/dock-style instances never collide
    registry = workspace.plugin_controller.plugin_keys
    assert registry.prefix(plugin_a) == "rect_test_plugin#1"
    assert registry.prefix(plugin_b) == "rect_test_plugin#2"
    assert view.rect_selections == {
        "rect_test_plugin#1.g": [QRect(2, 2, 20, 20)],
        "rect_test_plugin#2": [QRect(30, 30, 10, 10)],
    }

    # Discard/clear only touch the caller's namespace (asserted on the view's internal store)
    view_proxy.discard_rect_selection(plugin_a, QRect(2, 2, 20, 20), rect_id=id_a, group="g")
    assert view.rect_selections == {"rect_test_plugin#2": [QRect(30, 30, 10, 10)]}

    view_proxy.clear_rect_selections(plugin_b)
    assert view.rect_selections == {}


def test_editable_rect_selection_is_scoped_to_the_plugin(qtbot: QtBot, workspace: ScriptWorkspace) -> None:
    api = workspace.plugin_controller.api
    view_proxy = api.current_view
    plugin_a = RectPlugin(None, api)  # pyrefly: ignore[bad-argument-type]
    plugin_b = RectPlugin(None, api)  # pyrefly: ignore[bad-argument-type]
    qtbot.addWidget(plugin_a)
    qtbot.addWidget(plugin_b)

    view = workspace.tab_manager.tabs.view(0)
    registry = workspace.plugin_controller.plugin_keys

    # A plugin's own selection can be the one enabled for mouse editing
    sel_id = view_proxy.add_rect_selection(plugin_a, QRect(2, 2, 20, 20), rect_id="r1", editable=True)
    assert view.editable_rect_selection == (registry.prefix(plugin_a), sel_id)

    # Enabling another plugin's selection disables the previous one app-wide
    other_id = view_proxy.add_rect_selection(plugin_b, QRect(4, 4, 10, 10), rect_id="r2", editable=True)
    assert view.editable_rect_selection == (registry.prefix(plugin_b), other_id)

    view_proxy.set_rect_selection_editable(plugin_b, other_id, False)
    assert view.editable_rect_selection is None


def test_overlay_layers_are_namespaced_per_plugin_instance(qtbot: QtBot, workspace: ScriptWorkspace) -> None:
    api = workspace.plugin_controller.api
    view_proxy = api.current_view
    plugin_a = RectPlugin(None, api)  # pyrefly: ignore[bad-argument-type]
    plugin_b = RectPlugin(None, api)  # pyrefly: ignore[bad-argument-type]
    qtbot.addWidget(plugin_a)
    qtbot.addWidget(plugin_b)

    view = workspace.tab_manager.tabs.view(0)
    registry = workspace.plugin_controller.plugin_keys

    image = QImage(32, 32, QImage.Format.Format_RGB32)
    image.fill(Qt.GlobalColor.blue)

    view_proxy.set_overlay_layer(plugin_a, "l0", image, QRect(2, 2, 20, 20), 0.5, group="cmp")
    view_proxy.set_overlay_layer(plugin_b, "l0", QPixmap.fromImage(image), QRect(30, 30, 10, 10), 1.0)

    # QImage and QPixmap are both accepted; stored under per-instance namespaced keys
    assert view.overlay_layers == {
        f"{registry.prefix(plugin_a)}.cmp": [("l0", QRect(2, 2, 20, 20), 0.5)],
        registry.prefix(plugin_b): [("l0", QRect(30, 30, 10, 10), 1.0)],
    }

    # Remove/clear only touch the caller's namespace
    view_proxy.remove_overlay_layer(plugin_a, "l0", group="cmp")
    assert view.overlay_layers == {registry.prefix(plugin_b): [("l0", QRect(30, 30, 10, 10), 1.0)]}

    view_proxy.set_overlay_layer(plugin_a, "l1", image, QRect(4, 4, 8, 8), 0.25, group="other")
    view_proxy.clear_overlay_layers(plugin_a, group="other")
    assert view.overlay_layers == {registry.prefix(plugin_b): [("l0", QRect(30, 30, 10, 10), 1.0)]}

    view_proxy.clear_overlay_layers(plugin_b)
    assert view.overlay_layers == {}


def test_overlay_layer_with_empty_rect_or_null_image_removes_the_layer(
    qtbot: QtBot, workspace: ScriptWorkspace
) -> None:
    api = workspace.plugin_controller.api
    view_proxy = api.current_view
    plugin = RectPlugin(None, api)  # pyrefly: ignore[bad-argument-type]
    qtbot.addWidget(plugin)

    view = workspace.tab_manager.tabs.view(0)
    image = QImage(32, 32, QImage.Format.Format_RGB32)
    image.fill(Qt.GlobalColor.blue)

    view_proxy.set_overlay_layer(plugin, "l0", image, QRect(2, 2, 20, 20), 1.0, group="cmp")
    assert view.overlay_layers != {}

    view_proxy.set_overlay_layer(plugin, "l0", image, QRect(), 1.0, group="cmp")
    assert view.overlay_layers == {}

    view_proxy.set_overlay_layer(plugin, "l0", image, QRect(2, 2, 20, 20), 1.0, group="cmp")
    view_proxy.set_overlay_layer(plugin, "l0", QImage(), QRect(2, 2, 20, 20), 1.0, group="cmp")
    assert view.overlay_layers == {}


def test_api_views_exposes_all_tabs(qtbot: QtBot, workspace: ScriptWorkspace) -> None:
    _switch_tab(qtbot, workspace, 1)
    api = workspace.plugin_controller.api
    plugin = RectPlugin(None, api)  # pyrefly: ignore[bad-argument-type]
    qtbot.addWidget(plugin)

    image = QImage(32, 32, QImage.Format.Format_RGB32)
    image.fill(Qt.GlobalColor.red)

    views = api.views
    assert len(views) == 2

    for view_proxy in views:
        view_proxy.set_overlay_layer(plugin, "l0", image, QRect(0, 0, 16, 16), 1.0)

    assert workspace.tab_manager.tabs.view(0).overlay_layers != {}
    assert workspace.tab_manager.tabs.view(1).overlay_layers != {}

    for view_proxy in api.views:
        view_proxy.clear_overlay_layers(plugin)

    assert workspace.tab_manager.tabs.view(0).overlay_layers == {}
    assert workspace.tab_manager.tabs.view(1).overlay_layers == {}
