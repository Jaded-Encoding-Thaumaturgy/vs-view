from __future__ import annotations

import copy
import math
from pathlib import Path
from typing import Any, ClassVar, override

import pytest
from pydantic import BaseModel, Field, ValidationError
from PySide6.QtWidgets import QWidget
from pytestqt.qtbot import QtBot

from tests.harness import HarnessPluginController
from vsview.app.plugins._controller import PluginWorkspaceController
from vsview.app.plugins._interface import _diff_snapshots, _PluginSettingsStore, _SettingsProxy, _snapshot_model
from vsview.app.plugins.api import PluginAPI, WidgetPluginBase
from vsview.app.plugins.api_wk import PluginWorkspace
from vsview.app.plugins.contracts import LocalSettingsModel
from vsview.app.settings import SettingsManager
from vsview.vsenv.loop import QtEventLoop

pytestmark = [pytest.mark.unit]


class MockNestedModel(BaseModel):
    nest_attr: str = "nest_default"


class MockParentModel(BaseModel):
    attr1: str = "default1"
    nest: MockNestedModel = MockNestedModel()


class MockLevel3(BaseModel):
    val: int = 3


class MockLevel2(BaseModel):
    l3: MockLevel3 = MockLevel3()


class MockLevel1(BaseModel):
    l2: MockLevel2 = MockLevel2()


class MockGlobalSettings(BaseModel):
    attr1: str = "default1"
    attr2: int = 10


class MockLocalSettings(LocalSettingsModel):
    attr1: str | None = None
    attr2: int | None = None


class MockPlugin:
    identifier: ClassVar[str] = "test_plugin"
    global_settings_model: ClassVar[type[BaseModel] | None] = MockGlobalSettings
    local_settings_model: ClassVar[type[BaseModel] | None] = MockLocalSettings
    api: Any = None


@pytest.fixture
def script_path(tmp_path: Path) -> Path:
    return tmp_path / "test.vpy"


@pytest.fixture
def store(script_path: Path) -> _PluginSettingsStore:
    return _PluginSettingsStore(lambda: script_path)


def _local_plugins(script_path: Path) -> dict[str, Any]:
    return SettingsManager.get_local_settings(script_path).plugins


# _SettingsProxy
def test_proxy_reads_the_model() -> None:
    proxy = _SettingsProxy(MockGlobalSettings(attr1="a"))

    assert proxy.attr1 == "a"
    assert proxy.attr2 == 10


def test_proxy_write_is_stored_in_the_model() -> None:
    model = MockGlobalSettings()
    proxy = _SettingsProxy(model)

    proxy.attr1 = "new_value"

    assert model.attr1 == "new_value"


def test_proxy_write_stores_the_validated_value() -> None:
    model = MockGlobalSettings()
    proxy = _SettingsProxy(model)

    proxy.attr2 = "42"

    assert model.attr2 == 42


def test_proxy_equality() -> None:
    proxy1 = _SettingsProxy(MockGlobalSettings(attr1="a"))
    proxy2 = _SettingsProxy(MockGlobalSettings(attr1="a"))

    assert proxy1 == proxy2
    assert proxy1 == MockGlobalSettings(attr1="a")
    assert proxy1 != MockGlobalSettings(attr1="b")
    assert proxy1 != "not a proxy"


def test_proxy_rejects_unknown_attributes() -> None:
    model = MockGlobalSettings()
    proxy = _SettingsProxy(model)

    with pytest.raises(AttributeError, match="unknown_attr"):
        proxy.unknown_attr = 5

    assert model == MockGlobalSettings()


def test_proxy_write_of_the_wrong_type_leaves_the_model_unchanged() -> None:
    model = MockGlobalSettings(attr2=7)
    proxy = _SettingsProxy(model)

    with pytest.raises(ValidationError, match="attr2"):
        proxy.attr2 = "not a number"

    assert model == MockGlobalSettings(attr2=7)


def test_proxy_shallow_copy_writes_to_the_same_model() -> None:
    model = MockGlobalSettings(attr1="copied")
    proxy = _SettingsProxy(model)

    copied = copy.copy(proxy)
    copied.attr2 = 20

    assert copied == proxy
    assert model.attr2 == 20


