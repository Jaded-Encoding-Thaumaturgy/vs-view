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

from vsview.api import (
    PluginAPI,
    VideoOutputProxy,
    WidgetPluginBase,
    assert_main_thread,
    format_whats_this,
    from_thread,
    run_in_background,
)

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
        self.levels_bin_combo.setToolTip("Number of histogram bins (Auto scales with panel width)")
        self.levels_bin_combo.setWhatsThis(
            format_whats_this(
                "Sets how many sample buckets are plotted horizontally across the levels histogram. "
                "<b>Auto</b> dynamically chooses bin resolution to match the panel width.",
                title="Bin Resolution",
                doc_path="plugins/second-party/#levels",
            )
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
        self.levels_factor_spin.setToolTip("Peak clamping ceiling (0.001%-100%) to reveal smaller peaks")
        self.levels_factor_spin.setWhatsThis(
            format_whats_this(
                "Caps the vertical Y-axis ceiling as a percentage of total pixels so large spikes "
                "(such as letterbox bars) do not squash smaller distribution details.",
                title="Clamp Factor",
                doc_path="plugins/second-party/#levels",
            )
        )
        self.levels_factor_spin.valueChanged.connect(self.on_levels_factor_changed)
        controls_toolbar.addWidget(self.levels_factor_spin)

        self.levels_unsafe_checkbox = QCheckBox("Show unsafe zones", container)
        self.levels_unsafe_checkbox.setChecked(self.settings.global_.levels.show_unsafe)
        self.levels_unsafe_checkbox.setToolTip("Highlight broadcast-unsafe ranges in YUV clips")
        self.levels_unsafe_checkbox.setWhatsThis(
            format_whats_this(
                "Shades out-of-range limited-TV regions (below 16 or above 235 for luma / 240 for chroma in 8-bit) "
                "on YUV clips.",
                title="Show Unsafe Zones",
                doc_path="plugins/second-party/#levels",
            )
        )
        self.levels_unsafe_checkbox.stateChanged.connect(self.on_levels_unsafe_zones_changed)
        controls_toolbar.addWidget(self.levels_unsafe_checkbox)

        self.levels_container = HistogramContainerWidget(container, self.api, self.settings)
        self.levels_container.setWhatsThis(
            format_whats_this(
                "Displays per-plane value distribution histograms for the active frame "
                "so you can verify black/white levels, clipping, and dynamic range.",
                title="Levels Histogram",
                doc_path="plugins/second-party/#levels",
            )
        )
        layout.addWidget(controls_toolbar)
        layout.addWidget(self.levels_container)

        idx = self.tab_widget.addTab(container, "Levels")
        self.tab_widget.setTabWhatsThis(
            idx,
            format_whats_this(
                "Per-plane sample value distribution histogram for checking levels, clipping, "
                "and broadcast-safe ranges.",
                title="Levels Histogram",
                doc_path="plugins/second-party/#levels",
            ),
        )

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
        self.luma_shift_combo.setToolTip("Number of luma wrap-around cycles (higher exposes finer banding)")
        self.luma_shift_combo.setWhatsThis(
            format_whats_this(
                "Multiplies luma values by <code>2^shift</code> "
                "and wraps them to amplify tiny tonal steps, making subtle banding, dithering noise, "
                "and blocking immediately visible.",
                title="Luma Frequency (Shift)",
                doc_path="plugins/second-party/#luma",
            )
        )
        self.luma_shift_combo.setCurrentIndex(self.luma_shift_combo.findData(self.settings.global_.luma.shift))
        self.luma_shift_combo.currentIndexChanged.connect(self.on_luma_shift_changed)
        controls_toolbar.addWidget(self.luma_shift_combo)

        self.luma_sawtooth_checkbox = QCheckBox("Sawtooth style", container)
        self.luma_sawtooth_checkbox.setChecked(self.settings.global_.luma.sawtooth)
        self.luma_sawtooth_checkbox.setToolTip("Use sawtooth wrapping instead of symmetric triangle/sine cycles")
        self.luma_sawtooth_checkbox.setWhatsThis(
            format_whats_this(
                "Switches the luma-cycle transfer from smooth mirrored ramps "
                "to hard sawtooth wrap-arounds with sharper contrast edges.",
                title="Sawtooth Style",
                doc_path="plugins/second-party/#luma",
            )
        )
        self.luma_sawtooth_checkbox.stateChanged.connect(self.on_luma_sawtooth_changed)
        controls_toolbar.addWidget(self.luma_sawtooth_checkbox)

        self.luma_container = LumaContainerWidget(container, self.api, self.settings)
        self.luma_container.setWhatsThis(
            format_whats_this(
                "Amplifies fine luma variations using periodic cycling so faint banding, grain structure, "
                "and compression blocks stand out clearly.",
                title="Luma Scope",
                doc_path="plugins/second-party/#luma",
            )
        )
        layout.addWidget(controls_toolbar)
        layout.addWidget(self.luma_container)

        idx = self.tab_widget.addTab(container, "Luma")
        self.tab_widget.setTabWhatsThis(
            idx,
            format_whats_this(
                "High-contrast luma amplification view for spotting banding, dither patterns, "
                "and dark-scene compression artifacts.",
                title="Luma Scope",
                doc_path="plugins/second-party/#luma",
            ),
        )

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
        self.vectorscope_mode_combo.setToolTip("Vectorscope rendering style (Density, Chroma Wheel, or Pixel Color)")
        self.vectorscope_mode_combo.setWhatsThis(
            format_whats_this(
                "Choose how UV chroma points are rendered on the vectorscope:"
                "<ul>"
                "<li><b>Density</b>: Logarithmic phosphor heat-map showing where pixel density concentrates.</li>"
                "<li><b>Chroma Wheel</b>: Density map overlaid on a full-color UV reference wheel.</li>"
                "<li><b>Pixel Color</b>: Plots each pixel using its actual converted RGB color.</li>"
                "</ul>",
                title="Vectorscope Mode",
                doc_path="plugins/second-party/#vectorscope",
            )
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
        self.vectorscope_res_combo.setToolTip("Internal square resolution of the vectorscope")
        self.vectorscope_res_combo.setWhatsThis(
            format_whats_this(
                "Internal pixel resolution of the rendered vectorscope plot. "
                "<b>Auto</b> caps resolution to the clip's bit-depth precision.",
                title="Vectorscope Resolution",
                doc_path="plugins/second-party/#vectorscope",
            )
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
        self.vectorscope_matrix_combo.setToolTip("Color matrix for graticule targets (Auto detects from clip)")
        self.vectorscope_matrix_combo.setWhatsThis(
            format_whats_this(
                "Color matrix coefficients used to position the R/G/B/C/M/Y target boxes and convert UV coordinates. "
                "<b>Auto</b> reads <code>_Matrix</code> from frame properties or infers from clip resolution.",
                title="Vectorscope Matrix",
                doc_path="plugins/second-party/#vectorscope",
            )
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
        self.vectorscope_luma_spin.setToolTip("Reference luma brightness for Chroma Wheel mode")
        self.vectorscope_luma_spin.setWhatsThis(
            format_whats_this(
                "Fixed reference luma level used to reconstruct background colors "
                "when <b>Chroma Wheel</b> mode is selected.",
                title="Chroma Wheel Luma",
                doc_path="plugins/second-party/#vectorscope",
            )
        )
        self.vectorscope_luma_spin.valueChanged.connect(self.on_vectorscope_luma_changed)
        self.vectorscope_luma_spin.setEnabled(self.settings.global_.vectorscope.mode == RenderMode.CHROMA_WHEEL)
        controls_toolbar.addWidget(self.vectorscope_luma_spin)

        self.vectorscope_container = VectorscopeContainerWidget(self, self.api, self.settings)
        self.vectorscope_container.setWhatsThis(
            format_whats_this(
                "Plots chroma hue (angle) and saturation (distance from center) on the UV plane, "
                "with standard color-bar targets and skin-tone line.",
                title="Vectorscope",
                doc_path="plugins/second-party/#vectorscope",
            )
        )
        layout.addWidget(controls_toolbar)
        layout.addWidget(self.vectorscope_container)

        idx = self.tab_widget.addTab(container, "Vectorscope")
        self.tab_widget.setTabWhatsThis(
            idx,
            format_whats_this(
                "UV chroma vectorscope plotting hue and saturation against standard broadcast color targets.",
                title="Vectorscope",
                doc_path="plugins/second-party/#vectorscope",
            ),
        )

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
        self.waveform_mode_combo.setToolTip("Waveform layout (Luma or RGB/YUV Parade)")
        self.waveform_mode_combo.setWhatsThis(
            format_whats_this(
                "Selects the waveform layout:"
                "<ul>"
                "<li><b>Luma</b>: Single Y-plane waveform matching the horizontal frame position.</li>"
                "<li><b>RGB/YUV Parade</b>: Side-by-side waveforms for each individual color channel.</li>"
                "</ul>",
                title="Waveform Mode",
                doc_path="plugins/second-party/#waveform",
            )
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
        self.waveform_res_combo.setToolTip("Vertical resolution of the waveform (Auto matches bit depth)")
        self.waveform_res_combo.setWhatsThis(
            format_whats_this(
                "Number of vertical level buckets plotted in the waveform monitor. "
                "<b>Auto</b> caps to the clip's bit depth.",
                title="Waveform Resolution",
                doc_path="plugins/second-party/#waveform",
            )
        )
        self.waveform_res_combo.setCurrentIndex(self.waveform_res_combo.findData(self.settings.global_.waveform.res))
        self.waveform_res_combo.currentIndexChanged.connect(self.on_waveform_resolution_changed)
        controls_toolbar.addWidget(self.waveform_res_combo)

        self.waveform_zones_checkbox = QCheckBox("Show zones", container)
        self.waveform_zones_checkbox.setChecked(self.settings.global_.waveform.show_zones)
        self.waveform_zones_checkbox.setToolTip("Show neutral and broadcast-limit reference lines")
        self.waveform_zones_checkbox.setWhatsThis(
            format_whats_this(
                "Overlays neutral reference lines and broadcast legal limits (16/235 for luma, 16/240 for chroma) "
                "with shaded unsafe bands.",
                title="Show Legal / Unsafe Zones",
                doc_path="plugins/second-party/#waveform",
            )
        )
        self.waveform_zones_checkbox.stateChanged.connect(self.on_waveform_unsafe_changed)
        controls_toolbar.addWidget(self.waveform_zones_checkbox)

        self.waveform_dynamic_checkbox = QCheckBox("Dynamic gain", container)
        self.waveform_dynamic_checkbox.setChecked(self.settings.global_.waveform.dynamic_gain)
        self.waveform_dynamic_checkbox.setToolTip("Normalize trace brightness against the densest column")
        self.waveform_dynamic_checkbox.setWhatsThis(
            format_whats_this(
                "When checked, trace intensity normalizes relative to the densest column in the frame; "
                "when unchecked, it normalizes against the total frame height.",
                title="Dynamic Gain",
                doc_path="plugins/second-party/#waveform",
            )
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
        self.waveform_gain_spin.setToolTip("Trace brightness multiplier")
        self.waveform_gain_spin.setWhatsThis(
            format_whats_this(
                "Brightness multiplier applied on top of the logarithmic waveform trace "
                "so faint signal details remain visible.",
                title="Waveform Gain",
                doc_path="plugins/second-party/#waveform",
            )
        )
        self.waveform_gain_spin.valueChanged.connect(self.on_waveform_gain_changed)
        controls_toolbar.addWidget(self.waveform_gain_spin)

        self.waveform_container = WaveformContainerWidget(container, self.api, self.settings)
        self.waveform_container.setWhatsThis(
            format_whats_this(
                "Plots sample intensity vertically against horizontal frame position (left to right), "
                "revealing exposure balance, clipping, and uneven borders.",
                title="Waveform Monitor",
                doc_path="plugins/second-party/#waveform",
            )
        )
        layout.addWidget(controls_toolbar)
        layout.addWidget(self.waveform_container)

        idx = self.tab_widget.addTab(container, "Waveform")
        self.tab_widget.setTabWhatsThis(
            idx,
            format_whats_this(
                "Horizontal waveform monitor and RGB/YUV parade "
                "for checking exposure, black levels, and channel balance.",
                title="Waveform Monitor",
                doc_path="plugins/second-party/#waveform",
            ),
        )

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
        self.cie_mode_combo.setWhatsThis(
            format_whats_this(
                "Selects the chromaticity projection: "
                "classic <b>CIE 1931 (xy)</b> or the more perceptually uniform <b>CIE 1976 (u'v')</b> diagram.",
                title="CIE Projection",
                doc_path="plugins/second-party/#cie-chromaticity",
            )
        )
        self.cie_mode_combo.setCurrentIndex(self.settings.global_.cie.mode)
        self.cie_mode_combo.currentIndexChanged.connect(self.on_cie_mode_changed)
        controls_toolbar.addWidget(self.cie_mode_combo)

        render_mode_label = QLabel("Render Mode:", container)
        controls_toolbar.addWidget(render_mode_label)

        self.cie_render_mode_combo = QComboBox(container)
        self.cie_render_mode_combo.addItem("Density", RenderMode.DENSITY)
        self.cie_render_mode_combo.addItem("Chroma Wheel", RenderMode.CHROMA_WHEEL)
        self.cie_render_mode_combo.addItem("Pixel Color", RenderMode.PIXEL_COLOR)
        self.cie_render_mode_combo.setToolTip("CIE diagram rendering style (Density, Chroma Wheel, or Pixel Color)")
        self.cie_render_mode_combo.setWhatsThis(
            format_whats_this(
                "Controls how frame chromaticity points are drawn:"
                "<ul>"
                "<li><b>Density</b>: Logarithmic heat-map showing chromaticity concentration.</li>"
                "<li><b>Chroma Wheel</b>: Density plot drawn over the full chromaticity horseshoe.</li>"
                "<li><b>Pixel Color</b>: Plots each pixel using its actual RGB color.</li>"
                "</ul>",
                title="CIE Render Mode",
                doc_path="plugins/second-party/#cie-chromaticity",
            )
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
        self.cie_res_combo.setWhatsThis(
            format_whats_this(
                "Internal square resolution of the CIE diagram canvas (<b>Native</b> adapts to widget size).",
                title="CIE Resolution",
                doc_path="plugins/second-party/#cie-chromaticity",
            )
        )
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
        self.cie_luma_spin.setToolTip("Brightness scaling factor for colored CIE plots")
        self.cie_luma_spin.setWhatsThis(
            format_whats_this(
                "Adjusts brightness scaling of the plotted color cloud in <b>Chroma Wheel</b> "
                "and <b>Pixel Color</b> modes.",
                title="CIE Luma Scale",
                doc_path="plugins/second-party/#cie-chromaticity",
            )
        )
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

        gammut_toolbar.setWhatsThis(
            format_whats_this(
                "Toggle reference color-gamut triangles (Rec. 709, Rec. 601, DCI-P3, Rec. 2020) overlaid "
                "on the CIE diagram to check whether wide-gamut content exceeds a target gamut.",
                title="Gamut Reference Triangles",
                doc_path="plugins/second-party/#cie-chromaticity",
            )
        )

        self.cie_container = CIEDiagramContainerWidget(self, self.api, self.settings)
        self.cie_container.setWhatsThis(
            format_whats_this(
                "Plots linear RGB pixels in CIE chromaticity space against standard color-gamut triangles. "
                "Requires RGB input with valid <code>_Primaries</code> and <code>_Transfer</code> frame properties.",
                title="CIE Chromaticity Diagram",
                doc_path="plugins/second-party/#cie-chromaticity",
            )
        )
        layout.addWidget(controls_toolbar)
        layout.addWidget(gammut_toolbar)
        layout.addWidget(self.cie_container)

        idx = self.tab_widget.addTab(container, "CIE Chromaticity")
        self.tab_widget.setTabWhatsThis(
            idx,
            format_whats_this(
                "CIE 1931 / 1976 chromaticity diagram for visualizing color gamut usage on RGB clips.",
                title="CIE Chromaticity Diagram",
                doc_path="plugins/second-party/#cie-chromaticity",
            ),
        )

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

        @run_in_background(name="UpdateHistogramTab-00-02-03", owner=self.api.env_scope)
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

        @run_in_background(name="UpdateHistogramTab-04", owner=self.api.env_scope)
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
