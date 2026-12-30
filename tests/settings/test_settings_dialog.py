from __future__ import annotations

import json
import os
from collections.abc import Callable, Generator, Sequence
from pathlib import Path
from typing import Annotated, Any
from unittest.mock import MagicMock

import pytest
from keyring.backends.fail import Keyring as FailKeyring
from pydantic import BaseModel, BeforeValidator, ConfigDict
from PySide6.QtCore import Qt
from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import (
    QComboBox,
    QDialogButtonBox,
    QFormLayout,
    QKeySequenceEdit,
    QLineEdit,
    QMessageBox,
    QTreeWidgetItem,
    QWidget,
)
from pytest_mock import MockerFixture
from pytestqt.qtbot import QtBot

from vsview.app.plugins import specs
from vsview.app.plugins.manager import PluginManager
from vsview.app.settings.action import ActionID
from vsview.app.settings.dialog import SettingsDialog, SettingsTab
from vsview.app.settings.manager import SettingsManager
from vsview.app.settings.metadata import ColorPicker, Dropdown, FilePicker, LineEdit, ListEdit, SecretLineEdit
from vsview.app.settings.models import GlobalSettings, SettingEntry, ShortcutConfig, extract_settings
from vsview.app.settings.secrets import SecretsManager
from vsview.app.settings.shortcuts import ShortcutManager
from vsview.app.settings.widgets import ListEditWidget
from vsview.app.views.components import Accordion
from vsview.app.whats_this import format_whats_this
from vsview.vsenv import QtEventLoop

pytestmark = [pytest.mark.unit, pytest.mark.qt]

PLUGIN_ID = "test_plugin"
PLUGIN_SECTION = "Plugin - Test Plugin"

type RegisterEntries = Callable[[Sequence[SettingEntry], Sequence[SettingEntry]], None]


@pytest.fixture
def register_entries(init_plugin_manager: PluginManager, monkeypatch: pytest.MonkeyPatch) -> RegisterEntries:
    def register(global_entries: Sequence[SettingEntry], local_entries: Sequence[SettingEntry] = ()) -> None:
        monkeypatch.setattr(PluginManager, "plugin_global_settings", list(global_entries))
        monkeypatch.setattr(PluginManager, "plugin_local_settings", list(local_entries))

    return register


@pytest.fixture
def script(tmp_path: Path) -> Path:
    path = tmp_path / "script.vpy"
    path.touch()
    return path


@pytest.fixture(autouse=True)
def vsview_event_loop(vsview_event_loop: QtEventLoop) -> QtEventLoop:
    return vsview_event_loop


@pytest.fixture(autouse=True)
def warnings_shown(mocker: MockerFixture) -> MagicMock:
    """Record the warning message boxes, which would otherwise block the test in a modal loop."""
    return mocker.patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Ok)


def _entry(field: str, metadata: Any) -> SettingEntry:
    return SettingEntry(f"plugins.{PLUGIN_ID}.{field}", PLUGIN_SECTION, metadata)


def _open_dialog(qtbot: QtBot, script_path: Path | None = None) -> SettingsDialog:
    dialog = SettingsDialog(script_path)
    qtbot.addWidget(dialog)
    if dialog._loading_secret_widgets:
        qtbot.waitUntil(lambda: not dialog._loading_secret_widgets)
    return dialog


def _find_by_tooltip[W: QWidget](dialog: SettingsDialog, widget_type: type[W], tooltip: str) -> W:
    return next(w for w in dialog.findChildren(widget_type) if w.toolTip() == tooltip)


def _click_apply(dialog: SettingsDialog) -> None:
    button = dialog.button_box.button(QDialogButtonBox.StandardButton.Apply)
    assert button is not None
    button.click()


def _use_backend(monkeypatch: pytest.MonkeyPatch, backend: object) -> None:
    monkeypatch.setattr(SecretsManager, "_keyring", property(lambda self: backend))


GLOBAL_OPTION = _entry("option", LineEdit(label="Option", tooltip="global-option"))
GLOBAL_SECRET = _entry(
    "token", SecretLineEdit(label="Token", namespace=PLUGIN_ID, context="auth", key="token", tooltip="global-secret")
)
LOCAL_COUNT = _entry("count", LineEdit(label="Count", tooltip="local-count", from_ui=int))


def test_apply_does_not_save_global_when_local_part_fails(
    qtbot: QtBot, register_entries: RegisterEntries, script: Path
) -> None:
    register_entries([GLOBAL_OPTION], [LOCAL_COUNT])
    SettingsManager.global_settings.plugins[PLUGIN_ID] = {"option": "original"}
    SettingsManager.get_local_settings(script).plugins[PLUGIN_ID] = {"count": 1}
    dialog = _open_dialog(qtbot, script)
    _find_by_tooltip(dialog, QLineEdit, "global-option").setText("changed")
    _find_by_tooltip(dialog, QLineEdit, "local-count").setText("not a number")

    _click_apply(dialog)

    assert SettingsManager.global_settings.plugins[PLUGIN_ID] == {"option": "original"}


