from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from copy import copy
from datetime import timedelta
from enum import IntEnum
from typing import Any, Self, override

from jetpytools import cachedproperty
from PySide6.QtCore import (
    QAbstractItemModel,
    QEvent,
    QModelIndex,
    QPersistentModelIndex,
    QRect,
    QSize,
    Qt,
    QTime,
    Signal,
    Slot,
)
from PySide6.QtGui import QAction, QColor, QCursor, QPainter, QPalette, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QColorDialog,
    QLineEdit,
    QMessageBox,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QWidget,
)

from vsview.api import (
    AbstractTableModel,
    FrameEdit,
    IconName,
    NoCurrentVideoOutputError,
    NonClosingMenu,
    PluginAPI,
    Time,
    TimeEdit,
    VideoOutputProxy,
    load_icon,
)

from .models import AbstractRange, RangeFrame, RangeTime, SceneRow

ROLE_CHECK_STATE = Qt.ItemDataRole.UserRole + 10
EMPTY_MODEL_INDEX = QModelIndex()


class HeaderIntEnum(IntEnum):
    header_name: str

    def __new__(cls, value: int, header_name: str = "") -> Self:
        obj = int.__new__(cls, value)
        obj._value_ = value
        obj.header_name = header_name
        return obj


class Col(HeaderIntEnum):
    COLOR = 0, "Color"
    NAME = 1, "Name"
    OUTPUTS = 2, "Outputs"
    DISPLAY = 3, "Display"
    DELETE = 4, ""


