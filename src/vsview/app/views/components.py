from collections.abc import Generator, Sequence
from contextlib import contextmanager
from typing import Any, override

from jetpytools import copy_signature
from PySide6.QtCore import (
    QAbstractAnimation,
    QAbstractTableModel,
    QEasingCurve,
    QEvent,
    QModelIndex,
    QParallelAnimationGroup,
    QPoint,
    QPointF,
    QPropertyAnimation,
    QRectF,
    QSequentialAnimationGroup,
    QSignalBlocker,
    QSize,
    Qt,
    QTime,
    QTimer,
    QVariantAnimation,
    Signal,
    Slot,
)
from PySide6.QtGui import (
    QBrush,
    QColor,
    QHideEvent,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPalette,
    QPen,
    QResizeEvent,
    QShowEvent,
    QValidator,
)
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QBoxLayout,
    QButtonGroup,
    QCheckBox,
    QFormLayout,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QMenu,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QTimeEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ...assets import loading_icon
from ...types import Frame
from ..icon import IconReloadMixin
from ..utils import QWIDGETSIZE_MAX


class _OverlayWidget(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setVisible(False)

    @override
    def event(self, event: QEvent) -> bool:
        if event.type() in (
            QEvent.Type.MouseButtonPress,
            QEvent.Type.MouseButtonRelease,
            QEvent.Type.MouseButtonDblClick,
            QEvent.Type.MouseMove,
            QEvent.Type.Wheel,
            QEvent.Type.HoverEnter,
            QEvent.Type.HoverLeave,
            QEvent.Type.HoverMove,
            QEvent.Type.TabletPress,
            QEvent.Type.TabletRelease,
            QEvent.Type.TabletMove,
            QEvent.Type.TouchBegin,
            QEvent.Type.TouchUpdate,
            QEvent.Type.TouchEnd,
            QEvent.Type.TouchCancel,
            QEvent.Type.ContextMenu,
        ):
            event.accept()
            return True
        return super().event(event)


class BlockableWidget(QWidget):
    """
    A widget that can block all user interactions (mouse, keyboard, etc.)
    """

    @copy_signature(QWidget.__init__)
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._blocked = False
        self._overlay = _OverlayWidget(self)

    @override
    def setEnabled(self, arg__1: bool) -> None:
        self.blocked = not arg__1
        return super().setEnabled(arg__1)

    @override
    def setDisabled(self, arg__1: bool) -> None:
        self.blocked = arg__1
        return super().setDisabled(arg__1)

    @contextmanager
    def block(self) -> Generator[None]:
        was_blocked = self._blocked
        self.set_blocked(True)
        try:
            yield
        finally:
            self.set_blocked(was_blocked)

    def set_blocked(self, value: bool) -> None:
        if self._blocked != value:
            self._blocked = value
            if value:
                # Clear focus from any active descendant to prevent keyboard input
                window = self.window()
                if window:
                    focused = window.focusWidget()
                    if focused and (focused is self or self.isAncestorOf(focused)):
                        focused.clearFocus()
                self._overlay.setGeometry(self.rect())
                self._overlay.show()
                self._overlay.raise_()
            else:
                self._overlay.hide()
            self.update()

    @property
    def blocked(self) -> bool:
        return self._blocked

    @blocked.setter
    def blocked(self, value: bool) -> None:
        self.set_blocked(value)

    @override
    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._overlay.setGeometry(self.rect())

    @override
    def focusNextPrevChild(self, next: bool) -> bool:
        # Prevent tab focus transition when blocked
        if self._blocked:
            return False
        return super().focusNextPrevChild(next)

    @override
    def event(self, event: QEvent) -> bool:
        if self._blocked and event.type() in (
            QEvent.Type.KeyPress,
            QEvent.Type.KeyRelease,
            QEvent.Type.FocusIn,
            QEvent.Type.FocusOut,
            QEvent.Type.Shortcut,
            QEvent.Type.ShortcutOverride,
        ):
            event.accept()
            return True
        return super().event(event)


class SegmentedControl(QWidget, IconReloadMixin):
    """
    A segmented control widget for binary choices.

    Emits segmentChanged signal with the index of the selected segment.
    """

    segmentChanged = Signal(int)

    def __init__(
        self,
        labels: Sequence[str],
        parent: QWidget | None = None,
        direction: QBoxLayout.Direction = QBoxLayout.Direction.LeftToRight,
    ) -> None:
        super().__init__(parent)

        self.current_layout = QBoxLayout(direction, self)
        self.current_layout.setContentsMargins(2, 2, 2, 2)
        self.current_layout.setSpacing(2)

        self.button_group = QButtonGroup(self, exclusive=True)
        self.buttons = list[QPushButton]()

        for i, label in enumerate(labels):
            btn = QPushButton(label, self)
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)

            self.button_group.addButton(btn, i)
            self.buttons.append(btn)
            self.current_layout.addWidget(btn)

        if self.buttons:
            self.buttons[0].setChecked(True)

        self.button_group.idClicked.connect(self._on_button_clicked)
        self._update_button_colors()

        self.register_icon_callback(self._update_button_colors)

    @property
    def index(self) -> int:
        return self.button_group.checkedId()

    @index.setter
    def index(self, index: int) -> None:
        if 0 <= index < len(self.buttons):
            self.buttons[index].setChecked(True)
            self._update_button_colors()

    def _update_button_colors(self) -> None:
        states = {
            True: self.get_on_color_role(),
            False: QPalette.ColorRole.ButtonText,
        }

        for btn in self.buttons:
            palette = self.palette()
            palette.setColor(
                QPalette.ColorGroup.All,
                QPalette.ColorRole.ButtonText,
                palette.color(states[btn.isChecked()]),
            )
            btn.setPalette(palette)

    @Slot(int)
    def _on_button_clicked(self, button_id: int) -> None:
        self._update_button_colors()
        self.segmentChanged.emit(button_id)


