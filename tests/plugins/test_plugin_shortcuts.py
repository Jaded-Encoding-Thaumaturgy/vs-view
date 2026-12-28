from __future__ import annotations

from collections.abc import Generator
from typing import override

import pytest
import vapoursynth as vs
from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import QWidget
from pytestqt.qtbot import QtBot

from tests.harness import HarnessPluginController
from vsview.api import ActionDefinition, NodeProcessor, PluginAPI, ShortcutEnum, WidgetPluginBase, action, shortcut
from vsview.app.settings.shortcuts import ShortcutManager
from vsview.vsenv.loop import QtEventLoop

pytestmark = [pytest.mark.unit, pytest.mark.qt]


@pytest.fixture(autouse=True)
def isolate_shortcut_definitions() -> Generator[None]:
    orig = ShortcutManager.definitions.copy()
    try:
        yield
    finally:
        ShortcutManager.definitions.clear()
        ShortcutManager.definitions.update(orig)


def test_shortcut_enum_namespaces_members_as_action_definitions() -> None:
    class DemoShortcut(ShortcutEnum):
        __action_prefix__ = "demo_plugin"

        RELOAD = "reload", "Reload analysis", "Ctrl+R"
        CLEAR = "clear", "Clear results", "Delete"

    assert str(DemoShortcut.RELOAD) == "demo_plugin.reload"
    assert DemoShortcut.RELOAD.label == "Reload analysis"
    assert DemoShortcut.RELOAD.default_key == QKeySequence("Ctrl+R")
    assert DemoShortcut.RELOAD.definition is DemoShortcut.RELOAD
    assert repr(DemoShortcut.RELOAD) == "<DemoShortcut.RELOAD: 'demo_plugin.reload'>"
    assert DemoShortcut("demo_plugin.clear") is DemoShortcut.CLEAR


def test_widget_plugin_accepts_shortcut_enum_class_directly() -> None:
    class DemoShortcut(ShortcutEnum):
        __action_prefix__ = "enum_plugin"

        RUN = "run", "Run", "F5"

    class EnumPlugin(WidgetPluginBase):
        identifier = "enum_plugin"
        display_name = "Enum Plugin"
        shortcuts = DemoShortcut

    assert EnumPlugin.shortcuts == (DemoShortcut.RUN,)


def test_action_and_shortcut_decorators_auto_register_and_wire(
    qtbot: QtBot, qt_event_loop: QtEventLoop, plugin_controller: HarnessPluginController
) -> None:
    calls = list[tuple[str, bool | None]]()

    class DecoratedPlugin(WidgetPluginBase):
        identifier = "dec_plugin"
        display_name = "Decorated Plugin"

        @action("reload", "Reload", "Ctrl+R", tooltip="Reload data", checkable=True)
        def on_reload(self, checked: bool = False) -> None:
            calls.append(("reload", checked))

        @shortcut("clear", "Clear", "Delete", context=Qt.ShortcutContext.WindowShortcut)
        def on_clear(self) -> None:
            calls.append(("clear", None))

    ShortcutManager.register_definitions(DecoratedPlugin.shortcuts)

    parent = QWidget()
    qtbot.addWidget(parent)
    plugin = DecoratedPlugin(parent, plugin_controller.api)
    qtbot.addWidget(plugin)

    assert [str(d) for d in DecoratedPlugin.shortcuts] == ["dec_plugin.reload", "dec_plugin.clear"]

    reload_act = plugin.registered_actions["reload"]
    clear_sc = plugin.registered_shortcuts["clear"]

    assert reload_act in plugin.actions()
    assert reload_act.text() == "Reload"
    assert reload_act.isCheckable() is True
    assert reload_act.toolTip().startswith("Reload data (")
    assert reload_act.shortcutContext() == Qt.ShortcutContext.WidgetWithChildrenShortcut

    assert clear_sc.parent() is plugin
    assert clear_sc.context() == Qt.ShortcutContext.WindowShortcut

    reload_act.trigger()
    clear_sc.activated.emit()

    assert calls == [("reload", True), ("clear", None)]


def test_manual_shortcuts_and_decorators_merge() -> None:
    class ManualShortcut(ShortcutEnum):
        __action_prefix__ = "mixed_plugin"

        EXPORT = "export", "Export", "Ctrl+E"

    class MixedPlugin(WidgetPluginBase):
        identifier = "mixed_plugin"
        display_name = "Mixed Plugin"
        shortcuts = ManualShortcut

        @action("reload", "Reload", "Ctrl+R")
        def on_reload(self) -> None:
            return None

    assert [str(d) for d in MixedPlugin.shortcuts] == ["mixed_plugin.export", "mixed_plugin.reload"]