def test_apply_does_not_store_secrets_when_local_part_fails(
    qtbot: QtBot, register_entries: RegisterEntries, script: Path
) -> None:
    register_entries([GLOBAL_SECRET], [LOCAL_COUNT])
    SettingsManager.global_settings.plugins[PLUGIN_ID] = {"token": None}  # pyrefly: ignore[implicit-any-empty-container]
    SettingsManager.get_local_settings(script).plugins[PLUGIN_ID] = {"count": 1}
    dialog = _open_dialog(qtbot, script)
    _find_by_tooltip(dialog, QLineEdit, "global-secret").setText("new_secret")
    _find_by_tooltip(dialog, QLineEdit, "local-count").setText("not a number")

    _click_apply(dialog)

    assert SecretsManager.get(PLUGIN_ID, "auth", "token") is None


def test_apply_saves_settings_and_secrets(qtbot: QtBot, register_entries: RegisterEntries, script: Path) -> None:
    register_entries([GLOBAL_OPTION, GLOBAL_SECRET], [LOCAL_COUNT])
    SettingsManager.global_settings.plugins[PLUGIN_ID] = {"option": "original", "token": None}
    SettingsManager.get_local_settings(script).plugins[PLUGIN_ID] = {"count": 1}
    dialog = _open_dialog(qtbot, script)
    _find_by_tooltip(dialog, QLineEdit, "global-option").setText("changed")
    _find_by_tooltip(dialog, QLineEdit, "global-secret").setText("new_secret")
    _find_by_tooltip(dialog, QLineEdit, "local-count").setText("7")

    _click_apply(dialog)

    assert SettingsManager.global_settings.plugins[PLUGIN_ID] == {"option": "changed", "token": None}
    assert SettingsManager.get_local_settings(script).plugins[PLUGIN_ID] == {"count": 7}
    assert SecretsManager.get(PLUGIN_ID, "auth", "token") == "new_secret"


BROKEN_DROPDOWN = Dropdown(label="Broken", items=lambda value: [("A", value)])


def test_failed_widget_creation_does_not_break_dialog(
    qtbot: QtBot, register_entries: RegisterEntries, script: Path
) -> None:
    register_entries(
        [_entry("broken", BROKEN_DROPDOWN), GLOBAL_OPTION], [_entry("broken", BROKEN_DROPDOWN), LOCAL_COUNT]
    )
    SettingsManager.global_settings.plugins[PLUGIN_ID] = {"option": "original", "broken": "kept"}
    SettingsManager.get_local_settings(script).plugins[PLUGIN_ID] = {"count": 1, "broken": "kept"}
    dialog = _open_dialog(qtbot, script)
    _find_by_tooltip(dialog, QLineEdit, "global-option").setText("changed")
    _find_by_tooltip(dialog, QLineEdit, "local-count").setText("7")

    _click_apply(dialog)

    assert SettingsManager.global_settings.plugins[PLUGIN_ID] == {"option": "changed", "broken": "kept"}
    assert SettingsManager.get_local_settings(script).plugins[PLUGIN_ID] == {"count": 7, "broken": "kept"}


def test_apply_keeps_shortcuts_of_unregistered_actions(qtbot: QtBot, register_entries: RegisterEntries) -> None:
    register_entries([], [])
    stored = ShortcutConfig(
        action_id="missing_plugin.action", key_sequence=QKeySequence("Ctrl+Shift+F9"), is_custom=True
    )
    SettingsManager.global_settings.shortcuts.append(stored)
    dialog = _open_dialog(qtbot)

    _click_apply(dialog)

    kept = SettingsManager.global_settings.get_shortcut_config("missing_plugin.action")
    assert kept is not None
    assert kept.key_sequence.toString(QKeySequence.SequenceFormat.PortableText) == "Ctrl+Shift+F9"
    assert kept.is_custom is True


def test_local_dependent_dropdown_is_populated_from_local_settings(
    qtbot: QtBot, register_entries: RegisterEntries, script: Path
) -> None:
    mode = Dropdown(label="Mode", items=[("A", "a"), ("B", "b")], tooltip="local-mode")
    choice = Dropdown(
        label="Choice",
        items=lambda parent: [(f"{parent}-1", f"{parent}-1"), (f"{parent}-2", f"{parent}-2")],
        depends_on=f"plugins.{PLUGIN_ID}.mode",
        tooltip="local-choice",
    )
    register_entries([], [_entry("mode", mode), _entry("choice", choice)])
    SettingsManager.get_local_settings(script).plugins[PLUGIN_ID] = {"mode": "b", "choice": "b-2"}

    dialog = _open_dialog(qtbot, script)

    combo = _find_by_tooltip(dialog, QComboBox, "local-choice")
    assert [combo.itemData(i) for i in range(combo.count())] == ["b-1", "b-2"]
    assert combo.currentData() == "b-2"


DEVICE = Dropdown(label="Device", items=[("A", "a"), ("B", "b")], tooltip="device")


@pytest.mark.parametrize("scope", ["global", "local"])
def test_apply_keeps_a_dropdown_value_that_is_no_longer_listed(
    qtbot: QtBot, register_entries: RegisterEntries, script: Path, scope: str
) -> None:
    store = SettingsManager.global_settings if scope == "global" else SettingsManager.get_local_settings(script)
    register_entries(*(([_entry("device", DEVICE)], []) if scope == "global" else ([], [_entry("device", DEVICE)])))
    store.plugins[PLUGIN_ID] = {"device": "unplugged"}
    dialog = _open_dialog(qtbot, script)
    assert _find_by_tooltip(dialog, QComboBox, "device").currentIndex() == -1

    _click_apply(dialog)

    stored = SettingsManager.global_settings if scope == "global" else SettingsManager.get_local_settings(script)
    assert stored.plugins[PLUGIN_ID] == {"device": "unplugged"}