class DockButton(QToolButton):
    """Dock toggle button styled as a splitter handle."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("dockButton")
        self.setCheckable(True)
        self.setChecked(False)  # Dock is hidden by default
        self.setFixedWidth(6)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("Toggle dock panel")
        self.setStyleSheet("""
            QToolButton#dockButton {
                background-color: palette(mid);
                border: none;
                border-radius: 0px;
            }
            QToolButton#dockButton:hover {
                background-color: palette(highlight);
            }
            QToolButton#dockButton:checked {
                background-color: palette(mid);
            }
            QToolButton#dockButton:checked:hover {
                background-color: palette(highlight);
            }
        """)


class CustomLoadingPage(QWidget):
    """Custom loading page with a bouncing icon and progress bar."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        self.loading_layout = QVBoxLayout(self)
        self.loading_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.progress_bar = QProgressBar(self)
        self.progress_bar.setRange(0, 0)  # Indeterminate
        self.progress_bar.setFixedWidth(500)
        self.progress_bar.setTextVisible(False)

        self.icon_label = QLabel(self)
        self.icon_label.setPixmap(loading_icon().pixmap(QSize(150, 150)))
        self.icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.icon_label.setMinimumHeight(150 + 30)  # Reserve space for bounce
        self.loading_layout.addWidget(self.icon_label)
        self.loading_layout.addWidget(QLabel("Loading...", self))
        self.loading_layout.addWidget(self.progress_bar)

        self.icon_animation = QVariantAnimation(
            self,
            startValue=0,
            endValue=0,
            duration=1500,
            easingCurve=QEasingCurve(QEasingCurve.Type.InBounce),
        )
        self.icon_animation.setLoopCount(-1)
        self.icon_animation.setKeyValueAt(0.5, 30)
        self.icon_animation.valueChanged.connect(self._update_bounce)

    @override
    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)

        if self.icon_animation.state() != QAbstractAnimation.State.Running:
            QTimer.singleShot(0, self, self.icon_animation.start)

    @override
    def hideEvent(self, event: QHideEvent) -> None:
        super().hideEvent(event)

        self.icon_animation.stop()

    @Slot(int)
    def _update_bounce(self, value: int) -> None:
        self.icon_label.setContentsMargins(0, 0, 0, value)