class SceneTableModel(AbstractTableModel):
    """Table model for scene rows (Color | Name | Outputs | Display | Delete)."""

    SceneRowRole = Qt.ItemDataRole.UserRole + 1
    scenesModified = Signal()
    sceneRemoved = Signal(SceneRow)
    sceneDisplayModified = Signal(SceneRow)
    sceneColorModified = Signal(SceneRow)
    sceneCheckOutputsModified = Signal(SceneRow)

    def __init__(self, output_map: dict[int, str], parent: QWidget) -> None:
        super().__init__(parent)
        self.scenes = list[SceneRow]()
        self.output_map = output_map

    @override
    def rowCount(self, parent: QModelIndex | QPersistentModelIndex = EMPTY_MODEL_INDEX) -> int:
        return len(self.scenes)

    @override
    def columnCount(self, parent: QModelIndex | QPersistentModelIndex = EMPTY_MODEL_INDEX) -> int:
        return len(Col)

    @override
    def data(self, index: QModelIndex | QPersistentModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or not (0 <= index.row() < len(self.scenes)):
            return None

        scene = self.scenes[index.row()]
        col = Col(index.column())

        match role:
            case Qt.ItemDataRole.DisplayRole:
                if col == Col.NAME:
                    return scene.name
                if col == Col.OUTPUTS:
                    return (
                        "All Outputs"
                        if not scene.checked_outputs
                        else ", ".join(
                            self.output_map.get(idx, f"Output {idx}") for idx in sorted(scene.checked_outputs)
                        )
                    )

            case Qt.ItemDataRole.EditRole if col == Col.NAME:
                return scene.name

            case Qt.ItemDataRole.DecorationRole if col == Col.COLOR:
                return scene.color

            # NOTE: We intentionally ignore Qt.ItemDataRole.CheckStateRole
            # for the Display column because we draw it manually

            case _ if role == ROLE_CHECK_STATE and col == Col.DISPLAY:
                return Qt.CheckState.Checked if scene.display else Qt.CheckState.Unchecked

            case Qt.ItemDataRole.ToolTipRole if scene.read_only and col in (Col.NAME, Col.DELETE):
                return "Defined by the script. Click the lock or right-click → Duplicate to get an editable copy."

            case Qt.ItemDataRole.TextAlignmentRole:
                if col == Col.DISPLAY:
                    return Qt.AlignmentFlag.AlignCenter
                if col == Col.DELETE:
                    return Qt.AlignmentFlag.AlignCenter

                return Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter

            case self.SceneRowRole:
                return scene

        return None

    @override
    def setData(
        self, index: QModelIndex | QPersistentModelIndex, value: Any, role: int = Qt.ItemDataRole.EditRole
    ) -> bool:
        if not index.isValid() or not (0 <= index.row() < len(self.scenes)):
            return False

        scene = self.scenes[index.row()]
        col = Col(index.column())

        if scene.read_only and col in (Col.NAME, Col.COLOR):
            return False

        match role:
            case Qt.ItemDataRole.EditRole if col == Col.NAME:
                scene.name = str(value)

            case _ if role == ROLE_CHECK_STATE and col == Col.DISPLAY:
                scene.display = value == Qt.CheckState.Checked.value
                self.sceneDisplayModified.emit(scene)

            case Qt.ItemDataRole.DecorationRole if col == Col.COLOR and isinstance(value, QColor):
                scene.color = value
                self.sceneColorModified.emit(scene)

            case Qt.ItemDataRole.UserRole if col == Col.OUTPUTS and isinstance(value, set):
                scene.checked_outputs = value
                self.sceneCheckOutputsModified.emit(scene)

            case _:
                return False

        self.dataChanged.emit(index, index)
        self.scenesModified.emit()
        return True

    @override
    def flags(self, index: QModelIndex | QPersistentModelIndex) -> Qt.ItemFlag:
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags

        base = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable

        if Col(index.column()) == Col.NAME and not self.scenes[index.row()].read_only:
            return base | Qt.ItemFlag.ItemIsEditable

        return base

    @override
    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        return (
            Col(section).header_name
            if (
                orientation == Qt.Orientation.Horizontal
                and role == Qt.ItemDataRole.DisplayRole
                and 0 <= section < len(Col)
            )
            else None
        )

    def add_scene(self, scene: SceneRow | Sequence[SceneRow], emit_signal: bool = True) -> QModelIndex:
        return self.insert_scenes(len(self.scenes), scene, emit_signal)

    def insert_scenes(self, row: int, scene: SceneRow | Sequence[SceneRow], emit_signal: bool = True) -> QModelIndex:
        scenes = [scene] if isinstance(scene, SceneRow) else list(scene)

        if not scenes:
            return QModelIndex()

        with self.insert_rows(row, row + len(scenes) - 1):
            self.scenes[row:row] = scenes

        if emit_signal:
            self.scenesModified.emit()
        return self.index(row, 0)

    def remove_scene(self, row: int | Sequence[int], emit_signal: bool = True) -> None:
        rows = [row] if isinstance(row, int) else sorted(set(row), reverse=True)

        removed_scenes = list[SceneRow]()
        for r in rows:
            if 0 <= r < len(self.scenes):
                with self.remove_rows(r, r):
                    removed_scenes.append(self.scenes.pop(r))

        for scene in removed_scenes:
            self.sceneRemoved.emit(scene)

        if removed_scenes and emit_signal:
            self.scenesModified.emit()


class SceneTableDelegate(QStyledItemDelegate):
    SWATCH_SIZE = 16
    DELETE_ICON_SIZE = QSize(16, 16)

    colorChosen = Signal(QModelIndex)
    duplicateRequested = Signal(SceneRow)

    def __init__(self, outputs_map: dict[int, str], parent: QWidget) -> None:
        super().__init__(parent)
        self.output_map = outputs_map

    @cachedproperty
    def delete_pixmap(self) -> QPixmap:
        return load_icon(IconName.X_CIRCLE, self.DELETE_ICON_SIZE, QColor("#e74c3c"))

    @cachedproperty
    def lock_pixmap(self) -> QPixmap:
        return load_icon(
            IconName.LOCK,
            self.DELETE_ICON_SIZE,
            QApplication.palette().color(QPalette.ColorRole.PlaceholderText),
        )

    @override
    def initStyleOption(self, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex) -> None:
        super().initStyleOption(option, index)
        option.state &= ~QStyle.StateFlag.State_HasFocus

    @override
    def paint(
        self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex
    ) -> None:
        self.initStyleOption(option, index)

        # Background
        painter.save()
        if option.state & QStyle.StateFlag.State_Selected:
            painter.fillRect(option.rect, option.palette.highlight())
        elif isinstance(bg := index.data(Qt.ItemDataRole.BackgroundRole), QColor):
            painter.fillRect(option.rect, bg)
        painter.restore()

        # Content drawing per column
        match Col(index.column()):
            case Col.COLOR:
                self._paint_color(painter, option, index)
            case Col.NAME | Col.OUTPUTS:
                self._paint_text(painter, option, index)
            case Col.DISPLAY:
                self._paint_checkbox(painter, option, index)
            case Col.DELETE:
                self._paint_delete(painter, option, index)

    def _paint_text(
        self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex
    ) -> None:
        if not (text := option.text):
            return

        painter.save()
        color_role = (
            option.palette.highlightedText()
            if option.state & QStyle.StateFlag.State_Selected
            else option.palette.text()
        )
        painter.setPen(color_role.color())

        alignment = index.data(Qt.ItemDataRole.TextAlignmentRole) or (
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        painter.drawText(option.rect.adjusted(4, 0, -4, 0), alignment, text)
        painter.restore()

    def _paint_color(
        self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex
    ) -> None:
        if isinstance(color := index.data(Qt.ItemDataRole.DecorationRole), QColor):
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setBrush(color)
            painter.setPen(QColor("#555"))
            painter.drawRoundedRect(self._center_rect(option.rect, self.SWATCH_SIZE), 3, 3)
            painter.restore()

    def _paint_checkbox(
        self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex
    ) -> None:
        style = option.widget.style() if option.widget else QApplication.style()
        check_opt = QStyleOptionViewItem(option)

        is_checked = index.data(ROLE_CHECK_STATE) == Qt.CheckState.Checked
        check_opt.state |= QStyle.StateFlag.State_Enabled | (
            QStyle.StateFlag.State_On if is_checked else QStyle.StateFlag.State_Off
        )

        size = max(style.pixelMetric(QStyle.PixelMetric.PM_IndicatorWidth, option, option.widget), 14)
        check_opt.rect = self._center_rect(option.rect, size)

        style.drawPrimitive(QStyle.PrimitiveElement.PE_IndicatorItemViewItemCheck, check_opt, painter, option.widget)

    def _paint_delete(
        self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex
    ) -> None:
        scene = index.data(SceneTableModel.SceneRowRole)
        pm = self.lock_pixmap if isinstance(scene, SceneRow) and scene.read_only else self.delete_pixmap
        painter.drawPixmap(self._center_rect(option.rect, self.DELETE_ICON_SIZE.width()).topLeft(), pm)

    @override
    def editorEvent(
        self,
        event: QEvent,
        model: QAbstractItemModel,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> bool:
        read_only = isinstance(scene := index.data(SceneTableModel.SceneRowRole), SceneRow) and scene.read_only

        match Col(index.column()), event.type():
            case Col.DELETE, QEvent.Type.MouseButtonPress if read_only:
                self.duplicateRequested.emit(scene)
                return True

            case Col.COLOR | Col.DELETE, _ if read_only:
                return True

            case Col.DISPLAY, QEvent.Type.MouseButtonPress | QEvent.Type.MouseButtonDblClick:
                new_state = (
                    Qt.CheckState.Unchecked.value
                    if index.data(ROLE_CHECK_STATE) == Qt.CheckState.Checked
                    else Qt.CheckState.Checked.value
                )
                model.setData(index, new_state, ROLE_CHECK_STATE)
                return True

            case Col.DELETE, QEvent.Type.MouseButtonPress | QEvent.Type.MouseButtonDblClick:
                if isinstance(model, SceneTableModel):
                    row = QPersistentModelIndex(index)
                    if (
                        confirm_scene_removal(option.widget, [index.data(SceneTableModel.SceneRowRole)])
                        and row.isValid()
                    ):
                        model.remove_scene(row.row())
                return True

            case Col.DISPLAY | Col.DELETE, QEvent.Type.MouseButtonRelease:
                return True

            case Col.COLOR, QEvent.Type.MouseButtonRelease:
                chosen = QColorDialog.getColor(index.data(Qt.ItemDataRole.DecorationRole), option.widget, "Scene Color")

                if chosen.isValid():
                    model.setData(index, chosen, Qt.ItemDataRole.DecorationRole)
                    self.colorChosen.emit(index)

                return True

            case Col.OUTPUTS, QEvent.Type.MouseButtonRelease:
                self._open_outputs_menu(index, option.widget)
                return True

        return super().editorEvent(event, model, option, index)

    @override
    def createEditor(
        self,
        parent: QWidget,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> QWidget:
        return QLineEdit(parent) if Col(index.column()) == Col.NAME else super().createEditor(parent, option, index)

    @override
    def setEditorData(self, editor: QWidget, index: QModelIndex | QPersistentModelIndex) -> None:
        if Col(index.column()) == Col.NAME and isinstance(editor, QLineEdit):
            value = index.data(Qt.ItemDataRole.EditRole)
            editor.setText(str(value) if value else "")
            editor.selectAll()
            return

        super().setEditorData(editor, index)

    @override
    def setModelData(
        self,
        editor: QWidget,
        model: QAbstractItemModel,
        index: QModelIndex | QPersistentModelIndex,
    ) -> None:
        if Col(index.column()) == Col.NAME and isinstance(editor, QLineEdit):
            model.setData(index, editor.text(), Qt.ItemDataRole.EditRole)
            return

        super().setModelData(editor, model, index)

    @staticmethod
    def _center_rect(cell_rect: QRect, size: int) -> QRect:
        # Center a square rect of `size` inside `cell_rect`
        return QRect(
            cell_rect.x() + (cell_rect.width() - size) // 2,
            cell_rect.y() + (cell_rect.height() - size) // 2,
            size,
            size,
        )

    def _open_outputs_menu(self, index: QModelIndex | QPersistentModelIndex, widget: QWidget | None) -> None:
        if not widget or not isinstance(scene := index.data(SceneTableModel.SceneRowRole), SceneRow):
            return

        menu = NonClosingMenu(widget)
        all_action = menu.addAction("All Outputs")
        all_action.setCheckable(True)
        menu.addSeparator()

        # Track explicitly created output actions to avoid messy loop filtering later
        output_actions = list[QAction]()
        for vsindex, vs_name in self.output_map.items():
            action = menu.addAction(vs_name)
            action.setCheckable(True)
            action.setData(vsindex)
            action.setChecked(vsindex in scene.checked_outputs)
            output_actions.append(action)

        all_action.setChecked(not scene.checked_outputs)

        # Connect signals
        all_action.toggled.connect(lambda checked: self._on_all_action_toggle(checked, output_actions))

        for act in output_actions:
            act.toggled.connect(lambda checked: all_action.setChecked(False) if checked else None)

        # Block and show menu
        menu.exec(QCursor.pos())

        # Collect results
        new_checked = set() if all_action.isChecked() else {a.data() for a in output_actions if a.isChecked()}

        if index.model():
            index.model().setData(index, new_checked, Qt.ItemDataRole.UserRole)

        menu.deleteLater()

    def _on_all_action_toggle(self, checked: bool, output_actions: list[QAction]) -> None:
        if checked:
            for action in output_actions:
                action.setChecked(False)


class RangeCol(HeaderIntEnum):
    START_FRAME = 0, "Start Frame"
    END_FRAME = 1, "End Frame"
    START_TIME = 2, "Start Time"
    END_TIME = 3, "End Time"
    LABEL = 4, "Label"


class RangeTableModel(AbstractTableModel):
    RangeRole = Qt.ItemDataRole.UserRole + 1
    SceneRowRole = Qt.ItemDataRole.UserRole + 2
    rangesModified = Signal()
    rangeDataModified = Signal(AbstractRange, SceneRow)

    def __init__(self, parent: QWidget, api: PluginAPI, is_exclusive: Callable[[], bool]) -> None:
        super().__init__(parent)
        self._data = list[tuple[RangeFrame | RangeTime, SceneRow]]()
        self.api = api
        self._is_exclusive = is_exclusive
        self._sort_column = -1
        self._sort_order = Qt.SortOrder.AscendingOrder

        self.api.register_on_destroy(lambda: cachedproperty.clear_cache(self))

    @override
    def rowCount(self, parent: QModelIndex | QPersistentModelIndex = EMPTY_MODEL_INDEX) -> int:
        return len(self._data)

    @override
    def columnCount(self, parent: QModelIndex | QPersistentModelIndex = EMPTY_MODEL_INDEX) -> int:
        return len(RangeCol)

    @override
    def data(self, index: QModelIndex | QPersistentModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or not (0 <= index.row() < len(self._data)):
            return None

        range_item, scene = self._data[index.row()]
        col = RangeCol(index.column())

        match role:
            case Qt.ItemDataRole.DisplayRole:
                if col == RangeCol.LABEL:
                    return range_item.label

                if (v := self.current_voutput) is None:
                    return None

                match col:
                    case RangeCol.START_FRAME:
                        return str(range_item.as_frames(v)[0])
                    case RangeCol.END_FRAME:
                        return str(range_item.as_frames(v)[1] + self.end_offset)
                    case RangeCol.START_TIME:
                        return range_item.as_times(v)[0].to_ts("{H:02d}:{M:02d}:{S:02d}.{ms:03d}")
                    case RangeCol.END_TIME:
                        return range_item.as_times(v)[1].to_ts("{H:02d}:{M:02d}:{S:02d}.{ms:03d}")

            case Qt.ItemDataRole.EditRole:
                if col == RangeCol.LABEL:
                    return range_item.label

                if (v := self.current_voutput) is None:
                    return None

                match col:
                    case RangeCol.START_FRAME:
                        return range_item.as_frames(v)[0]
                    case RangeCol.END_FRAME:
                        return range_item.as_frames(v)[1] + self.end_offset
                    case RangeCol.START_TIME:
                        return range_item.as_times(v)[0]
                    case RangeCol.END_TIME:
                        return range_item.as_times(v)[1]

            case Qt.ItemDataRole.BackgroundRole:
                color = copy(scene.color)
                color.setAlphaF(color.alphaF() * 0.25)
                return color

            case Qt.ItemDataRole.TextAlignmentRole:
                return (
                    Qt.AlignmentFlag.AlignCenter
                    if col != RangeCol.LABEL
                    else Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
                )

            case self.RangeRole:
                return range_item

            case self.SceneRowRole:
                return scene

        return None

    @override
    def setData(
        self,
        index: QModelIndex | QPersistentModelIndex,
        value: Any,
        role: int = Qt.ItemDataRole.EditRole,
    ) -> bool:
        if not index.isValid() or not (0 <= index.row() < len(self._data)):
            return False

        range_item, scene_row = self._data[index.row()]
        col = RangeCol(index.column())

        if scene_row.read_only or (v := self.current_voutput) is None:
            return False

        if role == Qt.ItemDataRole.EditRole:
            match col:
                case RangeCol.LABEL:
                    range_item.label = str(value)
                case RangeCol.START_FRAME:
                    range_item.from_frames(int(value), None, v)
                case RangeCol.END_FRAME:
                    range_item.from_frames(None, int(value) - self.end_offset, v)
                case RangeCol.START_TIME:
                    range_item.from_times(Time.from_qtime(value), None, v)
                case RangeCol.END_TIME:
                    range_item.from_times(None, Time.from_qtime(value), v)

            if col in (RangeCol.START_FRAME, RangeCol.START_TIME):
                self.dataChanged.emit(
                    self.index(index.row(), RangeCol.START_FRAME), self.index(index.row(), RangeCol.START_TIME)
                )
            elif col in (RangeCol.END_FRAME, RangeCol.END_TIME):
                self.dataChanged.emit(
                    self.index(index.row(), RangeCol.END_FRAME), self.index(index.row(), RangeCol.END_TIME)
                )
            self.rangeDataModified.emit(range_item, scene_row)
            self.rangesModified.emit()
            return True

        return False

    @override
    def flags(self, index: QModelIndex | QPersistentModelIndex) -> Qt.ItemFlag:
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags

        base = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable

        if 0 <= index.row() < len(self._data) and self._data[index.row()][1].read_only:
            return base

        return base | Qt.ItemFlag.ItemIsEditable

    @override
    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if role != Qt.ItemDataRole.DisplayRole:
            return None

        if orientation == Qt.Orientation.Horizontal and 0 <= section < len(RangeCol):
            return RangeCol(section).header_name

        if orientation == Qt.Orientation.Vertical:
            return str(section + 1)

        return None

    @property
    def ranges(self) -> list[tuple[RangeFrame | RangeTime, SceneRow]]:
        return self._data

    @property
    def end_offset(self) -> int:
        return self._is_exclusive()

    @property
    def current_voutput(self) -> VideoOutputProxy | None:
        try:
            return self.api.current_voutput
        except NoCurrentVideoOutputError:
            return None

    @override
    def sort(self, column: int, order: Qt.SortOrder = Qt.SortOrder.AscendingOrder) -> None:
        self._sort_column = column
        self._sort_order = order
        self._apply_sort()

    @Slot()
    def refresh(self) -> None:
        if self._data:
            self.dataChanged.emit(self.index(0, 0), self.index(len(self._data) - 1, len(RangeCol) - 1))

    def set_scenes(self, scenes: list[SceneRow]) -> None:
        with self.reset_model():
            self._data.clear()

            for scene in scenes:
                for r in scene.ranges:
                    self._data.append((r, scene))

            if self._sort_column >= 0:
                self._data.sort(key=self._sort_key, reverse=self._sort_order == Qt.SortOrder.DescendingOrder)

    def add_range(self, range_item: RangeFrame | RangeTime, scene: SceneRow) -> None:
        row = len(self._data)

        with self.insert_rows(row):
            scene.ranges.append(range_item)  # pyrefly: ignore[bad-argument-type]
            self._data.append((range_item, scene))

        self.rangesModified.emit()

    def remove_ranges(
        self, indexes: Iterable[QModelIndex | QPersistentModelIndex]
    ) -> list[tuple[RangeFrame | RangeTime, SceneRow]]:
        """Remove the rows of `indexes`, except the ranges of read-only scenes, and return the removed ranges."""
        rows = sorted(
            {row for idx in indexes if 0 <= (row := idx.row()) < len(self._data) and not self._data[row][1].read_only},
            reverse=True,
        )
        removed = list[tuple[RangeFrame | RangeTime, SceneRow]]()

        # Rows are removed by runs of adjacent rows, from the bottom, so the rows above keep their index
        i = 0
        while i < len(rows):
            last = rows[i]
            while i + 1 < len(rows) and rows[i + 1] == rows[i] - 1:
                i += 1
            first = rows[i]
            i += 1

            with self.remove_rows(first, last):
                removed.extend(self._data[first : last + 1])
                del self._data[first : last + 1]

        if not removed:
            return removed

        removed_ids = {id(range_item) for range_item, _ in removed}
        for scene in {id(scene): scene for _, scene in removed}.values():
            scene.ranges = [r for r in scene.ranges if id(r) not in removed_ids]

        self.rangesModified.emit()
        return removed

    def _sort_key(self, item: tuple[RangeFrame | RangeTime, SceneRow]) -> Any:
        range_item, _ = item

        if (v := self.current_voutput) is None:
            return None

        match RangeCol(self._sort_column):
            case RangeCol.START_FRAME | RangeCol.START_TIME:
                return range_item.as_frames(v)[0]
            case RangeCol.END_FRAME | RangeCol.END_TIME:
                return range_item.as_frames(v)[1]
            case RangeCol.LABEL:
                return range_item.label.lower()

    def _apply_sort(self) -> None:
        if self._sort_column < 0 or not self._data:
            return

        self.layoutAboutToBeChanged.emit()

        old_rows = sorted(
            range(len(self._data)),
            key=lambda row: self._sort_key(self._data[row]),
            reverse=self._sort_order == Qt.SortOrder.DescendingOrder,
        )
        new_row_of = {old_row: new_row for new_row, old_row in enumerate(old_rows)}
        self._data[:] = [self._data[row] for row in old_rows]

        old_indexes = self.persistentIndexList()
        self.changePersistentIndexList(
            old_indexes, [self.index(new_row_of[idx.row()], idx.column()) for idx in old_indexes]
        )

        self.layoutChanged.emit()


class RangeTableDelegate(QStyledItemDelegate):
    SHOWN_FRAME = "shownFrame"

    @override
    def createEditor(
        self,
        parent: QWidget,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> QWidget:
        col = RangeCol(index.column())

        match col:
            case RangeCol.START_FRAME | RangeCol.END_FRAME:
                editor = FrameEdit(parent)
                editor.setButtonSymbols(FrameEdit.ButtonSymbols.NoButtons)

                if isinstance(model := index.model(), RangeTableModel) and (v := model.current_voutput):
                    offset = model.end_offset if col == RangeCol.END_FRAME else 0
                    editor.setMinimum(offset)
                    editor.setMaximum(v.vs_output.clip.num_frames - 1 + offset)

            case RangeCol.START_TIME | RangeCol.END_TIME:
                editor = TimeEdit(parent)

            case RangeCol.LABEL:
                editor = QLineEdit(parent)

        editor.setAutoFillBackground(True)
        return editor

    @override
    def setEditorData(self, editor: QWidget, index: QModelIndex | QPersistentModelIndex) -> None:
        col = RangeCol(index.column())
        value = index.data(Qt.ItemDataRole.EditRole)

        match col:
            case RangeCol.START_FRAME | RangeCol.END_FRAME:
                if isinstance(editor, FrameEdit):
                    editor.setValue(int(value))
                    editor.setProperty(RangeTableDelegate.SHOWN_FRAME, editor.value())
                    return

            case RangeCol.START_TIME | RangeCol.END_TIME:
                if isinstance(editor, TimeEdit) and isinstance(value, timedelta):
                    if isinstance(value, Time):
                        editor.setTime(value.to_qtime())
                    else:
                        editor.setTime(QTime.fromMSecsSinceStartOfDay(int(value.total_seconds() * 1000)))
                    return

            case RangeCol.LABEL:
                if isinstance(editor, QLineEdit):
                    editor.setText(str(value))
                    return

        super().setEditorData(editor, index)

    @override
    def setModelData(
        self,
        editor: QWidget,
        model: QAbstractItemModel,
        index: QModelIndex | QPersistentModelIndex,
    ) -> None:
        match RangeCol(index.column()):
            case RangeCol.START_FRAME | RangeCol.END_FRAME:
                if isinstance(editor, FrameEdit):
                    if editor.value() != editor.property(RangeTableDelegate.SHOWN_FRAME):
                        model.setData(index, editor.value(), Qt.ItemDataRole.EditRole)
                    return

            case RangeCol.START_TIME | RangeCol.END_TIME:
                if isinstance(editor, TimeEdit):
                    model.setData(index, editor.time(), Qt.ItemDataRole.EditRole)
                    return

            case RangeCol.LABEL:
                if isinstance(editor, QLineEdit):
                    model.setData(index, editor.text(), Qt.ItemDataRole.EditRole)
                    return

        super().setModelData(editor, model, index)


def confirm_scene_removal(parent: QWidget | None, scenes: Sequence[SceneRow]) -> bool:
    if not (n_ranges := sum(len(scene.ranges) for scene in scenes)):
        return True

    if len(scenes) == 1:
        text = f'Delete the scene "{scenes[0].name}" and its {n_ranges} range(s)?'
    else:
        text = f"Delete {len(scenes)} scene(s) and their {n_ranges} range(s)?"

    answer = QMessageBox.question(
        parent,
        "Delete Scene?",
        text,
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.No,
    )
    return answer == QMessageBox.StandardButton.Yes
