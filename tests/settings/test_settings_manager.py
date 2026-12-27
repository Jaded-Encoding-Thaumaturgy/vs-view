from __future__ import annotations

import json
import math
from collections.abc import Callable
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence
from pytestqt.qtbot import QtBot

import vsview.logging
from vsview.app.plugins.manager import PluginManager
from vsview.app.settings.dialog import SettingsDialog
from vsview.app.settings.manager import SettingsManager
from vsview.app.settings.metadata import LineEdit, ListEdit
from vsview.app.settings.models import (
    GlobalSettings,
    LocalSettings,
    SettingEntry,
    ShortcutConfig,
    ViewSettings,
    extract_settings,
)
from vsview.app.utils import path_to_hash

pytestmark = [pytest.mark.unit, pytest.mark.qt]


def test_settings_manager_load_default(fresh_settings_manager: Callable[[], SettingsManager]) -> None:
    # Ensure settings file does not exist initially
    if GlobalSettings.path.exists():
        GlobalSettings.path.unlink()
    assert GlobalSettings.path.exists() is False

    # Reset singleton instance to ensure a clean initial load
    sm = fresh_settings_manager()

    defaults = sm.default_global_settings
    assert sm.global_settings.timeline.mode == defaults.timeline.mode
    assert sm.global_settings.timeline.seek_step == defaults.timeline.seek_step
    assert sm.global_settings.playback.default_volume == defaults.playback.default_volume
    assert sm.global_settings.appearance.theme == defaults.appearance.theme
    assert sm.global_settings.appearance.palette_theme == defaults.appearance.palette_theme
    assert sm.global_settings.appearance.palette_theme is None
    assert sm.global_settings.status_message_timeout == defaults.status_message_timeout

    # Class-level property accessor via inject_self
    assert SettingsManager.global_settings.timeline.mode == defaults.timeline.mode

    # File should have been automatically written with reference default settings
    assert GlobalSettings.path.exists() is True


def test_settings_manager_save_and_signals() -> None:
    sm = SettingsManager()

    # Modify a setting on SettingsManager.global_settings
    sm.global_settings.timeline.seek_step = 60
    sm.global_settings.playback.default_volume = 0.85

    # Set up spies/receivers for aboutToSaveGlobal and globalChanged
    events = list[str]()

    def on_about_to_save() -> None:
        events.append("aboutToSaveGlobal")

    def on_global_changed() -> None:
        events.append("globalChanged")

    sm.signals.aboutToSaveGlobal.connect(on_about_to_save)
    sm.signals.globalChanged.connect(on_global_changed)

    # Call SettingsManager.save_global()
    SettingsManager.save_global()

    # Verify signals fired in the expected sequence
    assert events == ["aboutToSaveGlobal", "globalChanged"]

    # Verify the file is created on disk, contains valid JSON, and matches modified values
    assert GlobalSettings.path.exists() is True
    saved_data = json.loads(GlobalSettings.path.read_text(encoding="utf-8"))
    assert saved_data["timeline"]["seek_step"] == 60
    assert math.isclose(saved_data["playback"]["default_volume"], 0.85)


def test_settings_manager_local_settings(tmp_path: Path) -> None:
    sm = SettingsManager()

    script1 = tmp_path / "video_script_alpha.vpy"
    script2 = tmp_path / "video_script_beta.vpy"
    script1.touch()
    script2.touch()

    # Test SettingsManager.get_local_settings(script_path)
    settings1 = sm.get_local_settings(script1)
    assert settings1.last_frame == 0

    # Modify setting for script1
    settings1.last_frame = 350
    settings1.playback.current_volume = 0.3

    # Set up signal listeners
    about_local_emitted = list[str]()
    local_changed_emitted = list[str]()

    sm.signals.aboutToSaveLocal.connect(about_local_emitted.append)
    sm.signals.localChanged.connect(local_changed_emitted.append)

    # Save local settings
    SettingsManager.save_local(script1, settings1)

    expected_path1 = SettingsManager.local_settings_path(script1)
    hash1 = path_to_hash(script1)

    # Verify aboutToSaveLocal and localChanged signals fire with the local settings file path
    assert len(about_local_emitted) == 1
    assert about_local_emitted[0] == str(expected_path1)
    assert hash1 in about_local_emitted[0]
    assert Path(about_local_emitted[0]).stem == hash1

    assert len(local_changed_emitted) == 1
    assert local_changed_emitted[0] == str(expected_path1)
    assert hash1 in local_changed_emitted[0]
    assert Path(local_changed_emitted[0]).stem == hash1

    # Verify script1 settings were written to disk
    assert expected_path1.exists() is True
    disk_data1 = json.loads(expected_path1.read_text(encoding="utf-8"))
    assert disk_data1["last_frame"] == 350
    assert math.isclose(disk_data1["playback"]["current_volume"], 0.3)

    # Verify local settings hashing isolates settings for different script paths
    expected_path2 = SettingsManager.local_settings_path(script2)
    hash2 = path_to_hash(script2)
    assert hash1 != hash2
    assert expected_path1 != expected_path2

    settings2 = sm.get_local_settings(script2)
    assert settings2.last_frame == 0
    assert expected_path2.exists() is False


