import html
import os
from dataclasses import dataclass, field
from functools import partial
from itertools import combinations
from logging import getLogger
from pathlib import Path
from typing import Any, Literal, Self, override

from jetpytools import cachedproperty, classproperty
from PySide6.QtCore import (
    QAbstractAnimation,
    QCoreApplication,
    QEvent,
    QObject,
    QPoint,
    QSignalBlocker,
    QSize,
    Qt,
    Slot,
)
from PySide6.QtGui import QColor, QFont, QIcon, QKeyEvent, QKeySequence, QPalette
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QKeySequenceEdit,
    QLabel,
    QMessageBox,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QTabWidget,
    QTimeEdit,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import Shiboken

from ...assets import IconName
from ...vsenv import TaskLane, to_thread_in_lane
from ..icon import IconReloadMixin
from ..views.components import Accordion
from ..whats_this import format_whats_this
from .manager import SettingsManager
from .metadata import Dropdown, SecretWidgetMetadata, WidgetMetadataWithDependency
from .models import BaseSettings, GlobalSettings, LocalSettings, SettingEntry, ShortcutConfig, extract_settings
from .shortcuts import KeyboardLayoutMapper, ShortcutManager

# Style for shortcut editors with conflicts
# Must target internal QLineEdit since QKeySequenceEdit is a compound widget
CONFLICT_STYLE = "QKeySequenceEdit QLineEdit { border: 2px solid #e74c3c; }"
NORMAL_STYLE = ""

# Apparently missing from PySide6
QWIDGETSIZE_MAX = 16777215

PLUGIN_PREFIX = "Plugin"

logger = getLogger(__name__)


class WheelEventFilter(QObject):
    @override
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() != QEvent.Type.Wheel:
            return super().eventFilter(watched, event)

        # Ignore wheel event from the current widget
        event.ignore()
        # Send the event to the parent widget container instead, e.g. the SettingsTab.
        if parent := watched.parent():
            QCoreApplication.sendEvent(parent, event)
        return True