def test_proxy_nested_write_is_stored_in_the_model() -> None:
    model = MockParentModel()

    _SettingsProxy(model).nest.nest_attr = "new_nest_value"

    assert model.nest.nest_attr == "new_nest_value"


def test_proxy_deeply_nested_write_is_stored_in_the_model() -> None:
    model = MockLevel1()

    _SettingsProxy(model).l2.l3.val = 42

    assert model.l2.l3.val == 42


# _PluginSettingsStore
def test_store_reads_the_stored_raw_settings(store: _PluginSettingsStore) -> None:
    SettingsManager.global_settings.plugins["test_plugin"] = {"attr1": "from_storage"}

    proxy = store.get_proxy(MockPlugin(), "global")

    assert proxy == MockGlobalSettings(attr1="from_storage")


def test_store_resets_only_the_invalid_fields_of_the_stored_settings(store: _PluginSettingsStore) -> None:
    SettingsManager.global_settings.plugins["test_plugin"] = {"attr1": "kept", "attr2": "not a number"}

    proxy = store.get_proxy(MockPlugin(), "global")

    assert proxy == MockGlobalSettings(attr1="kept")
    assert SettingsManager.global_settings.plugins["test_plugin"] == MockGlobalSettings(attr1="kept")


def test_store_returns_none_for_a_scope_without_a_model(store: _PluginSettingsStore) -> None:
    class GlobalOnlyPlugin(MockPlugin):
        local_settings_model = None

    assert store.get_proxy(GlobalOnlyPlugin(), "local") is None


def test_store_write_is_seen_by_other_plugin_instances_and_workspaces(script_path: Path) -> None:
    panel_store = _PluginSettingsStore(lambda: script_path)
    other_workspace_store = _PluginSettingsStore(lambda: script_path)
    panel, dock = MockPlugin(), MockPlugin()
    dock_global = panel_store.get_proxy(dock, "global")
    dock_local = other_workspace_store.get_proxy(dock, "local")

    panel_store.update(panel, "global", attr1="global_write")
    panel_store.update(panel, "local", attr2=200)

    assert dock_global == MockGlobalSettings(attr1="global_write")
    assert other_workspace_store.get_proxy(dock, "global") == MockGlobalSettings(attr1="global_write")
    assert dock_local is not None
    assert dock_local.attr2 == 200


def test_store_local_reads_unset_fields_from_global(store: _PluginSettingsStore, script_path: Path) -> None:
    SettingsManager.global_settings.plugins["test_plugin"] = {"attr1": "global_val", "attr2": 100}
    _local_plugins(script_path)["test_plugin"] = {"attr2": 200}

    local = store.get_proxy(MockPlugin(), "local")

    assert local is not None
    assert (local.attr1, local.attr2) == ("global_val", 200)


def test_store_global_write_is_seen_through_local(store: _PluginSettingsStore) -> None:
    plugin = MockPlugin()
    local = store.get_proxy(plugin, "local")

    store.update(plugin, "global", attr1="changed")

    assert local is not None
    assert local.attr1 == "changed"


def test_store_local_write_stores_only_the_override(store: _PluginSettingsStore, script_path: Path) -> None:
    plugin = MockPlugin()
    local = store.get_proxy(plugin, "local")
    assert local is not None

    local.attr2 = 5

    assert _local_plugins(script_path)["test_plugin"] == MockLocalSettings(attr2=5)
    assert SettingsManager.global_settings.plugins["test_plugin"] == MockGlobalSettings()


def test_store_nested_local_override_keeps_reading_other_fields_from_global(
    store: _PluginSettingsStore, script_path: Path
) -> None:
    class SubModel(BaseModel):
        opacity: float | None = None
        color: str | None = None

    class NestedLocalSettings(LocalSettingsModel):
        visual: SubModel = SubModel()

    class NestedGlobalSettings(BaseModel):
        visual: SubModel = SubModel(opacity=1.0, color="red")

    class NestedPlugin(MockPlugin):
        identifier = "nested_plugin"
        global_settings_model = NestedGlobalSettings
        local_settings_model = NestedLocalSettings

    plugin = NestedPlugin()
    local = store.get_proxy(plugin, "local")
    assert local is not None

    local.visual.opacity = 0.5
    store.update(plugin, "global", visual=SubModel(opacity=1.0, color="blue"))

    assert (local.visual.opacity, local.visual.color) == (0.5, "blue")
    assert _local_plugins(script_path)["nested_plugin"] == NestedLocalSettings(visual=SubModel(opacity=0.5))