def test_settings_manager_save_local_callables(tmp_path: Path) -> None:
    sm = SettingsManager()
    script = tmp_path / "script_callables.vpy"
    script.touch()

    # 1-parameter callable updater
    sm.save_local(script, lambda s: s.model_copy(update={"last_frame": 500}))
    assert sm.get_local_settings(script).last_frame == 500

    # 0-parameter callable
    sm.save_local(script, lambda: LocalSettings(last_frame=600))
    assert sm.get_local_settings(script).last_frame == 600


def test_settings_manager_shortcuts_merge(fresh_settings_manager: Callable[[], SettingsManager]) -> None:
    sm = SettingsManager()

    # Create config with only one shortcut (subset of defaults)
    partial_shortcut = ShortcutConfig(action_id="custom_action", key_sequence=QKeySequence("Ctrl+Shift+X"))
    custom_settings = sm.default_global_settings.model_copy(update={"shortcuts": [partial_shortcut]})

    GlobalSettings.path.parent.mkdir(parents=True, exist_ok=True)
    GlobalSettings.path.write_text(custom_settings.model_dump_json(indent=2), encoding="utf-8")

    # Reload global settings
    new_sm = fresh_settings_manager()

    action_ids = {s.action_id for s in new_sm.global_settings.shortcuts}
    assert "custom_action" in action_ids
    # Verify default shortcuts were also merged in
    default_ids = {s.action_id for s in new_sm.default_global_settings.shortcuts}
    assert default_ids.issubset(action_ids) is True


