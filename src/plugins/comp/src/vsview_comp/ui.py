from __future__ import annotations

import math
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import wait
from functools import partial
from logging import getLogger
from pathlib import Path
from threading import Condition, Event, Lock
from typing import Any, NamedTuple, Self, overload, override
from uuid import uuid4

import jinja2
import vsengine.video
from jetpytools import cachedproperty, clamp
from PySide6.QtCore import (
    QEvent,
    QObject,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    QThreadPool,
    Signal,
    Slot,
)
from PySide6.QtGui import (
    QBrush,
    QCursor,
    QHideEvent,
    QIcon,
    QImage,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPalette,
    QPen,
    QPixmap,
    QShowEvent,
    QSinglePointEvent,
    QWheelEvent,
)
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QCompleter,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLayoutItem,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QStyle,
    QStyleOptionFrame,
    QToolButton,
    QToolTip,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
    QWidgetItem,
)
from shiboken6 import Shiboken
from vapoursynth import VideoFrame, VideoNode
from vsengine import UnifiedFuture, get_loop
from vstools import core, get_prop

from vsview.api import (
    IconName,
    IconReloadMixin,
    LineEdit,
    NonClosingMenu,
    PluginAPI,
    TaskLane,
    Time,
    VideoOutputProxy,
    WidgetMetadata,
    format_whats_this,
    from_thread,
    loading_icon,
    run_in_loop,
    to_thread_in_lane,
    to_thread_scoped,
)

from .models import ExtractedOutput, FrameSourceProvider, TMDBTitle

logger = getLogger(__name__)


class MainCompWidget(QScrollArea):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFrameShape(QScrollArea.Shape.NoFrame)

        self.container = QWidget(self)
        self.container_layout = QVBoxLayout(self.container)
        self.container_layout.setContentsMargins(8, 8, 8, 8)
        self.container_layout.setSpacing(8)

        self.setWidget(self.container)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.finalize()

    def add_section(self, section: QWidget) -> None:
        self.container_layout.addWidget(section)

    def finalize(self) -> None:
        self.container_layout.addStretch(1)


class PaddedCheckBox(QWidget):
    toggled = Signal(bool)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("Include this output")

        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)

        self.checkbox = QCheckBox(self)
        self.checkbox.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.checkbox.toggled.connect(self.toggled.emit)
        layout.addWidget(self.checkbox)

    def setChecked(self, checked: bool) -> None:
        self.checkbox.setChecked(checked)

    def isChecked(self) -> bool:
        return self.checkbox.isChecked()

    @override
    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.checkbox.toggle()
            event.accept()
            return

        super().mouseReleaseEvent(event)