class AnimatedToggle(QCheckBox):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        self.setContentsMargins(8, 0, 8, 0)
        self.handle_position = 0.0

        self.animation = QVariantAnimation(self)
        self.animation.setEasingCurve(QEasingCurve.Type.InOutCubic)
        self.animation.setDuration(150)
        self.animation.valueChanged.connect(self._on_value_changed)

        self.stateChanged.connect(self._setup_animation)
        self._setup_colors()

    @property
    def is_dark(self) -> bool:
        return self.palette().color(QPalette.ColorRole.Window).valueF() < 0.5

    def _setup_colors(self) -> None:
        palette = self.palette()
        cg = QPalette.ColorGroup.Disabled
        cr = QPalette.ColorRole

        self.bar_checked = palette.color(cr.Accent)
        self.bar_checked_disabled = palette.color(cg, cr.Accent)

        if self.is_dark:
            self.bar = palette.color(cr.Light)
            self.bar_disabled = palette.color(cg, cr.Light).darker()
            self.handle = palette.color(cr.Midlight)
            self.handle_disabled = palette.color(cg, cr.Midlight).darker(225)
            self.handle_checked = palette.color(cr.Highlight)
            self.handle_checked_disabled = self.bar_checked_disabled.darker()

            # Contrast fallback if a dark theme sets Accent == Highlight
            if abs(self.bar_checked.lightnessF() - self.handle_checked.lightnessF()) < 0.15:
                self.handle_checked = palette.color(cr.HighlightedText)

            self.border = self.border_checked = self.border_disabled = self.border_checked_disabled = None
            self.handle_border = self.handle_border_checked = self.handle_border_disabled = (
                self.handle_border_checked_disabled
            ) = None
        else:
            self.bar = palette.color(cr.Base)
            self.bar_disabled = palette.color(cg, cr.Base)

            self.border = self.handle = self.handle_border = self.handle_border_checked = palette.color(cr.Dark)
            self.border_disabled = self.handle_disabled = self.handle_border_disabled = (
                self.handle_border_checked_disabled
            ) = palette.color(cg, cr.Mid)
            self.border_checked = self.bar_checked
            self.border_checked_disabled = self.bar_checked_disabled

            handle_checked = palette.color(cr.HighlightedText)
            if abs(self.bar_checked.lightnessF() - handle_checked.lightnessF()) < 0.35:
                handle_checked = QColor(
                    Qt.GlobalColor.white if self.bar_checked.lightnessF() < 0.55 else Qt.GlobalColor.black
                )
            self.handle_checked = handle_checked
            self.handle_checked_disabled = palette.color(cg, cr.HighlightedText)

    @override
    def sizeHint(self) -> QSize:
        return QSize(58, 30)

    @override
    def hitButton(self, pos: QPoint) -> bool:
        return self.contentsRect().contains(pos)

    @override
    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        # Sync handle position with initial checked state without animation
        self.handle_position = 1.0 if self.isChecked() else 0.0

    @override
    def paintEvent(self, e: QPaintEvent) -> None:
        self._setup_colors()
        cont_rect = self.contentsRect()
        handle_radius = round(0.40 * cont_rect.height())
        t = self.handle_position

        bar = self._active_color(self.bar, self.bar_checked, self.bar_disabled, self.bar_checked_disabled, t)
        handle = self._active_color(
            self.handle, self.handle_checked, self.handle_disabled, self.handle_checked_disabled, t
        )

        # Subtle pulse effect: handle stretches slightly mid-animation
        pulse = 1.0 + 0.15 * (1.0 - abs(2.0 * t - 1.0))  # peaks at t=0.5
        handle_width = handle_radius * pulse

        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)

            bar_rect = QRectF(0, 0, cont_rect.width() - handle_radius, 0.60 * cont_rect.height())
            bar_rect.moveCenter(cont_rect.center())
            rounding = bar_rect.height() / 2

            bar_pen = self._border_pen(
                self.border,
                self.border_checked,
                self.border_disabled,
                self.border_checked_disabled,
                t,
            )
            p.setPen(bar_pen)
            p.setBrush(QBrush(bar))
            p.drawRoundedRect(
                bar_rect.adjusted(0.5, 0.5, -0.5, -0.5) if bar_pen != Qt.PenStyle.NoPen else bar_rect,
                rounding,
                rounding,
            )

            trail_length = cont_rect.width() - 2 * handle_radius
            x_pos = cont_rect.x() + handle_radius + trail_length * t

            p.setPen(
                self._border_pen(
                    self.handle_border,
                    self.handle_border_checked,
                    self.handle_border_disabled,
                    self.handle_border_checked_disabled,
                    t,
                )
            )
            p.setBrush(QBrush(handle))
            p.drawEllipse(QPointF(x_pos, bar_rect.center().y()), handle_width, handle_radius)

    @Slot(int)
    def _setup_animation(self, value: int) -> None:
        self.animation.stop()
        self.animation.setStartValue(self.handle_position)
        self.animation.setEndValue(1.0 if value else 0.0)
        self.animation.start()

    @Slot(float)
    def _on_value_changed(self, value: float) -> None:
        self.handle_position = value
        self.update()

    def _active_color(
        self,
        normal: QColor,
        checked: QColor,
        disabled: QColor,
        disabled_checked: QColor,
        t: float,
    ) -> QColor:
        c1 = normal if self.isEnabled() else disabled
        c2 = checked if self.isEnabled() else disabled_checked
        return self._interpolate_color(c1, c2, t)

    def _border_pen(
        self,
        normal: QColor | None,
        checked: QColor | None,
        disabled: QColor | None,
        disabled_checked: QColor | None,
        t: float,
    ) -> QPen | Qt.PenStyle:
        c1 = normal if self.isEnabled() else disabled
        c2 = checked if self.isEnabled() else disabled_checked
        if c1 is not None and c2 is not None:
            pen = QPen(self._interpolate_color(c1, c2, t), 1)
            pen.setCosmetic(True)
            return pen
        return Qt.PenStyle.NoPen

    def _interpolate_color(self, c1: QColor, c2: QColor, t: float) -> QColor:
        return QColor(
            round(c1.red() + (c2.red() - c1.red()) * t),
            round(c1.green() + (c2.green() - c1.green()) * t),
            round(c1.blue() + (c2.blue() - c1.blue()) * t),
            round(c1.alpha() + (c2.alpha() - c1.alpha()) * t),
        )


