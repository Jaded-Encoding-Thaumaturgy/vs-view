"""Unit tests for cascading dropdown dependencies in settings."""

from __future__ import annotations

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QComboBox, QFormLayout, QLabel
from pytestqt.qtbot import QtBot

from vsview.app.plugins.manager import PluginManager
from vsview.app.settings.dialog import SettingsDialog
from vsview.app.settings.metadata import Dropdown
from vsview.assets.themes import ThemeRegistry

pytestmark = [pytest.mark.unit]


@pytest.mark.qt
def test_dropdown_populate_static_items(qtbot: QtBot) -> None:
    dd = Dropdown(label="Test", items=[("Option 1", 1), ("Option 2", 2)])
    combo = QComboBox()
    qtbot.addWidget(combo)
    dd.populate(combo)

    assert combo.count() == 2
    assert combo.itemText(0) == "Option 1"
    assert combo.itemData(0) == 1
    assert combo.itemText(1) == "Option 2"
    assert combo.itemData(1) == 2


@pytest.mark.qt
def test_dropdown_populate_dynamic_callable(qtbot: QtBot) -> None:
    def dynamic_items(parent_val: int | None = None) -> list[tuple[str, int]]:
        multiplier = parent_val or 1
        return [("One", 1 * multiplier), ("Two", 2 * multiplier)]

    dd = Dropdown(label="Dynamic", depends_on="parent.val", items=dynamic_items)
    combo = QComboBox()
    qtbot.addWidget(combo)

    dd.populate(combo, 10)
    assert combo.count() == 2
    assert combo.itemData(0) == 10
    assert combo.itemData(1) == 20

    dd.populate(combo, 5)
    assert combo.count() == 2
    assert combo.itemData(0) == 5
    assert combo.itemData(1) == 10


@pytest.mark.qt
def test_dropdown_selection_retention_and_invalidation(qtbot: QtBot) -> None:
    def items_for_category(category: str | None = None) -> list[tuple[str, str]]:
        if category == "fruits":
            return [("Apple", "apple"), ("Banana", "banana")]
        if category == "vegetables":
            return [("Carrot", "carrot"), ("Banana", "banana")]
        return []

    dd = Dropdown(label="Produce", depends_on="category", items=items_for_category, default_value="default_produce")
    combo = QComboBox()
    qtbot.addWidget(combo)

    dd.populate(combo, "fruits")
    combo.setCurrentIndex(combo.findData("banana"))
    assert combo.currentData() == "banana"

    dd.populate(combo, "vegetables")
    assert combo.currentIndex() >= 0
    assert combo.currentData() == "carrot"

    combo.setCurrentIndex(combo.findData("banana"))
    assert combo.currentData() == "banana"

    dd.populate(combo, "fruits")
    assert dd.get_value(combo) == "apple"


def _find_combo_by_label(dialog: SettingsDialog, label_text: str) -> QComboBox:
    for form in dialog.global_tab.findChildren(QFormLayout):
        for row in range(form.rowCount()):
            label_item = form.itemAt(row, QFormLayout.ItemRole.LabelRole)
            field_item = form.itemAt(row, QFormLayout.ItemRole.FieldRole)
            if (
                label_item is not None
                and field_item is not None
                and isinstance(label := label_item.widget(), QLabel)
                and label.text() == f"{label_text}:"
                and isinstance(field := field_item.widget(), QComboBox)
            ):
                return field
    raise AssertionError(f"ComboBox for label {label_text!r} not found")


@pytest.mark.qt
def test_settings_dialog_cascading_dropdowns(init_plugin_manager: PluginManager, qtbot: QtBot) -> None:
    dialog = SettingsDialog(None)
    qtbot.addWidget(dialog)

    theme_combo = _find_combo_by_label(dialog, "Color Scheme")
    palette_combo = _find_combo_by_label(dialog, "Palette Theme")
    provider_combo = _find_combo_by_label(dialog, "Icon Provider")
    weight_combo = _find_combo_by_label(dialog, "Icon Weight")

    dark_themes = [None, *(theme.id for theme in ThemeRegistry.get_for_scheme(Qt.ColorScheme.Dark))]
    light_themes = [None, *(theme.id for theme in ThemeRegistry.get_for_scheme(Qt.ColorScheme.Light))]
    assert len(light_themes) > 1
    assert [palette_combo.itemData(i) for i in range(palette_combo.count())] == dark_themes

    # Set Icon Provider to Lucide (only has 1 weight: regular)
    lucide_idx = provider_combo.findData("lucide")
    assert lucide_idx >= 0
    provider_combo.setCurrentIndex(lucide_idx)

    assert [weight_combo.itemData(i) for i in range(weight_combo.count())] == ["regular"]

    # Set Icon Provider to Phosphor (multiple weights including bold)
    phosphor_idx = provider_combo.findData("phosphor")
    assert phosphor_idx >= 0
    provider_combo.setCurrentIndex(phosphor_idx)

    phosphor_weights = [weight_combo.itemData(i) for i in range(weight_combo.count())]
    assert len(phosphor_weights) > 1
    assert "bold" in phosphor_weights

    # Switch Color Scheme to Light and verify Palette Theme updates to Light themes
    light_idx = theme_combo.findData(Qt.ColorScheme.Light)
    assert light_idx >= 0
    theme_combo.setCurrentIndex(light_idx)

    assert [palette_combo.itemData(i) for i in range(palette_combo.count())] == light_themes