@pytest.mark.parametrize("scope", ["global", "local"])
def test_apply_stores_a_dropdown_value_chosen_after_an_unlisted_one(
    qtbot: QtBot, register_entries: RegisterEntries, script: Path, scope: str
) -> None:
    store = SettingsManager.global_settings if scope == "global" else SettingsManager.get_local_settings(script)
    register_entries(*(([_entry("device", DEVICE)], []) if scope == "global" else ([], [_entry("device", DEVICE)])))
    store.plugins[PLUGIN_ID] = {"device": "unplugged"}
    dialog = _open_dialog(qtbot, script)
    _find_by_tooltip(dialog, QComboBox, "device").setCurrentIndex(1)

    _click_apply(dialog)

    stored = SettingsManager.global_settings if scope == "global" else SettingsManager.get_local_settings(script)
    assert stored.plugins[PLUGIN_ID] == {"device": "b"}


def test_apply_keeps_global_writes_made_in_about_to_save_global(
    qtbot: QtBot, register_entries: RegisterEntries
) -> None:
    register_entries([GLOBAL_OPTION], [])
    SettingsManager.global_settings.plugins[PLUGIN_ID] = {"option": "original"}

    def flush() -> None:
        SettingsManager.global_settings.plugins["flushing_plugin"] = {"state": "flushed"}

    SettingsManager.signals.aboutToSaveGlobal.connect(flush)
    dialog = _open_dialog(qtbot)
    _find_by_tooltip(dialog, QLineEdit, "global-option").setText("changed")

    _click_apply(dialog)

    assert SettingsManager.global_settings.plugins["flushing_plugin"] == {"state": "flushed"}
    assert SettingsManager.global_settings.plugins[PLUGIN_ID] == {"option": "changed"}
    saved = json.loads(GlobalSettings.path_env.read_text(encoding="utf-8"))
    assert saved["plugins"]["flushing_plugin"] == {"state": "flushed"}
    assert saved["plugins"][PLUGIN_ID] == {"option": "changed"}


def _open_shown_dialog(qtbot: QtBot, script_path: Path | None = None) -> SettingsDialog:
    dialog = _open_dialog(qtbot, script_path)
    # The dialog deletes itself on close, which would leave qtbot nothing to tear down.
    dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
    dialog.show()
    qtbot.waitExposed(dialog)
    return dialog


def _click_ok(dialog: SettingsDialog) -> None:
    button = dialog.button_box.button(QDialogButtonBox.StandardButton.Ok)
    assert button is not None
    button.click()


def _shown_texts(warnings_shown: MagicMock) -> list[str]:
    return [call.args[2] for call in warnings_shown.call_args_list]


def _fail_replace_for(mocker: MockerFixture, target: Path) -> None:
    real_replace = os.replace

    def replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if Path(dst).resolve() == target.resolve():
            raise OSError("disk full")
        real_replace(src, dst)

    mocker.patch.object(os, "replace", side_effect=replace)


def test_ok_keeps_the_dialog_open_and_shows_a_message_when_the_global_save_fails(
    qtbot: QtBot, register_entries: RegisterEntries, mocker: MockerFixture, warnings_shown: MagicMock
) -> None:
    register_entries([GLOBAL_OPTION], [])
    SettingsManager.global_settings.plugins[PLUGIN_ID] = {"option": "original"}
    dialog = _open_shown_dialog(qtbot)
    _find_by_tooltip(dialog, QLineEdit, "global-option").setText("changed")
    _fail_replace_for(mocker, GlobalSettings.path_env)

    _click_ok(dialog)

    assert dialog.isVisible() is True
    assert _shown_texts(warnings_shown) == [
        f"The global settings could not be written to:\n{GlobalSettings.path_env}\n\nSee the log for details."
    ]


def test_ok_keeps_the_dialog_open_and_shows_a_message_when_the_local_save_fails(
    qtbot: QtBot, register_entries: RegisterEntries, script: Path, mocker: MockerFixture, warnings_shown: MagicMock
) -> None:
    register_entries([], [LOCAL_COUNT])
    SettingsManager.get_local_settings(script).plugins[PLUGIN_ID] = {"count": 1}
    dialog = _open_shown_dialog(qtbot, script)
    _find_by_tooltip(dialog, QLineEdit, "local-count").setText("7")
    local_path = SettingsManager.local_settings_path(script)
    _fail_replace_for(mocker, local_path)

    _click_ok(dialog)

    assert dialog.isVisible() is True
    assert _shown_texts(warnings_shown) == [
        f"The local settings could not be written to:\n{local_path}\n\nSee the log for details."
    ]