def test_decorator_inheritance_override_and_re_namespacing(
    qtbot: QtBot, qt_event_loop: QtEventLoop, plugin_controller: HarnessPluginController
) -> None:
    calls = list[str]()

    class BasePlugin(WidgetPluginBase):
        identifier = "base_plugin"
        display_name = "Base"

        @action("reload", "Reload Base", "Ctrl+R")
        def on_reload(self) -> None:
            calls.append("base_reload")

        @shortcut("ping", "Ping Base", "P")
        def on_ping(self) -> None:
            calls.append("base_ping")

    class SubPlugin(BasePlugin):
        identifier = "sub_plugin"
        display_name = "Sub"

        @override
        def on_reload(self) -> None:
            calls.append("sub_reload")

        @shortcut("ping", "Ping Sub", "Shift+P")
        @override
        def on_ping(self) -> None:
            calls.append("sub_ping")

    ShortcutManager.register_definitions(SubPlugin.shortcuts)
    assert [(str(d), d.label) for d in SubPlugin.shortcuts] == [
        ("sub_plugin.reload", "Reload Base"),
        ("sub_plugin.ping", "Ping Sub"),
    ]

    parent = QWidget()
    qtbot.addWidget(parent)
    plugin = SubPlugin(parent, plugin_controller.api)
    qtbot.addWidget(plugin)

    plugin.registered_actions["reload"].trigger()
    plugin.registered_shortcuts["ping"].activated.emit()

    assert calls == ["sub_reload", "sub_ping"]


@pytest.mark.parametrize("bad_name", ["", "a.b", ".leading"])
def test_decorator_rejects_invalid_local_name(bad_name: str) -> None:
    with pytest.raises(ValueError, match=r"without '\.'"):
        action(bad_name, "Label")

    with pytest.raises(ValueError, match=r"without '\.'"):
        shortcut(bad_name, "Label")


def test_stacking_decorators_raises_type_error() -> None:
    with pytest.raises(TypeError, match=r"already decorated"):

        @action("a", "A")
        @shortcut("b", "B")
        def _handler(_self: object) -> None:
            return None


def test_node_processor_rejects_shortcut_decorators() -> None:
    with pytest.raises(TypeError, match=r"NodeProcessor"):

        class BadProcessor(NodeProcessor[vs.VideoNode]):
            identifier = "bad_proc"
            display_name = "Bad Processor"

            @shortcut("run", "Run")
            def on_run(self) -> None:
                return None


def test_metaclass_validates_identifier_prefix_and_duplicates() -> None:
    class IntermediateBase(WidgetPluginBase):
        """Intermediate base without identifier or shortcuts should be allowed."""

    assert IntermediateBase.shortcuts == ()

    with pytest.raises(ValueError, match=r"identifier"):

        class MissingIdPlugin(WidgetPluginBase):
            @action("reload", "Reload")
            def on_reload(self) -> None:
                return None

    with pytest.raises(ValueError, match=r"expected prefix"):

        class BadPrefixPlugin(WidgetPluginBase):
            identifier = "good_id"
            display_name = "Bad Prefix"
            shortcuts = (ActionDefinition("other_id.reload", "Reload"),)

    with pytest.raises(ValueError, match=r"duplicate shortcut"):

        class DuplicatePlugin(WidgetPluginBase):
            identifier = "dup_id"
            display_name = "Duplicate"
            shortcuts = (ActionDefinition("dup_id.reload", "Reload"),)

            @action("reload", "Reload")
            def on_reload(self) -> None:
                return None


def test_plugin_api_binds_decorated_plugin(
    qtbot: QtBot, qt_event_loop: QtEventLoop, plugin_controller: HarnessPluginController
) -> None:
    class ApiCheckPlugin(WidgetPluginBase):
        identifier = "api_check"
        display_name = "API Check"

        def __init__(self, parent: QWidget, api: PluginAPI) -> None:
            super().__init__(parent, api)

        @action("go", "Go", "G")
        def on_go(self) -> None:
            return None

    ShortcutManager.register_definitions(ApiCheckPlugin.shortcuts)
    parent = QWidget()
    qtbot.addWidget(parent)
    plugin = ApiCheckPlugin(parent, plugin_controller.api)
    qtbot.addWidget(plugin)

    assert plugin.api.get_shortcut_key_sequence("api_check.go") == QKeySequence("G")