class OutputItemWidget(QWidget):
    inclusionChanged = Signal(bool)
    nameChanged = Signal(str)

    def __init__(self, vout: VideoOutputProxy, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.included = True
        self.vs_index = vout.vs_index
        self.vs_name = vout.vs_name
        self.num_frames = vout.vs_output.clip.num_frames
        self.duration = vout.info.total_duration

        layout = QHBoxLayout(self)
        layout.setContentsMargins(2, 1, 2, 1)

        self.checkbox = PaddedCheckBox(self)
        self.checkbox.setChecked(True)
        self.checkbox.toggled.connect(self._on_check)

        self.name_edit = QLineEdit(self.vs_name, self)
        self.name_edit.textChanged.connect(self._on_name)

        self.info_label = QLabel(f"{self.duration.to_ts('{H:01d}:{M:02d}:{S:02d}.{ms:03d}')} ({self.num_frames})", self)

        layout.addWidget(self.checkbox)
        layout.addWidget(self.name_edit)
        layout.addWidget(self.info_label)

    # Accept all clicks so they don't propagate to the menu and close it.
    @override
    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        event.accept()

    @Slot(bool)
    def _on_check(self, state: bool) -> None:
        self.included = state
        self.inclusionChanged.emit(state)

    @Slot(str)
    def _on_name(self, text: str) -> None:
        self.vs_name = text
        self.nameChanged.emit(text)


class OutputDropdown(QPushButton):
    outputsChanged = Signal()

    class Output(NamedTuple):
        vs_index: int
        label: str

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.items = list[OutputItemWidget]()
        self.total_outputs = 0
        self.shortest_dur_text = ""  # Set in init_load

        self.setMenu(NonClosingMenu(self))
        self.setStyleSheet("text-align: left; padding: 4px;")

    @property
    def included_outputs(self) -> list[Output]:
        return [OutputDropdown.Output(w.vs_index, w.vs_name) for w in self.items if w.included]

    def populate(self, voutputs: list[VideoOutputProxy]) -> None:
        self.menu().clear()
        self.items.clear()
        self.total_outputs = len(voutputs)

        for vout in voutputs:
            action = QWidgetAction(self.menu())
            action.setCheckable(True)

            widget = OutputItemWidget(vout, self.menu())
            action.setDefaultWidget(widget)
            self.menu().addAction(action)
            self.items.append(widget)

            widget.inclusionChanged.connect(self._update_text)
            widget.nameChanged.connect(self._update_text)

        self._update_text()

    @Slot()
    def _update_text(self) -> None:
        included = [w for w in self.items if w.included]

        if len(included) == self.total_outputs and self.total_outputs > 0:
            self.setText(f"All outputs{self.shortest_dur_text}")
        elif len(included) == 0:
            self.setText(f"No output{self.shortest_dur_text}")
        else:
            names = [w.vs_name for w in included]
            self.setText(f"{', '.join(names)}{self.shortest_dur_text}")

        self.outputsChanged.emit()


TIME_ROLE = Qt.ItemDataRole.UserRole


class ThumbnailItem(QListWidgetItem):
    def __init__(
        self,
        time: Time,
        frame: int,
        src_provider: FrameSourceProvider,
        pict_types: Mapping[int, str] | None = None,
    ) -> None:
        self.time = time
        self.frame = frame
        self.src_provider = src_provider
        self.thumbnails = dict[int, QPixmap]()
        self.pict_types = dict[int, str](pict_types or ())

        super().__init__(self._get_text("?"))

        self.setData(TIME_ROLE, time)
        self.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setIcon(loading_icon())
        self._update_tooltip("?")

    def update_display(self, idx: int, *, show_thumbnail: bool = True) -> None:
        pict_type = self.pict_types.get(idx, "?")
        self.setText(self._get_text(pict_type))
        self._update_tooltip(pict_type)

        if show_thumbnail and (pixmap := self.thumbnails.get(idx)) is not None:
            self.setIcon(pixmap)
        else:
            self.setIcon(loading_icon())

    def _update_tooltip(self, pict_type: str) -> None:
        base_text = f"{self.time.to_ts('{H:01d}:{M:02d}:{S:02d}.{ms:03d}')} ({self.frame})"
        if pict_type != "?":
            tooltip = f'{base_text} ({pict_type}) from "{self.src_provider}"'
        else:
            tooltip = f'{base_text} from "{self.src_provider}"'
        self.setToolTip(tooltip)

    def _get_text(self, pict_type: str) -> str:
        text = f"{self.time.to_ts('{H:01d}:{M:02d}:{S:02d}.{ms:03d}')} ({self.frame})"

        if pict_type != "?":
            text += f" ({pict_type})"

        return text


class FrameThumbnailList(QListWidget):
    ICON_SIZE = QSize(119, 67)

    listSizeChanged = Signal(int)  # delta
    thumbnailProgress = Signal(int, int)  # (pending, total)

    def __init__(
        self,
        api: PluginAPI,
        parent: QWidget | None = None,
        thumbnails_enabled: Callable[[], bool] = lambda: True,
    ) -> None:
        super().__init__(parent)
        self.api = api
        self._thumb_scope = api.env_scope.child("comp.thumbnails")
        self.included_outputs = list[VideoOutputProxy]()
        self._thumbnails_enabled = thumbnails_enabled
        self._active_vs_index: int | None = None
        self._render_generation = 0
        self._thumbnail_clips = dict[int, VideoNode]()
        self._clips_lock = Lock()
        self._max_thumbnail_tasks = max(1, QThreadPool.globalInstance().maxThreadCount() // 2)
        self._stop_thumbnails = Event()
        self._thumbnails_cond = Condition(Lock())
        self._queued_thumbnails = deque[tuple[ThumbnailItem, Time, VideoOutputProxy, int]]()
        self._queued_keys = set[tuple[int, int]]()
        self._inflight_keys = set[tuple[int, int]]()
        self._running_thumbnails = 0
        self._total_thumbnail_batch = 0

        self.setViewMode(QListWidget.ViewMode.IconMode)
        self.setFlow(QListWidget.Flow.LeftToRight)
        self.setWrapping(False)
        self.setIconSize(self.ICON_SIZE)
        self.setFixedHeight(125)
        self.setSpacing(4)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setStyleSheet("QListWidget { padding-right: 12px; }")

        self.setMovement(QListWidget.Movement.Static)
        self.setDragDropMode(QAbstractItemView.DragDropMode.NoDragDrop)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setResizeMode(QListWidget.ResizeMode.Adjust)

        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self.show_context_menu)

        self.api.register_on_destroy(self._on_environment_clear)

    @override
    def clear(self) -> None:
        self._active_vs_index = None
        self.cancel_queued_thumbnails()
        super().clear()

    @override
    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self.refresh_thumbnail_mode()

    @override
    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Delete:
            self.remove_selected()
            event.accept()
        else:
            super().keyPressEvent(event)

    @Slot()
    @Slot(bool)
    def add_item(
        self,
        frame: int | None = None,
        src_provider: FrameSourceProvider = FrameSourceProvider.MANUAL,
        pict_types: Mapping[int, str] | None = None,
    ) -> None:
        if frame is not None:
            time = self.api.current_voutput.frame_to_time(frame)
        else:
            time = self.api.current_time
            frame = self.api.current_frame

        # Reject duplicates
        for i in range(self.count()):
            if self.item(i).data(TIME_ROLE) == time:
                self.setCurrentRow(i)
                return

        self.add_items([(time, frame, src_provider, pict_types)])

    def add_items(self, entries: Sequence[tuple[Time, int, FrameSourceProvider, Mapping[int, str] | None]]) -> None:
        if not entries:
            return

        existing_times = {self.item(i).data(TIME_ROLE) for i in range(self.count())}
        show_thumbnail = self._thumbnails_enabled()
        active_idx = self._active_vs_index
        added = 0
        last_item: ThumbnailItem | None = None

        for time, frame, src_provider, pict_types in entries:
            if time in existing_times:
                continue
            existing_times.add(time)

            item = ThumbnailItem(time, frame, src_provider, pict_types)
            # Ensure the item has space for the icon before it's loaded
            item.setSizeHint(QSize(self.ICON_SIZE.width() + self.spacing() * 2, 92))

            if active_idx is not None:
                item.update_display(active_idx, show_thumbnail=show_thumbnail)

            insert_idx = self.count()
            for i in range(insert_idx):
                if self.item(i).data(TIME_ROLE) > time:
                    insert_idx = i
                    break

            self.insertItem(insert_idx, item)
            last_item = item
            added += 1

        if added == 0:
            return

        if last_item is not None:
            self.scrollToItem(last_item)

        self.listSizeChanged.emit(added)
        self._queue_missing_thumbnails()

    @Slot()
    def remove_selected(self) -> None:
        nb = len(self.selectedItems())

        for item in self.selectedItems():
            self.takeItem(self.row(item))

        self.listSizeChanged.emit(-nb)

    @Slot()
    def copy_timestamp(self) -> None:
        items = self.selectedItems()

        if len(items) == 1 and isinstance(item := items[0], ThumbnailItem):
            QApplication.clipboard().setText(item.time.to_ts())
            return

        timestamps = list[str]()
        for item in items:
            if not isinstance(item, ThumbnailItem):
                continue

            timestamps.append(item.time.to_ts())

        QApplication.clipboard().setText(str(timestamps))

    @Slot()
    def copy_frame_number(self) -> None:
        items = self.selectedItems()

        if len(items) == 1 and isinstance(item := items[0], ThumbnailItem):
            QApplication.clipboard().setText(str(item.frame))
            return

        frame_numbers = list[int]()
        for item in items:
            if not isinstance(item, ThumbnailItem):
                continue

            frame_numbers.append(item.frame)

        QApplication.clipboard().setText(str(frame_numbers))

    def get_data(self) -> list[tuple[Time, FrameSourceProvider]]:
        return [
            (it.time, it.src_provider) for i in range(self.count()) if isinstance(it := self.item(i), ThumbnailItem)
        ]

    def update_pict_types(self, extracted: Sequence[ExtractedOutput], voutputs: Sequence[VideoOutputProxy]) -> None:
        show_thumbnail = self._thumbnails_enabled()
        for i in range(self.count()):
            if not isinstance(it := self.item(i), ThumbnailItem):
                continue
            for out in extracted:
                if (vout := next((v for v in voutputs if v.vs_index == out.vs_index), None)) is None:
                    continue
                frame_no = vout.time_to_frame(it.time)
                if (pict_type := out.pict_types.get(frame_no)) is not None:
                    it.pict_types[out.vs_index] = pict_type
            if self._active_vs_index is not None:
                it.update_display(self._active_vs_index, show_thumbnail=show_thumbnail)

    def update_thumbnails(self, idx: int) -> None:
        self._active_vs_index = idx
        self.cancel_queued_thumbnails()

        show_thumbnail = self._thumbnails_enabled()
        for i in range(self.count()):
            if isinstance(it := self.item(i), ThumbnailItem):
                it.update_display(idx, show_thumbnail=show_thumbnail)

        self._queue_missing_thumbnails()

    def refresh_thumbnail_mode(self) -> None:
        if self._active_vs_index is None:
            return

        show_thumbnail = self._thumbnails_enabled()
        if not show_thumbnail:
            self.cancel_queued_thumbnails()

        for i in range(self.count()):
            if isinstance(it := self.item(i), ThumbnailItem):
                it.update_display(self._active_vs_index, show_thumbnail=show_thumbnail)

        if show_thumbnail:
            self._queue_missing_thumbnails()

    @Slot(QPoint)
    def show_context_menu(self, pos: QPoint) -> None:
        if not self.itemAt(pos):
            return

        menu = QMenu(self)
        count = len(self.selectedItems())
        plural = count > 1

        copy_timestamp_action = menu.addAction(f"Copy {count} timestamps" if plural else "Copy timestamp")
        copy_timestamp_action.triggered.connect(self.copy_timestamp)
        copy_frame_action = menu.addAction(f"Copy {count} frame numbers" if plural else "Copy frame number")
        copy_frame_action.triggered.connect(self.copy_frame_number)

        menu.addSeparator()

        remove_action = menu.addAction(f"Remove {count} frames" if plural else "Remove frame")
        remove_action.triggered.connect(self.remove_selected)

        menu.exec(self.mapToGlobal(pos))
        menu.deleteLater()

    def cancel_queued_thumbnails(self) -> None:
        with self._thumbnails_cond:
            self._render_generation += 1
            self._queued_thumbnails.clear()
            self._queued_keys.clear()
            self._total_thumbnail_batch = self._running_thumbnails
        self._schedule_thumbnails()

    def _get_thumbnail_clip(self, voutput: VideoOutputProxy) -> VideoNode:
        with self._clips_lock:
            if (cached := self._thumbnail_clips.get(voutput.vs_index)) is not None:
                return cached

        ar = voutput.vs_output.clip.width / voutput.vs_output.clip.height

        target_h = self.ICON_SIZE.height()
        target_w = round(target_h * ar)

        if target_w > self.ICON_SIZE.width():
            target_w = self.ICON_SIZE.width()
            target_h = round(target_w * 1 / ar)

        downscaled = core.resize.Bilinear(
            voutput.vs_output.clip,
            target_w,
            target_h,
            format=voutput.packer_sdr.format.vs,
        )
        packed = voutput.packer_sdr.to_rgb_packed(downscaled, alpha=None)

        with self._clips_lock:
            return self._thumbnail_clips.setdefault(voutput.vs_index, packed)

    def _queue_missing_thumbnails(self) -> None:
        if not self._thumbnails_enabled() or not self.isVisible() or self._active_vs_index is None:
            return

        voutput = next((v for v in self.included_outputs if v.vs_index == self._active_vs_index), None)
        if voutput is None:
            return

        enqueued = 0
        with self._thumbnails_cond:
            gen = self._render_generation
            for i in range(self.count()):
                if (not isinstance(it := self.item(i), ThumbnailItem)) or voutput.vs_index in it.thumbnails:
                    continue
                key = (id(it), voutput.vs_index)
                if key in self._queued_keys or key in self._inflight_keys:
                    continue
                self._queued_keys.add(key)
                self._queued_thumbnails.append((it, it.time, voutput, gen))
                enqueued += 1
            self._total_thumbnail_batch += enqueued

        if enqueued > 0:
            self._schedule_thumbnails()

    def _schedule_thumbnails(self) -> None:
        to_start = list[tuple[ThumbnailItem, Time, VideoOutputProxy, int]]()
        with self._thumbnails_cond:
            while self._queued_thumbnails and self._running_thumbnails < self._max_thumbnail_tasks:
                entry = self._queued_thumbnails.popleft()
                key = (id(entry[0]), entry[2].vs_index)
                self._queued_keys.discard(key)
                self._inflight_keys.add(key)
                self._running_thumbnails += 1
                to_start.append(entry)

            if not (pending := len(self._queued_thumbnails) + self._running_thumbnails):
                self._total_thumbnail_batch = 0
                self._thumbnails_cond.notify_all()
            total_batch = self._total_thumbnail_batch

        def on_thumbnail_done(_: UnifiedFuture[None], *, key: tuple[int, int]) -> None:
            with self._thumbnails_cond:
                self._inflight_keys.discard(key)
                self._running_thumbnails -= 1
            self._schedule_thumbnails()

        for item, item_time, voutput, generation in to_start:
            key = (id(item), voutput.vs_index)
            fut = to_thread_scoped(
                self._thumb_scope, "FetchThumbnail", self._fetch_thumbnail, item, item_time, voutput, generation
            )
            fut.add_done_callback(partial(on_thumbnail_done, key=key))

        self.thumbnailProgress.emit(pending, total_batch)

    def _fetch_thumbnail(
        self,
        item: ThumbnailItem,
        item_time: Time,
        voutput: VideoOutputProxy,
        generation: int,
    ) -> None:
        if self._stop_thumbnails.is_set() or generation != self._render_generation:
            return

        idx = voutput.vs_index
        frame_no = voutput.time_to_frame(item_time)

        def apply_metadata(image: QImage, pict_type: str) -> None:
            if not Shiboken.isValid(self) or self.row(item) == -1:
                return
            item.thumbnails[idx] = QPixmap.fromImage(image)
            item.pict_types[idx] = pict_type
            if idx == self._active_vs_index:
                item.update_display(idx, show_thumbnail=self._thumbnails_enabled())

        def on_success(frame: VideoFrame) -> None:
            with frame:
                image = voutput.packer_sdr.frame_to_qimage(frame)
                pict_type = get_prop(frame, "_PictType", str, default="?", func=self._fetch_thumbnail)
            from_thread(apply_metadata, image, pict_type)

        def remove_failed_item() -> None:
            if Shiboken.isValid(self) and generation == self._render_generation and (row := self.row(item)) != -1:
                self.takeItem(row)
                self.listSizeChanged.emit(-1)

        def on_error(e: BaseException) -> None:
            logger.warning("Failed to fetch thumbnail for output %d at frame %d: %s", idx, frame_no, e)
            if not self._stop_thumbnails.is_set() and generation == self._render_generation:
                from_thread(remove_failed_item)

        with self.api.vs_context():
            if self._stop_thumbnails.is_set() or generation != self._render_generation:
                return
            tclip = self._get_thumbnail_clip(voutput)
            f = vsengine.video.frame(tclip, frame_no).map(on_success).catch(on_error)
            f.add_done_callback(lambda _: get_loop().next_cycle())
        wait([f])

    def _on_environment_clear(self) -> UnifiedFuture[None] | None:
        with self._thumbnails_cond:
            self._render_generation += 1
            self._queued_thumbnails.clear()
            self._queued_keys.clear()
            if not self._running_thumbnails:
                with self._clips_lock:
                    self._thumbnail_clips.clear()
                self.included_outputs = []
                self._active_vs_index = None
                return None
            self._stop_thumbnails.set()

        def wait_and_clear() -> None:
            try:
                with self._thumbnails_cond:
                    self._thumbnails_cond.wait_for(
                        lambda: not (self._queued_thumbnails or self._running_thumbnails),
                        timeout=10,
                    )
            finally:
                with self._clips_lock:
                    self._thumbnail_clips.clear()
                self.included_outputs = []
                self._active_vs_index = None
                self._stop_thumbnails.clear()

        return to_thread_in_lane(TaskLane.WAITER, self.api.env_scope, "CancelWaitThumbnails", wait_and_clear)


class ProgressBar(QProgressBar):
    progressRunning = Signal()
    progressReady = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(24)
        self.setRange(0, 100)
        self.setTextVisible(True)
        self.setToolTip("Overall progress of extraction and upload tasks")

    @run_in_loop(return_future=False)
    def update_progress(
        self,
        *,
        value: int | None = None,
        range: tuple[int, int] | None = None,
        fmt: str | None = None,
        increment: int | None = None,
    ) -> None:
        self.progressRunning.emit()
        if range:
            self.setRange(*range)
        if fmt:
            self.setFormat(fmt)
        if value is not None:
            self.setValue(value)
        if increment is not None:
            self.setValue(self.value() + increment)

    @run_in_loop(return_future=False)
    def reset_progress(self) -> None:
        self.reset()
        self.setRange(0, 1)
        self.setFormat("%p%")
        self.progressReady.emit()


class PosterPayload(NamedTuple):
    result_serial: int
    row: int
    url: str


class AnchoredListPopup(QListWidget):
    def __init__(self, parent: QWidget, target: QWidget) -> None:
        super().__init__(parent)

        self._target: QWidget | None = target
        self._target_window: QWidget | None = target.window()

        self.setWindowFlags(Qt.WindowType.ToolTip | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setMaximumHeight(300)
        self.hide()

        self._target.installEventFilter(self)
        self._target_window.installEventFilter(self)
        self._target.destroyed.connect(self._on_target_destroyed)
        self.destroyed.connect(self._cleanup_event_filters)

    @override
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.MouseButtonPress and isinstance(event, QMouseEvent):
            self._handle_app_click(event.globalPosition().toPoint())

        if watched in [self._safe_target(), self._target_window]:
            if event.type() in [QEvent.Type.Move, QEvent.Type.Resize, QEvent.Type.Show] and self.isVisible():
                self.update_geometry()
            elif event.type() in [QEvent.Type.Hide, QEvent.Type.WindowDeactivate]:
                self.hide()

        return super().eventFilter(watched, event)

    def update_geometry(self) -> None:
        if not (target := self._safe_target()):
            self.hide()
            return

        pos = target.mapToGlobal(QPoint(0, target.height()))
        self.setFixedWidth(target.width())
        self.move(pos)

    def _handle_app_click(self, global_pos: QPoint) -> None:
        if not self.isVisible():
            return

        clicked = QApplication.widgetAt(global_pos)
        target = self._safe_target()

        is_inside_popup = clicked is self or (clicked and self.isAncestorOf(clicked))
        is_inside_target = clicked and target and (clicked is target or target.isAncestorOf(clicked))

        if not (is_inside_popup or is_inside_target):
            self.hide()

    def _safe_target(self) -> QWidget | None:
        if self._target and Shiboken.isValid(self._target):
            return self._target

        self._target = None
        return None

    @Slot()
    def _on_target_destroyed(self) -> None:
        self._target = None
        self._target_window = None
        self.hide()

    @Slot()
    def _cleanup_event_filters(self, *_: Any) -> None:
        if target := self._safe_target():
            target.removeEventFilter(self)

        if self._target_window and Shiboken.isValid(self._target_window):
            self._target_window.removeEventFilter(self)


class TMDBListPopup(AnchoredListPopup):
    POSTER_URL_PREFIX = "https://image.tmdb.org/t/p/w92"

    def __init__(self, parent: QWidget, target: QLineEdit) -> None:
        super().__init__(parent, target)
        self.setIconSize(QSize(32, 45))

        # Incremented on each new result set. Used to ignore stale async replies.
        self._results_serial = 0
        self._poster_cache = dict[str, QIcon]()
        self._poster_replies = dict[QNetworkReply, PosterPayload]()
        self._poster_loader = QNetworkAccessManager(self)
        self._poster_loader.finished.connect(self._on_poster_downloaded)

    @override
    def wheelEvent(self, event: QWheelEvent) -> None:
        if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
            delta = event.angleDelta().y() or event.angleDelta().x()
            self.horizontalScrollBar().setValue(self.horizontalScrollBar().value() - delta)
            event.accept()
        else:
            super().wheelEvent(event)

    @cachedproperty
    def tool_tip_template(self) -> jinja2.Template:
        return jinja2.Environment(
            loader=jinja2.FileSystemLoader(Path(__file__).parent),
            autoescape=True,
        ).get_template("tmdb_tooltip.html.jinja")

    def show_results(self, results: list[TMDBTitle]) -> None:
        self._results_serial += 1
        # Cancel old requests when query/results change.
        self._cancel_poster_requests()
        self.clear()

        for row, value in enumerate(results):
            item = QListWidgetItem(value.name)
            item.setToolTip(self._get_tmdb_tooltip(value))
            item.setData(Qt.ItemDataRole.UserRole, value)
            self.addItem(item)

            if not value.data.poster_path:
                continue

            url = f"{self.POSTER_URL_PREFIX}{value.data.poster_path}"
            if icon := self._poster_cache.get(url):
                item.setIcon(icon)
                continue

            # Load each poster asynchronously so text results appear instantly.
            reply = self._poster_loader.get(QNetworkRequest(url))
            self._poster_replies[reply] = PosterPayload(self._results_serial, row, url)

        self.setCurrentRow(0)
        self.update_geometry()
        self.show()

    def show_no_results(self) -> None:
        self._results_serial += 1
        self._cancel_poster_requests()
        self.clear()
        item = QListWidgetItem("No results found")
        item.setFlags(Qt.ItemFlag.NoItemFlags)
        item.setData(Qt.ItemDataRole.UserRole, None)
        self.addItem(item)
        self.clearSelection()
        self.setCurrentRow(-1)
        self.update_geometry()
        self.show()

    # Poster network
    def _cancel_poster_requests(self) -> None:
        if not self._poster_replies:
            return

        pending = list(self._poster_replies)
        self._poster_replies.clear()

        for reply in pending:
            reply.abort()
            reply.deleteLater()

    @Slot(QNetworkReply)
    def _on_poster_downloaded(self, reply: QNetworkReply) -> None:
        if not (payload := self._poster_replies.pop(reply, None)):
            reply.deleteLater()
            return

        # Ignore responses from older result sets or failed downloads.
        if payload.result_serial != self._results_serial or reply.error() != QNetworkReply.NetworkError.NoError:
            reply.deleteLater()
            return

        data = reply.readAll()
        pixmap = QPixmap()
        pixmap.loadFromData(data)

        if pixmap.isNull():
            reply.deleteLater()
            return

        icon = QIcon(
            pixmap.scaled(
                self.iconSize(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        )
        self._poster_cache[payload.url] = icon

        if payload.row < self.count():
            item = self.item(payload.row)
            item.setIcon(icon)
            mime = reply.header(QNetworkRequest.KnownHeaders.ContentTypeHeader) or "image/jpeg"
            b64_str = str(data.toBase64(), "ascii")  # type: ignore[pyrefly:bad-argument-type,ty:invalid-argument-type]
            item.setToolTip(
                self._get_tmdb_tooltip(item.data(Qt.ItemDataRole.UserRole), f"data:{mime};base64,{b64_str}")
            )

        reply.deleteLater()

    def _get_tmdb_tooltip(self, title: TMDBTitle, poster_data_uri: str | None = None) -> str:
        rows = [
            {"label": "Original title", "value": title.tooltip_data.original_name},
            {"label": "Genres", "value": title.tooltip_data.genres},
            {"label": "Language", "value": title.tooltip_data.language},
            {"label": "Country", "value": title.tooltip_data.country},
            {"label": "Release", "value": title.tooltip_data.release_date},
            {"label": "Rating", "value": title.tooltip_data.rating},
            {"label": "Popularity", "value": title.tooltip_data.popularity},
            {"label": "TMDB ID", "value": title.tooltip_data.tmdb_id},
        ]

        return self.tool_tip_template.render(
            header=title.tooltip_data.header,
            poster_data_uri=poster_data_uri,
            meta_rows=rows,
            overview=title.tooltip_data.overview,
        )

    @override
    def _cleanup_event_filters(self, *_: Any) -> None:
        self._cancel_poster_requests()
        super()._cleanup_event_filters()


class FlowLayout(QLayout):
    """A layout that arranges widgets left-to-right, wrapping to new rows."""

    def __init__(self, parent: QWidget | None = None, margin: int = -1, h_spacing: int = 4, v_spacing: int = 4) -> None:
        super().__init__(parent)
        self._items = list[QLayoutItem]()
        self._h_spacing = h_spacing
        self._v_spacing = v_spacing

        if margin >= 0:
            self.setContentsMargins(margin, margin, margin, margin)

    @override
    def addItem(self, item: QLayoutItem) -> None:
        self._items.append(item)
        self.invalidate()

    @override
    def count(self) -> int:
        return len(self._items)

    @override
    def itemAt(self, index: int) -> QLayoutItem | None:
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    @override
    def takeAt(self, index: int) -> QLayoutItem | None:
        if 0 <= index < len(self._items):
            return self._items.pop(index)
        return None

    @override
    def expandingDirections(self) -> Qt.Orientation:
        return Qt.Orientation(0)

    @override
    def hasHeightForWidth(self) -> bool:
        return True

    @override
    def heightForWidth(self, width: int) -> int:
        return self._do_layout(QRect(0, 0, width, 0), test_only=True)

    @override
    def setGeometry(self, rect: QRect) -> None:
        super().setGeometry(rect)
        self._do_layout(rect, test_only=False)

    @override
    def sizeHint(self) -> QSize:
        return self.minimumSize()

    @override
    def minimumSize(self) -> QSize:
        size = QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        m = self.contentsMargins()
        size += QSize(m.left() + m.right(), m.top() + m.bottom())
        return size

    def insert_widget(self, index: int, widget: QWidget) -> None:
        self.addChildWidget(widget)
        item = QWidgetItem(widget)
        self._items.insert(index, item)
        self.invalidate()

    def _do_layout(self, rect: QRect, *, test_only: bool) -> int:
        m = self.contentsMargins()
        effective = rect.adjusted(m.left(), m.top(), -m.right(), -m.bottom())
        x = effective.x()
        y = effective.y()
        row_h = 0

        for item in self._items:
            wid = item.widget()
            hint = item.sizeHint()
            w = hint.width()
            h = hint.height()

            next_x = x + w + self._h_spacing
            if next_x - self._h_spacing > effective.right() + 1 and row_h > 0:
                x = effective.x()
                y += row_h + self._v_spacing
                next_x = x + w + self._h_spacing
                row_h = 0

            if not test_only:
                # If this is the last item and it's a QLineEdit, stretch it to fill the row.
                if wid and item is self._items[-1] and isinstance(wid, QLineEdit):
                    remaining = effective.right() + 1 - x
                    w = max(w, remaining)
                item.setGeometry(QRect(QPoint(x, y), QSize(w, h)))

            x = next_x
            row_h = max(row_h, h)

        return y + row_h - rect.y() + m.bottom()


class TagsLineEdit(QWidget):
    editingStarted = Signal()
    inputTextChanged = Signal(str)
    tagsChanged = Signal()

    STYLESHEET = """
        QWidget#tagsLineEdit {
            background: palette(button);
        }
        QWidget#tagsLineEdit QLineEdit#tagsInput {
            border: none;
            background: transparent;
            padding: 0px;
        }
        QWidget#tagsLineEdit QLineEdit#tagsInput:disabled {
            color: palette(mid);
        }
        QFrame#tagChip,
        QFrame#tagChip:hover,
        QFrame#tagChip:pressed {
            border: 1px solid palette(mid);
            border-radius: 10px;
            background: palette(button);
            color: palette(text);
        }
        QFrame#tagChip QLabel {
            background: transparent;
            border: none;
        }
        QToolButton#tagChipRemove,
        QToolButton#tagChipRemove:hover,
        QToolButton#tagChipRemove:pressed {
            border: none;
            background: transparent;
            padding: 0px;
            margin: 0px;
            min-width: 14px;
            max-width: 14px;
            min-height: 14px;
            max-height: 14px;
            color: palette(text);
        }
    """

    def __init__(self, parent: QWidget | None = None, *, placeholder_text: str | None = None) -> None:
        super().__init__(parent)
        self._chips = dict[str, QWidget]()
        self._tag_order = list[str]()
        self.setObjectName("tagsLineEdit")

        self._layout = FlowLayout(self, h_spacing=4, v_spacing=4)
        self._layout.setContentsMargins(6, 2, 6, 2)

        self._input = QLineEdit(self, placeholderText=placeholder_text)
        self._input.setObjectName("tagsInput")
        self._input.setFrame(False)
        self._input.setMinimumWidth(80)
        self._input.textChanged.connect(self.inputTextChanged.emit)
        self._input.installEventFilter(self)
        self._placeholder_text = placeholder_text or ""

        self._layout.addWidget(self._input)
        self.setFocusProxy(self._input)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        self.setStyleSheet(self.STYLESHEET)

        self.tagsChanged.connect(self._on_tags_changed)

    @override
    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)

        with QPainter(self) as painter:
            option = QStyleOptionFrame()
            option.initFrom(self)
            option.rect = self.rect()
            option.lineWidth = self.style().pixelMetric(QStyle.PixelMetric.PM_DefaultFrameWidth, option, self)
            option.midLineWidth = 0
            option.state |= QStyle.StateFlag.State_Sunken
            if self._input.hasFocus():
                option.state |= QStyle.StateFlag.State_HasFocus

            self.style().drawPrimitive(QStyle.PrimitiveElement.PE_PanelLineEdit, option, painter, self)

    @override
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self._input:
            if event.type() == QEvent.Type.FocusIn:
                self.editingStarted.emit()
            elif event.type() == QEvent.Type.KeyPress and isinstance(event, QKeyEvent):
                if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                    value = self.input_text().strip()
                    if value:
                        self.add_tag(value, value)
                        self.clear()
                        return True
                elif event.key() == Qt.Key.Key_Backspace and not self.input_text() and self._tag_order:
                    self.remove_tag(self._tag_order[-1])
                    return True

        return super().eventFilter(watched, event)

    def add_tag(self, value: str, label: str) -> bool:
        value = value.strip()
        label = label.strip() or value

        if not value or value in self._chips:
            return False

        chip = QFrame(self)
        chip.setObjectName("tagChip")
        chip_layout = QHBoxLayout(chip)
        chip_layout.setContentsMargins(6, 2, 4, 2)
        chip_layout.setSpacing(4)

        chip_label = QLabel(label, chip, textFormat=Qt.TextFormat.PlainText)
        chip_layout.addWidget(chip_label)

        remove_btn = QToolButton(chip)
        remove_btn.setObjectName("tagChipRemove")
        remove_btn.setText("x")
        remove_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        remove_btn.clicked.connect(lambda: self.remove_tag(value))
        chip_layout.addWidget(remove_btn)

        self._layout.insert_widget(self._layout.count() - 1, chip)

        self._chips[value] = chip
        self._tag_order.append(value)
        self.tagsChanged.emit()
        self.updateGeometry()
        return True

    def remove_tag(self, value: str) -> bool:
        if not (chip := self._chips.pop(value, None)):
            return False

        if value in self._tag_order:
            self._tag_order.remove(value)

        self._layout.removeWidget(chip)
        chip.deleteLater()
        self.tagsChanged.emit()
        self.updateGeometry()
        return True

    def selected_tags(self) -> list[str]:
        return self._tag_order.copy()

    def text(self) -> str:
        return ", ".join(self._tag_order)

    def input_text(self) -> str:
        return self._input.text()

    def clear(self) -> None:
        self._input.clear()

    @Slot()
    def _on_tags_changed(self) -> None:
        if self._tag_order:
            self._input.setPlaceholderText("")
        else:
            self._input.setPlaceholderText(self._placeholder_text)


class TagsListPopup(AnchoredListPopup):
    tagPicked = Signal(str, str)  # value, label

    def __init__(self, parent: QWidget, target: QWidget) -> None:
        super().__init__(parent, target)
        self._all_tags = list[tuple[str, str]]()

        self.itemPressed.connect(self._on_item_selected)

    def set_tags(self, tags: Sequence[tuple[str, str]]) -> None:
        self._all_tags = list(tags)

    def has_tags(self) -> bool:
        return bool(self._all_tags)

    def show_filtered(self, query: str, selected: set[str]) -> None:
        if not self._all_tags:
            self.hide()
            return

        q = query.strip().lower()
        self.clear()

        for value, label in self._all_tags:
            if value in selected:
                continue

            if q and q not in label.lower() and q not in value.lower():
                continue

            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, (value, label))
            self.addItem(item)

        if self.count() == 0:
            self.hide()
            return

        self.setCurrentRow(0)
        self.update_geometry()
        self.show()

    @Slot(QListWidgetItem)
    def _on_item_selected(self, item: QListWidgetItem) -> None:
        if not (data := item.data(Qt.ItemDataRole.UserRole)):
            return

        self.tagPicked.emit(*data)
        self.hide()


class PlaceholderLineEdit(QLineEdit):
    def __init__(self, items: list[str], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._completer = QCompleter(items, self)
        self._completer.setWidget(self)
        self._completer.activated.connect(self._on_completer_activated)

    @override
    def keyPressEvent(self, e: QKeyEvent) -> None:
        if (
            (p := self._completer.popup())
            and p.isVisible()
            and e.key() in (Qt.Key.Key_Enter, Qt.Key.Key_Return, Qt.Key.Key_Tab)
        ):
            return e.ignore()

        super().keyPressEvent(e)

        popup = self._completer.popup()
        i = self.text().rfind("{", 0, self.cursorPosition())
        if i != -1 and "}" not in self.text()[i : self.cursorPosition()] and popup:
            self._completer.setCompletionPrefix(self.text()[i + 1 : self.cursorPosition()])
            self._completer.complete()
        elif popup:
            popup.hide()
        return None

    @Slot(str)
    def _on_completer_activated(self, s: str) -> None:
        t, p = self.text(), self.cursorPosition()
        i = t.rfind("{", 0, p)
        self.setText(f"{t[:i]}{{{s}}}{t[p:]}")
        self.setCursorPosition(i + len(s) + 2)


class LineEditCompleter(LineEdit):
    @override
    def create_widget(self, parent: QWidget | None = None) -> QLineEdit:
        return PlaceholderLineEdit([*TMDBTitle.format_hints, "vs_names"], parent)


class BrowserIDWidget(QWidget, IconReloadMixin):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        self.browser_id_lbl = QLabel(self)
        self.browser_id_lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.browser_id_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.browser_id_lbl.setStyleSheet("""
            border: 1px solid palette(mid);
            border-radius: 4px;
            padding: 4px;
            background: palette(button);
        """)

        self.regenerate_id_btn = self.make_tool_button(IconName.ARROW_CLOCKWISE, "Generate a new browser ID", self)
        self.regenerate_id_btn.clicked.connect(self.on_regenerate_id_btn_clicked)

        self.copy_btn = self.make_tool_button(IconName.CLIPBOARD, "Copy browser ID", self)
        self.copy_btn.clicked.connect(self.on_copy_btn_clicked)

        layout.addWidget(self.browser_id_lbl)
        layout.addWidget(self.regenerate_id_btn)
        layout.addWidget(self.copy_btn)

    @property
    def id(self) -> str:
        return self.browser_id_lbl.text()

    @id.setter
    def id(self, value: str) -> None:
        self.browser_id_lbl.setText(value)

    @Slot()
    def on_regenerate_id_btn_clicked(self) -> None:
        self.id = str(uuid4())

    @Slot()
    def on_copy_btn_clicked(self) -> None:
        QApplication.clipboard().setText(self.browser_id_lbl.text())
        QToolTip.showText(QCursor.pos(), "Copied!", self.copy_btn)


class BrowserID(WidgetMetadata[BrowserIDWidget]):
    @override
    def create_widget(self, parent: QWidget | None = None) -> BrowserIDWidget:
        return BrowserIDWidget(parent)

    @override
    def load_value(self, widget: BrowserIDWidget, value: Any) -> None:
        with self.apply_transform(value, self.to_ui) as v:
            widget.id = v

    @override
    def get_value(self, widget: BrowserIDWidget) -> Any:
        with self.apply_transform(widget.id, self.from_ui) as value:
            return value


class PointEditorPopup(QFrame):
    pointChanged = Signal(int, int, float)
    dismissed = Signal(QFrame)

    def __init__(
        self,
        parent: QWidget,
        point_idx: int,
        frame: int,
        weight: float,
        is_endpoint: bool,
        min_frame: int,
        max_frame: int,
        max_weight: float,
    ) -> None:
        super().__init__(parent, Qt.WindowType.Popup)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setAutoFillBackground(True)

        self.point_idx = point_idx
        self._initial_frame = frame
        self._initial_weight = weight
        self._reverted = False

        self.setStyleSheet("""
            PointEditorPopup {
                background: palette(window);
                border: 1px solid palette(mid);
                border-radius: 6px;
            }
            QLabel {
                font-weight: 500;
                font-size: 11px;
            }
            QSpinBox, QDoubleSpinBox {
                padding: 2px 4px;
                min-width: 65px;
            }
        """)

        layout = QFormLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(6)

        self.frame_spin = QSpinBox(self, minimum=min_frame, maximum=max_frame, value=frame)
        self.frame_spin.setEnabled(not is_endpoint and min_frame < max_frame)

        self.weight_spin = QDoubleSpinBox(
            self,
            value=weight,
            minimum=0,
            maximum=max_weight,
            decimals=2,
            singleStep=0.1,
            stepType=QDoubleSpinBox.StepType.AdaptiveDecimalStepType,
        )

        layout.addRow("Frame:", self.frame_spin)
        layout.addRow("Weight:", self.weight_spin)

        self.frame_spin.valueChanged.connect(self._emit_change)
        self.weight_spin.valueChanged.connect(self._emit_change)

        self.frame_spin.installEventFilter(self)
        self.weight_spin.installEventFilter(self)
        self.frame_spin.lineEdit().installEventFilter(self)
        self.weight_spin.lineEdit().installEventFilter(self)

        (self.weight_spin if is_endpoint or not self.frame_spin.isEnabled() else self.frame_spin).setFocus()

    @override
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.KeyPress and isinstance(event, QKeyEvent):
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self.frame_spin.interpretText()
                self.weight_spin.interpretText()
                self._emit_change()
                self.close()
                return True
            if event.key() == Qt.Key.Key_Escape:
                self._revert()
                self.close()
                return True
        return super().eventFilter(watched, event)

    @override
    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.frame_spin.interpretText()
            self.weight_spin.interpretText()
            self._emit_change()
            self.close()
            event.accept()
            return
        if event.key() == Qt.Key.Key_Escape:
            self._revert()
            self.close()
            event.accept()
            return
        super().keyPressEvent(event)

    @override
    def hideEvent(self, event: QHideEvent) -> None:
        if not self._reverted:
            self.frame_spin.interpretText()
            self.weight_spin.interpretText()
            self._emit_change()
        super().hideEvent(event)
        self.dismissed.emit(self)

    @Slot()
    def _emit_change(self) -> None:
        if not self._reverted:
            self.pointChanged.emit(self.point_idx, self.frame_spin.value(), self.weight_spin.value())

    @Slot()
    def _revert(self) -> None:
        self._reverted = True
        self.pointChanged.emit(self.point_idx, self._initial_frame, self._initial_weight)


class ProbabilityCurveWidget(QWidget):
    curveChanged = Signal()

    MARGINS = 40
    MAX_Y = 5.0
    Y_VAL_GRID_LINES = range(int(MAX_Y) + 1)

    def __init__(self, parent: QWidget, start_frame: int, end_frame: int) -> None:
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)

        self._start_frame = start_frame
        self._end_frame = end_frame
        self._dragged_index: int | None = None
        self._hovered_index: int | None = None
        self._point_editor_popup: PointEditorPopup | None = None
        self._points = [QPointF(0.0, 1.0), QPointF(1.0, 1.0)]

    @property
    def points(self) -> list[QPointF]:
        return self._points.copy()

    @points.setter
    def points(self, value: Sequence[QPointF]) -> None:
        if self._point_editor_popup is not None:
            if Shiboken.isValid(self._point_editor_popup):
                self._point_editor_popup.close()
            self._point_editor_popup = None
        self._points = [QPointF(p.x(), clamp(p.y(), 0.0, self.MAX_Y)) for p in sorted(value, key=lambda p: p.x())]
        if not self._points or not math.isclose(self._points[0].x(), 0.0, abs_tol=1e-9):
            self._points.insert(0, QPointF(0.0, 1.0))
        if not math.isclose(self._points[-1].x(), 1.0):
            self._points.append(QPointF(1.0, 1.0))
        self.update()

    @property
    def plot_rect(self) -> QRectF:
        m = self.MARGINS
        w = max(1.0, self.width() - 2 * m)
        h = max(1.0, self.height() - 2 * m)
        return QRectF(m, m, w, h)

    @override
    def keyPressEvent(self, event: QKeyEvent) -> None:
        if (
            event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace)
            and self._hovered_index is not None
            and 0 < self._hovered_index < len(self._points) - 1
        ):
            self._points.pop(self._hovered_index)
            self._hovered_index = None
            self._dragged_index = None
            self.curveChanged.emit()
            self.update()
            event.accept()
            return
        super().keyPressEvent(event)

    @override
    def leaveEvent(self, event: QEvent) -> None:
        super().leaveEvent(event)
        self._hovered_index = None
        self.update()

    @override
    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            idx = self._hovered_index if self._hovered_index is not None else self.find_point_near(event)
            if idx is not None:
                self._dragged_index = None
                self.open_point_editor(idx)
                return
            self.add_point_at(event)

    @override
    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            if (idx := self.find_point_near(event)) is not None:
                self._dragged_index = idx
                self.update()
            else:
                if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                    self.add_point_at(event)

    @override
    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._dragged_index is not None:
            nx, ny = self.to_normalized(event)

            if self._dragged_index == 0:
                nx = 0.0
            elif self._dragged_index == len(self._points) - 1:
                nx = 1.0
            else:
                min_x = self._points[self._dragged_index - 1].x() + 0.01
                max_x = self._points[self._dragged_index + 1].x() - 0.01
                nx = clamp(nx, min_x, max_x)

            self._points[self._dragged_index] = QPointF(nx, ny)
            self.curveChanged.emit()
            self.update()
        else:
            old_hover = self._hovered_index
            self._hovered_index = self.find_point_near(event)

            if self._hovered_index != old_hover:
                self.update()

            if self._hovered_index is not None:
                self.setCursor(Qt.CursorShape.PointingHandCursor)
            else:
                self.setCursor(
                    Qt.CursorShape.CrossCursor
                    if self.plot_rect.contains(event.position())
                    else Qt.CursorShape.ArrowCursor
                )

    @override
    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._dragged_index = None
            self.update()
        elif (
            event.button() == Qt.MouseButton.RightButton
            and (idx := self.find_point_near(event)) is not None
            and 0 < idx < len(self._points) - 1
        ):
            self._points.pop(idx)
            if self._hovered_index == idx:
                self._hovered_index = None
            self.curveChanged.emit()
            self.update()
            event.accept()
            return

        super().mouseReleaseEvent(event)

    @override
    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        plot_rect = self.plot_rect

        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)

            # Draw background grid
            grid_color = self.palette().color(QPalette.ColorRole.WindowText)
            grid_color.setAlphaF(0.15)
            grid_pen = QPen(grid_color, 1, Qt.PenStyle.DashLine)
            painter.setPen(grid_pen)

            # Horizontal grid lines
            for y_val in self.Y_VAL_GRID_LINES:
                p_left = self.to_pixels(0.0, y_val)
                p_right = self.to_pixels(1.0, y_val)
                painter.drawLine(p_left, p_right)

                # Draw Y labels
                painter.setPen(self.palette().color(QPalette.ColorRole.WindowText))
                painter.drawText(
                    QRectF(0.0, p_left.y() - 7.0, self.MARGINS - 5, 14.0),
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                    f"{y_val:.0f}",
                )
                painter.setPen(grid_pen)

            # Draw axes border
            painter.setPen(QPen(self.palette().color(QPalette.ColorRole.Mid)))
            painter.drawRect(plot_rect)

            # X labels
            painter.setPen(self.palette().color(QPalette.ColorRole.WindowText))
            font = painter.font()
            font.setPointSize(8)
            painter.setFont(font)

            start_lbl_rect = QRectF(plot_rect.left() - 40, plot_rect.bottom() + 5, 80, 15)
            end_lbl_rect = QRectF(plot_rect.right() - 40, plot_rect.bottom() + 5, 80, 15)
            painter.drawText(start_lbl_rect, Qt.AlignmentFlag.AlignCenter, f"Frame {self._start_frame}")
            painter.drawText(end_lbl_rect, Qt.AlignmentFlag.AlignCenter, f"Frame {self._end_frame}")

            # Draw active point info overlay
            active_idx = self._dragged_index if self._dragged_index is not None else self._hovered_index
            if active_idx is not None:
                val = self.points[active_idx]
                f_num = int(self._start_frame + val.x() * (self._end_frame - self._start_frame))
                info_text = f"Point {active_idx}: Frame {f_num} (Weight: {val.y():.2f})"

                painter.setPen(self.palette().color(QPalette.ColorRole.WindowText))
                bold_font = painter.font()
                bold_font.setBold(True)
                painter.setFont(bold_font)

                info_rect = QRectF(plot_rect.left(), 0.0, plot_rect.width(), self.MARGINS)
                painter.drawText(info_rect, Qt.AlignmentFlag.AlignCenter, info_text)

            # Plot the curve
            curve_path = QPainterPath()
            if self.points:
                p0 = self.to_pixels(self.points[0])
                curve_path.moveTo(p0)
                for p in self.points[1:]:
                    pt = self.to_pixels(p)
                    curve_path.lineTo(pt)

            painter.setPen(QPen(self.palette().color(QPalette.ColorRole.Highlight), 2))
            painter.drawPath(curve_path)

            # Draw control points
            node_brush = QBrush(self.palette().color(QPalette.ColorRole.Button))
            node_pen = QPen(self.palette().color(QPalette.ColorRole.Highlight), 1.5)
            hover_pen = QPen(self.palette().color(QPalette.ColorRole.WindowText), 2)

            for idx, p in enumerate(self.points):
                pt = self.to_pixels(p)

                if idx == self._hovered_index or idx == self._dragged_index:
                    painter.setPen(hover_pen)
                    radius = 6.0
                else:
                    painter.setPen(node_pen)
                    radius = 4.5

                painter.setBrush(node_brush)
                painter.drawEllipse(pt, radius, radius)

    @overload
    def to_pixels(self, pt: QPointF, /) -> QPointF: ...
    @overload
    def to_pixels(self, x: float, y: float, /) -> QPointF: ...
    def to_pixels(self, x_or_pt: float | QPointF, y: float | None = None) -> QPointF:
        if isinstance(x_or_pt, QPointF):
            x, y = x_or_pt.toTuple()
        elif y is not None:
            x = x_or_pt
        else:
            raise TypeError

        plot_rect = self.plot_rect
        px = plot_rect.left() + x * plot_rect.width()
        py = plot_rect.bottom() - (y / self.MAX_Y) * plot_rect.height()
        return QPointF(px, py)

    def to_normalized(self, event: QSinglePointEvent) -> tuple[float, float]:
        plot_rect = self.plot_rect
        pt = event.position()
        x = (pt.x() - plot_rect.left()) / plot_rect.width()
        y = ((plot_rect.bottom() - pt.y()) / plot_rect.height()) * self.MAX_Y
        return clamp(x, 0, 1), clamp(y, 0, self.MAX_Y)

    def add_point_at(self, event: QSinglePointEvent) -> None:
        nx, ny = self.to_normalized(event)
        if nx <= 0.005 or nx >= 0.995:
            return

        insert_idx = 0
        for i, p in enumerate(self._points):
            if p.x() > nx:
                insert_idx = i
                break
        else:
            insert_idx = len(self._points)

        self._points.insert(insert_idx, QPointF(nx, ny))
        self._dragged_index = insert_idx
        self._hovered_index = insert_idx
        self.curveChanged.emit()
        self.update()

    def find_point_near(self, event: QSinglePointEvent) -> int | None:
        pos = event.position()

        for idx, p in enumerate(self.points):
            pp = self.to_pixels(p)
            dist_sq = (pp.x() - pos.x()) ** 2 + (pp.y() - pos.y()) ** 2
            if dist_sq <= 100.0:  # 10px radius
                return idx

        return None

    def open_point_editor(self, idx: int) -> None:
        if not (0 <= idx < len(self._points)):
            return

        if self._point_editor_popup is not None:
            if Shiboken.isValid(self._point_editor_popup):
                self._point_editor_popup.close()
            self._point_editor_popup = None

        pt = self._points[idx]
        is_endpoint = idx == 0 or idx == len(self._points) - 1
        total_frames = max(1, self._end_frame - self._start_frame)

        current_frame = round(self._start_frame + pt.x() * total_frames)

        if idx == 0:
            min_frame = self._start_frame
            max_frame = self._start_frame
        elif idx == len(self._points) - 1:
            min_frame = self._end_frame
            max_frame = self._end_frame
        else:
            prev_f = round(self._start_frame + self._points[idx - 1].x() * total_frames)
            next_f = round(self._start_frame + self._points[idx + 1].x() * total_frames)
            min_frame = min(prev_f + 1, current_frame)
            max_frame = max(next_f - 1, current_frame)

        popup = PointEditorPopup(
            self,
            point_idx=idx,
            frame=current_frame,
            weight=pt.y(),
            is_endpoint=is_endpoint,
            min_frame=min_frame,
            max_frame=max_frame,
            max_weight=self.MAX_Y,
        )
        popup.pointChanged.connect(self._on_point_value_changed)
        popup.dismissed.connect(self._on_popup_dismissed)
        self._point_editor_popup = popup

        global_pos = self.mapToGlobal(self.to_pixels(pt).toPoint())

        hint = popup.sizeHint()
        popup_w = max(hint.width(), 160)
        popup_h = max(hint.height(), 80)

        x = global_pos.x() + 12
        y = global_pos.y() - popup_h // 2

        if screen := (self.screen() or QApplication.primaryScreen()):
            screen_geo = screen.availableGeometry()
            if x + popup_w > screen_geo.right():
                x = global_pos.x() - popup_w - 12
            x = clamp(x, screen_geo.left() + 5, screen_geo.right() - popup_w - 5)
            y = clamp(y, screen_geo.top() + 5, screen_geo.bottom() - popup_h - 5)

        popup.move(x, y)
        popup.show()

    @Slot(int, int, float)
    def _on_point_value_changed(self, idx: int, new_frame: int, new_weight: float) -> None:
        if not (0 <= idx < len(self._points)):
            return

        total_frames = max(1, self._end_frame - self._start_frame)
        if idx == 0:
            nx = 0.0
        elif idx == len(self._points) - 1:
            nx = 1.0
        else:
            nx = clamp((new_frame - self._start_frame) / total_frames, 0.0, 1.0)

        ny = clamp(new_weight, 0.0, self.MAX_Y)
        self._points[idx] = QPointF(nx, ny)
        self.curveChanged.emit()
        self.update()

    @Slot(PointEditorPopup)
    def _on_popup_dismissed(self, popup: PointEditorPopup) -> None:
        if self._point_editor_popup is popup:
            self._point_editor_popup = None