def test_ok_keeps_the_dialog_open_and_shows_a_message_when_a_value_cannot_be_read(
    qtbot: QtBot, register_entries: RegisterEntries, script: Path, warnings_shown: MagicMock
) -> None:
    register_entries([], [LOCAL_COUNT])
    SettingsManager.get_local_settings(script).plugins[PLUGIN_ID] = {"count": 1}
    dialog = _open_shown_dialog(qtbot, script)
    _find_by_tooltip(dialog, QLineEdit, "local-count").setText("not a number")

    _click_ok(dialog)

    assert dialog.isVisible() is True
    assert _shown_texts(warnings_shown) == [
        (
            "The settings could not be applied:\n\n"
            f"{PLUGIN_SECTION} > Count: invalid literal for int() with base 10: 'not a number'"
        )
    ]
    assert SettingsManager.get_local_settings(script).plugins[PLUGIN_ID] == {"count": 1}


class TypedPluginSettings(BaseModel):
    option: int = 0


class TypedPlugin:
    identifier = PLUGIN_ID
    display_name = "Test Plugin"
    global_settings_model = TypedPluginSettings
    local_settings_model: None = None

    @specs.hookimpl
    def vsview_register_tooldock(self) -> type[TypedPlugin]:
        return TypedPlugin


@pytest.fixture
def typed_plugin(init_plugin_manager: PluginManager) -> Generator[None]:
    plugin = TypedPlugin()
    init_plugin_manager.manager.register(plugin, name="typed_plugin")
    try:
        yield
    finally:
        init_plugin_manager.manager.unregister(plugin)


@pytest.mark.usefixtures("typed_plugin")
def test_apply_rejects_a_plugin_value_that_does_not_match_the_plugin_model(
    qtbot: QtBot,
    register_entries: RegisterEntries,
    warnings_shown: MagicMock,
) -> None:
    register_entries([GLOBAL_OPTION], [])
    SettingsManager.global_settings.plugins[PLUGIN_ID] = TypedPluginSettings(option=3)
    dialog = _open_shown_dialog(qtbot)
    _find_by_tooltip(dialog, QLineEdit, "global-option").setText("abc")

    _click_ok(dialog)

    assert dialog.isVisible() is True
    assert SettingsManager.global_settings.plugins[PLUGIN_ID] == TypedPluginSettings(option=3)
    [text] = _shown_texts(warnings_shown)
    assert text.startswith("The settings could not be applied:\n\n1 validation error for TypedPluginSettings\noption\n")


@pytest.mark.usefixtures("typed_plugin")
def test_apply_stores_plugin_values_validated_by_the_plugin_model(
    qtbot: QtBot,
    register_entries: RegisterEntries,
    warnings_shown: MagicMock,
) -> None:
    register_entries([GLOBAL_OPTION], [])
    SettingsManager.global_settings.plugins[PLUGIN_ID] = TypedPluginSettings(option=3)
    dialog = _open_shown_dialog(qtbot)
    _find_by_tooltip(dialog, QLineEdit, "global-option").setText("12")

    _click_ok(dialog)

    assert dialog.isVisible() is False
    assert SettingsManager.global_settings.plugins[PLUGIN_ID] == TypedPluginSettings(option=12)
    assert warnings_shown.call_count == 0


def test_ok_keeps_the_dialog_open_and_shows_a_message_when_a_secret_cannot_be_stored(
    qtbot: QtBot, register_entries: RegisterEntries, monkeypatch: pytest.MonkeyPatch, warnings_shown: MagicMock
) -> None:
    register_entries([GLOBAL_SECRET, GLOBAL_OPTION], [])
    SettingsManager.global_settings.plugins[PLUGIN_ID] = {"option": "original", "token": None}
    dialog = _open_shown_dialog(qtbot)
    _find_by_tooltip(dialog, QLineEdit, "global-option").setText("changed")
    _find_by_tooltip(dialog, QLineEdit, "global-secret").setText("new_secret")
    _use_backend(monkeypatch, FailKeyring())

    _click_ok(dialog)

    assert dialog.isVisible() is True
    assert SettingsManager.global_settings.plugins[PLUGIN_ID] == {"option": "changed", "token": None}
    assert _shown_texts(warnings_shown) == [
        (
            f"These secrets could not be stored in the system keyring:\n{PLUGIN_SECTION} > Token\n\n"
            "The other settings were saved. See the log for details."
        )
    ]


def test_ok_closes_the_dialog_without_a_message_when_everything_is_saved(
    qtbot: QtBot, register_entries: RegisterEntries, script: Path, warnings_shown: MagicMock
) -> None:
    register_entries([GLOBAL_OPTION], [LOCAL_COUNT])
    SettingsManager.global_settings.plugins[PLUGIN_ID] = {"option": "original"}
    SettingsManager.get_local_settings(script).plugins[PLUGIN_ID] = {"count": 1}
    dialog = _open_shown_dialog(qtbot, script)
    _find_by_tooltip(dialog, QLineEdit, "global-option").setText("changed")
    _find_by_tooltip(dialog, QLineEdit, "local-count").setText("7")

    _click_ok(dialog)

    assert dialog.isVisible() is False
    assert warnings_shown.call_count == 0


class _NestedInherited(BaseModel):
    inherited_field: Annotated[str, LineEdit(label="Inherited", whats_this="field-help")] = "a"


class _NestedOwnSection(BaseModel):
    __section__ = "Child"
    __section_whats_this__ = "child-section-help"
    child_field: Annotated[str, LineEdit(label="Child")] = "b"


class _RootWhatsThisModel(BaseModel):
    __section__ = "Root"
    __section_whats_this__ = "root-section-help"
    nested_inherited: _NestedInherited = _NestedInherited()
    nested_own: _NestedOwnSection = _NestedOwnSection()