def test_store_write_into_a_global_fallback_is_refused(store: _PluginSettingsStore, script_path: Path) -> None:
    class Visual(BaseModel):
        opacity: float = 1.0

    class OptionalVisualLocal(LocalSettingsModel):
        visual: Visual | None = None

    class VisualGlobal(BaseModel):
        visual: Visual = Visual()

    class OptionalVisualPlugin(MockPlugin):
        identifier = "optional_visual_plugin"
        global_settings_model = VisualGlobal
        local_settings_model = OptionalVisualLocal

    local = store.get_proxy(OptionalVisualPlugin(), "local")
    assert local is not None

    with pytest.raises(TypeError, match="opacity"):
        local.visual.opacity = 0.5

    assert math.isclose(local.visual.opacity, 1.0)
    assert SettingsManager.global_settings.plugins["optional_visual_plugin"] == VisualGlobal()
    assert _local_plugins(script_path)["optional_visual_plugin"] == OptionalVisualLocal()


def test_store_in_place_change_of_a_global_fallback_list_keeps_the_global_list(store: _PluginSettingsStore) -> None:
    class ListGlobal(BaseModel):
        items: list[int] = [1, 2]

    class ListLocal(LocalSettingsModel):
        items: list[int] | None = None

    class ListPlugin(MockPlugin):
        identifier = "list_plugin"
        global_settings_model = ListGlobal
        local_settings_model = ListLocal

    local = store.get_proxy(ListPlugin(), "local")
    assert local is not None

    local.items.append(3)

    assert SettingsManager.global_settings.plugins["list_plugin"] == ListGlobal(items=[1, 2])


def test_store_update_sets_a_nested_field_by_dotted_key(store: _PluginSettingsStore) -> None:
    class NestedPlugin(MockPlugin):
        identifier = "nested_plugin"
        global_settings_model = MockParentModel

    store.update(NestedPlugin(), "global", **{"nest.nest_attr": "dotted"})

    assert SettingsManager.global_settings.plugins["nested_plugin"] == MockParentModel(
        nest=MockNestedModel(nest_attr="dotted")
    )


@pytest.mark.parametrize(
    "updates",
    [
        {"attr2": "not a number"},
        {"attr1": "valid", "attr2": "not a number"},
    ],
)
def test_store_update_with_a_wrong_type_changes_nothing(store: _PluginSettingsStore, updates: dict[str, Any]) -> None:
    SettingsManager.global_settings.plugins["test_plugin"] = {"attr1": "kept", "attr2": 7}
    proxy = store.get_proxy(MockPlugin(), "global")

    with pytest.raises(ValidationError, match="attr2"):
        store.update(MockPlugin(), "global", **updates)

    assert proxy == MockGlobalSettings(attr1="kept", attr2=7)


def test_store_update_without_a_model_is_refused(store: _PluginSettingsStore) -> None:
    class GlobalOnlyPlugin(MockPlugin):
        local_settings_model = None

    with pytest.raises(ValueError, match="local_settings_model"):
        store.update(GlobalOnlyPlugin(), "local", attr1="x")


def test_store_keeps_local_writes_without_a_file_path() -> None:
    store = _PluginSettingsStore(lambda: None)

    store.update(MockPlugin(), "local", attr2=5)

    assert store.get_proxy(MockPlugin(), "local") == MockLocalSettings(attr2=5)


def test_store_moves_session_settings_to_the_file_when_a_path_appears(script_path: Path) -> None:
    path: list[Path | None] = [None]
    store = _PluginSettingsStore(lambda: path[0])
    store.update(MockPlugin(), "local", attr2=5)

    path[0] = script_path

    assert store.get_proxy(MockPlugin(), "local") == MockLocalSettings(attr2=5)
    assert _local_plugins(script_path)["test_plugin"] == MockLocalSettings(attr2=5)


