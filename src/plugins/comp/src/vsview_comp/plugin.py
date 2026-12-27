import ast
import asyncio
import html
from collections.abc import Sequence
from concurrent.futures import CancelledError
from logging import getLogger
from operator import attrgetter
from typing import Annotated, Any, override
from uuid import uuid4

from jetpytools import SupportsString
from pydantic import BaseModel, Field
from PySide6.QtCore import QEvent, QObject, QPointF, QSignalBlocker, Qt, QTime, QTimer, Slot
from PySide6.QtGui import QCursor
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QStackedWidget,
    QToolBar,
    QToolButton,
    QToolTip,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import Shiboken
from vsengine.futures import UnifiedFuture
from vstools import DitherType

from vsview.api import (
    Accordion,
    ActionDefinition,
    Checkbox,
    Frame,
    FrameEdit,
    IconName,
    IconReloadMixin,
    Login,
    NotificationSeverity,
    PluginAPI,
    QtFuture,
    SegmentedControl,
    Spin,
    TaskLane,
    Time,
    TimeEdit,
    VideoOutputProxy,
    WidgetPluginBase,
    format_whats_this,
    run_in_loop,
)

from ._metadata import LOGIN_CONTEXT, PLUGIN_DISPLAY, PLUGIN_ID
from .models import (
    ComparisonImage,
    ComparisonSource,
    ExtractedOutput,
    ExtractFramesConfig,
    FrameSourceProvider,
    SelectedFrame,
    SelectFrameConfig,
    SlowPicsSources,
    TMDBTitle,
)
from .ui import (
    BrowserID,
    FrameThumbnailList,
    LineEditCompleter,
    MainCompWidget,
    OutputDropdown,
    ProbabilityCurveDialog,
    ProgressBar,
    TagsLineEdit,
    TagsListPopup,
    TMDBListPopup,
)
from .utils import demote_ssl_socket_logs
from .worker import ExtractFramesWorker, SelectFrameWorker, SlowPicsWorker, Tag, TMDBWorker

logger = getLogger(__name__)


class GlobalSettings(BaseModel):
    __section_whats_this__ = format_whats_this(
        "", title="Comparison Settings", doc_path="plugins/second-party/#comparison"
    )

    browser_id: Annotated[
        str,
        BrowserID(
            label="Browser ID",
            tooltip="Unique Slow.pics browser cookie ID for claiming uploads",
            whats_this=format_whats_this(
                "Unique identifier sent as a cookie when uploading to Slow.pics. "
                "Copy this ID into your browser's cookies to claim and manage anonymous uploads from VSView.",
                title="Browser ID",
                doc_path="plugins/second-party/#comparison",
            ),
        ),
    ] = Field(default_factory=lambda: str(uuid4()))

    tmdb_format: Annotated[
        str,
        LineEditCompleter(
            label="TMDB Format name",
            tooltip="Collection name template when picking a TMDB title",
            whats_this=format_whats_this(
                "Template used to fill the <b>Collection</b> name automatically when a TMDB title is chosen "
                "(only when Collection is empty)."
                "<ul>"
                + "".join(
                    f"<li><code>{{{fmt}}}</code>: {html.escape(doc)}</li>"
                    for fmt, doc in TMDBTitle.format_hints.items()
                )
                + '<li><code>{vs_names}</code>: Joined output names (e.g., "Source vs Encode")</li>'
                "</ul>",
                title="TMDB Format Name",
                doc_path="plugins/second-party/#comparison",
            ),
        ),
    ] = "{name} ({year}) - {vs_names}"

    login: Annotated[
        str,
        Login(
            label="Slow.pics credentials",
            namespace=PLUGIN_ID,
            context=LOGIN_CONTEXT,
            tooltip="Optional Slow.pics account credentials",
            whats_this=format_whats_this(
                "Optional Slow.pics login credentials stored in your system keyring "
                "so uploads are associated with your Slow.pics account.",
                title="Slow.pics Credentials",
                doc_path="plugins/second-party/#comparison",
            ),
        ),
    ] = ""

    allowed_frame_searches: Annotated[
        int,
        Spin(
            label="Allowed frame searches",
            min=10,
            max=9999,
            tooltip="Maximum candidate draws when searching for matching frames",
            whats_this=format_whats_this(
                "Upper limit on random search attempts when finding frames "
                "that satisfy the selected picture-type and combing filters.",
                title="Allowed Frame Searches",
                doc_path="plugins/second-party/#comparison",
            ),
        ),
    ] = 150

    brightness_candidates: Annotated[
        int,
        Spin(
            label="Brightness candidates",
            min=0,
            max=9999,
            min_text="Auto",
            tooltip="Candidate frames sampled when picking darkest/lightest frames (0 = auto)",
            whats_this=format_whats_this(
                "Number of frames sampled across the range when selecting random <b>Dark</b> and <b>Light</b> frames. "
                "Leave at <code>0</code> (Auto) to scale automatically with clip length.",
                title="Brightness Candidates",
                doc_path="plugins/second-party/#comparison",
            ),
        ),
    ] = 0
    auto_load_frames: Annotated[
        bool,
        Checkbox(
            label="Preserve frames on reload",
            text="",
            tooltip="Restore selected frame list across script reloads",
            whats_this=format_whats_this(
                "Automatically keeps and restores your selected comparison frame list when the script reloads.",
                title="Preserve Frames on Reload",
                doc_path="plugins/second-party/#comparison",
            ),
        ),
    ] = False
    generate_thumbnails: Annotated[
        bool,
        Checkbox(
            label="Generate thumbnails",
            text="",
            tooltip="Render frame thumbnails in the selected frames list",
            whats_this=format_whats_this(
                "Generates preview thumbnails for each selected frame using the active output. "
                "Disable to speed up large frame lists.",
                title="Generate Thumbnails",
                doc_path="plugins/second-party/#comparison",
            ),
        ),
    ] = True
    auto_copy_slowpics_url: Annotated[
        bool,
        Checkbox(
            label="Auto-Copy URL",
            text="",
            tooltip="Automatically copy the Slow.pics link after upload completes",
            whats_this=format_whats_this(
                "Copies the resulting Slow.pics comparison URL to the clipboard automatically "
                "as soon as an upload finishes.",
                title="Auto-Copy Slow.pics URL",
                doc_path="plugins/second-party/#comparison",
            ),
        ),
    ] = False

    pict_types_i: bool = True
    pict_types_p: bool = True
    pict_types_b: bool = True
    combed: bool = False
    public_comp_default: bool = True