class ProbabilityCurveDialog(QDialog):
    def __init__(
        self,
        current_points: Sequence[QPointF],
        start_frame: int,
        end_frame: int,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Frame Selection Probability Curve")
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, True)
        self.resize(800, 500)

        layout = QVBoxLayout(self)
        info_layout = QVBoxLayout()
        info_layout.setContentsMargins(20, 0, 0, 0)

        info_label = QLabel(
            "<b>Probability Curve Editor</b><br/>"
            "– Double-click on the graph to add a point.<br/>"  # ruff: ignore[ambiguous-unicode-character-string]
            "– Drag points to change position and probability.<br/>"  # ruff: ignore[ambiguous-unicode-character-string]
            "– Double-click on a point to adjust the frame and the weight.<br/>"  # ruff: ignore[ambiguous-unicode-character-string]
            "– Right-click or press Delete/Backspace on a point to remove it. Outer boundaries are fixed horizontally.",  # ruff: ignore[ambiguous-unicode-character-string]
            self,
        )
        info_label.setStyleSheet("color: palette(placeholder-text); font-size: 12px;")
        info_layout.addWidget(info_label)
        layout.addLayout(info_layout)

        self.curve_widget = ProbabilityCurveWidget(self, start_frame, end_frame)
        self.curve_widget.setWhatsThis(
            format_whats_this(
                "Defines the relative probability weight of sampling frames across the selected range. "
                "Higher curve regions are sampled more often; "
                "drop regions to <code>0</code> to exclude openings, endings, or credits.",
                title="Probability Curve Graph",
                doc_path="plugins/second-party/#comparison",
            )
        )
        self.curve_widget.points = current_points
        layout.addWidget(self.curve_widget, 1)

        button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
            | QDialogButtonBox.StandardButton.Reset,
            self,
        )
        button_box.accepted.connect(self.accept)
        button_box.rejected.connect(self.reject)
        button_box.button(QDialogButtonBox.StandardButton.Reset).clicked.connect(self.on_reset)

        layout.addWidget(button_box)

    @property
    def points(self) -> Sequence[QPointF]:
        return self.curve_widget.points

    @Slot()
    def on_reset(self) -> None:
        self.curve_widget.points = [QPointF(0.0, 1.0), QPointF(1.0, 1.0)]