def test_extract_settings_propagates_section_whats_this_to_nested_models_only_when_unscoped() -> None:
    entries = {entry.key: entry for entry in extract_settings(_RootWhatsThisModel)}

    assert entries["nested_inherited.inherited_field"].section == "Root"
    assert entries["nested_inherited.inherited_field"].section_whats_this == "root-section-help"
    assert entries["nested_inherited.inherited_field"].metadata.whats_this == "field-help"
    assert entries["nested_own.child_field"].section == "Child"
    assert entries["nested_own.child_field"].section_whats_this == "child-section-help"


def test_settings_dialog_propagates_whats_this_to_widget_label_accordion_and_nav_tree(
    qtbot: QtBot, register_entries: RegisterEntries
) -> None:
    entry: SettingEntry[Any] = SettingEntry(
        f"plugins.{PLUGIN_ID}.documented",
        PLUGIN_SECTION,
        LineEdit(label="Documented", tooltip="doc-widget", whats_this="<p>Field help</p>"),
        section_whats_this="<p>Section help</p>",
    )
    register_entries([entry], [])
    SettingsManager.global_settings.plugins[PLUGIN_ID] = {"documented": "value"}

    dialog = _open_dialog(qtbot)

    widget = _find_by_tooltip(dialog, QLineEdit, "doc-widget")
    assert widget.whatsThis() == "<p>Field help</p>"

    matching_labels = [
        label
        for form in dialog.global_tab.findChildren(QFormLayout)
        if (label := form.labelForField(widget)) is not None
    ]
    assert len(matching_labels) == 1
    assert matching_labels[0].whatsThis() == "<p>Field help</p>"

    plugin_accordion = _find_accordion(dialog.global_tab, PLUGIN_SECTION)
    assert plugin_accordion.header.whatsThis() == "<p>Section help</p>"

    plugins_root = _find_top_tree_item(dialog.global_tab, "Plugins")
    plugin_item = next(
        child
        for i in range(plugins_root.childCount())
        if (child := plugins_root.child(i)) is not None and child.text(0) == "Test Plugin"
    )
    assert plugin_item.whatsThis(0) == "<p>Section help</p>"


def _find_top_tree_item(tab: SettingsTab, title: str) -> QTreeWidgetItem:
    return next(
        item
        for i in range(tab.tree.topLevelItemCount())
        if (item := tab.tree.topLevelItem(i)) is not None and item.text(0) == title
    )


def _find_accordion(tab: SettingsTab, title: str) -> Accordion:
    return next(acc for acc in tab.findChildren(Accordion) if acc.header.text().strip() == title)


def _find_filter_action(dialog: SettingsDialog, token: str) -> QAction:
    return next(action for action in dialog.filter_menu.actions() if token in action.text())


def _set_shortcut_override(action_id: ActionID, key: str) -> None:
    shortcuts = SettingsManager.global_settings.shortcuts
    for idx, config in enumerate(shortcuts):
        if config.action_id == action_id:
            shortcuts[idx] = ShortcutConfig(action_id=action_id, key_sequence=QKeySequence(key), is_custom=True)
            return
    shortcuts.append(ShortcutConfig(action_id=action_id, key_sequence=QKeySequence(key), is_custom=True))


def test_search_filters_rows_sections_tree_and_updates_tab_badges_without_switching(
    qtbot: QtBot, register_entries: RegisterEntries, script: Path
) -> None:
    register_entries([GLOBAL_OPTION], [LOCAL_COUNT])
    SettingsManager.global_settings.plugins[PLUGIN_ID] = {"option": "original"}
    SettingsManager.get_local_settings(script).plugins[PLUGIN_ID] = {"count": 1}
    dialog = _open_shown_dialog(qtbot, script)

    assert dialog.focusWidget() is dialog.search_edit
    assert dialog.shortcuts_tab is None

    dialog.search_edit.setText("global-option")
    qtbot.waitUntil(lambda: dialog.tab_widget.tabText(0) == "Global (1)")

    assert dialog.tab_widget.currentIndex() == 0
    assert dialog.shortcuts_tab is None
    assert dialog.tab_widget.tabText(1) == "Local (0)"
    assert dialog.tab_widget.tabText(2) == "Shortcuts (0)"

    assert _find_top_tree_item(dialog.global_tab, "Plugins").isHidden() is False
    assert _find_top_tree_item(dialog.global_tab, "Playback").isHidden() is True
    assert _find_accordion(dialog.global_tab, "Playback").isHidden() is True
    assert _find_by_tooltip(dialog, QLineEdit, "global-option").isHidden() is False


def test_search_expands_collapsed_accordions_and_restores_state_on_clear(
    qtbot: QtBot, register_entries: RegisterEntries
) -> None:
    register_entries([GLOBAL_OPTION], [])
    SettingsManager.global_settings.plugins[PLUGIN_ID] = {"option": "original"}
    dialog = _open_shown_dialog(qtbot)

    plugin_section = _find_accordion(dialog.global_tab, PLUGIN_SECTION)
    plugin_section.set_expanded(False, animate=False)
    assert plugin_section.header.isChecked() is False

    dialog.search_edit.setText("global-option")
    qtbot.waitUntil(lambda: dialog.tab_widget.tabText(0) == "Global (1)")
    assert plugin_section.isHidden() is False
    assert plugin_section.header.isChecked() is True

    dialog.search_edit.clear()
    qtbot.waitUntil(lambda: dialog.tab_widget.tabText(0) == "Global")
    assert plugin_section.header.isChecked() is False