class CompPlugin(WidgetPluginBase[GlobalSettings, None], IconReloadMixin):
    identifier = PLUGIN_ID
    display_name = PLUGIN_DISPLAY
    default_visible_as_dock = False
    default_visible_as_panel = True

    shortcuts = (ActionDefinition(f"{PLUGIN_ID}.add_current_frame", "Add Current Frame", "Ctrl+Space"),)

    def __init__(self, parent: QWidget, api: PluginAPI) -> None:
        super().__init__(parent, api)

        self._pending_select_frames: UnifiedFuture[Any] | None = None
        self._pending_extract_frames: UnifiedFuture[list[ExtractedOutput]] | None = None
        self._pending_upload: UnifiedFuture[str] | UnifiedFuture[None] | None = None
        self._pending_tags: UnifiedFuture[Any] | None = None
        self._select_frames_worker: SelectFrameWorker | None = None
        self._extract_frames_worker: ExtractFramesWorker | None = None
        self._is_upload_cancelled = False
        self._extraction_finished = False
        self._extracted: list[ExtractedOutput] | None = None
        self._reported_url = ""
        self._collection_name_tmdb: str | None = None
        self._current_data: list[tuple[Time, FrameSourceProvider]] | None = None
        self._pending_restore_data: list[tuple[Time, FrameSourceProvider]] | None = None
        self.curve_points: Sequence[QPointF] = [QPointF(0.0, 1.0), QPointF(1.0, 1.0)]

        # Build UI
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        with MainCompWidget(self) as main:
            self._setup_clip_options(main)
            self._setup_upload_settings(main)
            self._setup_actions(main)

        self._update_buttons_state()

        main_layout.addWidget(main, 1)

        self.progress_stack = QStackedWidget(self)
        self.progress_stack.hide()

        self.progress_container = QWidget(self.progress_stack)
        progress_layout = QHBoxLayout(self.progress_container)
        progress_layout.setContentsMargins(0, 0, 0, 0)
        progress_layout.setSpacing(4)

        self.progress_bar = ProgressBar(self.progress_container)
        self.progress_bar.progressRunning.connect(self.set_progress_bar_on_top)

        self.cancel_btn = self.make_tool_button(IconName.X_CIRCLE, "Cancel operation", self.progress_container)
        self.cancel_btn.setWhatsThis(
            format_whats_this(
                "Cancels the currently running frame selection, PNG extraction, or Slow.pics upload task.",
                title="Cancel Operation",
                doc_path="plugins/second-party/#comparison",
            )
        )
        self.cancel_btn.clicked.connect(self.on_cancel_clicked)

        progress_layout.addWidget(self.progress_bar, 1)
        progress_layout.addWidget(self.cancel_btn)

        self.reported_url_container = QWidget(self.progress_stack)
        reported_url_layout = QHBoxLayout(self.reported_url_container)
        reported_url_layout.setContentsMargins(0, 0, 0, 0)
        reported_url_layout.setSpacing(0)
        self.url_label = QLabel(
            self.reported_url_container,
            textFormat=Qt.TextFormat.RichText,
            openExternalLinks=True,
            textInteractionFlags=Qt.TextInteractionFlag.TextBrowserInteraction,
        )
        self.url_copy_btn = self.make_tool_button(IconName.CLIPBOARD, "Copy Slow.pics URL", self.reported_url_container)
        self.url_copy_btn.setWhatsThis(
            format_whats_this(
                "Copies the uploaded Slow.pics comparison link to the clipboard.",
                title="Copy Slow.pics URL",
                doc_path="plugins/second-party/#comparison",
            )
        )
        self.url_copy_btn.clicked.connect(self.on_url_copy_btn_clicked)
        reported_url_layout.addStretch()
        reported_url_layout.addWidget(self.url_label)
        reported_url_layout.addWidget(self.url_copy_btn)

        self.progress_stack.addWidget(self.progress_container)
        self.progress_stack.addWidget(self.reported_url_container)
        self.progress_stack.setCurrentWidget(self.progress_container)

        main_layout.addWidget(self.progress_stack)

        self.slowpics_worker = SlowPicsWorker(self.api, self.settings, self.secrets, self)

        self.api.register_action(
            f"{PLUGIN_ID}.add_current_frame",
            self.add_frame_act,
            context=Qt.ShortcutContext.WindowShortcut,
        )

        self.api.register_on_destroy(self._on_environment_clear)

        # Disable the whole plugin if we don't have a local storage
        self.setEnabled(has_file := bool(self.api.file_path))
        if not has_file:
            self.setToolTip("Plugin disabled: the current workspace doesn't have a local storage.")

        # Install event filter to override child tooltips when disabled
        self.installEventFilter(self)

        # Demote the "QIODevice::read (QSslSocket): device not open" log
        # because niquests lets an idle socket linger in memory and this triggers
        # the internal Qt socket notifier when the remote server closes the connection after 120 s.
        demote_ssl_socket_logs()

    def _setup_clip_options(self, main: MainCompWidget) -> None:
        self.clip_section = Accordion("Clip Options", main)
        self.clip_section.setToolTip("Configure source clips and select frames for comparison")

        form = self.clip_section.add_form_layout()

        self.outputs_dropdown = OutputDropdown(self.clip_section)
        self.outputs_dropdown.setToolTip("Select and rename outputs.")
        self.outputs_dropdown.setWhatsThis(
            format_whats_this(
                "Choose which VapourSynth outputs are included in the comparison "
                "and optionally rename their Slow.pics display labels.",
                title="Comparison Outputs",
                doc_path="plugins/second-party/#comparison",
            )
        )
        self.outputs_dropdown.outputsChanged.connect(self._update_buttons_state)
        self.outputs_dropdown.outputsChanged.connect(self._refresh_pict_types_supported)
        form.addRow(self.outputs_dropdown)

        # Current frames + add remove buttons
        frame_widget = QWidget(self.clip_section)
        frame_row = QVBoxLayout(frame_widget)
        frame_row.setContentsMargins(0, 0, 0, 0)
        frame_row.setSpacing(4)

        toolbar = QToolBar(
            frame_widget,
            movable=False,
            toolButtonStyle=Qt.ToolButtonStyle.ToolButtonTextBesideIcon,
        )

        self.add_frame_act = self.make_action(IconName.PLUS, "Add current frame to the list", frame_widget)
        self.add_frame_act.setIconText("Add current frame")
        self.add_frame_act.setWhatsThis(
            format_whats_this(
                "Adds the active playhead frame to the comparison list. "
                "Use the dropdown arrow to enter multiple frame numbers at once.",
                title="Add Current Frame",
                doc_path="plugins/second-party/#comparison",
            )
        )

        menu = QMenu(frame_widget)
        self.add_multi_frames_act = menu.addAction("Add multiple frames...")
        self.add_multi_frames_act.triggered.connect(self.on_add_multiple_frames)
        self.add_frame_act.setMenu(menu)

        toolbar.addAction(self.add_frame_act)
        if isinstance(add_btn := toolbar.widgetForAction(self.add_frame_act), QToolButton):
            add_btn.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
            add_btn.setStyleSheet("QToolButton::menu-button:hover { background-color: palette(midlight); }")

        self.remove_frame_act = self.make_action(IconName.MINUS, "Remove selected frame(s) from the list", frame_widget)
        self.remove_frame_act.setIconText("Remove selected frame(s)")
        self.remove_frame_act.setWhatsThis(
            format_whats_this(
                "Removes the highlighted frames from the comparison list (also available via the <b>Delete</b> key).",
                title="Remove Selected Frames",
                doc_path="plugins/second-party/#comparison",
            )
        )
        self.remove_frame_act.setEnabled(False)

        toolbar.addAction(self.remove_frame_act)

        spacer = QWidget(toolbar)
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        toolbar.addWidget(spacer)

        self.frames_status_stack = QStackedWidget(frame_widget)

        self.frames_count_label = QLabel("0 frames", self.frames_status_stack)
        self.frames_count_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.frames_count_label.setStyleSheet("""
            QLabel {
                padding-right: 6px;
                color: palette(placeholder-text);
                font-weight: 500;
            }
            QLabel[overLimit="true"] {
                color: #e74c3c;
            }
        """)

        self.thumbnail_progress_label = QLabel("Loading thumbnails...", self.frames_status_stack)
        self.thumbnail_progress_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.thumbnail_progress_label.setStyleSheet("padding-right: 6px; color: palette(highlight); font-weight: 500;")

        self.frames_status_stack.addWidget(self.frames_count_label)
        self.frames_status_stack.addWidget(self.thumbnail_progress_label)
        self.frames_status_stack.setCurrentWidget(self.frames_count_label)

        toolbar.addWidget(self.frames_status_stack)

        self.frames_list = FrameThumbnailList(
            self.api,
            frame_widget,
            thumbnails_enabled=lambda: self.settings.global_.generate_thumbnails,
        )
        self.frames_list.setToolTip("Double-click to seek to frame. Use 'Delete' to remove.")
        self.frames_list.setWhatsThis(
            format_whats_this(
                "Frames queued for PNG extraction and Slow.pics upload. "
                "Double-click any item to jump to that frame, or press <b>Delete</b> to remove selected entries.",
                title="Selected Frames List",
                doc_path="plugins/second-party/#comparison",
            )
        )
        self.frames_list.itemDoubleClicked.connect(
            lambda item: self.api.playback.seek(
                self.api.current_voutput.time_to_frame(item.data(Qt.ItemDataRole.UserRole))
            )
        )
        self.frames_list.itemSelectionChanged.connect(
            lambda: self.remove_frame_act.setEnabled(len(self.frames_list.selectedItems()) > 0)
        )
        self.frames_list.listSizeChanged.connect(self.on_list_size_changed)
        self.frames_list.thumbnailProgress.connect(self.on_thumbnail_progress)

        self.add_frame_act.triggered.connect(lambda: self.frames_list.add_item())  # ruff: ignore[unnecessary-lambda]
        self.remove_frame_act.triggered.connect(self.frames_list.remove_selected)

        frame_row.addWidget(toolbar)
        frame_row.addWidget(self.frames_list)
        form.addRow(frame_widget)

        # Group box for the Auto Select automation
        auto_select_container = QGroupBox("Auto Select", self.clip_section)
        auto_select_container.setToolTip("Automated frame selection tools based on brightness and picture type")
        auto_select_frame_layout = QFormLayout(auto_select_container)

        # Frame counts
        frame_count_widget = QWidget(auto_select_container)
        frame_count_layout = QHBoxLayout(frame_count_widget)
        frame_count_layout.setContentsMargins(0, 0, 0, 0)
        frame_count_layout.setSpacing(8)

        self.random_frame_count = FrameEdit(frame_count_widget)
        self.random_frame_count.setMaximum(9999)
        self.random_frame_count.setValue(0)
        self.random_frame_count.setFixedWidth(80)
        self.random_frame_count.setToolTip("Total number of random frames to select")
        self.random_frame_count.setWhatsThis(
            format_whats_this(
                "Number of general random frames to pick within the configured range, "
                "weighted by the probability curve.",
                title="Random Frame Count",
                doc_path="plugins/second-party/#comparison",
            )
        )
        self.random_frame_count.frameChanged.connect(self.on_random_frame_count_changed)

        self.curve_btn = QPushButton("Curve...", frame_count_widget)
        self.curve_btn.setToolTip("Edit frame selection probability curve")
        self.curve_btn.setWhatsThis(
            format_whats_this(
                "Opens the interactive probability curve editor to bias random frame selection "
                "toward or away from specific parts of the clip (such as skipping openings/endings).",
                title="Probability Curve",
                doc_path="plugins/second-party/#comparison",
            )
        )
        self.curve_btn.setFixedWidth(65)
        self.curve_btn.clicked.connect(self.on_curve_button_clicked)

        self.dark_frame_count = FrameEdit(frame_count_widget)
        self.dark_frame_count.setMaximum(9999)
        self.dark_frame_count.setValue(0)
        self.dark_frame_count.setFixedWidth(80)
        self.dark_frame_count.setToolTip("Number of random darkest frames to include")
        self.dark_frame_count.setWhatsThis(
            format_whats_this(
                "Number of dark-scene frames to automatically sample based on low average luma.",
                title="Dark Frame Count",
                doc_path="plugins/second-party/#comparison",
            )
        )
        self.dark_frame_count.frameChanged.connect(self.on_random_frame_count_changed)

        self.light_frame_count = FrameEdit(frame_count_widget)
        self.light_frame_count.setMaximum(9999)
        self.light_frame_count.setValue(0)
        self.light_frame_count.setFixedWidth(80)
        self.light_frame_count.setToolTip("Number of random lightest frames to include")
        self.light_frame_count.setWhatsThis(
            format_whats_this(
                "Number of bright-scene frames to automatically sample based on high average luma.",
                title="Light Frame Count",
                doc_path="plugins/second-party/#comparison",
            )
        )
        self.light_frame_count.frameChanged.connect(self.on_random_frame_count_changed)

        frame_count_layout.addWidget(self.random_frame_count)
        frame_count_layout.addWidget(self.curve_btn)
        frame_count_layout.addStretch()
        frame_count_layout.addWidget(QLabel("Dark:"))
        frame_count_layout.addWidget(self.dark_frame_count)
        frame_count_layout.addSpacing(4)
        frame_count_layout.addWidget(QLabel("Light:"))
        frame_count_layout.addWidget(self.light_frame_count)

        auto_select_frame_layout.addRow("Total Random:", frame_count_widget)

        # Range limit
        self.range_mode_selector = SegmentedControl(["Frame", "Time"], auto_select_container)
        self.range_mode_selector.setToolTip("Switch between frame-based and time-based range selection")
        self.range_mode_selector.setWhatsThis(
            format_whats_this(
                "Switches the auto-select bounds between frame indices and timestamps.",
                title="Range Unit",
                doc_path="plugins/second-party/#comparison",
            )
        )
        auto_select_frame_layout.addRow("Range Unit:", self.range_mode_selector)

        self.range_stack = QStackedWidget(auto_select_container)
        self.range_stack.setWhatsThis(
            format_whats_this(
                "Inclusive start and end bounds restricting where automated frame selection samples from.",
                title="Selection Range",
                doc_path="plugins/second-party/#comparison",
            )
        )

        # Frame/time range inputs
        frame_page = QWidget(self.range_stack)
        frame_row = QHBoxLayout(frame_page)
        frame_row.setContentsMargins(0, 0, 0, 0)
        frame_row.setSpacing(8)

        self.frame_edit_start = FrameEdit(frame_page)
        self.frame_edit_start.setToolTip("Start frame for comparison range")
        self.frame_edit_start.frameChanged.connect(self.on_frame_edit_start_changed)

        self.frame_edit_end = FrameEdit(frame_page)
        self.frame_edit_end.setToolTip("End frame for comparison range")
        self.frame_edit_end.frameChanged.connect(self.on_frame_edit_end_changed)

        frame_row.addWidget(self.frame_edit_start)
        frame_row.addWidget(self.frame_edit_end)
        self.range_stack.addWidget(frame_page)

        time_page = QWidget(self.range_stack)
        time_row = QHBoxLayout(time_page)
        time_row.setContentsMargins(0, 0, 0, 0)
        time_row.setSpacing(8)

        self.time_edit_start = TimeEdit(time_page)
        self.time_edit_start.setToolTip("Start time for comparison range")
        self.time_edit_start.valueChanged.connect(self.on_time_edit_start_changed)

        self.time_edit_end = TimeEdit(time_page)
        self.time_edit_end.setToolTip("End time for comparison range")
        self.time_edit_end.valueChanged.connect(self.on_time_edit_end_changed)

        time_row.addWidget(self.time_edit_start)
        time_row.addWidget(self.time_edit_end)

        self.range_stack.addWidget(time_page)
        self.range_mode_selector.segmentChanged.connect(self.range_stack.setCurrentIndex)

        auto_select_frame_layout.addRow("Range:", self.range_stack)

        # Picture Type Group
        self.frame_props_container = QGroupBox("Frame Properties", auto_select_container)
        self.frame_props_container.setWhatsThis(
            format_whats_this(
                "Filters automatically selected frames using VapourSynth <code>_PictType</code> (I, P, B) and "
                "<code>_Combed</code> frame properties. "
                "Disabled if the selected outputs do not expose picture-type metadata.",
                title="Frame Property Filters",
                doc_path="plugins/second-party/#comparison",
            )
        )
        frame_props_layout = QHBoxLayout(self.frame_props_container)

        self.pict_type_i_cb = QCheckBox("I-Frame", self.frame_props_container)
        self.pict_type_i_cb.setToolTip("Include I-frames (Intra-coded)")
        self.pict_type_p_cb = QCheckBox("P-Frame", self.frame_props_container)
        self.pict_type_p_cb.setToolTip("Include P-frames (Predictive)")
        self.pict_type_b_cb = QCheckBox("B-Frame", self.frame_props_container)
        self.pict_type_b_cb.setToolTip("Include B-frames (Bi-predictive)")
        self.combed_cb = QCheckBox("Combed", self.frame_props_container)
        self.combed_cb.setToolTip("Include Combed frames")
        self.combed_cb.setWhatsThis(
            format_whats_this(
                "When checked, allows frames flagged with <code>_Combed=1</code> to be picked during auto-selection; "
                "leave unchecked to skip combed frames.",
                title="Allow Combed Frames",
                doc_path="plugins/second-party/#comparison",
            )
        )
        self.pict_type_i_cb.setChecked(self.settings.global_.pict_types_i)
        self.pict_type_p_cb.setChecked(self.settings.global_.pict_types_p)
        self.pict_type_b_cb.setChecked(self.settings.global_.pict_types_b)
        self.combed_cb.setChecked(self.settings.global_.combed)
        self.pict_type_i_cb.toggled.connect(lambda state: setattr(self.settings.global_, "pict_types_i", state))
        self.pict_type_p_cb.toggled.connect(lambda state: setattr(self.settings.global_, "pict_types_p", state))
        self.pict_type_b_cb.toggled.connect(lambda state: setattr(self.settings.global_, "pict_types_b", state))
        self.combed_cb.toggled.connect(lambda state: setattr(self.settings.global_, "combed", state))
        frame_props_layout.addWidget(self.pict_type_i_cb)
        frame_props_layout.addWidget(self.pict_type_p_cb)
        frame_props_layout.addWidget(self.pict_type_b_cb)
        frame_props_layout.addWidget(self.combed_cb)

        auto_select_frame_layout.addRow(self.frame_props_container)

        # The actual button
        self.select_frames_btn = QPushButton("Select frames", auto_select_container)
        self.select_frames_btn.setDisabled(True)
        self.select_frames_btn.setToolTip("Collect frames based on the current settings")
        self.select_frames_btn.setWhatsThis(
            format_whats_this(
                "Runs automated frame selection with the configured counts, range, probability curve, "
                "and frame property filters, appending results to the list above.",
                title="Select Frames",
                doc_path="plugins/second-party/#comparison",
            )
        )
        self.select_frames_btn.clicked.connect(self.on_select_frames_clicked)

        auto_select_frame_layout.addRow(self.select_frames_btn)
        form.addRow(auto_select_container)

        self.extract_btn = QPushButton("Extract", self.clip_section)
        self.extract_btn.setDisabled(True)
        self.extract_btn.setToolTip("Extract selected frames to disk")
        self.extract_btn.setWhatsThis(
            format_whats_this(
                "Renders and saves PNG screenshots for every selected frame across all checked outputs "
                "into a local comparison folder next to the script.",
                title="Extract Frames",
                doc_path="plugins/second-party/#comparison",
            )
        )
        self.extract_btn.clicked.connect(self.on_extract_btn_clicked)
        form.addRow(self.extract_btn)

        main.add_section(self.clip_section)

    def _setup_upload_settings(self, main: MainCompWidget) -> None:
        section = Accordion("Upload Settings", main)
        section.setToolTip("Configure upload settings for Slow.pics")
        form = section.add_form_layout()

        # Collection name
        self.collection_name = QLineEdit(section, placeholderText="Name for the image collection")
        self.collection_name.setToolTip("The name of the comparison collection")
        self.collection_name.setWhatsThis(
            format_whats_this(
                "Title shown at the top of the Slow.pics comparison page. "
                "Auto-filled using your <b>TMDB Format name</b> setting if left empty when selecting a TMDB title.",
                title="Collection Name",
                doc_path="plugins/second-party/#comparison",
            )
        )
        form.addRow("Collection:", self.collection_name)

        # Network stuff
        self.tmdb_title: TMDBTitle | None = None
        self.tmdb_worker = TMDBWorker(self)

        self.tmdb_name = QLineEdit(section, placeholderText="Search for a movie or TV show...")
        self.tmdb_name.setToolTip("Movie or TV show name to fetch metadata from TMDB")
        self.tmdb_name.setWhatsThis(
            format_whats_this(
                "Search The Movie Database (TMDB) to link official show/movie metadata to your Slow.pics upload "
                "and populate the collection name.",
                title="TMDB Title",
                doc_path="plugins/second-party/#comparison",
            )
        )
        self.tmdb_name.textChanged.connect(self.on_tmdb_text_changed)
        self.tmdb_name.editingFinished.connect(self.on_tmdb_editing_finished)
        form.addRow("TMDB Name:", self.tmdb_name)

        self.tmdb_popup = TMDBListPopup(section, self.tmdb_name)
        self.tmdb_popup.itemClicked.connect(self.on_tmdb_item_selected)
        self.tmdb_popup.itemActivated.connect(self.on_tmdb_item_selected)

        self.tmdb_debounce_timer = QTimer(self, singleShot=True, interval=300)
        self.tmdb_debounce_timer.timeout.connect(self.perform_tmdb_search)

        self.tags = TagsLineEdit(section, placeholder_text="Search for additional information...")
        self.tags.editingStarted.connect(self.on_tags_editing_started)
        self.tags.inputTextChanged.connect(self.on_tags_input_changed)
        self.tags.tagsChanged.connect(self.on_tags_input_changed)
        self.tags.setToolTip("Additional tags to help find the comparison")
        self.tags.setWhatsThis(
            format_whats_this(
                "Optional Slow.pics tags attached to <b>Public</b> comparisons "
                "to make them searchable by source, release group, or workflow.",
                title="Slow.pics Tags",
                doc_path="plugins/second-party/#comparison",
            )
        )
        form.addRow("Tags:", self.tags)

        self.tags_popup = TagsListPopup(section, self.tags)
        self.tags_popup.tagPicked.connect(self.on_tag_item_selected)

        # Public / NSFW checkboxes
        flags_widget = QWidget(section)
        flags_row = QHBoxLayout(flags_widget)
        flags_row.setContentsMargins(0, 0, 0, 0)
        flags_row.setSpacing(16)

        self.public_check = QCheckBox("Public", flags_widget)
        self.public_check.setChecked(self.settings.global_.public_comp_default)
        self.public_check.setToolTip("Make the comparison publicly visible")
        self.public_check.setWhatsThis(
            format_whats_this(
                "Lists the upload publicly on Slow.pics. "
                "Uncheck to make it unlisted (accessible only via the direct link).",
                title="Public Visibility",
                doc_path="plugins/second-party/#comparison",
            )
        )
        self.public_check.toggled.connect(lambda state: setattr(self.settings.global_, "public_comp_default", state))
        self.nsfw_check = QCheckBox("NSFW", flags_widget)
        self.nsfw_check.setToolTip("Mark the comparison as Not Safe For Work")
        self.nsfw_check.setWhatsThis(
            format_whats_this(
                "Flags the Slow.pics comparison as NSFW / adult content.",
                title="NSFW Flag",
                doc_path="plugins/second-party/#comparison",
            )
        )

        flags_row.addWidget(self.public_check)
        flags_row.addWidget(self.nsfw_check)
        flags_row.addStretch(1)

        form.addRow("Flags:", flags_widget)

        # Remove after N days
        self.remove_after = QSpinBox(section)
        self.remove_after.setRange(0, 999999)
        self.remove_after.setSpecialValueText("Never")
        self.remove_after.setSuffix(" days")
        self.remove_after.setToolTip("Remove comparison after N days (0 = never)")
        self.remove_after.setWhatsThis(
            format_whats_this(
                "Requests Slow.pics to automatically expire and delete the comparison "
                "after the specified number of days (<code>0</code> keeps it indefinitely).",
                title="Auto-Remove",
                doc_path="plugins/second-party/#comparison",
            )
        )
        form.addRow("Auto-Remove:", self.remove_after)

        self.upload_btn = QPushButton("Upload", section)
        self.upload_btn.setDisabled(True)
        self.upload_btn.setToolTip("Upload extracted frames")
        self.upload_btn.setWhatsThis(
            format_whats_this(
                "Uploads the previously extracted PNG frames to Slow.pics using the configured collection settings.",
                title="Upload to Slow.pics",
                doc_path="plugins/second-party/#comparison",
            )
        )
        self.upload_btn.clicked.connect(self.on_upload_btn_clicked)
        form.addRow(self.upload_btn)

        main.add_section(section)

    def _setup_actions(self, main: MainCompWidget) -> None:
        actions_widget = QWidget(main)
        actions_layout = QVBoxLayout(actions_widget)
        actions_layout.setContentsMargins(8, 4, 8, 4)
        actions_layout.setSpacing(6)

        self.do_all_btn = QPushButton("Extract && Upload", actions_widget)
        self.do_all_btn.setToolTip("Extract selected frames → Upload")
        self.do_all_btn.setWhatsThis(
            format_whats_this(
                "Runs PNG frame extraction for all selected frames "
                "and immediately uploads the comparison to Slow.pics.",
                title="Extract & Upload",
                doc_path="plugins/second-party/#comparison",
            )
        )
        self.do_all_btn.clicked.connect(self.on_do_all_btn_clicked)
        actions_layout.addWidget(self.do_all_btn)

        main.add_section(actions_widget)

    @property
    def pict_types_supported(self) -> bool:
        return self.pict_type_i_cb.isEnabled() and self.pict_type_p_cb.isEnabled() and self.pict_type_b_cb.isEnabled()

    @pict_types_supported.setter
    def pict_types_supported(self, value: bool) -> None:
        self.pict_type_i_cb.setEnabled(value)
        self.pict_type_p_cb.setEnabled(value)
        self.pict_type_b_cb.setEnabled(value)

    @property
    def comp_voutputs(self) -> list[VideoOutputProxy]:
        return [v for v in self.api.voutputs if v.kwargs.get("allow_comp", True)]

    @property
    def selected_voutputs(self) -> list[VideoOutputProxy]:
        included = [o.vs_index for o in self.outputs_dropdown.included_outputs]
        return [v for v in self.comp_voutputs if v.vs_index in included]

    @property
    def _select_frame_config(self) -> SelectFrameConfig:
        v = self.api.current_voutput
        pict_types = list[str]()
        if self.pict_type_i_cb.isChecked():
            pict_types.append("I")
        if self.pict_type_p_cb.isChecked():
            pict_types.append("P")
        if self.pict_type_b_cb.isChecked():
            pict_types.append("B")

        dark = self.dark_frame_count.value()
        light = self.light_frame_count.value()
        normal = self.random_frame_count.value() - dark - light

        return SelectFrameConfig(
            start=Time.from_qtime(self.time_edit_start.time()),
            end=Time.from_qtime(self.time_edit_end.time()),
            normal=normal,
            dark=dark,
            light=light,
            voutputs=self.selected_voutputs,
            curve_points=self.curve_points,
            checked=[int(v.time_to_frame(t)) for t, _ in self.frames_list.get_data()],
            pict_types=pict_types,
            should_check_pict=len(pict_types) < 3 and self.pict_types_supported,
            should_check_combed=not self.combed_cb.isChecked(),
            allowed_frame_searches=self.settings.global_.allowed_frame_searches,
            brightness_candidates=self.settings.global_.brightness_candidates,
        )

    @property
    def _extract_frames_config(self) -> ExtractFramesConfig:
        if not (storage := self.api.get_local_storage(self)):
            raise NotImplementedError

        try:
            dither_type = attrgetter("settings.global_.view.dither_type")(self.api)
        except AttributeError:
            logger.debug("Can't determine dither_type, fallback to RANDOM")
            dither_type = DitherType.RANDOM

        return ExtractFramesConfig(
            storage=storage,
            frames_data=[t for t, _ in self.frames_list.get_data()],
            voutputs=self.selected_voutputs,
            dither_type=dither_type,
        )

    @override
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        # Intercept tooltips for this plugin tree when disabled
        if (
            event.type() == QEvent.Type.ToolTip
            and not self.isEnabled()
            and isinstance(watched, QWidget)
            and (watched is self or self.isAncestorOf(watched))
        ):
            QToolTip.showText(QCursor.pos(), self.toolTip(), watched)
            return True
        return super().eventFilter(watched, event)

    @override
    def on_workspace_loaded(self) -> None:
        if not (voutputs := self.comp_voutputs):
            return

        max_total_frames = min(voutputs, key=lambda v: v.info.total_frames).info.total_frames
        shortest = min(voutputs, key=lambda v: v.info.total_duration)
        max_total_duration = shortest.frame_to_time(shortest.info.total_frames)

        self.outputs_dropdown.shortest_dur_text = f" - {max_total_duration.to_ts()} ({max_total_frames})"
        self.outputs_dropdown.populate(voutputs)
        self._refresh_pict_types_supported()
        if self.settings.global_.auto_load_frames and self._current_data:
            self._pending_restore_data = list(self._current_data)
        else:
            self._pending_restore_data = None
        self.frames_list.clear()
        self.frames_list.included_outputs = voutputs
        self._update_frames_count()

        max_frame = max_total_frames - 1
        max_time = shortest.frame_to_time(shortest.info.total_frames - 1)

        with QSignalBlocker(self.frame_edit_start), QSignalBlocker(self.frame_edit_end):
            self.frame_edit_start.setRange(0, max_frame)
            self.frame_edit_end.setRange(0, max_frame)
            self.frame_edit_start.setValue(0)
            self.frame_edit_end.setValue(max_frame)

        qtime_s = QTime()
        qtime_e = max_time.to_qtime()

        with QSignalBlocker(self.time_edit_start), QSignalBlocker(self.time_edit_end):
            self.time_edit_start.setTime(qtime_s)
            self.time_edit_start.setMinimumTime(qtime_s)
            self.time_edit_start.setMaximumTime(qtime_e)

            self.time_edit_end.setTime(qtime_e)
            self.time_edit_end.setMinimumTime(qtime_s)
            self.time_edit_end.setMaximumTime(qtime_e)

        self._update_buttons_state()

    @override
    def on_workspace_destroy(self) -> None:
        self._on_environment_clear()

    @override
    def on_current_voutput_changed(self, voutput: VideoOutputProxy, tab_index: int) -> None:
        self._refresh_pict_types_supported()

        if self._pending_restore_data:
            pending, self._pending_restore_data = self._pending_restore_data, None
            self.frames_list.add_items([(t, voutput.time_to_frame(t), provider, None) for t, provider in pending])

        self.frames_list.update_thumbnails(voutput.vs_index)

    @Slot()
    def set_progress_bar_on_top(self) -> None:
        self.progress_stack.setCurrentWidget(self.progress_container)
        self.progress_stack.show()

    def set_url_on_top(self) -> None:
        self.progress_stack.setCurrentWidget(self.reported_url_container)
        self.progress_stack.show()

    @Slot(object, object)
    def on_frame_edit_start_changed(self, new: Frame, old: Frame) -> None:
        with QSignalBlocker(self.frame_edit_end), QSignalBlocker(self.time_edit_start):
            self.frame_edit_end.setMinimum(new)
            self.time_edit_start.setTime(self.api.current_voutput.frame_to_time(new).to_qtime())

    @Slot(object, object)
    def on_frame_edit_end_changed(self, new: Frame, old: Frame) -> None:
        with QSignalBlocker(self.frame_edit_start), QSignalBlocker(self.time_edit_end):
            self.frame_edit_start.setMaximum(new)
            self.time_edit_end.setTime(self.api.current_voutput.frame_to_time(new).to_qtime())

    @Slot(QTime, QTime)
    def on_time_edit_start_changed(self, new: QTime, old: QTime) -> None:
        with QSignalBlocker(self.time_edit_end), QSignalBlocker(self.frame_edit_start):
            self.time_edit_end.setMinimumTime(new)
            self.frame_edit_start.setValue(self.api.current_voutput.time_to_frame(Time.from_qtime(new)))

    @Slot(QTime, QTime)
    def on_time_edit_end_changed(self, new: QTime, old: QTime) -> None:
        with QSignalBlocker(self.time_edit_start), QSignalBlocker(self.frame_edit_end):
            self.time_edit_start.setMaximumTime(new)
            self.frame_edit_end.setValue(self.api.current_voutput.time_to_frame(Time.from_qtime(new)))

    @Slot(int)
    def on_list_size_changed(self, delta: int) -> None:
        self._extraction_finished = False
        self._update_buttons_state()
        self._update_frames_count()

        if self.settings.global_.auto_load_frames:
            self._current_data = self.frames_list.get_data()
        else:
            self._current_data = None

    @Slot(int, int)
    def on_thumbnail_progress(self, pending: int, total: int) -> None:
        if pending > 0:
            completed = total - pending
            self.thumbnail_progress_label.setText(f"Loading thumbnails ({completed}/{total})...")
            self.frames_status_stack.setCurrentWidget(self.thumbnail_progress_label)
        else:
            self.frames_status_stack.setCurrentWidget(self.frames_count_label)

    def _update_frames_count(self) -> None:
        count = self.frames_list.count()
        self.frames_count_label.setText(f"{count} {'frame' if count == 1 else 'frames'}")

        is_over = count > 50
        self.frames_count_label.setToolTip(
            "Too many frames selected! Uploading may not be supported." if is_over else ""
        )
        if bool(self.frames_count_label.property("overLimit")) != is_over:
            self.frames_count_label.setProperty("overLimit", is_over)
            self.frames_count_label.style().unpolish(self.frames_count_label)
            self.frames_count_label.style().polish(self.frames_count_label)

    @Slot(object, object)
    def on_random_frame_count_changed(self, new: Frame, old: Frame) -> None:
        self._update_buttons_state()

    @Slot()
    def on_curve_button_clicked(self) -> None:
        dialog = ProbabilityCurveDialog(
            self.curve_points,
            self.frame_edit_start.value(),
            self.frame_edit_end.value(),
            self,
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.curve_points = dialog.points

    @Slot()
    def on_add_multiple_frames(self) -> None:
        text, ok = QInputDialog.getText(
            self,
            "Add Multiple Frames",
            "Enter frames as a Python list or tuple (e.g. [1, 2, 3]):",
        )
        if not any([ok, text]):
            return
        try:
            frames = ast.literal_eval(text)
        except (SyntaxError, ValueError) as e:
            self.api.notify(
                f"Failed to parse frame list: {e}",
                NotificationSeverity.ERROR,
                self.display_name,
                f"{self.identifier}.frame_list",
            )
            return

        if isinstance(frames, int):
            frames = [frames]
        elif not isinstance(frames, Sequence):
            self.api.notify(
                f"Invalid frame list format: {text}",
                NotificationSeverity.ERROR,
                self.display_name,
                f"{self.identifier}.frame_list",
            )
            return

        v = self.api.current_voutput
        valid_entries = list[tuple[Time, int, FrameSourceProvider, None]]()
        for f in frames:
            if f in range(v.info.total_frames):
                valid_entries.append((v.frame_to_time(f), f, FrameSourceProvider.MANUAL, None))
            else:
                self.api.notify(
                    f"Skipping invalid frame number: {f}",
                    NotificationSeverity.WARNING,
                    self.display_name,
                    f"{self.identifier}.frame_list",
                )
        self.frames_list.add_items(valid_entries)

    @Slot()
    def on_select_frames_clicked(self) -> None:
        cfg = self._select_frame_config

        if cfg.total_count > 50:
            result = QMessageBox.warning(
                self,
                "Too Many Frames",
                "You are auto-selecting more than 50 frames.\n\n"
                "If you expect to upload the results to Slow.pics, this may not be supported."
                "\n\nPress OK to continue anyway, or Cancel to stop the selection.",
                QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if result == QMessageBox.StandardButton.Cancel:
                return

        def on_done(_: Any) -> None:
            self.progress_bar.reset_progress()
            self.progress_stack.hide()

            self._pending_select_frames = None
            self._select_frames_worker = None

        def on_success(selected: list[SelectedFrame]) -> None:
            v = self.api.current_voutput
            self.frames_list.add_items(
                [(sf.time, v.time_to_frame(sf.time), sf.src_provider, sf.pict_types) for sf in selected]
            )

        def on_error(exc: BaseException) -> None:
            if isinstance(exc, CancelledError):
                logger.info("Frame selection cancelled.")
            else:
                self.api.notify(
                    f"Error during frame selection: {exc}",
                    NotificationSeverity.ERROR,
                    self.display_name,
                    f"{self.identifier}.select_frames",
                )

        worker = SelectFrameWorker(self.api, cfg, self.progress_bar.update_progress, self)
        self._select_frames_worker = worker
        self._pending_select_frames = (
            self.api.env_scope.to_thread_named("SelectFrames", worker)
            .add_loop_callback(on_done, owner=self)
            .then(on_success, on_error, on_loop=True, owner=(self, self.frames_list))
            .add_loop_callback(lambda _: self._update_buttons_state(), owner=self)
        )
        self._update_buttons_state()

    @Slot()
    def on_extract_btn_clicked(self) -> None:
        def prepare_and_extract(*_: Any) -> None:
            def on_done(_: Any) -> None:
                self.clip_section.setEnabled(True)
                self.progress_bar.reset_progress()
                self.progress_stack.hide()
                self._pending_extract_frames = None
                self._extract_frames_worker = None
                self.frames_list.refresh_thumbnail_mode()

            def on_success(extracted: list[ExtractedOutput]) -> list[ExtractedOutput]:
                self._extracted = extracted
                self._extraction_finished = True
                self.frames_list.update_pict_types(extracted, self.selected_voutputs)
                return extracted

            def on_error(exc: BaseException) -> list[ExtractedOutput]:
                if isinstance(exc, CancelledError):
                    logger.info("Frame extraction cancelled.")
                else:
                    self.api.notify(
                        f"Error during frame extraction: {exc}",
                        NotificationSeverity.ERROR,
                        self.display_name,
                        f"{self.identifier}.extract_frames",
                    )
                return []

            self._extraction_finished = False
            self._extracted = None
            self.frames_list.cancel_queued_thumbnails()

            worker = ExtractFramesWorker(self.api, self._extract_frames_config, self.progress_bar.update_progress, self)
            self._extract_frames_worker = worker
            self._pending_extract_frames = (
                self.api.env_scope.to_thread_in_lane(TaskLane.WAITER, "ExtractFrames", worker)
                .add_loop_callback(on_done, owner=self)
                .then(on_success, on_error, on_loop=True, owner=(self, self.frames_list))
                .add_loop_callback(lambda _: self._update_buttons_state(), owner=self)
            )
            self._update_buttons_state()

        self.clip_section.setDisabled(True)

        if self._pending_select_frames:
            self._pending_select_frames.map(prepare_and_extract, on_loop=True)
        else:
            prepare_and_extract()

    @Slot(str)
    def on_tmdb_text_changed(self, text: str) -> None:
        self.tmdb_title = None
        if not text.strip():
            self.tmdb_debounce_timer.stop()
            self.tmdb_popup.hide()
            return

        self.tmdb_debounce_timer.start()

    @Slot()
    def on_tmdb_editing_finished(self) -> None:
        text = self.tmdb_name.text().strip()

        if not text:
            self.tmdb_title = None
            self.tmdb_popup.hide()
            return

        if self.tmdb_title and self.tmdb_title.name == text:
            return

        with QSignalBlocker(self.tmdb_name):
            self.tmdb_name.clear()

        self.tmdb_title = None
        self.tmdb_popup.hide()

    @Slot()
    def perform_tmdb_search(self) -> None:
        if not (query := self.tmdb_name.text().strip()):
            self.tmdb_popup.hide()
            return

        def on_success(results: list[TMDBTitle]) -> None:
            if self.tmdb_name.text().strip() != query:
                return

            if not results:
                self.tmdb_popup.show_no_results()
            else:
                self.tmdb_popup.show_results(results)

        def on_error(_: BaseException) -> None:
            self.tmdb_popup.hide()

        QApplication.setOverrideCursor(Qt.CursorShape.BusyCursor)
        (
            self.api.ui_scope.to_thread_named("TMDBSearch", self.tmdb_worker, query)
            .add_loop_callback(lambda _: QApplication.restoreOverrideCursor())
            .then(on_success, on_error, on_loop=True, owner=(self, self.tmdb_popup))
        )

    @Slot(QListWidgetItem)
    def on_tmdb_item_selected(self, item: QListWidgetItem) -> None:
        title: TMDBTitle = item.data(Qt.ItemDataRole.UserRole)

        self.tmdb_popup.hide()

        with QSignalBlocker(self.tmdb_name):
            self.tmdb_name.setText(title.name)

        self.tmdb_title = title

        # Automatically set the collection name if it's currently empty
        # or the collection name hasn't been changed by the user
        if (
            not (collection_name := self.collection_name.text().strip())
            or collection_name == self._collection_name_tmdb
        ):
            included_outputs = self.outputs_dropdown.included_outputs
            vs_names = " vs ".join(v.label for v in included_outputs)
            self.collection_name.setText(title.format_name(self.settings.global_.tmdb_format, vs_names=vs_names))
            self._collection_name_tmdb = self.collection_name.text().strip()

    @Slot()
    def on_tags_editing_started(self) -> None:
        if self.tags_popup.has_tags():
            self.on_tags_input_changed()
            return

        if self._pending_tags:
            return

        def on_done(_: Any) -> None:
            self._pending_tags = None

        def on_success(tags: list[Tag]) -> None:
            self.tags_popup.set_tags(tags)
            self.on_tags_input_changed()

        def on_error(_: BaseException) -> None:
            self.tags_popup.hide()

        QApplication.setOverrideCursor(Qt.CursorShape.BusyCursor)
        self._pending_tags = (
            self.api.ui_scope.to_thread_named("SlowPicsTags", self.slowpics_worker.get_tags)
            .add_loop_callback(on_done)
            .then(on_success, on_error, on_loop=True, owner=(self, self.tags_popup))
            .add_loop_callback(lambda _: QApplication.restoreOverrideCursor())
        )

    @Slot()
    @Slot(str)
    def on_tags_input_changed(self, *_: Any) -> None:
        self.tags_popup.show_filtered(self.tags.input_text(), set(self.tags.selected_tags()))

    @Slot(str, str)
    def on_tag_item_selected(self, value: str, label: str) -> None:
        self.tags.add_tag(value, label)
        self.tags.clear()
        self.on_tags_input_changed()

    @Slot()
    def on_upload_btn_clicked(self) -> None:
        if not self._extracted:
            self.api.notify(
                "No extracted frames to upload",
                NotificationSeverity.WARNING,
                self.display_name,
                f"{self.identifier}.upload",
            )
            return

        data = self.frames_list.get_data()
        voutputs = {v.vs_index: v for v in self.selected_voutputs}
        labels = {o.vs_index: o.label for o in self.outputs_dropdown.included_outputs}

        self._is_upload_cancelled = False
        self._pending_upload = self._prepare_and_upload(data, voutputs, labels)
        self._update_buttons_state()

    @Slot()
    def on_do_all_btn_clicked(self) -> None:
        self.on_extract_btn_clicked()

        def after_extract() -> None:
            if Shiboken.isValid(self) and self._extraction_finished:
                self.on_upload_btn_clicked()

        if self._pending_extract_frames:
            self._pending_extract_frames.map(lambda _: after_extract(), on_loop=True)
        else:
            after_extract()

    def _prepare_and_upload(
        self,
        data: list[tuple[Time, FrameSourceProvider]],
        voutputs: dict[int, VideoOutputProxy],
        labels: dict[int, str],
    ) -> QtFuture[None]:
        def on_error(e: BaseException) -> None:
            logger.error("Error while preparing the upload", exc_info=e)
            self._on_upload_error()

        fut = self.api.ui_scope.to_thread_named("PrepareAndUpload", self._start_upload, data, voutputs, labels)
        return fut.catch(on_error, on_loop=True, owner=self)

    def _start_upload(
        self,
        data: list[tuple[Time, FrameSourceProvider]],
        voutputs: dict[int, VideoOutputProxy],
        labels: dict[int, str],
    ) -> None:
        if not self._extracted:
            self.api.notify(
                "No extracted frames to upload",
                NotificationSeverity.WARNING,
                self.display_name,
                f"{self.identifier}.upload",
            )
            self._on_upload_error()
            return

        src_providers = [src_provider for _, src_provider in data]
        autogenerated_count = len([p for p in src_providers if p.name.startswith("RANDOM")])

        if len(src_providers) > 100:
            logger.error("Too many images selected for upload: %d", len(src_providers))
            self._on_upload_error("Too many images selected. Slow.pics supports at most 100 images per upload.")
            return

        if autogenerated_count > 50:
            logger.error(
                "Too many autogenerated images selected for upload: %d",
                autogenerated_count,
            )
            self._on_upload_error(
                "Too many autogenerated images selected. Slow.pics supports at most 50 autogenerated images per upload."
            )
            return

        # Build sources from the extracted images on disk
        sources = list[ComparisonSource]()

        for extracted in self._extracted:
            images = list[ComparisonImage]()
            output = voutputs[extracted.vs_index]

            for time, _ in data:
                frame = output.time_to_frame(time)
                image_path = extracted.images.get(frame)

                if not image_path or not image_path.is_file():
                    self.api.notify(
                        f"Missing extracted image for frame {frame} in {extracted.directory}",
                        NotificationSeverity.ERROR,
                        self.display_name,
                        f"{self.identifier}.upload",
                    )
                    self._on_upload_error()
                    return

                pict_type = extracted.pict_types.get(frame, "?")
                images.append(ComparisonImage(image_path, pict_type, frame, time.to_ts()))

            sources.append(ComparisonSource(labels[extracted.vs_index], images))

        if not sources or not any(images for _, images in sources):
            self.api.notify("No images found to upload", "error", self.display_name, f"{self.identifier}.upload")
            self._on_upload_error()
            return

        # Run the upload
        def on_cookies_success(cookies: dict[str, str]) -> None:
            if self._is_upload_cancelled:
                self._on_upload_error()
                return

            # Once we have the cookies, run the upload
            src = SlowPicsSources(
                collection_name=self.collection_name.text() or "Untitled",
                sources=sources,
                public=self.public_check.isChecked(),
                nsfw=self.nsfw_check.isChecked(),
                tmdb_id=f"{self.tmdb_title.media_tag}_{self.tmdb_title.id}" if self.tmdb_title else None,
                remove_after=self.remove_after.value(),
                tags=self.tags.selected_tags(),
            )

            # Once the upload is finished, reset the progress bar and update the buttons state
            def on_done(_: Any) -> None:
                self.progress_bar.reset_progress()
                self.progress_stack.hide()
                self._pending_upload = None

            def on_upload_success(escaped_url: str) -> None:
                self.api.notify(
                    f"Upload complete: {escaped_url}",
                    NotificationSeverity.SUCCESS,
                    self.display_name,
                    f"{self.identifier}.upload",
                    log=True,
                )
                self._reported_url = escaped_url
                self.url_label.setText(f'<a href="{escaped_url}">{escaped_url}</a>')
                self.set_url_on_top()
                if self.settings.global_.auto_copy_slowpics_url:
                    self.url_copy_btn.click()
                self._update_buttons_state()
                self.upload_btn.setDisabled(True)

            def on_upload_error(exc: BaseException) -> None:
                if isinstance(exc, asyncio.CancelledError):
                    self.api.notify(
                        "Upload cancelled",
                        NotificationSeverity.INFO,
                        self.display_name,
                        f"{self.identifier}.upload",
                        log=True,
                    )
                else:
                    self.api.notify(
                        f"Error during upload: {exc}",
                        NotificationSeverity.ERROR,
                        self.display_name,
                        f"{self.identifier}.upload",
                    )
                self._update_buttons_state()

            cb = self.progress_bar.update_progress
            self._pending_upload = (
                self.api.ui_scope.to_thread_named("SlowPicsUpload", self.slowpics_worker.upload, src, cookies, cb)
                .add_loop_callback(on_done, owner=self)
                .map(html.escape)
                .then(on_upload_success, on_upload_error, on_loop=True, owner=self)
            )

        # Get the cookies and then upload
        fut = self.api.ui_scope.to_thread_named("SlowPicsLogin", self.slowpics_worker.get_cookies)
        fut.then(on_cookies_success, self._on_upload_error, on_loop=True, owner=self)

    @run_in_loop(return_future=False)
    def _on_upload_error(self, message: SupportsString | None = None) -> None:
        if not Shiboken.isValid(self):
            return
        # Helper to cleanup UI on failure from background
        self.progress_bar.reset_progress()
        self.progress_stack.hide()
        self.clip_section.setEnabled(True)
        self._pending_upload = None
        self._update_buttons_state()
        if message is not None:
            QMessageBox.critical(self, "Upload Error", str(message))

    @Slot()
    def _refresh_pict_types_supported(self) -> None:
        self.pict_types_supported = all(
            not v.props or any("_PictType" in props for props in v.props.values()) for v in self.selected_voutputs
        )

    @Slot()
    def _update_buttons_state(self) -> None:
        current_outputs = self.outputs_dropdown.included_outputs

        is_idle = not (self._pending_select_frames or self._pending_extract_frames or self._pending_upload)
        has_outputs = bool(current_outputs)
        has_frames = bool(self.frames_list.get_data())

        can_operate = has_outputs and is_idle
        frames_ready = can_operate and has_frames

        extracted_indices = {e.vs_index for e in self._extracted or ()}
        needs_extraction = not self._extraction_finished or {o.vs_index for o in current_outputs} != extracted_indices

        self.select_frames_btn.setEnabled(
            can_operate
            and (
                self.random_frame_count.value() > 0
                or self.dark_frame_count.value() > 0
                or self.light_frame_count.value() > 0
            )
        )

        # Extract and Do All share the exact same requirements
        can_extract = frames_ready and needs_extraction
        self.extract_btn.setEnabled(can_extract)
        self.do_all_btn.setEnabled(can_extract)

        # Upload is the exact logical opposite of needing an extraction
        self.upload_btn.setEnabled(frames_ready and not needs_extraction)

    def _on_environment_clear(self) -> None:
        self.on_cancel_clicked(None, manual=True)
        self.tmdb_debounce_timer.stop()

    @Slot()
    def on_cancel_clicked(self, clicked: bool | None = None, manual: bool = False) -> None:
        if not manual:
            logger.info("Cancel button clicked, aborting active tasks...")
        if self._select_frames_worker:
            self._select_frames_worker.cancel()
        if self._extract_frames_worker:
            self._extract_frames_worker.cancel()
        if self._pending_upload and not self._pending_upload.done():
            self._is_upload_cancelled = True
            self.slowpics_worker.cancel()
        self.progress_stack.hide()

    @Slot()
    def on_url_copy_btn_clicked(self) -> None:
        QApplication.clipboard().setText(self._reported_url)
        QToolTip.showText(QCursor.pos(), "Copied!", self.url_copy_btn)