def test_store_keeps_the_stored_file_settings_when_a_path_appears(script_path: Path) -> None:
    _local_plugins(script_path)["test_plugin"] = {"attr2": 200}
    path: list[Path | None] = [None]
    store = _PluginSettingsStore(lambda: path[0])
    store.update(MockPlugin(), "local", attr2=5)

    path[0] = script_path

    assert store.get_proxy(MockPlugin(), "local") == MockLocalSettings(attr2=200)


# Snapshot & diff helpers
def test_snapshot_and_diff_reports_dotted_paths_for_nested_models_and_leaf_dicts() -> None:
    class AliasedChild(BaseModel):
        mode: str = Field(default="auto", alias="nested.mode")
        enabled: bool = True

    class OptionalChild(BaseModel):
        alpha: int = 1
        beta: int = 2

    class ComplexModel(BaseModel):
        title: str = "init"
        mapping: dict[str, int] = Field(default_factory=lambda: {"a": 1})
        child: AliasedChild = Field(default_factory=AliasedChild)
        optional: OptionalChild | None = None
        score: float = float("nan")
        transient: int = Field(default=0, exclude=True)

    model = ComplexModel()
    before = _snapshot_model(model)

    # Identical state (including NaN and excluded fields) produces no diff
    model.transient = 99
    assert _diff_snapshots(before, _snapshot_model(model)) == frozenset()

    # In-place mutation of a plain dict field reports the dict field name as a leaf
    model.mapping["a"] = 2
    model.child.mode = "strict"
    model.optional = OptionalChild(alpha=10, beta=20)
    after = _snapshot_model(model)

    assert _diff_snapshots(before, after) == frozenset(
        {"mapping", "child.mode", "optional", "optional.alpha", "optional.beta"}
    )


# Scoped settings hooks
class _TrackedGlobalSettings(BaseModel):
    mode: str = "h"
    nested: MockNestedModel = Field(default_factory=MockNestedModel)


class _TrackedLocalSettings(LocalSettingsModel):
    mode: str | None = None
    step: int = 1


class _OtherGlobalSettings(BaseModel):
    flag: bool = False


class _TrackedPlugin(WidgetPluginBase[_TrackedGlobalSettings, _TrackedLocalSettings]):
    identifier = "tracked_plugin"
    display_name = "Tracked Plugin"

    def __init__(self, parent: QWidget | None, api: PluginAPI) -> None:
        # pyrefly: ignore[bad-argument-type]
        super().__init__(parent, api)
        self.global_changes = list[frozenset[str]]()
        self.local_changes = list[frozenset[str]]()

    @override
    def on_global_settings_changed(self, changed: frozenset[str]) -> None:
        self.global_changes.append(changed)

    @override
    def on_local_settings_changed(self, changed: frozenset[str]) -> None:
        self.local_changes.append(changed)


class _OtherPlugin(WidgetPluginBase[_OtherGlobalSettings]):
    identifier = "other_plugin"
    display_name = "Other Plugin"

    def __init__(self, parent: QWidget | None, api: PluginAPI) -> None:
        # pyrefly: ignore[bad-argument-type]
        super().__init__(parent, api)
        self.global_changes = list[frozenset[str]]()

    @override
    def on_global_settings_changed(self, changed: frozenset[str]) -> None:
        self.global_changes.append(changed)


@pytest.mark.qt
def test_global_settings_hook_fires_only_for_changed_plugin_and_fields(
    plugin_controller: HarnessPluginController,
) -> None:
    tracked = plugin_controller.create_plugin(_TrackedPlugin)
    other = plugin_controller.create_plugin(_OtherPlugin)

    # Unrelated core save fires neither plugin
    SettingsManager.global_settings.notification_timeout = 1234
    SettingsManager.save_global()
    assert tracked.global_changes == []
    assert other.global_changes == []

    # Editing tracked plugin fires only tracked plugin with exact dotted paths
    tracked.update_global_settings(mode="v", **{"nested.nest_attr": "updated"})
    SettingsManager.save_global()
    assert tracked.global_changes == [frozenset({"mode", "nested.nest_attr"})]
    assert other.global_changes == []

    # Re-saving without further changes does not re-fire
    SettingsManager.save_global()
    assert tracked.global_changes == [frozenset({"mode", "nested.nest_attr"})]

    # Global fallback change does not fire on_local_settings_changed
    assert tracked.local_changes == []