def test_search_preserves_tree_visibility_and_selection_across_inactive_tabs_and_zero_matches(
    qtbot: QtBot, register_entries: RegisterEntries, script: Path
) -> None:
    parent_entry: SettingEntry[Any] = SettingEntry(
        f"plugins.{PLUGIN_ID}.parent_opt",
        PLUGIN_SECTION,
        LineEdit(label="Parent Opt", tooltip="parent-only-token"),
    )
    child_entry: SettingEntry[Any] = SettingEntry(
        f"plugins.{PLUGIN_ID}.child_opt",
        f"{PLUGIN_SECTION} - Sub",
        LineEdit(label="Child Opt", tooltip="child-only-token"),
    )
    register_entries([parent_entry, child_entry], [LOCAL_COUNT])
    SettingsManager.global_settings.plugins[PLUGIN_ID] = {"parent_opt": "a", "child_opt": "b"}
    SettingsManager.get_local_settings(script).plugins[PLUGIN_ID] = {"count": 1}
    dialog = _open_shown_dialog(qtbot, script)

    dialog.tab_widget.setCurrentIndex(1)
    dialog.search_edit.setText("parent-only-token")
    qtbot.waitUntil(lambda: dialog.tab_widget.tabText(0) == "Global (1)")

    dialog.tab_widget.setCurrentIndex(0)
    plugins_root = _find_top_tree_item(dialog.global_tab, "Plugins")
    assert plugins_root.isHidden() is False
    parent_item = next(
        child
        for i in range(plugins_root.childCount())
        if (child := plugins_root.child(i)) is not None and child.text(0) == "Test Plugin"
    )
    assert parent_item.isHidden() is False
    assert dialog.global_tab.tree.currentItem() is parent_item

    dialog.search_edit.setText("zzzz_nonexistent_token")
    qtbot.waitUntil(lambda: dialog.tab_widget.tabText(0) == "Global (0)")
    assert dialog.global_tab.tree.currentItem() is None

    dialog.search_edit.clear()
    qtbot.waitUntil(lambda: dialog.tab_widget.tabText(0) == "Global")
    restored = dialog.global_tab.tree.currentItem()
    assert restored is not None
    assert restored.isHidden() is False


def test_search_descriptions_opt_in_matches_field_help_without_section_or_doc_link_pollution(
    qtbot: QtBot, register_entries: RegisterEntries
) -> None:
    documented: SettingEntry[Any] = SettingEntry(
        f"plugins.{PLUGIN_ID}.secret_word",
        PLUGIN_SECTION,
        LineEdit(
            label="Custom Field",
            tooltip="custom-field-tip",
            whats_this=format_whats_this(
                "Uses unique_zyxwvut_token inside help prose.",
                title="Custom Field",
                doc_path="usage/configuration/",
            ),
        ),
        section_whats_this="<p>Section summary mentioning unique_section_only_token.</p>",
    )
    register_entries([documented], [])
    SettingsManager.global_settings.plugins[PLUGIN_ID] = {"secret_word": "x"}
    dialog = _open_shown_dialog(qtbot)

    dialog.search_edit.setText("unique_zyxwvut_token")
    qtbot.waitUntil(lambda: dialog.tab_widget.tabText(0) == "Global (0)")

    _find_filter_action(dialog, "@desc").trigger()
    assert dialog.filter_button.text() == "Filters (1)"
    assert dialog.tab_widget.tabText(0) == "Global (1)"

    dialog.search_edit.setText("unique_section_only_token @desc")
    qtbot.waitUntil(lambda: dialog.tab_widget.tabText(0) == "Global (0)")

    dialog.search_edit.setText("read more in the documentation @desc")
    qtbot.waitUntil(lambda: dialog.tab_widget.tabText(0) == "Global (0)")


def test_empty_state_clear_button_and_menu_clear_search_reset_filter(
    qtbot: QtBot, register_entries: RegisterEntries
) -> None:
    register_entries([GLOBAL_OPTION], [])
    SettingsManager.global_settings.plugins[PLUGIN_ID] = {"option": "original"}
    dialog = _open_shown_dialog(qtbot)

    dialog.search_edit.setText("zzzz_no_match @desc")
    qtbot.waitUntil(lambda: dialog.tab_widget.tabText(0) == "Global (0)")
    assert dialog.global_tab.empty_state.isVisible() is True

    qtbot.mouseClick(dialog.global_tab.clear_filter_button, Qt.MouseButton.LeftButton)
    assert dialog.search_edit.text() == ""
    assert dialog.tab_widget.tabText(0) == "Global"
    assert dialog.filter_button.text() == "Filters"
    assert dialog.global_tab.empty_state.isVisible() is False

    dialog.search_edit.setText("global-option")
    qtbot.waitUntil(lambda: dialog.tab_widget.tabText(0) == "Global (1)")
    clear_action = next(action for action in dialog.filter_menu.actions() if action.text() == "Clear search")
    clear_action.trigger()
    assert dialog.search_edit.text() == ""
    assert dialog.tab_widget.tabText(0) == "Global"