def test_settings_manager_noop_mode(
    tmp_path: Path,
    fresh_settings_manager: Callable[[], SettingsManager],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    noop_sm = fresh_settings_manager()
    monkeypatch.setattr(noop_sm, "_noop", True)
    script = tmp_path / "script_noop.vpy"
    script.touch()

    loc_path = SettingsManager.local_settings_path(script)
    assert loc_path.exists() is False

    # Save local in noop mode
    noop_sm.save_local(script, LocalSettings(last_frame=999))
    # File should not be created on disk
    assert loc_path.exists() is False
    # But in-memory dictionary is updated
    assert noop_sm.get_local_settings(script).last_frame == 999


@pytest.mark.parametrize(
    ("input_factors", "expected_factors"),
    [
        ([-1.0, 0, 2.0], [2.0]),
        ([], [1.0]),
        ([-5.0, -1.0, 0.0], [1.0]),
        ([3.0, 0.5, -2.0, 1.0], [0.5, 1.0, 3.0]),
    ],
)
def test_view_settings_zoom_factors_validator(input_factors: list[float], expected_factors: list[float]) -> None:
    settings = ViewSettings(zoom_factors=input_factors)
    assert settings.zoom_factors == expected_factors


def test_settings_dialog_global_settings_registry_dynamic_combination(monkeypatch: pytest.MonkeyPatch) -> None:
    core_entries = extract_settings(GlobalSettings)
    dummy_entry1 = SettingEntry("plugins.plugin_a.option1", "Plugin - Plugin A", metadata=LineEdit(label="Option 1"))
    dummy_entry2 = SettingEntry("plugins.plugin_b.option2", "Plugin - Plugin B", metadata=LineEdit(label="Option 2"))

    # First state: overwrite the property on the class with a list
    monkeypatch.setattr(PluginManager, "plugin_global_settings", [dummy_entry1])

    registry1 = SettingsDialog.global_settings_registry
    assert len(registry1) == len(core_entries) + 1
    assert registry1[: len(core_entries)] == core_entries
    assert registry1[-1] == dummy_entry1

    # Second state: update the attribute directly
    monkeypatch.setattr(PluginManager, "plugin_global_settings", [dummy_entry1, dummy_entry2])

    registry2 = SettingsDialog.global_settings_registry
    assert len(registry2) == len(core_entries) + 2
    assert registry2[: len(core_entries)] == core_entries
    assert registry2[len(core_entries) :] == [dummy_entry1, dummy_entry2]


@pytest.mark.parametrize(
    ("is_gui", "pyapp_env", "expected_default"),
    [
        (False, "0", ["script", "file", "quick-script"]),
        (True, "0", ["script", "file", "quick-script"]),
        (False, "1", ["script", "file", "quick-script"]),
        (True, "1", ["editor"]),
    ],
)
def test_global_settings_default_workspaces_factory(
    monkeypatch: pytest.MonkeyPatch,
    is_gui: bool,
    pyapp_env: str,
    expected_default: list[str],
) -> None:
    monkeypatch.setattr(vsview.logging.core, "IS_GUI_MODE", is_gui)
    monkeypatch.setenv("PYAPP", pyapp_env)

    settings = GlobalSettings()
    assert settings.default_workspaces == expected_default


@pytest.mark.parametrize(
    ("unique", "sort", "input_vals", "expected_vals"),
    [
        (True, True, ["b", "a", "b"], ["a", "b"]),
        (True, False, ["b", "a", "b"], ["b", "a"]),
        (False, True, ["b", "a", "b"], ["a", "b", "b"]),
        (False, False, ["b", "a", "b"], ["b", "a", "b"]),
    ],
)
def test_list_edit_unique_and_sort_options(
    qtbot: QtBot,
    unique: bool,
    sort: bool,
    input_vals: list[str],
    expected_vals: list[str],
) -> None:
    meta = ListEdit(label="Items", value_type=str, unique=unique, sort=sort)
    widget = meta.create_widget()
    qtbot.addWidget(widget)

    meta.load_value(widget, input_vals)
    assert meta.get_value(widget) == expected_vals


def test_list_edit_items_allow_empty_and_reset(qtbot: QtBot) -> None:
    choices = [("Script", "script"), ("File", "file"), ("Quick Script", "quick-script")]
    meta = ListEdit(
        label="Default workspaces",
        value_type=str,
        default_value=lambda: ["script", "file"],
        items=lambda: choices,
        unique=False,
        sort=False,
        allow_empty=True,
    )
    widget = meta.create_widget()
    qtbot.addWidget(widget)

    assert widget.dialog.comboBoxItems() == ["Script", "File", "Quick Script"]
    assert widget.dialog.isComboBoxEditable() is False
    assert widget.reset_btn is not None

    # Load initial values and verify human-readable labels and underlying UserRole values
    meta.load_value(widget, ["quick-script", "script"])
    assert [widget.list_widget.item(i).text() for i in range(widget.list_widget.count())] == ["Quick Script", "Script"]
    assert meta.get_value(widget) == ["quick-script", "script"]

    # Validate adding an item by its display label
    widget.validate_text("File")
    assert meta.get_value(widget) == ["quick-script", "script", "file"]

    # Clear all items via remove_btn and verify allow_empty=True preserves []
    widget.list_widget.selectAll()
    qtbot.mouseClick(widget.remove_btn, Qt.MouseButton.LeftButton)
    assert meta.get_value(widget) == []

    # Click reset_btn to restore default_value
    qtbot.mouseClick(widget.reset_btn, Qt.MouseButton.LeftButton)
    assert meta.get_value(widget) == ["script", "file"]


def test_list_edit_stringifies_custom_objects_when_items_not_set(qtbot: QtBot) -> None:
    class FakeKernel:
        def __init__(self, name: str) -> None:
            self.name = name

        def __str__(self) -> str:
            return self.name

    meta = ListEdit(label="Kernels", value_type=str)
    widget = meta.create_widget()
    qtbot.addWidget(widget)

    meta.load_value(widget, [FakeKernel("Bilinear"), FakeKernel("Bicubic")])
    assert meta.get_value(widget) == ["Bicubic", "Bilinear"]