class Accordion(QFrame):
    HEADER_STYLE = """
    QToolButton {
        border: none;
        padding: 6px 6px;
        font-weight: bold;
        text-align: left;
    }
    QToolButton:hover {
        background-color: palette(midlight);
    }
    """

    def __init__(self, title: str, parent: QWidget | None = None, collapsed: bool = False) -> None:
        super().__init__(parent)

        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setFrameShadow(QFrame.Shadow.Raised)

        self.main_layout = QVBoxLayout(self)
        self.main_layout.setContentsMargins(0, 0, 0, 0)
        self.main_layout.setSpacing(0)

        self.header = QToolButton(self)
        self.header.setText(f"  {title}")
        self.header.setCheckable(True)
        self.header.setChecked(not collapsed)
        self.header.setArrowType(Qt.ArrowType.DownArrow if not collapsed else Qt.ArrowType.RightArrow)
        self.header.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.header.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.header.setSizePolicy(
            self.header.sizePolicy().horizontalPolicy(),
            self.header.sizePolicy().verticalPolicy(),
        )
        self.header.setStyleSheet(self.HEADER_STYLE)
        self.header.toggled.connect(self.on_toggle)
        self.main_layout.addWidget(self.header)

        self.content = QWidget(self)
        self.content_layout = QVBoxLayout(self.content)
        self.content_layout.setContentsMargins(12, 8, 12, 8)
        self.content_layout.setSpacing(6)
        self.main_layout.addWidget(self.content)

        self.animation = QParallelAnimationGroup(self)
        self.anim_content = QPropertyAnimation(self.content, b"maximumHeight")
        self.anim_self = QPropertyAnimation(self, b"maximumHeight")
        self.animation.addAnimation(self.anim_content)
        self.animation.addAnimation(self.anim_self)

        self.anim_content.setDuration(120)
        self.anim_self.setDuration(120)
        self.anim_content.setEasingCurve(QEasingCurve.Type.InOutQuad)
        self.anim_self.setEasingCurve(QEasingCurve.Type.InOutQuad)
        self.animation.finished.connect(self._on_animation_finished)

        if collapsed:
            self.set_expanded(False, animate=False)

    def add_widget(self, widget: QWidget) -> None:
        self.content_layout.addWidget(widget)

    def add_form_layout(self) -> QFormLayout:
        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setSpacing(8)
        self.content_layout.addLayout(form)
        return form

    def add_hlayout(self) -> QHBoxLayout:
        layout = QHBoxLayout()
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        self.content_layout.addLayout(layout)
        return layout

    def set_expanded(self, expanded: bool, *, animate: bool = True) -> None:
        if animate:
            if self.header.isChecked() != expanded:
                self.header.setChecked(expanded)
            return

        self.animation.stop()
        with QSignalBlocker(self.header):
            self.header.setChecked(expanded)
        self.header.setArrowType(Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow)
        self.content.setUpdatesEnabled(True)

        if expanded:
            self.setMaximumHeight(QWIDGETSIZE_MAX)
            self.content.setMaximumHeight(QWIDGETSIZE_MAX)
            self.content.setMinimumHeight(0)
            self.content.show()
        else:
            self.content.hide()
            self.content.setMaximumHeight(0)
            self.content.setMinimumHeight(0)
            self.setMaximumHeight(self.header.sizeHint().height() + 4)

    @Slot()
    def _on_animation_finished(self) -> None:
        self.set_expanded(self.header.isChecked(), animate=False)

    @Slot(bool)
    def on_toggle(self, checked: bool) -> None:
        self.header.setArrowType(Qt.ArrowType.DownArrow if checked else Qt.ArrowType.RightArrow)

        self.animation.stop()

        header_h = self.header.sizeHint().height() + 4
        content_h = self.content.sizeHint().height()
        total_h = header_h + content_h

        if checked:
            self.content.show()
            self.content.setUpdatesEnabled(True)
            self.content.setMinimumHeight(0)
            self.anim_content.setStartValue(0)
            self.anim_content.setEndValue(content_h)
            self.anim_self.setStartValue(header_h)
            self.anim_self.setEndValue(total_h)
        else:
            self.content.setUpdatesEnabled(False)
            self.content.setMinimumHeight(0)
            self.anim_content.setStartValue(self.content.height())
            self.anim_content.setEndValue(0)
            self.anim_self.setStartValue(self.height())
            self.anim_self.setEndValue(header_h)

        self.animation.start()