@pytest.mark.qt
def test_local_settings_hook_scopes_to_active_script_only(
    plugin_controller: HarnessPluginController,
    tmp_path: Path,
) -> None:
    active_script = tmp_path / "active.vpy"
    other_script = tmp_path / "other.vpy"
    plugin_controller.set_file_path(active_script)
    tracked = plugin_controller.create_plugin(_TrackedPlugin)

    # Saving local settings for another script does not notify this workspace
    SettingsManager.get_local_settings(other_script).plugins["tracked_plugin"] = {"step": 99}
    SettingsManager.save_local(other_script)
    assert tracked.local_changes == []

    # Saving local settings for the active script notifies with changed fields only
    tracked.update_local_settings(step=5)
    SettingsManager.save_local(active_script)
    assert tracked.local_changes == [frozenset({"step"})]

    # Re-saving without changes does not re-fire
    SettingsManager.save_local(active_script)
    assert tracked.local_changes == [frozenset({"step"})]


@pytest.mark.qt
def test_local_settings_hook_ignores_saves_when_workspace_has_no_file_path(
    plugin_controller: HarnessPluginController,
    tmp_path: Path,
) -> None:
    plugin_controller.set_file_path(None)
    tracked = plugin_controller.create_plugin(_TrackedPlugin)

    other_script = tmp_path / "other.vpy"
    SettingsManager.get_local_settings(other_script).plugins["tracked_plugin"] = {"step": 7}
    SettingsManager.save_local(other_script)

    assert tracked.local_changes == []


@pytest.mark.qt
def test_controller_isolates_failing_settings_hook_and_notifies_hidden_plugins(
    qtbot: QtBot,
    qt_event_loop: QtEventLoop,
) -> None:
    class _BrokenPlugin(WidgetPluginBase[_TrackedGlobalSettings]):
        identifier = "broken_plugin"
        display_name = "Broken Plugin"

        @override
        def on_global_settings_changed(self, changed: frozenset[str]) -> None:
            raise RuntimeError("boom")

    class _FakeWorkspace(QWidget):
        def __init__(self) -> None:
            super().__init__()
            from vsview.vsenv.loop import TaskScope

            self.env_scope = TaskScope("env")
            self.ui_scope = TaskScope("ui")
            self.plugins = list[WidgetPluginBase[Any, Any]]()

    workspace = _FakeWorkspace()
    qtbot.addWidget(workspace)
    # pyrefly: ignore[bad-argument-type]
    controller = PluginWorkspaceController(workspace)

    broken = _BrokenPlugin(workspace, controller.api)
    hidden = _TrackedPlugin(workspace, controller.api)
    hidden.hide()
    workspace.plugins.extend([broken, hidden])
    controller.update_subscribers()

    broken.update_global_settings(mode="v")
    hidden.update_global_settings(mode="v")
    SettingsManager.save_global()

    assert hidden.global_changes == [frozenset({"mode"})]


@pytest.mark.qt
def test_plugin_workspace_receives_scoped_global_settings_hook(qtbot: QtBot, qt_event_loop: QtEventLoop) -> None:
    class _TrackedWorkspace(PluginWorkspace[_TrackedGlobalSettings, _TrackedLocalSettings]):
        identifier = "tracked_workspace"
        display_name = "Tracked Workspace"
        title = "Tracked Workspace"

        def __init__(self, parent: QWidget | None = None) -> None:
            super().__init__(parent)
            self.global_changes = list[frozenset[str]]()

        @override
        def on_global_settings_changed(self, changed: frozenset[str]) -> None:
            self.global_changes.append(changed)

    workspace = _TrackedWorkspace()
    qtbot.addWidget(workspace)

    SettingsManager.global_settings.notification_timeout = 999
    SettingsManager.save_global()
    assert workspace.global_changes == []

    workspace.update_global_settings(mode="v")
    SettingsManager.save_global()
    assert workspace.global_changes == [frozenset({"mode"})]