class SettingsTab(QWidget):
    def __init__(self, tab_name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.tab_name = tab_name
        self._sections = list[tuple[QTreeWidgetItem, Accordion]]()
        self._updating_scroll = False
        self._updating_tree = False

        main_layout = QHBoxLayout(self)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        self.splitter = QSplitter(Qt.Orientation.Horizontal, self)
        main_layout.addWidget(self.splitter)

        # Left navigation tree
        self.tree = QTreeWidget(self.splitter)
        self.tree.setHeaderHidden(True)
        self.tree.setAnimated(True)
        self.tree.setIndentation(12)
        self.tree.setFrameShape(QFrame.Shape.NoFrame)
        self.tree.setStyleSheet("QTreeWidget { border: none; } QTreeWidget::item { padding: 4px 2px; }")
        self.tree.currentItemChanged.connect(self._on_tree_selection_changed)

        # Right scroll area
        self.scroll_area = QScrollArea(self.splitter)
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll_area.setFrameShape(QScrollArea.Shape.NoFrame)

        # Container widget for scroll area
        self.container = QWidget(self.scroll_area)
        self.container_layout = QVBoxLayout(self.container)
        self.container_layout.setContentsMargins(4, 8, 8, 8)
        self.container_layout.setSpacing(8)

        self.scroll_area.setWidget(self.container)
        self.scroll_area.verticalScrollBar().valueChanged.connect(self._on_scroll_changed)

        self.splitter.addWidget(self.tree)
        self.splitter.addWidget(self.scroll_area)
        self.splitter.setCollapsible(0, False)
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setSizes([200, 600])

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.finalize()

    def add_section(self, section: Accordion, whats_this: str | None = None) -> None:
        self.container_layout.addWidget(section)

        if whats_this:
            section.header.setWhatsThis(whats_this)
            section.setWhatsThis(whats_this)

        title = section.header.text().strip()
        if title.startswith(f"{PLUGIN_PREFIX} - "):
            parts = title.removeprefix(f"{PLUGIN_PREFIX} - ").split(" - ")
            current_parent = self._get_or_create_parent_item("Plugins")

            for i, part in enumerate(parts):
                is_leaf = i == len(parts) - 1
                child = self._find_child_item(current_parent, part)
                if child is None:
                    child = QTreeWidgetItem(current_parent, [part])
                    current_parent.setExpanded(True)
                if is_leaf or child.data(0, Qt.ItemDataRole.UserRole) is None:
                    child.setData(0, Qt.ItemDataRole.UserRole, section)
                current_parent = child

            item = current_parent
        else:
            item = QTreeWidgetItem(self.tree, [title])
            item.setData(0, Qt.ItemDataRole.UserRole, section)

        if whats_this:
            item.setWhatsThis(0, whats_this)

        self._sections.append((item, section))

    def set_section_whats_this(self, section: Accordion, whats_this: str) -> None:
        section.header.setWhatsThis(whats_this)
        section.setWhatsThis(whats_this)
        for item, candidate in self._sections:
            if candidate is section:
                item.setWhatsThis(0, whats_this)
                break

    def finalize(self) -> None:
        """Add stretch at the end to push sections to the top."""
        self.container_layout.addStretch(1)
        if self._sections:
            self.tree.setCurrentItem(self._sections[0][0])

    def _get_or_create_parent_item(self, parent_title: str) -> QTreeWidgetItem:
        if item := self._find_child_item(self.tree, parent_title):
            return item
        parent_item = QTreeWidgetItem(self.tree, [parent_title])
        parent_item.setExpanded(True)
        return parent_item

    def _find_child_item(self, parent: QTreeWidget | QTreeWidgetItem, title: str) -> QTreeWidgetItem | None:
        if isinstance(parent, QTreeWidget):
            count = parent.topLevelItemCount()
            get_item = parent.topLevelItem
        else:
            count = parent.childCount()
            get_item = parent.child
        for i in range(count):
            item = get_item(i)
            if item and item.text(0) == title:
                return item
        return None

    @Slot(QTreeWidgetItem, QTreeWidgetItem)
    def _on_tree_selection_changed(self, current: QTreeWidgetItem | None, previous: QTreeWidgetItem | None) -> None:
        if current is None or self._updating_tree:
            return

        section: Accordion | None = current.data(0, Qt.ItemDataRole.UserRole)
        if section is None:
            return

        if not section.header.isChecked():
            section.header.setChecked(True)

        self._updating_scroll = True
        try:
            y = section.mapTo(self.container, QPoint(0, 0)).y()
            self.scroll_area.verticalScrollBar().setValue(max(0, y - self.container_layout.contentsMargins().top()))
        finally:
            self._updating_scroll = False

    @Slot(int)
    def _on_scroll_changed(self, value: int) -> None:
        if (
            self._updating_scroll
            or not self._sections
            or any(s.animation.state() == QAbstractAnimation.State.Running for _, s in self._sections)
        ):
            return

        viewport = self.scroll_area.viewport()
        viewport_top = viewport.rect().top()
        closest_item: QTreeWidgetItem | None = None
        min_diff = float("inf")

        for item, section in self._sections:
            if not section.isVisible():
                continue
            section_y = section.mapTo(viewport, QPoint(0, 0)).y()
            diff = abs(section_y - viewport_top)
            if section_y <= viewport_top + 50 and diff < min_diff:
                min_diff = diff
                closest_item = item

        if closest_item is None and self._sections:
            closest_item = self._sections[0][0]

        if closest_item and closest_item != self.tree.currentItem():
            self._updating_tree = True
            try:
                self.tree.setCurrentItem(closest_item)
            finally:
                self._updating_tree = False


class ShortcutEditor(QKeySequenceEdit):
    """
    Subclass of QKeySequenceEdit that allows capturing Tab.
    """

    @override
    def event(self, event: QEvent) -> bool:
        if (
            event.type() == QEvent.Type.KeyPress
            and isinstance(event, QKeyEvent)
            and event.key() in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab)
        ):
            self.setKeySequence(QKeySequence(Qt.Key.Key_Tab | event.modifiers().value))
            return True
        return super().event(event)


@dataclass(slots=True, repr=False, eq=False, match_args=False)
class ShortcutWidgets:
    """UI widgets and state for shortcut configuration."""

    editors: dict[str, ShortcutEditor] = field(default_factory=dict)
    reset_buttons: dict[str, QToolButton] = field(default_factory=dict)
    conflict_labels: dict[str, QLabel] = field(default_factory=dict)
    original_shortcuts: dict[str, QKeySequence] = field(default_factory=dict)
    is_custom_flags: dict[str, bool] = field(default_factory=dict)


