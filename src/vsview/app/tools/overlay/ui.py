import math
from bisect import bisect_right
from typing import override

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QMouseEvent, QPainter, QPaintEvent, QPen
from PySide6.QtWidgets import QComboBox, QFrame, QHBoxLayout, QRadioButton, QSlider, QSpinBox, QToolButton, QWidget

from vsview.api import ColorPickerInput, format_whats_this

from .constants import SELECTION_WIDTH_MAX, SELECTION_WIDTH_MIN, BlendMode


class LayerRow(QFrame):
    PROGRESS_SEGMENT_FRACTION = 0.3
    PROGRESS_FADE_FRACTION = 0.3
    PROGRESS_SAMPLE_STEP = 3.0
    PROGRESS_WIDTH = 2
    ROW_CORNER_RADIUS = 4

    selectRequested = Signal()

    def __init__(self, remove_btn: QToolButton, parent: QWidget | None = None, opacity_max: int = 100) -> None:
        super().__init__(parent)
        self._pending = False
        self._phase = 0.0
        self._sample_key: tuple[float, ...] | None = None
        self._sample_lengths = list[float]()
        self._sample_points = list[QPointF]()

        self.select_radio = QRadioButton(self)
        self.select_radio.setToolTip("Select layer for region editing")
        self.select_radio.setWhatsThis(
            format_whats_this(
                "Marks this layer as active so you can draw or resize its region "
                "when <b>Edit Layer Regions</b> is toggled on.",
                title="Active Overlay Layer",
                doc_path="plugins/first-party/#overlay",
            )
        )

        self.source_combo = QComboBox(self)
        self.source_combo.setWhatsThis(
            format_whats_this(
                "Selects which VapourSynth video output is rendered in this overlay layer.",
                title="Layer Source Output",
                doc_path="plugins/first-party/#overlay",
            )
        )

        self.blend_mode_combo = QComboBox(self)
        for mode in BlendMode:
            self.blend_mode_combo.addItem(mode.label, mode)
        self.blend_mode_combo.setToolTip("Blend mode for compositing this layer")
        self.blend_mode_combo.setWhatsThis(
            format_whats_this(
                "Compositing mode (such as Normal, Difference, Exclusion, or Multiply) used to blend this layer "
                "over the active output.",
                title="Blend Mode",
                doc_path="plugins/first-party/#overlay",
            )
        )

        self.width_spin = QSpinBox(self, suffix=" px", minimum=SELECTION_WIDTH_MIN, maximum=SELECTION_WIDTH_MAX)
        self.width_spin.setToolTip("Outline thickness in pixels")
        self.width_spin.setWhatsThis(
            format_whats_this(
                "Border thickness (in pixels) drawn around this layer's region rectangle. "
                "Set to <code>0</code> to hide the border.",
                title="Outline Width",
                doc_path="plugins/first-party/#overlay",
            )
        )

        self.opacity_slider = QSlider(Qt.Orientation.Horizontal, self)
        self.opacity_slider.setRange(0, opacity_max)
        self.opacity_slider.setMaximumWidth(120)
        self.opacity_slider.setWhatsThis(
            format_whats_this(
                "Controls the transparency (0-100%) of this overlay layer over the base output.",
                title="Layer Opacity",
                doc_path="plugins/first-party/#overlay",
            )
        )

        self.color_picker = ColorPickerInput(self, show_hex=False)
        self.color_picker.setToolTip("Selection outline color")
        self.color_picker.setWhatsThis(
            format_whats_this(
                "Outline color used to distinguish this layer's region rectangle in the frame viewer.",
                title="Outline Color",
                doc_path="plugins/first-party/#overlay",
            )
        )

        self.remove_btn = remove_btn
        self.remove_btn.setParent(self)
        self.remove_btn.setWhatsThis(
            format_whats_this(
                "Removes this overlay layer from the workspace.",
                title="Remove Layer",
                doc_path="plugins/first-party/#overlay",
            )
        )

        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 2, 4, 2)
        layout.setSpacing(6)
        layout.addWidget(self.select_radio)
        layout.addWidget(self.source_combo, 1)
        layout.addWidget(self.blend_mode_combo)
        layout.addWidget(self.width_spin)
        layout.addWidget(self.opacity_slider)
        layout.addWidget(self.color_picker)
        layout.addWidget(self.remove_btn)

        self.source_combo.activated.connect(lambda _: self.selectRequested.emit())
        self.blend_mode_combo.activated.connect(lambda _: self.selectRequested.emit())
        self.width_spin.valueChanged.connect(lambda _: self.selectRequested.emit())
        self.opacity_slider.actionTriggered.connect(lambda _: self.selectRequested.emit())
        self.color_picker.swatch.clicked.connect(self.selectRequested)

    @property
    def pending(self) -> bool:
        return self._pending

    @pending.setter
    def pending(self, value: bool) -> None:
        if self._pending != value:
            self._pending = value
            if not value:
                self._phase = 0.0
            self.update()

    @override
    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.selectRequested.emit()
        super().mousePressEvent(event)

    @override
    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        if not self._pending:
            return

        rect = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        if rect.width() <= 0 or rect.height() <= 0:
            return
        radius = min(self.ROW_CORNER_RADIUS, rect.width() / 2, rect.height() / 2)
        lengths, points = self._perimeter_samples(rect, radius)
        if (perimeter := lengths[-1]) <= 0:
            return
        start = self._phase * perimeter
        segment = perimeter * self.PROGRESS_SEGMENT_FRACTION

        steps = max(2, math.ceil(segment / self.PROGRESS_SAMPLE_STEP))
        base_color = self.color_picker.color
        pen = QPen(base_color, self.PROGRESS_WIDTH, c=Qt.PenCapStyle.FlatCap)
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            for k in range(steps):
                p0 = self._point_at(lengths, points, (start + segment * k / steps) % perimeter)
                p1 = self._point_at(lengths, points, (start + segment * (k + 1) / steps) % perimeter)
                color = QColor(base_color)
                color.setAlphaF(self._fade_alpha((k + 0.5) / steps))
                pen.setColor(color)
                painter.setPen(pen)
                painter.drawLine(p0, p1)

    def advance_progress(self, delta: float) -> None:
        if not self._pending:
            return
        self._phase = (self._phase + delta) % 1.0
        self.update()

    def _perimeter_samples(self, rect: QRectF, radius: float) -> tuple[list[float], list[QPointF]]:
        key = (rect.x(), rect.y(), rect.width(), rect.height(), radius)
        if key == self._sample_key:
            return self._sample_lengths, self._sample_points

        x, y, w, h = rect.x(), rect.y(), rect.width(), rect.height()
        edges = (
            (QPointF(x + radius, y), QPointF(x + w - radius, y)),
            (QPointF(x + w, y + radius), QPointF(x + w, y + h - radius)),
            (QPointF(x + w - radius, y + h), QPointF(x + radius, y + h)),
            (QPointF(x, y + h - radius), QPointF(x, y + radius)),
        )
        arcs = (
            (x + w - radius, y + radius, -90.0, 0.0),
            (x + w - radius, y + h - radius, 0.0, 90.0),
            (x + radius, y + h - radius, 90.0, 180.0),
            (x + radius, y + radius, 180.0, 270.0),
        )

        lengths = [0.0]
        points = [edges[0][0]]
        s = 0.0
        for (p0, p1), (cx, cy, a0, a1) in zip(edges, arcs):
            length = math.hypot(p1.x() - p0.x(), p1.y() - p0.y())
            n = max(1, math.ceil(length / self.PROGRESS_SAMPLE_STEP))
            for k in range(1, n + 1):
                t = k / n
                s += length / n
                lengths.append(s)
                points.append(QPointF(p0.x() + (p1.x() - p0.x()) * t, p0.y() + (p1.y() - p0.y()) * t))

            arc_length = radius * math.radians(a1 - a0)
            n = max(1, math.ceil(arc_length / self.PROGRESS_SAMPLE_STEP))
            for k in range(1, n + 1):
                angle = math.radians(a0 + (a1 - a0) * k / n)
                s += arc_length / n
                lengths.append(s)
                points.append(QPointF(cx + radius * math.cos(angle), cy + radius * math.sin(angle)))

        self._sample_key = key
        self._sample_lengths = lengths
        self._sample_points = points
        return lengths, points

    @staticmethod
    def _fade_alpha(t: float) -> float:
        fade = LayerRow.PROGRESS_FADE_FRACTION
        if t < fade:
            u = t / fade
        elif t > 1.0 - fade:
            u = (1.0 - t) / fade
        else:
            return 1.0
        return u * u * (3.0 - 2.0 * u)

    @staticmethod
    def _point_at(lengths: list[float], points: list[QPointF], s: float) -> QPointF:
        i = max(bisect_right(lengths, s) - 1, 0)
        if i >= len(lengths) - 1:
            return points[0]

        s0, s1 = lengths[i], lengths[i + 1]
        if s1 <= s0:
            return points[i]

        t = (s - s0) / (s1 - s0)
        p0, p1 = points[i], points[i + 1]
        return QPointF(p0.x() + (p1.x() - p0.x()) * t, p0.y() + (p1.y() - p0.y()) * t)
