import html
import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from functools import partial
from itertools import combinations
from logging import getLogger
from pathlib import Path
from typing import Any, Final, Literal, NamedTuple, Self, override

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
    QTimer,
    Signal,
    Slot,
)
from PySide6.QtGui import QAction, QColor, QFont, QIcon, QKeyEvent, QKeySequence, QPalette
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
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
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
from ..utils import stop_and_delete_timer
from ..views.components import Accordion, NonClosingMenu
from ..whats_this import format_whats_this
from ._search import FilterToken, SearchQuery, build_haystack, strip_whats_this_html, toggle_filter_token, values_equal
from .action import ActionDefinition
from .manager import SettingsManager
from .metadata import Checkbox, DoubleSpin, Dropdown, SecretWidgetMetadata, Spin, WidgetMetadataWithDependency
from .models import BaseSettings, GlobalSettings, LocalSettings, SettingEntry, ShortcutConfig, extract_settings
from .shortcuts import KeyboardLayoutMapper, ShortcutManager

# Style for shortcut editors with conflicts
# Must target internal QLineEdit since QKeySequenceEdit is a compound widget
CONFLICT_STYLE = "QKeySequenceEdit QLineEdit { border: 2px solid #e74c3c; }"
NORMAL_STYLE = ""

PLUGIN_PREFIX = "Plugin"
SEARCH_DEBOUNCE_MS: Final[int] = 120
TAB_BASE_LABELS: Final[tuple[str, str, str]] = ("Global", "Local", "Shortcuts")

logger = getLogger(__name__)