class SettingsDialog(QDialog, IconReloadMixin):
    def __init__(self, script_path: os.PathLike[str] | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        self._script_path = Path(script_path) if script_path else None

        self._global_widgets = dict[str, QWidget]()
        self._local_widgets = dict[str, QWidget]()
        self._shortcut_widgets = ShortcutWidgets()
        self._shortcuts_loaded = False
        self._loading_secret_widgets = set[QWidget]()
        self._wheel_filter = WheelEventFilter(self)
        self._updating_shortcuts_ui = False
        self.shortcuts_tab: SettingsTab | None = None

        self.setWindowTitle("Settings")
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, True)
        self.setMinimumSize(750, 550)
        self.resize(950, 650)

        self._setup_ui()
        self._load_settings_to_ui()
        self._wire_setting_dependencies()

        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)

    @override
    def deleteLater(self) -> None:
        self._global_widgets.clear()
        self._local_widgets.clear()
        self._loading_secret_widgets.clear()
        super().deleteLater()

    @classproperty
    @classmethod
    def global_settings_registry(cls) -> list[SettingEntry]:
        """Registry of global settings extracted from GlobalSettings and plugins."""
        from ..plugins.manager import PluginManager

        return cls._core_global_settings + PluginManager.plugin_global_settings

    @classproperty
    @classmethod
    def local_settings_registry(cls) -> list[SettingEntry]:
        """Registry of local settings extracted from LocalSettings and plugins."""
        from ..plugins.manager import PluginManager

        return cls._core_local_settings + PluginManager.plugin_local_settings

    def _setup_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 12)

        self.tab_widget = QTabWidget(self)
        layout.addWidget(self.tab_widget)

        self.global_tab = self._create_global_tab()
        self.local_tab = self._create_local_tab()
        self._shortcuts_placeholder = QWidget(self)

        self.tab_widget.addTab(self.global_tab, "Global")
        self.tab_widget.addTab(self.local_tab, "Local")
        self.tab_widget.addTab(self._shortcuts_placeholder, "Shortcuts")
        self.tab_widget.currentChanged.connect(self._on_tab_changed)
        self.tab_widget.setTabWhatsThis(
            0,
            format_whats_this(
                "Application-wide settings shared across all workspaces, scripts, and plugins.",
                title="Global Settings",
                doc_path="usage/configuration/",
            ),
        )
        self.tab_widget.setTabWhatsThis(
            1,
            format_whats_this(
                "Per-script settings stored alongside the active script (in <code>.vsjet</code>). "
                "Load a script to enable this tab.",
                title="Local Settings",
                doc_path="usage/configuration/",
            ),
        )
        self.tab_widget.setTabWhatsThis(
            2,
            format_whats_this(
                "Customize keyboard shortcuts for core workspace actions and installed plugins.",
                title="Keyboard Shortcuts",
                doc_path="usage/configuration/",
            ),
        )
        self.global_tab.tree.setFocus()

        # Disable local tab if no script path
        if self._script_path is None:
            self.tab_widget.setTabEnabled(1, False)
            self.tab_widget.setTabToolTip(1, "Load a script to configure local settings")

        # Can't set the parent on this one
        button_layout = QHBoxLayout()
        button_layout.setContentsMargins(12, 0, 12, 0)
        button_layout.addStretch()
        button_layout.addStretch()

        # Manually create button box to control order
        self.button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
            | QDialogButtonBox.StandardButton.Apply,
            self,
        )
        self.button_box.accepted.connect(self._on_ok)
        self.button_box.rejected.connect(self.reject)

        if apply_btn := self.button_box.button(QDialogButtonBox.StandardButton.Apply):
            apply_btn.clicked.connect(self._on_apply)

        button_layout.addWidget(self.button_box)

        layout.addLayout(button_layout)

    def _apply_wheel_filter(self, widget: QWidget) -> None:
        if isinstance(widget, (QComboBox, QSpinBox, QDoubleSpinBox, QTimeEdit)):
            widget.installEventFilter(self._wheel_filter)

    def _create_global_tab(self) -> SettingsTab:
        # Build sections from registry
        sections = dict[str, tuple[Accordion, QFormLayout]]()

        with SettingsTab("Global", self) as tab:
            for entry in self.global_settings_registry:
                # Get or create section
                if entry.section not in sections:
                    section = Accordion(entry.section, tab)
                    form = section.add_form_layout()
                    sections[entry.section] = (section, form)
                    tab.add_section(section, whats_this=entry.section_whats_this)
                elif entry.section_whats_this and not sections[entry.section][0].whatsThis():
                    tab.set_section_whats_this(sections[entry.section][0], entry.section_whats_this)

                _, form = sections[entry.section]

                # Create widget from metadata
                try:
                    widget = entry.metadata.create_widget(self)
                except Exception:
                    logger.exception("Error creating the widget of the entry %s", entry)
                    continue
                self._global_widgets[entry.key] = widget
                self._apply_wheel_filter(widget)

                form.addRow(f"{entry.metadata.label}:", widget)
                if entry.metadata.whats_this and (label := form.labelForField(widget)) is not None:
                    label.setWhatsThis(entry.metadata.whats_this)

        return tab

    def _create_shortcuts_tab(self) -> SettingsTab:
        self._shortcut_widgets = ShortcutWidgets()

        grouped_actions = dict[str, list[str]]()

        for aid, definition in ShortcutManager.definitions.items():
            # Extract first component from action ID (e.g., "workspace" from "workspace.loader.view.reload")
            first_component = aid.split(".")[0]

            # Check if this is a plugin shortcut
            if first_component in self._plugin_names:
                group_name = f"{PLUGIN_PREFIX} - {self._plugin_names[first_component]}"
            else:
                group_name = first_component.title()

            grouped_actions.setdefault(group_name, []).append(aid)

        reset_icon_size = QSize(20, 20)

        def make_reset_icon() -> QIcon:
            return self._make_icon_from_iconname(IconName.ARROW_U_TOP_LEFT, self.palette(), reset_icon_size)

        def reload_reset_icons() -> None:
            icon = make_reset_icon()
            for btn in self._shortcut_widgets.reset_buttons.values():
                if Shiboken.isValid(btn):
                    btn.setIcon(icon)

        self.register_icon_callback(reload_reset_icons)

        reset_icon = make_reset_icon()
        conflict_font = QFont(self.font())
        conflict_font.setBold(True)
        conflict_palette = QPalette(self.palette())
        conflict_palette.setColor(QPalette.ColorRole.WindowText, QColor("#e74c3c"))
        conflict_whats_this = format_whats_this(
            "Indicates that this key sequence is currently assigned to another action in the same scope.",
            title="Shortcut Conflict",
        )

        with SettingsTab("Shortcuts", self) as tab:
            # Create a section for each group
            for group_name, actions in grouped_actions.items():
                shortcuts_section = Accordion(group_name, tab)
                form = shortcuts_section.add_form_layout()

                # Create an editor for each shortcut action in this group
                for aid in actions:
                    config = SettingsManager.global_settings.get_shortcut_config(aid)
                    self._shortcut_widgets.is_custom_flags[aid] = config.is_custom if config is not None else False

                    definition = ShortcutManager.definitions[aid]
                    current_key = SettingsManager.global_settings.get_key(aid)
                    self._shortcut_widgets.original_shortcuts[aid] = current_key

                    row_widget = QWidget(shortcuts_section)
                    row_layout = QHBoxLayout(row_widget)
                    row_layout.setContentsMargins(0, 0, 0, 0)
                    row_layout.setSpacing(4)

                    editor = ShortcutEditor(
                        row_widget,
                        keySequence=current_key,
                        clearButtonEnabled=True,
                        maximumSequenceLength=1,
                    )
                    default_key_str = definition.default_key.toString(QKeySequence.SequenceFormat.NativeText) or "None"
                    shortcut_help = format_whats_this(
                        f"Click the field and press a key combination to rebind <b>{html.escape(definition.label)}</b> "
                        f"(default: <code>{html.escape(default_key_str)}</code>). "
                        "Supports <b>Tab</b> and can be cleared with the clear button.",
                        title=f"Shortcut: {definition.label}",
                        doc_path="usage/configuration/",
                    )
                    editor.setWhatsThis(shortcut_help)
                    editor.keySequenceChanged.connect(lambda _, aid=aid: self._on_shortcut_user_edited(aid))
                    editor.keySequenceChanged.connect(self._on_shortcut_changed)
                    row_layout.addWidget(editor)

                    reset_btn = self.make_tool_button(
                        reset_icon,
                        f"Reset to default: {default_key_str}",
                        row_widget,
                        register_icon=False,
                        icon_size=reset_icon_size,
                    )
                    reset_btn.setWhatsThis(
                        format_whats_this(
                            f"Restores <b>{html.escape(definition.label)}</b> to its default key binding "
                            f"(<code>{html.escape(default_key_str)}</code>).",
                            title="Reset Shortcut",
                        )
                    )
                    reset_btn.clicked.connect(lambda checked=False, aid=aid: self._reset_shortcut(aid))
                    row_layout.addWidget(reset_btn)

                    conflict_label = QLabel(row_widget)
                    conflict_label.setFixedWidth(20)
                    conflict_label.setFont(conflict_font)
                    conflict_label.setPalette(conflict_palette)
                    conflict_label.setToolTip("This shortcut conflicts with another action")
                    conflict_label.setWhatsThis(conflict_whats_this)
                    row_layout.addWidget(conflict_label)

                    row_layout.addStretch()

                    self._shortcut_widgets.editors[aid] = editor
                    self._shortcut_widgets.reset_buttons[aid] = reset_btn
                    self._shortcut_widgets.conflict_labels[aid] = conflict_label
                    form.addRow(f"{definition.label}:", row_widget)
                    if (label := form.labelForField(row_widget)) is not None:
                        label.setWhatsThis(shortcut_help)

                tab.add_section(shortcuts_section)

        return tab

    def _create_local_tab(self) -> SettingsTab:
        with SettingsTab("Local", self) as tab:
            # Script info section
            if self._script_path:
                info_section = Accordion("Script", tab)
                form = info_section.add_form_layout()

                path_label = QLabel(str(self._script_path), self)
                path_label.setWordWrap(True)
                form.addRow("Path:", path_label)

                tab.add_section(info_section)

            # Build sections from registry
            sections = dict[str, tuple[Accordion, QFormLayout]]()

            for entry in self.local_settings_registry:
                # Get or create section
                if entry.section not in sections:
                    section = Accordion(entry.section, tab)
                    form = section.add_form_layout()
                    sections[entry.section] = (section, form)
                    tab.add_section(section, whats_this=entry.section_whats_this)
                elif entry.section_whats_this and not sections[entry.section][0].whatsThis():
                    tab.set_section_whats_this(sections[entry.section][0], entry.section_whats_this)

                _, form = sections[entry.section]

                # Create widget from metadata
                try:
                    widget = entry.metadata.create_widget(self)
                except Exception:
                    logger.exception("Error creating the widget of the entry %s", entry)
                    continue
                self._local_widgets[entry.key] = widget
                self._apply_wheel_filter(widget)
                form.addRow(f"{entry.metadata.label}:", widget)
                if entry.metadata.whats_this and (label := form.labelForField(widget)) is not None:
                    label.setWhatsThis(entry.metadata.whats_this)

        return tab

    def _load_settings_to_ui(self) -> None:
        global_settings = SettingsManager.global_settings

        def populate_if_supported(entry: SettingEntry[Any], widget: QWidget, settings: BaseSettings) -> None:
            if not (widget_type := entry.metadata.get_widget_type()):
                logger.warning("The entry %s doesn't expose its widget type", entry)
                return
            if isinstance(entry.metadata, WidgetMetadataWithDependency) and entry.metadata.depends_on is not None:
                if not isinstance(widget, widget_type):
                    logger.warning(
                        "The entry %s didn't resolve to a %s widget (%s)", entry, widget_type.__name__, type(widget)
                    )
                elif not entry.metadata.depends_on:
                    logger.warning("The entry %s specifies an empty string", entry)
                else:
                    entry.metadata.populate(widget, settings.get_nested_value(entry.metadata.depends_on))

        pending_secrets = list[tuple[SettingEntry[Any], SecretWidgetMetadata[Any], QWidget, Any]]()

        def load_scope(registry: list[SettingEntry], widgets: dict[str, QWidget], settings: BaseSettings) -> None:
            for entry in registry:
                if (widget := widgets.get(entry.key)) is None:
                    continue
                populate_if_supported(entry, widget, settings)

                value = settings.get_nested_value(entry.key)
                if isinstance(entry.metadata, SecretWidgetMetadata):
                    entry.metadata.prepare_load(widget)
                    pending_secrets.append((entry, entry.metadata, widget, value))
                    continue

                try:
                    entry.metadata.load_value(widget, value)
                except Exception:
                    logger.exception("The entry %s couldn't be load with the error:", entry)

        load_scope(self.global_settings_registry, self._global_widgets, global_settings)

        if self._script_path:
            local_settings = SettingsManager.get_local_settings(self._script_path)
            load_scope(self.local_settings_registry, self._local_widgets, local_settings)

        if not pending_secrets:
            return

        for _, _, widget, _ in pending_secrets:
            self._loading_secret_widgets.add(widget)
            widget.setEnabled(False)

        def fetch_all() -> list[tuple[Any, bool]]:
            results = list[tuple[Any, bool]]()
            for entry, meta, _, value in pending_secrets:
                try:
                    results.append((meta.fetch_secret(value), True))
                except Exception:
                    logger.exception("The entry %s couldn't be load with the error:", entry)
                    results.append((None, False))
            return results

        def apply_all(results: list[tuple[Any, bool]]) -> None:
            for (entry, meta, widget, _), (secret_data, ok) in zip(pending_secrets, results, strict=True):
                self._loading_secret_widgets.discard(widget)
                if not Shiboken.isValid(widget):
                    continue
                widget.setEnabled(True)
                if not ok:
                    continue
                try:
                    meta.apply_secret(widget, secret_data)
                except Exception:
                    logger.exception("The entry %s couldn't be load with the error:", entry)

        fut = to_thread_in_lane(TaskLane.WAITER, self, "LoadSettingsSecrets", fetch_all)
        fut.map(apply_all, on_loop=True, owner=self)

    def _wire_setting_dependencies(self) -> None:
        def on_parent_combobox_changed(meta: Dropdown, target: QComboBox, parent: QComboBox, index: int) -> None:
            meta.populate(target, parent.currentData())

        for registry, widgets in (
            (self.global_settings_registry, self._global_widgets),
            (self.local_settings_registry, self._local_widgets),
        ):
            for entry in registry:
                if isinstance(entry.metadata, Dropdown) and (dep_key := entry.metadata.depends_on) is not None:
                    if not dep_key:
                        logger.warning("The entry %s specifies an empty string", entry)
                        continue

                    parent_widget = widgets.get(dep_key)
                    target_widget = widgets.get(entry.key)
                    if isinstance(parent_widget, QComboBox) and isinstance(target_widget, QComboBox):
                        parent_widget.currentIndexChanged.connect(
                            partial(on_parent_combobox_changed, entry.metadata, target_widget, parent_widget)
                        )
                    else:
                        logger.warning("Unsupported combo of dependencies between %s and %s dependency", entry, dep_key)

    def _get_global_settings_from_ui(self) -> GlobalSettings:
        # Start from the stored configs, so actions without an editor (e.g. from an unloaded plugin) keep theirs
        shortcuts = {config.action_id: config for config in SettingsManager.global_settings.shortcuts}
        for aid, editor in self._shortcut_widgets.editors.items():
            is_custom = self._shortcut_widgets.is_custom_flags.get(aid, False)
            definition = ShortcutManager.definitions.get(aid)
            default_key = definition.default_key if definition else ""
            key_seq = editor.keySequence() if is_custom else QKeySequence(default_key)
            shortcuts[aid] = ShortcutConfig(action_id=aid, key_sequence=key_seq, is_custom=is_custom)

        # Use existing settings as base to preserve hidden fields
        data = SettingsManager.global_settings.model_dump()

        for entry in self.global_settings_registry:
            if (
                (widget := self._global_widgets.get(entry.key)) is None
                or widget in self._loading_secret_widgets
                or (
                    isinstance(entry.metadata, Dropdown)
                    and isinstance(widget, QComboBox)
                    and widget.currentIndex() == -1
                )
            ):
                continue
            try:
                value = (
                    entry.metadata.read_value(widget)
                    if isinstance(entry.metadata, SecretWidgetMetadata)
                    else entry.metadata.get_value(widget)
                )
                GlobalSettings.set_nested_value(data, entry.key, value)
            except Exception as e:
                logger.error("Failed to get value for %s", entry.key)
                raise ValueError(f"{entry.name}: {e}") from e

        # Add shortcuts (not in registry) and build settings dynamically
        data["shortcuts"] = list(shortcuts.values())
        _validate_plugin_entries(data["plugins"], "global")

        return GlobalSettings.model_validate(data)

    def _get_local_settings_from_ui(self, base_settings: LocalSettings | None = None) -> LocalSettings:
        if not self._script_path:
            raise ValueError("No script path provided")

        local_settings = base_settings or SettingsManager.get_local_settings(self._script_path)

        # Use existing settings as base to preserve hidden fields
        data = local_settings.model_dump()

        for entry in self.local_settings_registry:
            if (
                (widget := self._local_widgets.get(entry.key)) is None
                or widget in self._loading_secret_widgets
                or (
                    isinstance(entry.metadata, Dropdown)
                    and isinstance(widget, QComboBox)
                    and widget.currentIndex() == -1
                )
            ):
                continue
            try:
                value = (
                    entry.metadata.read_value(widget)
                    if isinstance(entry.metadata, SecretWidgetMetadata)
                    else entry.metadata.get_value(widget)
                )
                LocalSettings.set_nested_value(data, entry.key, value)
            except Exception as e:
                logger.error("Failed to get value for %s", entry.key)
                raise ValueError(f"{entry.name}: {e}") from e

        _validate_plugin_entries(data["plugins"], "local")

        return LocalSettings.model_validate(data)

    @Slot(int)
    def _on_tab_changed(self, index: int) -> None:
        if self._shortcuts_loaded or self.tab_widget.widget(index) is not self._shortcuts_placeholder:
            return

        self._shortcuts_loaded = True
        self.tab_widget.setUpdatesEnabled(False)
        try:
            self.shortcuts_tab = self._create_shortcuts_tab()
            self._on_shortcut_changed()

            if (idx := self.tab_widget.indexOf(self._shortcuts_placeholder)) < 0:
                return

            whats_this = self.tab_widget.tabWhatsThis(idx)
            with QSignalBlocker(self.tab_widget):
                self.tab_widget.removeTab(idx)
                self._shortcuts_placeholder.deleteLater()
                self.tab_widget.insertTab(idx, self.shortcuts_tab, "Shortcuts")
                self.tab_widget.setTabWhatsThis(idx, whats_this)
                self.tab_widget.setCurrentIndex(idx)
        finally:
            self.tab_widget.setUpdatesEnabled(True)

    @Slot()
    def _on_ok(self) -> None:
        if self._on_apply():
            self.accept()

    @Slot(result=bool)
    def _on_apply(self) -> bool:
        # Build and validate both models before anything is saved, so a failure leaves no partial Apply
        try:
            self._get_global_settings_from_ui()
            if self._script_path:
                self._get_local_settings_from_ui()
        except Exception as e:
            logger.exception("Failed to read the settings")
            return self._apply_failed(e)

        try:
            saved = SettingsManager.save_global(self._get_global_settings_from_ui)
        except Exception as e:
            logger.exception("Failed to build the global settings")
            return self._apply_failed(e)

        if not saved:
            return self._show_apply_error(
                f"The global settings could not be written to:\n{GlobalSettings.path_env}\n\nSee the log for details."
            )

        if self._script_path:
            try:
                # Built again from a callable, so changes made by aboutToSaveLocal slots are kept
                saved = SettingsManager.save_local(self._script_path, self._get_local_settings_from_ui)
            except Exception as e:
                logger.exception("Failed to build the local settings")
                return self._apply_failed(e)

            if not saved:
                return self._show_apply_error(
                    "The local settings could not be written to:\n"
                    f"{SettingsManager.local_settings_path(self._script_path)}\n\nSee the log for details."
                )

        if failed_secrets := self._store_secrets():
            return self._show_apply_error(
                "These secrets could not be stored in the system keyring:\n"
                + "\n".join(failed_secrets)
                + "\n\nThe other settings were saved. See the log for details."
            )

        return True

    def _apply_failed(self, error: Exception) -> bool:
        return self._show_apply_error(f"The settings could not be applied:\n\n{error}")

    def _show_apply_error(self, message: str) -> bool:
        QMessageBox.warning(self, "Settings", message)
        return False

    def _store_secrets(self) -> list[str]:
        scopes = [(self.global_settings_registry, self._global_widgets)]
        if self._script_path:
            scopes.append((self.local_settings_registry, self._local_widgets))

        failed = list[str]()

        for registry, widgets in scopes:
            for entry in registry:
                if (
                    not isinstance(entry.metadata, SecretWidgetMetadata)
                    or (widget := widgets.get(entry.key)) is None
                    or widget in self._loading_secret_widgets
                ):
                    continue
                try:
                    entry.metadata.store_secret(widget)
                except Exception:
                    logger.exception("Failed to store the secret of %s", entry.key)
                    failed.append(entry.name)

        return failed

    def _on_shortcut_user_edited(self, aid: str) -> None:
        if not self._updating_shortcuts_ui:
            self._shortcut_widgets.is_custom_flags[aid] = True

    @Slot()
    def _on_shortcut_changed(self) -> None:
        key_to_actions = dict[str, list[str]]()

        for aid, editor in self._shortcut_widgets.editors.items():
            if key := editor.keySequence().toString():
                key_to_actions.setdefault(key, []).append(aid)

        # Collect conflicting pairs among actions sharing the same key
        conflicts = dict[str, list[str]]()
        for actions in key_to_actions.values():
            for first, second in combinations(actions, 2):
                if self._shortcuts_conflict(first, second):
                    conflicts.setdefault(first, []).append(second)
                    conflicts.setdefault(second, []).append(first)

        # Update each editor's conflict state
        for aid, editor in self._shortcut_widgets.editors.items():
            conflicting_ids = conflicts.get(aid, [])
            has_conflict = bool(conflicting_ids)
            conflict_label = self._shortcut_widgets.conflict_labels[aid]

            conflict_label.setText("⚠" if has_conflict else "")
            target_style = CONFLICT_STYLE if has_conflict else NORMAL_STYLE
            if editor.styleSheet() != target_style:
                editor.setStyleSheet(target_style)

            # Update tooltip to show what it conflicts with
            if has_conflict:
                conflict_label.setToolTip(
                    f"Conflicts with: {
                        ', '.join(ShortcutManager.definitions[other_aid].label for other_aid in conflicting_ids)
                    }"
                )

    def _shortcuts_conflict(self, first: str, second: str) -> bool:
        def is_scoped_plugin_shortcut(aid: str) -> bool:
            return (
                aid.split(".", maxsplit=1)[0] in self._plugin_names
                and ShortcutManager.get_hierarchy(aid)
                <= ShortcutManager.SCOPE_HIERARCHY[Qt.ShortcutContext.WidgetWithChildrenShortcut]
            )

        # Shortcuts outside plugin widget scopes are always considered conflicting with each other
        if not (is_scoped_plugin_shortcut(first) or is_scoped_plugin_shortcut(second)):
            return True

        # Plugin shortcuts with a reduced scope only conflict when both can be active for the same focused widget
        return ShortcutManager.scopes_overlap(first, second)

    @cachedproperty
    def _default_shortcuts(self) -> dict[str, QKeySequence]:
        return {aid: d.default_key for aid, d in ShortcutManager.definitions.items()}

    @cachedproperty
    def _plugin_names(self) -> dict[str, str]:
        from ..plugins.manager import PluginManager

        return {plugin.identifier: plugin.display_name for plugin in PluginManager.all_plugins}

    @classproperty.cached
    @classmethod
    def _core_global_settings(cls) -> list[SettingEntry]:
        return extract_settings(GlobalSettings)

    @classproperty.cached
    @classmethod
    def _core_local_settings(cls) -> list[SettingEntry]:
        return extract_settings(LocalSettings)

    def _reset_shortcut(self, aid: str) -> None:
        self._updating_shortcuts_ui = True
        try:
            self._shortcut_widgets.is_custom_flags[aid] = False
            default_key = self._default_shortcuts.get(aid, QKeySequence())
            translated = KeyboardLayoutMapper.translate_qwerty_to_active(default_key)
            self._shortcut_widgets.editors[aid].setKeySequence(translated)
        finally:
            self._updating_shortcuts_ui = False


def _validate_plugin_entries(plugins: dict[str, Any], scope: Literal["global", "local"]) -> None:
    from ..plugins.manager import PluginManager

    for plugin in PluginManager.all_plugins:
        if (model := getattr(plugin, f"{scope}_settings_model", None)) is None or plugin.identifier not in plugins:
            continue
        plugins[plugin.identifier] = model.model_validate(plugins[plugin.identifier])