def test_modified_filter_tracks_live_edits_and_keeps_rows_stable_while_editing(
    qtbot: QtBot, register_entries: RegisterEntries
) -> None:
    register_entries([GLOBAL_OPTION, GLOBAL_SECRET], [])
    SettingsManager.global_settings.plugins[PLUGIN_ID] = {"option": "original", "token": None}
    dialog = _open_shown_dialog(qtbot)

    option_widget = _find_by_tooltip(dialog, QLineEdit, "global-option")
    secret_widget = _find_by_tooltip(dialog, QLineEdit, "global-secret")
    option_widget.setText("edited")
    secret_widget.setText("my-token")

    _find_filter_action(dialog, "@modified").trigger()
    assert dialog.search_edit.text() == "@modified"
    assert option_widget.isHidden() is False
    assert secret_widget.isHidden() is False

    # Reverting while @modified is active keeps the row visible until the filter is re-run
    option_widget.setText("original")
    assert option_widget.isHidden() is False


def test_modified_filter_ignores_untouched_canonicalized_defaults(
    qtbot: QtBot, init_plugin_manager: PluginManager, register_entries: RegisterEntries
) -> None:
    class CanonicalPluginSettings(BaseModel):
        color: str = "#FFD64F"
        items: list[str] = ["b", "a"]
        optional_text: str | None = None
        executable: str = ""

    class CanonicalPlugin:
        identifier = PLUGIN_ID
        display_name = "Test Plugin"
        global_settings_model = CanonicalPluginSettings
        local_settings_model: None = None

        @specs.hookimpl
        def vsview_register_tooldock(self) -> type[CanonicalPlugin]:
            return CanonicalPlugin

    plugin = CanonicalPlugin()
    init_plugin_manager.manager.register(plugin, name="canonical_plugin")
    try:
        entries = [
            _entry("color", ColorPicker(label="Color", tooltip="canon-color")),
            _entry("items", ListEdit(label="Items", value_type=str, tooltip="canon-items", sort=True)),
            _entry("optional_text", LineEdit(label="Optional", tooltip="canon-opt")),
            _entry("executable", FilePicker(label="Executable", tooltip="canon-file")),
        ]
        register_entries(entries, [])
        SettingsManager.global_settings.plugins[PLUGIN_ID] = CanonicalPluginSettings()
        dialog = _open_shown_dialog(qtbot)

        _find_filter_action(dialog, "@modified").trigger()

        assert dialog.tab_widget.tabText(0) == "Global (0)"
    finally:
        init_plugin_manager.manager.unregister(plugin)


class _UnorderableItem:
    def __init__(self, label: str) -> None:
        self.label = label

    def __str__(self) -> str:
        return self.label

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _UnorderableItem) and self.label == other.label

    def __hash__(self) -> int:
        return hash(self.label)


type _CoercedUnorderableItem = Annotated[
    _UnorderableItem,
    BeforeValidator(lambda v: v if isinstance(v, _UnorderableItem) else _UnorderableItem(str(v))),
]


def test_modified_filter_handles_unorderable_list_edit_model_defaults(
    qtbot: QtBot, init_plugin_manager: PluginManager, register_entries: RegisterEntries
) -> None:
    class UnorderablePluginSettings(BaseModel):
        model_config = ConfigDict(arbitrary_types_allowed=True)

        sorted_items: list[_CoercedUnorderableItem] = [_UnorderableItem("beta"), _UnorderableItem("alpha")]
        transformed_items: list[_CoercedUnorderableItem] = [_UnorderableItem("beta"), _UnorderableItem("alpha")]

    class UnorderablePlugin:
        identifier = PLUGIN_ID
        display_name = "Test Plugin"
        global_settings_model = UnorderablePluginSettings
        local_settings_model: None = None

        @specs.hookimpl
        def vsview_register_tooldock(self) -> type[UnorderablePlugin]:
            return UnorderablePlugin

    plugin = UnorderablePlugin()
    init_plugin_manager.manager.register(plugin, name="unorderable_plugin")
    try:
        entries = [
            _entry(
                "sorted_items",
                ListEdit(label="Sorted Items", value_type=str, tooltip="unorderable-sorted", sort=True),
            ),
            _entry(
                "transformed_items",
                ListEdit(
                    label="Transformed Items",
                    value_type=str,
                    tooltip="unorderable-transformed",
                    sort=False,
                    to_ui=lambda items: [str(item) for item in items],
                    from_ui=lambda items: [_UnorderableItem(item) for item in items],
                ),
            ),
        ]
        register_entries(entries, [])
        SettingsManager.global_settings.plugins[PLUGIN_ID] = UnorderablePluginSettings()
        dialog = _open_shown_dialog(qtbot)

        _find_filter_action(dialog, "@modified").trigger()
        assert dialog.tab_widget.tabText(0) == "Global (0)"

        sorted_widget = _find_by_tooltip(dialog, ListEditWidget, "unorderable-sorted")
        sorted_widget.set_values(["alpha", "beta", "gamma"])

        _find_filter_action(dialog, "@modified").trigger()
        _find_filter_action(dialog, "@modified").trigger()
        assert dialog.tab_widget.tabText(0) == "Global (1)"
        assert sorted_widget.isHidden() is False
    finally:
        init_plugin_manager.manager.unregister(plugin)