class SearchableRow(NamedTuple):
    form: QFormLayout
    widget: QWidget
    section: Accordion
    primary_haystack: str
    description_haystack: str = ""
    dynamic_haystack: Callable[[], str] | None = None
    is_modified: bool | Callable[[], bool] = False
    is_conflict: bool | Callable[[], bool] = False
    is_unbound: bool | Callable[[], bool] = False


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
    clearFilterRequested = Signal()

    def __init__(self, tab_name: str, parent: QWidget | None = None, *, is_shortcuts: bool = False) -> None:
        super().__init__(parent)
        self.tab_name = tab_name
        self._is_shortcuts = is_shortcuts
        self._sections = list[tuple[QTreeWidgetItem, Accordion]]()
        self._rows = list[SearchableRow]()
        self._saved_expanded: dict[Accordion, bool] | None = None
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

        self.empty_state = QWidget(self.container)
        empty_layout = QVBoxLayout(self.empty_state)
        empty_layout.setContentsMargins(16, 48, 16, 16)
        empty_layout.setSpacing(8)
        empty_layout.setAlignment(Qt.AlignmentFlag.AlignHCenter)

        empty_label = QLabel("No settings match the current filter.", self.empty_state)
        empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_label.setEnabled(False)
        empty_layout.addWidget(empty_label)

        self.clear_filter_button = QPushButton("Clear filter", self.empty_state)
        self.clear_filter_button.setAutoDefault(False)
        self.clear_filter_button.clicked.connect(self.clearFilterRequested)
        empty_layout.addWidget(self.clear_filter_button, alignment=Qt.AlignmentFlag.AlignHCenter)
        self.empty_state.setVisible(False)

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

    def register_row(self, row: SearchableRow) -> None:
        self._rows.append(row)

    def finalize(self) -> None:
        """Add stretch at the end to push sections to the top."""
        self.container_layout.addWidget(self.empty_state)
        self.container_layout.addStretch(1)
        if self._sections:
            self.tree.setCurrentItem(self._sections[0][0])

    def count_matches(self, query: SearchQuery) -> int:
        return (
            len(self._rows)
            if not query.narrows_results
            else sum(1 for row in self._rows if self._row_matches(row, query))
        )

    def apply_filter(self, query: SearchQuery) -> int:
        narrowing = query.narrows_results

        self.container.setUpdatesEnabled(False)
        try:
            if narrowing and self._saved_expanded is None:
                # Snapshot once per filter session so repeated keystrokes do not overwrite pre-filter collapse state
                self._saved_expanded = {section: section.header.isChecked() for _, section in self._sections}

            visible_sections = set[Accordion]()
            total_matches = 0
            for row in self._rows:
                matched = self._row_matches(row, query) if narrowing else True
                row.form.setRowVisible(row.widget, matched)
                if matched:
                    total_matches += 1
                    visible_sections.add(row.section)

            visible_items = set[QTreeWidgetItem]()
            for item, section in self._sections:
                visible = (not narrowing) or (section in visible_sections)
                section.setVisible(visible)
                if narrowing and visible:
                    section.set_expanded(True, animate=False)
                item.setHidden(not visible)
                if visible:
                    visible_items.add(item)

            if not narrowing and self._saved_expanded is not None:
                for section, was_expanded in self._saved_expanded.items():
                    section.set_expanded(was_expanded, animate=False)
                self._saved_expanded = None

            for i in range(self.tree.topLevelItemCount()):
                if (top := self.tree.topLevelItem(i)) is not None:
                    self._sync_tree_item_visibility(top, visible_items)

            current = self.tree.currentItem()
            if current is None or current.isHidden():
                first_visible = self._first_visible_tree_item()
                self._updating_tree = True
                try:
                    if first_visible is not None:
                        self.tree.setCurrentItem(first_visible)
                    elif (sel := self.tree.selectionModel()) is not None:
                        # Clear both selection and currentItem so a hidden item does not stay current after clearing
                        sel.clear()
                finally:
                    self._updating_tree = False

            if narrowing:
                self._updating_scroll = True
                try:
                    self.scroll_area.verticalScrollBar().setValue(0)
                finally:
                    self._updating_scroll = False

            self.empty_state.setVisible(narrowing and total_matches == 0)
            return total_matches
        finally:
            self.container.setUpdatesEnabled(True)

    def focus_first_visible_row(self) -> bool:
        # Flush layout geometry so ensureWidgetVisible sees rows that _apply_search just unhid
        self.container_layout.activate()
        for row in self._rows:
            # Use isHidden() rather than isVisible() because inactive tab pages have a hidden ancestor
            if row.section.isHidden() or row.widget.isHidden():
                continue
            # Compound setting widgets keep NoFocus on their wrapper and delegate focus via focusProxy
            target = row.widget.focusProxy() or row.widget
            if not target.isEnabled() or target.focusPolicy() == Qt.FocusPolicy.NoFocus:
                continue
            self.scroll_area.ensureWidgetVisible(row.widget)
            row.widget.setFocus()
            return True
        return False

    def _row_matches(self, row: SearchableRow, query: SearchQuery) -> bool:
        extra = row.dynamic_haystack() if row.dynamic_haystack is not None else ""
        return query.matches(
            row.primary_haystack,
            description_haystack=row.description_haystack,
            extra_haystack=extra,
            is_shortcut=self._is_shortcuts,
            is_modified=row.is_modified,
            is_conflict=row.is_conflict,
            is_unbound=row.is_unbound,
        )

    def _sync_tree_item_visibility(self, item: QTreeWidgetItem, visible_items: set[QTreeWidgetItem]) -> bool:
        # Post-order pass so containers ("Plugins") and parent plugin nodes stay visible if any child matches
        any_child_visible = False
        for i in range(item.childCount()):
            if (child := item.child(i)) is not None and self._sync_tree_item_visibility(child, visible_items):
                any_child_visible = True

        visible = any_child_visible or item in visible_items
        item.setHidden(not visible)
        return visible

    def _first_visible_descendant_section(self, item: QTreeWidgetItem) -> Accordion | None:
        section: Accordion | None = item.data(0, Qt.ItemDataRole.UserRole)
        if section is not None and not section.isHidden():
            return section

        for i in range(item.childCount()):
            if (
                (child := item.child(i)) is not None
                and not child.isHidden()
                and (found := self._first_visible_descendant_section(child)) is not None
            ):
                return found
        return None

    def _first_visible_tree_item(self) -> QTreeWidgetItem | None:
        return next((item for item, section in self._sections if not section.isHidden() and not item.isHidden()), None)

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
        if current is None or current.isHidden() or self._updating_tree:
            return

        section = self._first_visible_descendant_section(current)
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
            if section.isHidden():
                continue
            section_y = section.mapTo(viewport, QPoint(0, 0)).y()
            diff = abs(section_y - viewport_top)
            if section_y <= viewport_top + 50 and diff < min_diff:
                min_diff = diff
                closest_item = item

        if closest_item is None:
            closest_item = self._first_visible_tree_item()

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
        if event.type() == QEvent.Type.ShortcutOverride and isinstance(event, QKeyEvent):
            # Keep dialog shortcuts like Ctrl+F from hijacking key capture while editing a binding
            event.accept()
            return True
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
        self._shortcut_conflicts = set[str]()
        self._shortcuts_loaded = False
        self._loading_secret_widgets = set[QWidget]()
        self._wheel_filter = WheelEventFilter(self)
        self._updating_shortcuts_ui = False
        self._current_query = SearchQuery()
        self.shortcuts_tab: SettingsTab | None = None

        self._search_timer = QTimer(self, singleShot=True, interval=SEARCH_DEBOUNCE_MS)
        self._search_timer.timeout.connect(self._apply_search)
        # Stop on finished because WA_DeleteOnClose bypasses Python's deleteLater override and closed dialogs can linger
        self.finished.connect(self._search_timer.stop)

        self.setWindowTitle("Settings")
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, True)
        self.setMinimumSize(750, 550)
        self.resize(950, 650)

        self._setup_ui()
        self._load_settings_to_ui()
        self._wire_setting_dependencies()

        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)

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

    @override
    def deleteLater(self) -> None:
        stop_and_delete_timer(self._search_timer)
        self._global_widgets.clear()
        self._local_widgets.clear()
        self._shortcut_conflicts.clear()
        self._loading_secret_widgets.clear()
        super().deleteLater()

    @override
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if (
            watched is self.search_edit
            and event.type() == QEvent.Type.KeyPress
            and isinstance(event, QKeyEvent)
            and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
        ):
            self._apply_search()
            if isinstance(tab := self.tab_widget.currentWidget(), SettingsTab):
                tab.focus_first_visible_row()
            event.accept()
            return True
        return super().eventFilter(watched, event)

    @override
    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.matches(QKeySequence.StandardKey.Find) and not self._is_focus_widget_key_sequence_edit():
            self._focus_search()
            event.accept()
            return
        if (
            event.key() == Qt.Key.Key_Escape
            # Check live text too so pressing Esc during the debounce window clears search instead of closing the dialog
            and (bool(self.search_edit.text()) or self._current_query.is_active)
            and not self._is_focus_widget_key_sequence_edit()
        ):
            self._clear_search()
            event.accept()
            return
        super().keyPressEvent(event)

    def _setup_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 12)

        search_layout = QHBoxLayout()
        search_layout.setContentsMargins(12, 8, 12, 4)
        search_layout.setSpacing(6)

        self.search_edit = QLineEdit(
            self,
            placeholderText="Search settings... (@modified, @conflict, @unbound, @desc)",
            clearButtonEnabled=True,
        )
        self.search_edit.setWhatsThis(
            format_whats_this(
                "Filter settings across Global, Local, and Shortcuts tabs. "
                "Separate multiple terms with spaces, or use filter tokens such as "
                "<code>@modified</code>, <code>@conflict</code>, <code>@unbound</code>, and <code>@desc</code>.",
                title="Search Settings",
            )
        )
        search_icon_action = self.make_action(
            IconName.MAGNIFYING_GLASS,
            "Search settings",
            self.search_edit,
            icon_size=QSize(16, 16),
        )
        search_icon_action.triggered.connect(self._focus_search)
        self.search_edit.addAction(search_icon_action, QLineEdit.ActionPosition.LeadingPosition)
        self.search_edit.textChanged.connect(self._on_search_text_changed)
        self.search_edit.installEventFilter(self)
        search_layout.addWidget(self.search_edit, 1)

        self.filter_button = QToolButton(self)
        self.filter_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.filter_button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Minimum)
        self.filter_button.setText("Filters")
        self.filter_button.setToolTip("Toggle quick search filters")

        self.filter_menu = NonClosingMenu(self.filter_button)
        self._filter_actions = dict[FilterToken, QAction]()
        for spec in (
            (FilterToken.DESC, "Search descriptions (@desc)"),
            (FilterToken.MODIFIED, "Modified only (@modified)"),
            "Shortcuts",
            (FilterToken.CONFLICT, "Conflicts only (@conflict)"),
            (FilterToken.UNBOUND, "Unbound only (@unbound)"),
        ):
            if isinstance(spec, str):
                self.filter_menu.addSection(spec)
                continue
            token, label = spec
            action = self.filter_menu.addAction(label)
            action.setCheckable(True)
            action.toggled.connect(partial(self._on_filter_action_toggled, token))
            self._filter_actions[token] = action
        self.filter_menu.addSeparator()
        self._clear_search_action = self.filter_menu.addAction("Clear search")
        self._clear_search_action.setEnabled(False)
        self._clear_search_action.triggered.connect(self._clear_search)

        self.filter_button.setMenu(self.filter_menu)
        search_layout.addWidget(self.filter_button)
        layout.addLayout(search_layout)

        self.tab_widget = QTabWidget(self)
        layout.addWidget(self.tab_widget)

        self.global_tab = self._create_global_tab()
        self.global_tab.clearFilterRequested.connect(self._clear_search)
        self.local_tab = self._create_local_tab()
        self.local_tab.clearFilterRequested.connect(self._clear_search)
        self._shortcuts_placeholder = QWidget(self)

        self.tab_widget.addTab(self.global_tab, TAB_BASE_LABELS[0])
        self.tab_widget.addTab(self.local_tab, TAB_BASE_LABELS[1])
        self.tab_widget.addTab(self._shortcuts_placeholder, TAB_BASE_LABELS[2])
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
        self.search_edit.setFocus()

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
        with SettingsTab("Global", self) as tab:
            self._populate_settings_tab(tab, "global", self.global_settings_registry, self._global_widgets)
        return tab

    def _create_local_tab(self) -> SettingsTab:
        with SettingsTab("Local", self) as tab:
            if self._script_path:
                info_section = Accordion("Script", tab)
                form = info_section.add_form_layout()

                path_label = QLabel(str(self._script_path), self)
                path_label.setWordWrap(True)
                form.addRow("Path:", path_label)

                tab.add_section(info_section)
                tab.register_row(
                    SearchableRow(
                        form=form,
                        widget=path_label,
                        section=info_section,
                        primary_haystack=build_haystack("Script", "Path", str(self._script_path)),
                    )
                )

            self._populate_settings_tab(tab, "local", self.local_settings_registry, self._local_widgets)

        return tab

    def _create_shortcuts_tab(self) -> SettingsTab:
        self._shortcut_widgets = ShortcutWidgets()

        grouped_actions = dict[str, list[str]]()

        for aid in ShortcutManager.definitions:
            grouped_actions.setdefault(self._shortcut_group_name(aid), []).append(aid)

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

        with SettingsTab("Shortcuts", self, is_shortcuts=True) as tab:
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
                    row_widget.setFocusProxy(editor)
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

                    tab.register_row(
                        SearchableRow(
                            form,
                            row_widget,
                            shortcuts_section,
                            primary_haystack=self._shortcut_primary_haystack(aid, group_name, definition),
                            dynamic_haystack=lambda e=editor: self._key_seq_haystack(e.keySequence()),
                            is_modified=lambda a=aid: self._shortcut_widgets.is_custom_flags.get(a, False),
                            is_conflict=lambda a=aid: a in self._shortcut_conflicts,
                            is_unbound=lambda e=editor: e.keySequence().isEmpty(),
                        )
                    )

                tab.add_section(shortcuts_section)

        return tab

    def _populate_settings_tab(
        self,
        tab: SettingsTab,
        scope: Literal["global", "local"],
        registry: list[SettingEntry],
        widgets: dict[str, QWidget],
    ) -> None:
        sections = dict[str, tuple[Accordion, QFormLayout]]()

        for entry in registry:
            if entry.section not in sections:
                section = Accordion(entry.section, tab)
                form = section.add_form_layout()
                sections[entry.section] = (section, form)
                tab.add_section(section, whats_this=entry.section_whats_this)
            elif entry.section_whats_this and not sections[entry.section][0].whatsThis():
                tab.set_section_whats_this(sections[entry.section][0], entry.section_whats_this)

            section, form = sections[entry.section]

            try:
                widget = entry.metadata.create_widget(self)
            except Exception:
                logger.exception("Error creating the widget of the entry %s", entry)
                continue
            widgets[entry.key] = widget
            self._apply_wheel_filter(widget)

            form.addRow(f"{entry.metadata.label}:", widget)
            if entry.metadata.whats_this and (label := form.labelForField(widget)) is not None:
                label.setWhatsThis(entry.metadata.whats_this)

            tab.register_row(self._make_setting_row(scope, entry, section, form, widget))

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

            if FilterToken.MODIFIED in self._current_query.filters:
                # Re-evaluate @modified now that keyring secrets have loaded and left _loading_secret_widgets
                self._apply_search()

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
        if FilterToken.MODIFIED in self._current_query.filters:
            self._set_tab_count(0, self.global_tab.count_matches(self._current_query))
            if self._script_path is not None:
                self._set_tab_count(1, self.local_tab.count_matches(self._current_query))

        if self._shortcuts_loaded or self.tab_widget.widget(index) is not self._shortcuts_placeholder:
            return

        self._shortcuts_loaded = True
        self.tab_widget.setUpdatesEnabled(False)
        try:
            self.shortcuts_tab = self._create_shortcuts_tab()
            self.shortcuts_tab.clearFilterRequested.connect(self._clear_search)
            self._update_shortcut_conflicts()
            count = self.shortcuts_tab.apply_filter(self._current_query) if self._current_query.narrows_results else 0

            if (idx := self.tab_widget.indexOf(self._shortcuts_placeholder)) < 0:
                return

            whats_this = self.tab_widget.tabWhatsThis(idx)
            with QSignalBlocker(self.tab_widget):
                self.tab_widget.removeTab(idx)
                self._shortcuts_placeholder.deleteLater()
                self.tab_widget.insertTab(idx, self.shortcuts_tab, TAB_BASE_LABELS[2])
                self.tab_widget.setTabWhatsThis(idx, whats_this)
                self.tab_widget.setCurrentIndex(idx)
            self._set_tab_count(2, count)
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
        self._update_shortcut_conflicts()
        if self._current_query.narrows_results and self.shortcuts_tab is not None:
            self._set_tab_count(2, self.shortcuts_tab.count_matches(self._current_query))

    def _update_shortcut_conflicts(self) -> None:
        conflicts = self._find_shortcut_conflicts(
            (aid, editor.keySequence()) for aid, editor in self._shortcut_widgets.editors.items()
        )
        self._shortcut_conflicts = set(conflicts)

        for aid, editor in self._shortcut_widgets.editors.items():
            conflicting_ids = conflicts.get(aid, [])
            has_conflict = bool(conflicting_ids)
            conflict_label = self._shortcut_widgets.conflict_labels[aid]

            conflict_label.setText("⚠" if has_conflict else "")
            target_style = CONFLICT_STYLE if has_conflict else NORMAL_STYLE
            if editor.styleSheet() != target_style:
                editor.setStyleSheet(target_style)

            if has_conflict:
                conflict_label.setToolTip(
                    f"Conflicts with: {
                        ', '.join(ShortcutManager.definitions[other_aid].label for other_aid in conflicting_ids)
                    }"
                )

    def _find_shortcut_conflicts(self, keys: Iterable[tuple[str, QKeySequence]]) -> dict[str, list[str]]:
        key_to_actions = dict[str, list[str]]()
        for aid, seq in keys:
            if key := seq.toString():
                key_to_actions.setdefault(key, []).append(aid)

        conflicts = dict[str, list[str]]()
        for actions in key_to_actions.values():
            for first, second in combinations(actions, 2):
                if self._shortcuts_conflict(first, second):
                    conflicts.setdefault(first, []).append(second)
                    conflicts.setdefault(second, []).append(first)
        return conflicts

    def _make_setting_row(
        self,
        scope: Literal["global", "local"],
        entry: SettingEntry[Any],
        section: Accordion,
        form: QFormLayout,
        widget: QWidget,
    ) -> SearchableRow:
        extra_parts = list[str | None]([entry.section, entry.metadata.label, entry.key, entry.metadata.tooltip])
        if isinstance(entry.metadata, Checkbox):
            extra_parts.append(entry.metadata.text)
        elif isinstance(entry.metadata, Spin):
            extra_parts.extend((entry.metadata.suffix, entry.metadata.min_text, entry.metadata.max_text))
        elif isinstance(entry.metadata, DoubleSpin):
            extra_parts.append(entry.metadata.suffix)

        dynamic_haystack: Callable[[], str] | None = (
            partial(self._combobox_items_haystack, widget) if isinstance(widget, QComboBox) else None
        )
        return SearchableRow(
            form=form,
            widget=widget,
            section=section,
            primary_haystack=build_haystack(*extra_parts),
            description_haystack=strip_whats_this_html(entry.metadata.whats_this),
            dynamic_haystack=dynamic_haystack,
            is_modified=partial(self._is_setting_modified, scope, entry, widget),
        )

    def _is_setting_modified(
        self, scope: Literal["global", "local"], entry: SettingEntry[Any], widget: QWidget
    ) -> bool:
        if isinstance(entry.metadata, SecretWidgetMetadata):
            return widget not in self._loading_secret_widgets and entry.metadata.has_value(widget)

        stored = (
            SettingsManager.global_settings
            if scope == "global" or self._script_path is None
            else SettingsManager.get_local_settings(self._script_path)
        )
        if isinstance(entry.metadata, Dropdown) and isinstance(widget, QComboBox) and widget.currentIndex() == -1:
            # Unlisted values leave currentIndex == -1; compare against the preserved stored value instead
            try:
                current = stored.get_nested_value(entry.key)
            except (KeyError, AttributeError):
                return False
        else:
            try:
                current = entry.metadata.get_value(widget)
            except Exception:
                logger.debug(
                    "Treating %s as modified because its widget value failed to parse", entry.key, exc_info=True
                )
                return True

        defaults = self._default_global_settings if scope == "global" else self._default_local_settings
        try:
            default_value = defaults.get_nested_value(entry.key)
        except (KeyError, AttributeError):
            # Untyped plugins without a settings model have no schema defaults, so compare against their stored value
            try:
                default_value = stored.get_nested_value(entry.key)
            except (KeyError, AttributeError):
                return False

        try:
            normalized_default = entry.metadata.normalize_default(default_value)
        except Exception:
            logger.debug(
                "Falling back to raw default for %s because normalize_default failed",
                entry.key,
                exc_info=True,
            )
            normalized_default = default_value

        return not values_equal(current, normalized_default)

    def _shortcut_group_name(self, aid: str) -> str:
        first_component = aid.split(".", maxsplit=1)[0]
        if first_component in self._plugin_names:
            return f"{PLUGIN_PREFIX} - {self._plugin_names[first_component]}"
        return first_component.title()

    def _shortcut_primary_haystack(self, aid: str, group_name: str, definition: ActionDefinition) -> str:
        return build_haystack(group_name, definition.label, aid, self._key_seq_haystack(definition.default_key))

    def _is_focus_widget_key_sequence_edit(self) -> bool:
        widget = self.focusWidget()
        while widget is not None:
            if isinstance(widget, QKeySequenceEdit):
                return True
            widget = widget.parentWidget()
        return False

    @Slot(str)
    def _on_search_text_changed(self, text: str) -> None:
        self._sync_filter_controls(SearchQuery.parse(text))
        self._search_timer.start()

    def _on_filter_action_toggled(self, token: FilterToken, checked: bool) -> None:
        updated = toggle_filter_token(self.search_edit.text(), token, checked)
        with QSignalBlocker(self.search_edit):
            self.search_edit.setText(updated)
        self._apply_search()

    @Slot()
    def _clear_search(self) -> None:
        self.filter_menu.close()
        with QSignalBlocker(self.search_edit):
            self.search_edit.clear()
        self._apply_search()
        self.search_edit.setFocus()

    @Slot()
    def _focus_search(self) -> None:
        if self._is_focus_widget_key_sequence_edit():
            return
        self.search_edit.setFocus()
        self.search_edit.selectAll()

    def _sync_filter_controls(self, query: SearchQuery) -> None:
        for token, action in self._filter_actions.items():
            with QSignalBlocker(action):
                action.setChecked(token in query.filters)

        active_count = query.active_filter_count
        self.filter_button.setText(f"Filters ({active_count})" if active_count else "Filters")
        self._clear_search_action.setEnabled(query.is_active)

    @Slot()
    def _apply_search(self) -> None:
        def count_lazy_shortcuts(query: SearchQuery) -> int:
            # Compute Shortcuts tab badge counts directly from settings so the tab stays lazy until opened
            if not query.narrows_results:
                return len(ShortcutManager.definitions)

            settings = SettingsManager.global_settings
            keys = {aid: settings.get_key(aid) for aid in ShortcutManager.definitions}
            custom_ids = {cfg.action_id for cfg in settings.shortcuts if cfg.is_custom}
            conflicts = (
                set(self._find_shortcut_conflicts(keys.items()))
                if FilterToken.CONFLICT in query.filters
                else set[str]()
            )

            return sum(
                1
                for aid, definition in ShortcutManager.definitions.items()
                if query.matches(
                    self._shortcut_primary_haystack(aid, self._shortcut_group_name(aid), definition),
                    extra_haystack=self._key_seq_haystack(keys[aid]),
                    is_shortcut=True,
                    is_modified=aid in custom_ids,
                    is_conflict=aid in conflicts,
                    is_unbound=keys[aid].isEmpty(),
                )
            )

        self._search_timer.stop()
        query = SearchQuery.parse(self.search_edit.text())
        self._current_query = query
        self._sync_filter_controls(query)

        self._set_tab_count(0, self.global_tab.apply_filter(query))
        self._set_tab_count(1, self.local_tab.apply_filter(query) if self._script_path is not None else 0)
        shortcuts_count = (
            self.shortcuts_tab.apply_filter(query) if self.shortcuts_tab is not None else count_lazy_shortcuts(query)
        )
        self._set_tab_count(2, shortcuts_count)

    def _set_tab_count(self, index: int, count: int) -> None:
        base_label = TAB_BASE_LABELS[index]
        if self._current_query.narrows_results and self.tab_widget.isTabEnabled(index):
            self.tab_widget.setTabText(index, f"{base_label} ({count})")
        else:
            self.tab_widget.setTabText(index, base_label)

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

    def _reset_shortcut(self, aid: str) -> None:
        self._updating_shortcuts_ui = True
        try:
            self._shortcut_widgets.is_custom_flags[aid] = False
            default_key = self._default_shortcuts.get(aid, QKeySequence())
            translated = KeyboardLayoutMapper.translate_qwerty_to_active(default_key)
            self._shortcut_widgets.editors[aid].setKeySequence(translated)
        finally:
            self._updating_shortcuts_ui = False

        if self._current_query.narrows_results and self.shortcuts_tab is not None:
            # Refresh badge explicitly because setKeySequence emits no signal if the custom key already matched default
            self._set_tab_count(2, self.shortcuts_tab.count_matches(self._current_query))

    @cachedproperty
    def _default_global_settings(self) -> GlobalSettings:
        return self._build_default_settings(GlobalSettings, "global")

    @cachedproperty
    def _default_local_settings(self) -> LocalSettings:
        return self._build_default_settings(LocalSettings, "local")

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

    @staticmethod
    def _combobox_items_haystack(combo: QComboBox) -> str:
        return " ".join(combo.itemText(i) for i in range(combo.count())).casefold()

    @staticmethod
    def _key_seq_haystack(seq: QKeySequence) -> str:
        return build_haystack(
            seq.toString(QKeySequence.SequenceFormat.NativeText),
            seq.toString(QKeySequence.SequenceFormat.PortableText),
        )

    @staticmethod
    def _build_default_settings[S: BaseSettings](model_cls: type[S], scope: Literal["global", "local"]) -> S:
        from ..plugins.manager import PluginManager

        defaults = model_cls()
        for plugin in PluginManager.all_plugins:
            if (plugin_model := getattr(plugin, f"{scope}_settings_model", None)) is None:
                continue
            try:
                defaults.plugins[plugin.identifier] = plugin_model()
            except Exception:
                logger.debug("Skipping default settings for plugin %r", plugin.identifier, exc_info=True)
        return defaults


def _validate_plugin_entries(plugins: dict[str, Any], scope: Literal["global", "local"]) -> None:
    from ..plugins.manager import PluginManager

    for plugin in PluginManager.all_plugins:
        if (model := getattr(plugin, f"{scope}_settings_model", None)) is None or plugin.identifier not in plugins:
            continue
        plugins[plugin.identifier] = model.model_validate(plugins[plugin.identifier])
