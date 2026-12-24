from logging import getLogger
from typing import override

from jetpytools import fallback
from PySide6.QtCore import QTimer, Slot
from PySide6.QtGui import QCloseEvent, QHideEvent, QResizeEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QLabel,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import Shiboken
from vsengine import UnifiedFuture
from vstools import core, vs

from vsview.api import PluginAPI, VideoOutputProxy, WidgetPluginBase, assert_main_thread, from_thread, run_in_background

from .cie import CIEDiagramContainerWidget
from .levels import HistogramContainerWidget
from .luma import LumaContainerWidget
from .settings import CieMode, GlobalSettings, RenderMode
from .ui import DiagramToolBar
from .vectorscope import VectorscopeContainerWidget
from .waveform import WaveformContainerWidget

logger = getLogger(__name__)


class HistogramPlugin(WidgetPluginBase[GlobalSettings]):
    identifier = "jet_vsview_histogram"
    display_name = "Histogram"
    default_visible_as_dock = False
    default_visible_as_panel = True

    def __init__(self, parent: QWidget, api: PluginAPI) -> None:
        super().__init__(parent, api)

        self.tab_widget = QTabWidget(self)
        self.setup_levels()
        self.setup_luma()
        self.setup_vectorscope()
        self.setup_waveform()
        self.setup_cie()

        # Set default tab
        self.tab_widget.setCurrentIndex(self.settings.global_.selected_tab)
        self.tab_widget.currentChanged.connect(self.on_tab_changed)

        # Main Layout
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.addWidget(self.tab_widget)

        self.cie_nodes = dict[VideoOutputProxy, tuple[vs.VideoNode, vs.VideoNode]]()
        self._update_generation = 0

        self._resize_timer = QTimer(self, singleShot=True, interval=60)
        self._resize_timer.timeout.connect(self.update_histogram)

        self.api.register_on_destroy(self._on_destroy)

    def setup_levels(self) -> None:
        container = QWidget(self)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)

        # Levels controls
        controls_toolbar = DiagramToolBar(container, movable=False, floatable=False)

        bin_label = QLabel("Bin resolution:", container)
        controls_toolbar.addWidget(bin_label)

        self.levels_bin_combo = QComboBox(container)
        self.levels_bin_combo.addItem("Auto (Width-based)", 0)
        self.levels_bin_combo.addItem("256 bins", 256)
        self.levels_bin_combo.addItem("512 bins", 512)
        self.levels_bin_combo.addItem("1024 bins", 1024)
        self.levels_bin_combo.setToolTip(
            "Target number of histogram bins.\n'Auto' dynamically scales based on panel width."
        )
        self.levels_bin_combo.setCurrentIndex(self.levels_bin_combo.findData(self.settings.global_.levels.bin_res))
        self.levels_bin_combo.currentIndexChanged.connect(self.on_levels_bin_resolution_changed)
        controls_toolbar.addWidget(self.levels_bin_combo)

        factor_label = QLabel("Clamp factor", container)
        controls_toolbar.addWidget(factor_label)

        self.levels_factor_spin = QDoubleSpinBox(
            container,
            suffix=" %",
            decimals=3,
            minimum=0.001,
            maximum=100.0,
            singleStep=0.001,
            value=self.settings.global_.levels.factor,
        )
        self.levels_factor_spin.setToolTip(
            "Clamping threshold for peak pixel counts\nto make smaller peaks visible (0.001% to 100%)"
        )
        self.levels_factor_spin.valueChanged.connect(self.on_levels_factor_changed)
        controls_toolbar.addWidget(self.levels_factor_spin)

        self.levels_unsafe_checkbox = QCheckBox("Show unsafe zones", container)
        self.levels_unsafe_checkbox.setChecked(self.settings.global_.levels.show_unsafe)
        self.levels_unsafe_checkbox.setToolTip("Highlight broadcast unsafe ranges in YUV format.")
        self.levels_unsafe_checkbox.stateChanged.connect(self.on_levels_unsafe_zones_changed)
        controls_toolbar.addWidget(self.levels_unsafe_checkbox)

        self.levels_container = HistogramContainerWidget(container, self.api, self.settings)
        layout.addWidget(controls_toolbar)
        layout.addWidget(self.levels_container)

        self.tab_widget.addTab(container, "Levels")

    def setup_luma(self) -> None:
        container = QWidget(self)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)

        controls_toolbar = DiagramToolBar(container, movable=False, floatable=False)

        shift_label = QLabel("Frequency (Shift):", container)
        controls_toolbar.addWidget(shift_label)

        self.luma_shift_combo = QComboBox(container)
        for i in range(1, 8 + 1):
            self.luma_shift_combo.addItem(f"{2**i} cycles ({i})", i)
        self.luma_shift_combo.setToolTip("Controls the number of luma cycles displayed across the scope.")
        self.luma_shift_combo.setCurrentIndex(self.luma_shift_combo.findData(self.settings.global_.luma.shift))
        self.luma_shift_combo.currentIndexChanged.connect(self.on_luma_shift_changed)
        controls_toolbar.addWidget(self.luma_shift_combo)

        self.luma_sawtooth_checkbox = QCheckBox("Sawtooth style", container)
        self.luma_sawtooth_checkbox.setChecked(self.settings.global_.luma.sawtooth)
        self.luma_sawtooth_checkbox.setToolTip("Switches the rendering style from sine-like to a sawtooth waveform.")
        self.luma_sawtooth_checkbox.stateChanged.connect(self.on_luma_sawtooth_changed)
        controls_toolbar.addWidget(self.luma_sawtooth_checkbox)

        self.luma_container = LumaContainerWidget(container, self.api, self.settings)
        layout.addWidget(controls_toolbar)
        layout.addWidget(self.luma_container)

        self.tab_widget.addTab(container, "Luma")

    def setup_vectorscope(self) -> None:
        container = QWidget(self)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)

        # Vectorscope controls
        controls_toolbar = DiagramToolBar(container, movable=False, floatable=False)

        mode_label = QLabel("Vectorscope mode:", container)
        controls_toolbar.addWidget(mode_label)

        self.vectorscope_mode_combo = QComboBox(container)
        self.vectorscope_mode_combo.addItem("Density", RenderMode.DENSITY)
        self.vectorscope_mode_combo.addItem("Chroma Wheel", RenderMode.CHROMA_WHEEL)
        self.vectorscope_mode_combo.addItem("Pixel Color", RenderMode.PIXEL_COLOR)
        self.vectorscope_mode_combo.setToolTip(
            "Display mode for vectorscope plots:\n"
            "- Density: logarithmic heat-map with phosphor color table\n"
            "- Chroma Wheel: density map drawn over a full-color UV background wheel\n"
            "- Pixel Color: each pixel plotted at its actual RGB-converted color"
        )
        self.vectorscope_mode_combo.setCurrentIndex(self.settings.global_.vectorscope.mode)
        self.vectorscope_mode_combo.currentIndexChanged.connect(self.on_vectorscope_mode_changed)
        controls_toolbar.addWidget(self.vectorscope_mode_combo)

        res_label = QLabel("Resolution:", container)
        controls_toolbar.addWidget(res_label)

        self.vectorscope_res_combo = QComboBox(container)
        self.vectorscope_res_combo.addItem("Auto", 0)
        self.vectorscope_res_combo.addItem("256x256", 256)
        self.vectorscope_res_combo.addItem("512x512", 512)
        self.vectorscope_res_combo.addItem("1024x1024", 1024)
        self.vectorscope_res_combo.setToolTip(
            "Size of the internal scope image (square).\n'Auto' caps to the bit depth limit."
        )
        self.vectorscope_res_combo.setCurrentIndex(
            self.vectorscope_res_combo.findData(self.settings.global_.vectorscope.res)
        )
        self.vectorscope_res_combo.currentIndexChanged.connect(self.on_vectorscope_resolution_changed)
        controls_toolbar.addWidget(self.vectorscope_res_combo)

        matrix_label = QLabel("Matrix:", container)
        controls_toolbar.addWidget(matrix_label)

        self.vectorscope_matrix_combo = QComboBox(container)
        self.vectorscope_matrix_combo.addItem("Auto", "auto")
        self.vectorscope_matrix_combo.addItem("BT.709", "bt709")
        self.vectorscope_matrix_combo.addItem("BT.601", "bt601")
        self.vectorscope_matrix_combo.addItem("BT.2020", "bt2020")
        self.vectorscope_matrix_combo.addItem("ST 240M", "st240m")
        self.vectorscope_matrix_combo.setToolTip(
            "Color matrix coefficients used for target graticules and signal conversion.\n"
            "'Auto' detects from clip properties or resolution."
        )
        self.vectorscope_matrix_combo.setCurrentIndex(
            self.vectorscope_matrix_combo.findData(self.settings.global_.vectorscope.matrix)
        )
        self.vectorscope_matrix_combo.currentIndexChanged.connect(self.on_vectorscope_matrix_changed)
        controls_toolbar.addWidget(self.vectorscope_matrix_combo)

        luma_label = QLabel("Luma:", container)
        controls_toolbar.addWidget(luma_label)

        self.vectorscope_luma_spin = QDoubleSpinBox(
            container,
            decimals=2,
            minimum=0.01,
            maximum=2.0,
            value=self.settings.global_.vectorscope.luma,
        )
        self.vectorscope_luma_spin.setToolTip(
            "Fixed luma value used for color reconstruction in Chroma Wheel mode.\nOnly active in Chroma Wheel mode."
        )
        self.vectorscope_luma_spin.valueChanged.connect(self.on_vectorscope_luma_changed)
        self.vectorscope_luma_spin.setEnabled(self.settings.global_.vectorscope.mode == RenderMode.CHROMA_WHEEL)
        controls_toolbar.addWidget(self.vectorscope_luma_spin)

        self.vectorscope_container = VectorscopeContainerWidget(self, self.api, self.settings)
        layout.addWidget(controls_toolbar)
        layout.addWidget(self.vectorscope_container)

        self.tab_widget.addTab(container, "Vectorscope")

    def setup_waveform(self) -> None:
        container = QWidget(self)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)

        # Waveform controls
        controls_toolbar = DiagramToolBar(container, movable=False, floatable=False)

        mode_label = QLabel("Waveform mode:", container)
        controls_toolbar.addWidget(mode_label)

        self.waveform_mode_combo = QComboBox(container)
        self.waveform_mode_combo.addItem("Luma", "luma")
        self.waveform_mode_combo.addItem("RGB/YUV Parade", "parade")
        self.waveform_mode_combo.setToolTip(
            "Waveform rendering layout:\n"
            "- Luma: single Y-plane waveform\n"
            "- RGB/YUV Parade: one waveform per plane side-by-side"
        )
        self.waveform_mode_combo.setCurrentIndex(self.waveform_mode_combo.findData(self.settings.global_.waveform.mode))
        self.waveform_mode_combo.currentIndexChanged.connect(self.on_waveform_mode_changed)
        controls_toolbar.addWidget(self.waveform_mode_combo)

        res_label = QLabel("Resolution:", container)
        controls_toolbar.addWidget(res_label)

        self.waveform_res_combo = QComboBox(container)
        self.waveform_res_combo.addItem("Auto", 0)
        self.waveform_res_combo.addItem("256 lines", 256)
        self.waveform_res_combo.addItem("512 lines", 512)
        self.waveform_res_combo.addItem("1024 lines", 1024)
        self.waveform_res_combo.setToolTip("Vertical resolution of the scope.\n'Auto' caps to the bit depth limit.")
        self.waveform_res_combo.setCurrentIndex(self.waveform_res_combo.findData(self.settings.global_.waveform.res))
        self.waveform_res_combo.currentIndexChanged.connect(self.on_waveform_resolution_changed)
        controls_toolbar.addWidget(self.waveform_res_combo)

        self.waveform_zones_checkbox = QCheckBox("Show zones", container)
        self.waveform_zones_checkbox.setChecked(self.settings.global_.waveform.show_zones)
        self.waveform_zones_checkbox.setToolTip(
            "Overlay neutral lines and broadcast-limit lines\n"
            "(16/235 for luma, 16/240 for chroma) with shaded unsafe regions."
        )
        self.waveform_zones_checkbox.stateChanged.connect(self.on_waveform_unsafe_changed)
        controls_toolbar.addWidget(self.waveform_zones_checkbox)

        self.waveform_dynamic_checkbox = QCheckBox("Dynamic gain", container)
        self.waveform_dynamic_checkbox.setChecked(self.settings.global_.waveform.dynamic_gain)
        self.waveform_dynamic_checkbox.setToolTip(
            "When enabled, scales brightness relative to the densest column.\n"
            "When disabled, scales relative to the frame height."
        )
        self.waveform_dynamic_checkbox.stateChanged.connect(self.on_waveform_dynamic_gain_changed)
        controls_toolbar.addWidget(self.waveform_dynamic_checkbox)

        gain_label = QLabel("Gain:", container)
        controls_toolbar.addWidget(gain_label)

        self.waveform_gain_spin = QDoubleSpinBox(
            container,
            suffix="x",
            decimals=1,
            minimum=0.1,
            maximum=10.0,
            singleStep=0.1,
            value=self.settings.global_.waveform.gain,
        )
        self.waveform_gain_spin.setToolTip("Brightness multiplier applied on top of the logarithmic scale.")
        self.waveform_gain_spin.valueChanged.connect(self.on_waveform_gain_changed)
        controls_toolbar.addWidget(self.waveform_gain_spin)

        self.waveform_container = WaveformContainerWidget(container, self.api, self.settings)
        layout.addWidget(controls_toolbar)
        layout.addWidget(self.waveform_container)

        self.tab_widget.addTab(container, "Waveform")

    def setup_cie(self) -> None:
        container = QWidget(self)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)

        controls_toolbar = DiagramToolBar(container, movable=False, floatable=False)

        mode_label = QLabel("CIE Mode:", container)
        controls_toolbar.addWidget(mode_label)

        self.cie_mode_combo = QComboBox(container)
        self.cie_mode_combo.addItem("CIE 1931 (xy)", CieMode.CIE_1931)
        self.cie_mode_combo.addItem("CIE 1976 (u'v')", CieMode.CIE_1976)
        self.cie_mode_combo.setCurrentIndex(self.settings.global_.cie.mode)
        self.cie_mode_combo.currentIndexChanged.connect(self.on_cie_mode_changed)
        controls_toolbar.addWidget(self.cie_mode_combo)

        render_mode_label = QLabel("Render Mode:", container)
        controls_toolbar.addWidget(render_mode_label)

        self.cie_render_mode_combo = QComboBox(container)
        self.cie_render_mode_combo.addItem("Density", RenderMode.DENSITY)
        self.cie_render_mode_combo.addItem("Chroma Wheel", RenderMode.CHROMA_WHEEL)
        self.cie_render_mode_combo.addItem("Pixel Color", RenderMode.PIXEL_COLOR)
        self.cie_render_mode_combo.setToolTip(
            "Display mode for CIE diagram plots:\n"
            "- Density: logarithmic heat-map with phosphor color table\n"
            "- Chroma Wheel: density map drawn over a full-color background diagram\n"
            "- Pixel Color: each pixel plotted at its actual RGB color"
        )
        self.cie_render_mode_combo.setCurrentIndex(self.settings.global_.cie.render_mode)
        self.cie_render_mode_combo.currentIndexChanged.connect(self.on_cie_render_mode_changed)
        controls_toolbar.addWidget(self.cie_render_mode_combo)

        res_label = QLabel("Resolution:", container)
        controls_toolbar.addWidget(res_label)

        self.cie_res_combo = QComboBox(container)
        self.cie_res_combo.addItem("Native", 0)
        self.cie_res_combo.addItem("256x256", 256)
        self.cie_res_combo.addItem("512x512", 512)
        self.cie_res_combo.addItem("1024x1024", 1024)
        self.cie_res_combo.setCurrentIndex(self.cie_res_combo.findData(self.settings.global_.cie.res))
        self.cie_res_combo.currentIndexChanged.connect(self.on_cie_resolution_changed)
        controls_toolbar.addWidget(self.cie_res_combo)

        luma_label = QLabel("Luma:", container)
        controls_toolbar.addWidget(luma_label)

        self.cie_luma_spin = QDoubleSpinBox(
            container,
            decimals=2,
            minimum=0.01,
            maximum=2.0,
            singleStep=0.01,
            value=self.settings.global_.cie.luma,
        )
        self.cie_luma_spin.setToolTip("Luma / brightness scaling factor for the colored points cloud.")
        self.cie_luma_spin.valueChanged.connect(self.on_cie_luma_changed)
        self.cie_luma_spin.setEnabled(self.settings.global_.cie.render_mode != RenderMode.DENSITY)
        controls_toolbar.addWidget(self.cie_luma_spin)

        gammut_toolbar = DiagramToolBar(container, movable=False, floatable=False)
        gammut_toolbar.current_layout.setContentsMargins(8, 0, 8, 4)

        self.cie_rec709_checkbox = QCheckBox("Rec. 709", container)
        self.cie_rec709_checkbox.setChecked(self.settings.global_.cie.show_rec709)
        self.cie_rec709_checkbox.stateChanged.connect(self.on_cie_rec709_changed)
        gammut_toolbar.addWidget(self.cie_rec709_checkbox)

        self.cie_rec601_checkbox = QCheckBox("Rec. 601", container)
        self.cie_rec601_checkbox.setChecked(self.settings.global_.cie.show_rec601)
        self.cie_rec601_checkbox.stateChanged.connect(self.on_cie_rec601_changed)
        gammut_toolbar.addWidget(self.cie_rec601_checkbox)

        self.cie_dcip3_checkbox = QCheckBox("DCI-P3", container)
        self.cie_dcip3_checkbox.setChecked(self.settings.global_.cie.show_dcip3)
        self.cie_dcip3_checkbox.stateChanged.connect(self.on_cie_dcip3_changed)
        gammut_toolbar.addWidget(self.cie_dcip3_checkbox)

        self.cie_rec2020_checkbox = QCheckBox("Rec. 2020", container)
        self.cie_rec2020_checkbox.setChecked(self.settings.global_.cie.show_rec2020)
        self.cie_rec2020_checkbox.stateChanged.connect(self.on_cie_rec2020_changed)
        gammut_toolbar.addWidget(self.cie_rec2020_checkbox)

        self.cie_container = CIEDiagramContainerWidget(self, self.api, self.settings)
        layout.addWidget(controls_toolbar)
        layout.addWidget(gammut_toolbar)
        layout.addWidget(self.cie_container)

        self.tab_widget.addTab(container, "CIE Chromaticity")

    @override
    def hideEvent(self, event: QHideEvent) -> None:
        self._resize_timer.stop()
        super().hideEvent(event)

    @override
    def closeEvent(self, event: QCloseEvent) -> None:
        self._resize_timer.stop()
        super().closeEvent(event)

    @override
    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        if not self.api.is_playing:
            self._resize_timer.start()

    @override
    def on_current_frame_changed(self, n: int) -> None:
        if not self.api.is_playing:
            from_thread(self.update_histogram, n)

    @override
    def on_playback_stopped(self) -> None:
        self.update_histogram()

    def update_histogram(self, n: int | None = None) -> UnifiedFuture[None]:
        assert_main_thread("HistogramPlugin.update_histogram")
        if not self._is_shown or self.api.is_playing or not self.isEnabled():
            return UnifiedFuture.resolve(None)

        if (active_tab := self.tab_widget.currentIndex()) == 1:
            # This tab is managed automatically
            return UnifiedFuture.resolve(None)

        self._update_generation += 1
        generation = self._update_generation
        frame_n = fallback(n, self.api.current_frame)
        voutput = self.api.current_voutput

        if active_tab == 4 and voutput.vs_output.clip.format.color_family != vs.RGB:
            self.cie_container.cie_diagram.paint_error("CIE Chromaticity Diagram requires RGB input.")
            return UnifiedFuture.resolve(None)

        cie_render_mode = self.settings.global_.cie.render_mode
        cached_cie_nodes = self.cie_nodes.get(voutput) if active_tab == 4 else None

        @run_in_background(name="UpdateHistogramTab-00-02-03", owner=self)
        def get_frame() -> vs.VideoFrame:
            with self.api.blocker(self):
                return voutput.vs_output.clip.get_frame(frame_n)

        def update_tabs_simple(frame: vs.VideoFrame) -> None:
            with frame:
                if (
                    not Shiboken.isValid(self)
                    or generation != self._update_generation
                    or self.api.is_playing
                    or self.tab_widget.currentIndex() != active_tab
                ):
                    return
                if active_tab == 0:
                    self.levels_container.update_histogram(frame)
                elif active_tab == 2:
                    self.vectorscope_container.update_histogram(frame)
                elif active_tab == 3:
                    self.waveform_container.update_histogram(frame)

        if active_tab in (0, 2, 3):
            return get_frame().map(update_tabs_simple, on_loop=True)

        @run_in_background(name="UpdateHistogramTab-04", owner=self)
        def get_cie_reqs() -> tuple[tuple[vs.VideoNode, vs.VideoNode], vs.VideoFrame | None, vs.VideoFrame]:
            clip = voutput.vs_output.clip
            with clip.get_frame(frame_n) as fram:
                prims = fram.props.get("_Primaries", vs.PRIMARIES_UNSPECIFIED)
                trans = fram.props.get("_Transfer", vs.TRANSFER_UNSPECIFIED)
                if (
                    prims not in vs.ColorPrimaries
                    or trans not in vs.TransferCharacteristics
                    or prims == vs.PRIMARIES_UNSPECIFIED
                    or trans == vs.TRANSFER_UNSPECIFIED
                ):
                    raise RuntimeError(
                        "CIE Chromaticity Diagram requires valid primaries and transfer frame properties."
                    )

            if cached_cie_nodes is None:
                with self.api.vs_context():
                    linear = core.resize.Point(clip, format=vs.RGBS, transfer=vs.TRANSFER_LINEAR)
                    xyz = core.resize.Point(linear, primaries=vs.PRIMARIES_ST428, chromatic_adaptation=False)
                cie_nodes = (linear, xyz)
            else:
                cie_nodes = cached_cie_nodes

            linear_frame: vs.VideoFrame | None = None
            if cie_render_mode == RenderMode.PIXEL_COLOR:
                linear_frame = cie_nodes[0].get_frame(frame_n)
            try:
                xyz_frame = cie_nodes[1].get_frame(frame_n)
            except BaseException:
                if linear_frame is not None:
                    linear_frame.close()
                raise
            return cie_nodes, linear_frame, xyz_frame

        def update_cie_tab(
            cie: tuple[vs.VideoNode, vs.VideoNode],
            linear: vs.VideoFrame | None,
            xyz: vs.VideoFrame,
        ) -> None:
            try:
                if (
                    not Shiboken.isValid(self)
                    or generation != self._update_generation
                    or self.api.is_playing
                    or self.tab_widget.currentIndex() != active_tab
                ):
                    return
                self.cie_nodes[voutput] = cie
                self.cie_container.update_histogram(linear, xyz)
            finally:
                if linear is not None:
                    linear.close()
                xyz.close()

        def on_error(e: BaseException) -> None:
            self.cie_container.cie_diagram.paint_error(str(e))

        return get_cie_reqs().then(lambda r: update_cie_tab(*r), on_error, on_loop=True)

    @property
    def _is_shown(self) -> bool:
        return not self.visibleRegion().isEmpty()

    def _on_destroy(self) -> None:
        self._update_generation += 1
        self._resize_timer.stop()
        self.cie_nodes.clear()

    @Slot(int)
    def on_tab_changed(self, index: int) -> None:
        self.settings.global_.selected_tab = index
        if index == 1 and self.luma_container.view.current_tab == -1:
            self.luma_container.view.refresh()
        self.update_histogram()

    @Slot(int)
    def on_levels_bin_resolution_changed(self, index: int) -> None:
        self.settings.global_.levels.bin_res = self.levels_bin_combo.currentData()
        self.update_histogram()

    @Slot(float)
    def on_levels_factor_changed(self, value: float) -> None:
        self.settings.global_.levels.factor = value
        self.update_histogram()

    @Slot(int)
    def on_levels_unsafe_zones_changed(self, state: int) -> None:
        self.settings.global_.levels.show_unsafe = self.levels_unsafe_checkbox.isChecked()
        self.update_histogram()

    @Slot(int)
    def on_waveform_unsafe_changed(self, state: int) -> None:
        self.settings.global_.waveform.show_zones = self.waveform_zones_checkbox.isChecked()
        self.update_histogram()

    @Slot(int)
    def on_waveform_dynamic_gain_changed(self, state: int) -> None:
        self.settings.global_.waveform.dynamic_gain = self.waveform_dynamic_checkbox.isChecked()
        self.update_histogram()

    @Slot(float)
    def on_waveform_gain_changed(self, value: float) -> None:
        self.settings.global_.waveform.gain = value
        self.update_histogram()

    @Slot(int)
    def on_waveform_mode_changed(self, index: int) -> None:
        self.settings.global_.waveform.mode = self.waveform_mode_combo.currentData()
        self.update_histogram()

    @Slot(int)
    def on_waveform_resolution_changed(self, index: int) -> None:
        self.settings.global_.waveform.res = self.waveform_res_combo.currentData()
        self.update_histogram()

    @Slot(int)
    def on_vectorscope_mode_changed(self, index: int) -> None:
        mode = self.vectorscope_mode_combo.currentData()
        self.settings.global_.vectorscope.mode = mode
        self.vectorscope_luma_spin.setEnabled(mode == RenderMode.CHROMA_WHEEL)
        self.update_histogram()

    @Slot(int)
    def on_vectorscope_resolution_changed(self, index: int) -> None:
        self.settings.global_.vectorscope.res = self.vectorscope_res_combo.currentData()
        self.update_histogram()

    @Slot(int)
    def on_vectorscope_matrix_changed(self, index: int) -> None:
        self.settings.global_.vectorscope.matrix = self.vectorscope_matrix_combo.currentData()
        self.update_histogram()

    @Slot(float)
    def on_vectorscope_luma_changed(self, value: float) -> None:
        self.settings.global_.vectorscope.luma = value
        self.update_histogram()

    @Slot(int)
    def on_luma_shift_changed(self, index: int) -> None:
        self.settings.global_.luma.shift = self.luma_shift_combo.currentData()
        self.luma_container.view.refresh()

    @Slot(int)
    def on_luma_sawtooth_changed(self, state: int) -> None:
        self.settings.global_.luma.sawtooth = self.luma_sawtooth_checkbox.isChecked()
        self.luma_container.view.refresh()

    @Slot(int)
    def on_cie_mode_changed(self, index: int) -> None:
        self.settings.global_.cie.mode = self.cie_mode_combo.currentData()
        self.update_histogram()

    @Slot(int)
    def on_cie_render_mode_changed(self, index: int) -> None:
        self.settings.global_.cie.render_mode = self.cie_render_mode_combo.currentData()
        self.cie_luma_spin.setEnabled(self.settings.global_.cie.render_mode != RenderMode.DENSITY)
        self.update_histogram()

    @Slot(int)
    def on_cie_resolution_changed(self, index: int) -> None:
        self.settings.global_.cie.res = self.cie_res_combo.currentData()
        self.update_histogram()

    @Slot(int)
    def on_cie_rec709_changed(self, state: int) -> None:
        self.settings.global_.cie.show_rec709 = self.cie_rec709_checkbox.isChecked()
        self.update_histogram()

    @Slot(int)
    def on_cie_rec601_changed(self, state: int) -> None:
        self.settings.global_.cie.show_rec601 = self.cie_rec601_checkbox.isChecked()
        self.update_histogram()

    @Slot(int)
    def on_cie_dcip3_changed(self, state: int) -> None:
        self.settings.global_.cie.show_dcip3 = self.cie_dcip3_checkbox.isChecked()
        self.update_histogram()

    @Slot(int)
    def on_cie_rec2020_changed(self, state: int) -> None:
        self.settings.global_.cie.show_rec2020 = self.cie_rec2020_checkbox.isChecked()
        self.update_histogram()

    @Slot(float)
    def on_cie_luma_changed(self, value: float) -> None:
        self.settings.global_.cie.luma = value
        self.update_histogram()