class AbstractTableModel(QAbstractTableModel):
    @contextmanager
    def insert_rows(self, first: int, last: int | None = None) -> Generator[None]:
        self.beginInsertRows(QModelIndex(), first, last or first)
        try:
            yield
        finally:
            self.endInsertRows()

    @contextmanager
    def remove_rows(self, first: int, last: int | None = None) -> Generator[None]:
        self.beginRemoveRows(QModelIndex(), first, last or first)
        try:
            yield
        finally:
            self.endRemoveRows()

    @contextmanager
    def reset_model(self) -> Generator[None]:
        self.beginResetModel()
        try:
            yield
        finally:
            self.endResetModel()


class NonClosingMenu(QMenu):
    @override
    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if action := self.actionAt(event.position().toPoint()):
            return action.trigger()

        return super().mouseReleaseEvent(event)


def _show_focus_for_user(self: QAbstractSpinBox) -> None:
    self.setFocus()
    self.selectAll()

    accent = self.palette().color(QPalette.ColorRole.Accent)
    effect = QGraphicsDropShadowEffect(self)
    effect.setBlurRadius(0)
    effect.setColor(accent)
    effect.setOffset(0, 0)
    self.setGraphicsEffect(effect)

    # Ramp up: fast
    anim_in = QPropertyAnimation(effect, b"blurRadius", self)
    anim_in.setDuration(200)
    anim_in.setStartValue(0.0)
    anim_in.setEndValue(50.0)
    anim_in.setEasingCurve(QEasingCurve.Type.OutCubic)

    # Decay: slow fade
    anim_out = QPropertyAnimation(effect, b"blurRadius", self)
    anim_out.setDuration(800)
    anim_out.setStartValue(50.0)
    anim_out.setEndValue(0.0)
    anim_out.setEasingCurve(QEasingCurve.Type.InCubic)

    group = QSequentialAnimationGroup(self)
    group.addAnimation(anim_in)
    group.addAnimation(anim_out)
    group.finished.connect(effect.deleteLater)
    group.start(QSequentialAnimationGroup.DeletionPolicy.DeleteWhenStopped)


class FrameEdit(QSpinBox):
    frameChanged = Signal(Frame, Frame)

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.valueChanged.connect(self._on_value_changed)

        self.setMinimum(0)
        self.setKeyboardTracking(False)

        self.old_value = self.value()

    @override
    def validate(self, input_text: str, pos: int) -> tuple[QValidator.State, str, int]:
        if input_text.isdigit():
            val = int(input_text)

            if val > self.maximum():
                max_str = str(self.maximum())
                return QValidator.State.Acceptable, max_str, len(max_str)

        return super().validate(input_text, pos)

    show_focus_for_user = _show_focus_for_user

    @Slot(int)
    def _on_value_changed(self, value: int) -> None:
        self.frameChanged.emit(Frame(value), Frame(self.old_value))
        self.old_value = value


class TimeEdit(QTimeEdit):
    valueChanged = Signal(QTime, QTime)

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.timeChanged.connect(self._on_time_changed)

        self.setDisplayFormat("HH:mm:ss.zzz")
        self.setButtonSymbols(QTimeEdit.ButtonSymbols.NoButtons)
        self.setMinimumTime(QTime())
        self.setKeyboardTracking(False)

        self.old_time = self.time()

    show_focus_for_user = _show_focus_for_user

    @Slot(QTime)
    def _on_time_changed(self, value: QTime) -> None:
        self.valueChanged.emit(self.time(), self.old_time)
        self.old_time = self.time()


class StepSpinBox(QSpinBox):
    @override
    def stepBy(self, steps: int) -> None:
        if self.value() == 1 and steps < 0:
            self.setValue(-1)
        elif self.value() == -1 and steps > 0:
            self.setValue(1)
        else:
            super().stepBy(steps)