def test_shortcut_conflict_filter_stays_lazy_and_updates_badge_on_live_resolution(
    qtbot: QtBot, register_entries: RegisterEntries
) -> None:
    register_entries([], [])
    _set_shortcut_override(ActionID.PLAY_PAUSE, "F9")
    _set_shortcut_override(ActionID.SEEK_NEXT_FRAME, "F9")
    dialog = _open_shown_dialog(qtbot)

    _find_filter_action(dialog, "@conflict").trigger()
    assert dialog.shortcuts_tab is None
    assert dialog.tab_widget.tabText(0) == "Global (0)"
    assert dialog.tab_widget.tabText(2) == "Shortcuts (2)"

    dialog.tab_widget.setCurrentIndex(2)
    assert dialog.shortcuts_tab is not None
    visible_editors = [e for e in dialog.shortcuts_tab.findChildren(QKeySequenceEdit) if e.isVisible()]
    assert len(visible_editors) == 2

    # Resolving a conflict updates the tab count badge without hiding the row mid-edit
    visible_editors[0].setKeySequence(QKeySequence("Ctrl+Alt+F9"))
    assert dialog.tab_widget.tabText(2) == "Shortcuts (0)"
    assert visible_editors[0].isVisible() is True


def test_shortcut_unbound_filter_matches_cleared_shortcuts(qtbot: QtBot, register_entries: RegisterEntries) -> None:
    register_entries([], [])
    baseline_unbound = sum(
        1 for aid in ShortcutManager.definitions if SettingsManager.global_settings.get_key(aid).isEmpty()
    )
    _set_shortcut_override(ActionID.SEEK_PREVIOUS_FRAME, "")
    dialog = _open_shown_dialog(qtbot)

    _find_filter_action(dialog, "@unbound").trigger()

    assert dialog.shortcuts_tab is None
    assert dialog.tab_widget.tabText(2) == f"Shortcuts ({baseline_unbound + 1})"


def test_search_enter_focuses_first_focusable_widget_and_skips_labels(
    qtbot: QtBot, register_entries: RegisterEntries, script: Path
) -> None:
    file_entry = _entry("exe", FilePicker(label="Executable", tooltip="local-file-picker"))
    register_entries([], [file_entry])
    SettingsManager.get_local_settings(script).plugins[PLUGIN_ID] = {"exe": ""}
    dialog = _open_shown_dialog(qtbot, script)

    dialog.tab_widget.setCurrentIndex(1)
    dialog.search_edit.setFocus()
    qtbot.keyClick(dialog.search_edit, Qt.Key.Key_Return)

    # Skips the non-focusable Script > Path QLabel and focuses a real input widget
    assert dialog.isVisible() is True
    assert dialog.focusWidget() is not dialog.search_edit

    dialog.search_edit.setFocus()
    dialog.search_edit.setText("local-file-picker")
    qtbot.keyClick(dialog.search_edit, Qt.Key.Key_Return)
    picker = _find_by_tooltip(dialog, QWidget, "local-file-picker")
    assert dialog.focusWidget() is picker.focusProxy()


def test_escape_clears_search_during_debounce_without_closing_and_cancel_closes(
    qtbot: QtBot, register_entries: RegisterEntries
) -> None:
    register_entries([GLOBAL_OPTION], [])
    SettingsManager.global_settings.plugins[PLUGIN_ID] = {"option": "original"}
    dialog = _open_shown_dialog(qtbot)

    # Press Esc immediately before the 120 ms debounce timer fires
    dialog.search_edit.setText("global-option")
    qtbot.keyClick(dialog, Qt.Key.Key_Escape)
    assert dialog.isVisible() is True
    assert dialog.search_edit.text() == ""

    dialog.search_edit.setText("global-option")
    qtbot.waitUntil(lambda: dialog.tab_widget.tabText(0) == "Global (1)")
    cancel_btn = dialog.button_box.button(QDialogButtonBox.StandardButton.Cancel)
    assert cancel_btn is not None
    qtbot.mouseClick(cancel_btn, Qt.MouseButton.LeftButton)
    assert dialog.isVisible() is False


def test_ctrl_f_focuses_search_from_setting_widgets_and_is_captured_by_shortcut_editor(
    qtbot: QtBot, register_entries: RegisterEntries
) -> None:
    register_entries([GLOBAL_OPTION], [])
    SettingsManager.global_settings.plugins[PLUGIN_ID] = {"option": "original"}
    dialog = _open_shown_dialog(qtbot)

    option_widget = _find_by_tooltip(dialog, QLineEdit, "global-option")
    option_widget.setFocus()
    qtbot.keyClick(option_widget, Qt.Key.Key_F, Qt.KeyboardModifier.ControlModifier)
    assert dialog.focusWidget() is dialog.search_edit

    dialog.tab_widget.setCurrentIndex(2)
    assert dialog.shortcuts_tab is not None
    first_editor = dialog.shortcuts_tab.findChildren(QKeySequenceEdit)[0]
    inner_edit = first_editor.findChild(QLineEdit)
    assert inner_edit is not None
    inner_edit.setFocus()
    qtbot.keyClick(inner_edit, Qt.Key.Key_F, Qt.KeyboardModifier.ControlModifier)
    assert first_editor.keySequence() == QKeySequence("Ctrl+F")
    assert dialog.focusWidget() is not dialog.search_edit
