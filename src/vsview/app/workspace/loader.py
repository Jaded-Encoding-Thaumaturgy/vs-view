from __future__ import annotations

import enum
import gc
import re
from abc import abstractmethod
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import Future
from contextlib import ExitStack, suppress
from dataclasses import dataclass, field
from functools import partial
from logging import getLogger
from pathlib import Path
from threading import Lock
from types import ModuleType
from typing import Any, ClassVar, Literal, assert_never, override

from jetpytools import clamp, fallback
from PySide6.QtCore import QObject, QSignalBlocker, Qt, QTimer, Signal, Slot
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QStackedWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import Shiboken
from vsengine import UnifiedFuture
from vsengine.loops import Cancelled
from vsengine.policy import ManagedEnvironment
from vsengine.vpy import ExecutionError, Script, load_code, load_script

from ...api.info import Context
from ...api.scening import ScriptScene
from ...env import getenv_bool
from ...types import Frame, Time
from ...vsenv import QtFuture, TaskLane, assert_main_thread, assert_not_main_thread, unset_environment
from ...vsenv.loop import TaskInfo
from ..cache.job import JobState
from ..error import ResolvedScriptError, ScriptLoadError, resolve_error_location, show_error
from ..outputs import AudioMetadata, AudioOutput, OutputsManager, VideoMetadata, VideoOutput
from ..plugins._controller import PluginWorkspaceController
from ..plugins.api import WidgetPluginBase
from ..settings import ActionID, SettingsManager, ShortcutManager
from ..settings.models import CacheRange
from ..utils import ProcessMemorySnapshot, has_overriding_method, measure_memory, stop_and_delete_timer
from ..views import Notification, PluginDock, PluginSplitter
from ..views.components import BlockableWidget, CustomLoadingPage, DockButton
from ..views.tab import TabViewWidget
from ..views.timeline import CacheRenderAction, TimelineControlBar
from ..views.video import GraphicsView, ViewState
from ..whats_this import format_whats_this
from .base import BaseWorkspace
from .callbacks import CallbackHandle, CallbackRegistry
from .lifecycle import Generation, LoadResult, Phase, StaleGenerationError
from .playback import PlaybackManager, show_warning
from .render_cache import RenderCacheController
from .tab_manager import PlayHeadToolButton, TabManager
from .utils import State, evict_packages, find_local_packages

loader_lock = Lock()
logger = getLogger(__name__)


@dataclass(slots=True)
class LoadRun[T]:
    content: T
    reload: bool
    replacing: bool
    result_fut: UnifiedFuture[LoadResult]
    frame: int | None = None
    time: float | None = None
    tab_index: int | None = None
    ui: ExitStack = field(default_factory=ExitStack)
    saved_view: tuple[ViewState, int, bool] | None = None
    generation: Generation | None = None

    @property
    def task_name(self) -> str:
        return "ReloadContent" if self.reload else "LoadContent"

    def resolve(self, value: LoadResult) -> None:
        self.result_fut.try_set_result(value)

    def reject(self, exc: BaseException) -> None:
        self.result_fut.try_set_exception(exc)


class LoaderWorkspace[T](BaseWorkspace):
    """A workspace that supports loading content."""

    content: T  # pyrefly: ignore[uninitialized-instance-variable]
    """The content being loaded."""

    task_timeout_ms: ClassVar[int] = 10_000
    """How long a teardown or a reload waits for the workspace's tasks to end."""

    # Status bar signals
    statusLoadingStarted = Signal(str)  # message
    statusLoadingFinished = Signal(str)  # completed message
    statusLoadingErrored = Signal(str)  # error message
    statusOutputChanged = Signal(object)  # OutputInfo dataclass

    # Notification signal
    notificationRequested = Signal(object)  # Notification

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        self.reload_count = 0
        self._tab_disable_timer: QTimer | None = None
        self._tab_switch_token = 0

        self.stack = QStackedWidget(self)
        self.current_layout.addWidget(self.stack)

        # API & plugins
        self.plugin_controller = PluginWorkspaceController(self)
        self._release_callbacks = CallbackRegistry()
        self._unload_callbacks = CallbackRegistry()
        self.plugins = list[WidgetPluginBase[Any, Any]]()
        self.docks = list[PluginDock]()
        self.plugins_loaded = False

        # Empty State
        self.empty_page = QWidget(self)
        self.empty_layout = QVBoxLayout(self.empty_page)
        self.empty_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.load_btn = QPushButton(f"Load {self.title}", self.empty_page)
        self.load_btn.setFixedSize(200, 50)
        self.load_btn.setWhatsThis(
            format_whats_this(
                f"Opens a file chooser to load content into this {self.title} workspace. "
                "You can also drag and drop a file onto the window.",
                title=f"Load {self.title}",
                doc_path="usage/workspaces/workspace/",
            )
        )
        self.empty_layout.addWidget(self.load_btn)
        self.stack.addWidget(self.empty_page)

        # Error State (failed content with reload option)
        self.error_page = QWidget(self)
        self.error_layout = QHBoxLayout(self.error_page)
        self.error_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.reload_btn = QPushButton(f"Reload {self.title}", self.error_page)
        self.reload_btn.setFixedSize(200, 50)
        self.reload_btn.setWhatsThis(
            format_whats_this(
                "Re-evaluates the previously failed script or source after you fix the error.",
                title=f"Reload {self.title}",
                doc_path="usage/workspaces/workspace/",
            )
        )
        self.reload_btn.clicked.connect(self._on_reload_failed)
        self.error_layout.addWidget(self.reload_btn)
        self.error_load_btn = QPushButton(f"Load {self.title}", self.error_page)
        self.error_load_btn.setFixedSize(200, 50)
        self.error_load_btn.setWhatsThis(
            format_whats_this(
                f"Chooses a different file to load into this {self.title} workspace.",
                title=f"Load {self.title}",
                doc_path="usage/workspaces/workspace/",
            )
        )
        self.error_layout.addWidget(self.error_load_btn)
        self.stack.addWidget(self.error_page)

        # Loading State
        self.loading_page = CustomLoadingPage(self)
        self.stack.addWidget(self.loading_page)

        # Loaded State
        self.loaded_page = BlockableWidget(self)
        self.loaded_layout = QVBoxLayout(self.loaded_page)
        self.loaded_layout.setContentsMargins(0, 0, 0, 0)
        self.loaded_layout.setSpacing(0)

        # Horizontal container for toggle button and main content
        self.content_area = QWidget(self.loaded_page)
        self.content_layout = QHBoxLayout(self.content_area)
        self.content_layout.setContentsMargins(0, 0, 0, 0)
        self.content_layout.setSpacing(0)

        # Left dock toggle button styled as a splitter handle
        self.dock_toggle_btn = DockButton(self.content_area)
        self.dock_toggle_btn.setWhatsThis(
            format_whats_this(
                "Shows or hides the workspace's tool docks. Manage individual docks from <b>View → Tool Docks</b>.",
                title="Toggle Tool Docks",
                doc_path="usage/workspaces/workspace/#5-tool-docks",
            )
        )
        self.dock_toggle_btn.raise_()
        self.dock_toggle_btn.toggled.connect(self._on_dock_toggle)
        self.content_layout.addWidget(self.dock_toggle_btn, alignment=Qt.AlignmentFlag.AlignRight)

        # Embedded QMainWindow for dock widget support in the view area
        self.dock_container = QMainWindow(self.content_area, documentMode=True)
        self.dock_container.setWindowFlags(Qt.WindowType.Widget)
        for area in (
            Qt.DockWidgetArea.LeftDockWidgetArea,
            Qt.DockWidgetArea.RightDockWidgetArea,
            Qt.DockWidgetArea.TopDockWidgetArea,
            Qt.DockWidgetArea.BottomDockWidgetArea,
        ):
            self.dock_container.setTabPosition(area, QTabWidget.TabPosition.North)

        self.plugin_splitter = PluginSplitter(self.dock_container)

        # Video Area (Tabs)
        self.tab_manager = TabManager(self.plugin_splitter, self.plugin_controller)
        self.tab_manager.switch_allowed = lambda: self.lifecycle.phase is Phase.LOADED
        self.tab_manager.tabChanged.connect(self._on_tab_changed)
        self.tab_manager.sarTransformed.connect(lambda _: self._emit_output_info())
        self.plugin_splitter.insert_main_widget(self.tab_manager)

        # Connect plugin visibility signals
        self.tab_manager.toggle_tooldock_btn.toggled.connect(self._on_dock_toggle)
        self.tab_manager.toggle_toolpanel_btn.toggled.connect(self.plugin_splitter.toggle_right_panel)
        self.plugin_splitter.rightPanelVisibilityChanged.connect(self._sync_toolpanel_btn)
        self.plugin_splitter.rightPanelVisibilityChanged.connect(self._on_splitter_visibility_changed)
        self.plugin_splitter.pluginTabChanged.connect(self._on_splitter_tab_changed)

        self.dock_container.setCentralWidget(self.plugin_splitter)
        self.content_layout.addWidget(self.dock_container)

        self.loaded_layout.addWidget(self.content_area)

        # Timeline and Playback Controls
        self.tbar = TimelineControlBar(self)
        self.loaded_layout.addWidget(self.tbar)
        self.stack.addWidget(self.loaded_page)

        self.outputs_manager = OutputsManager()

        # PlaybackManager - handles video/audio playback logic
        self.playback = PlaybackManager(
            self.loop,
            lambda: self.env,
            self.plugin_controller,
            self.outputs_manager,
            self.tab_manager,
            self.tbar,
            parent=self,
            scope=self.env_scope.child("playback"),
        )

        # Connect PlaybackManager signals to UI handlers
        self.playback.frameRendered.connect(self.tab_manager.update_current_view)
        self.playback.timelineCursorChanged.connect(self.update_timeline_cursor)
        self.playback.seekRefused.connect(self.restore_timeline_cursor)
        self.playback.loadFailed.connect(self._on_render_failed)

        # Audio control signals
        self.playback.audioOutputChanged.connect(
            lambda index: setattr(self.outputs_manager, "current_audio_index", index)
        )

        self.render_cache = RenderCacheController(
            self.loop,
            self.outputs_manager,
            parent=self,
            scope=self.env_scope.child("render_cache"),
        )
        self.render_cache.changed.connect(self._on_render_cache_changed)
        self.render_cache.notificationRequested.connect(self.notificationRequested)

        # Connected after `_on_tab_changed`, which sets the current output the render cache reads.
        self.tab_manager.tabChanged.connect(self.render_cache.on_current_output_changed)
        self.playback.playbackStateChanged.connect(self.render_cache.set_playing)

        self.tbar.timeline.contextMenuRequested.connect(self._on_timeline_context_menu)
        self.tbar.timeline.cacheStartRequested.connect(self.render_cache.set_start)
        self.tbar.timeline.cacheEndRequested.connect(self.render_cache.set_end)
        self.tbar.timeline.cacheRenderToggled.connect(self.render_cache.toggle_render)
        self.tbar.timeline.cacheClearRequested.connect(self.render_cache.clear)
        self.tbar.timeline.cacheConcurrencyChanged.connect(self.render_cache.set_concurrency_override)
        self.tbar.playback_container.zoneToCacheRequested.connect(self._on_zone_to_cache_requested)

        self._set_shorcuts()
        self._register_shortcuts()

        SettingsManager.signals.connect_global_weak(self._set_shorcuts)

    def _set_shorcuts(self) -> None:
        sm = ShortcutManager()
        self.tbar.timeline.cache_start_action.setShortcut(sm.get_key(ActionID.CACHE_SET_START))
        self.tbar.timeline.cache_end_action.setShortcut(sm.get_key(ActionID.CACHE_SET_END))
        self.tbar.timeline.cache_render_action.setShortcut(sm.get_key(ActionID.CACHE_TOGGLE_RENDER))
        self.tbar.timeline.cache_clear_action.setShortcut(sm.get_key(ActionID.CACHE_CLEAR))

    def _register_shortcuts(self) -> None:
        sm = ShortcutManager()

        # Playback controls
        sm.register_shortcut(
            ActionID.PLAY_PAUSE,
            self.tbar.playback_container.play_pause_btn.click,
            self.loaded_page,
        )
        sm.register_shortcut(
            ActionID.SEEK_PREVIOUS_FRAME,
            self.tbar.playback_container.seek_1_back_btn.click,
            self.loaded_page,
        )
        sm.register_shortcut(
            ActionID.SEEK_NEXT_FRAME,
            self.tbar.playback_container.seek_1_fwd_btn.click,
            self.loaded_page,
        )
        sm.register_shortcut(
            ActionID.SEEK_N_FRAMES_BACK,
            self.tbar.playback_container.seek_n_back_btn.click,
            self.loaded_page,
        )
        sm.register_shortcut(
            ActionID.SEEK_N_FRAMES_FORWARD,
            self.tbar.playback_container.seek_n_fwd_btn.click,
            self.loaded_page,
        )
        sm.register_shortcut(
            ActionID.SEEK_FIRST_FRAME,
            lambda: self.playback.seek_to_frame_coalesced(Frame(0)),
            self.loaded_page,
        )
        sm.register_shortcut(
            ActionID.SEEK_LAST_FRAME,
            lambda: self.playback.seek_to_frame_coalesced(Frame(0x7FFFFFFF)),
            self.loaded_page,
        )
        for action, forward, starts_only in (
            (ActionID.SEEK_PREVIOUS_NOTCH, False, False),
            (ActionID.SEEK_NEXT_NOTCH, True, False),
            (ActionID.SEEK_PREVIOUS_NOTCH_START, False, True),
            (ActionID.SEEK_NEXT_NOTCH_START, True, True),
        ):
            sm.register_shortcut(
                action,
                partial(self.seek_to_notch, forward=forward, starts_only=starts_only),
                self.loaded_page,
            )
        sm.register_shortcut(
            ActionID.JUMP_TO_TIME,
            self.tbar.playback_container.time_edit.show_focus_for_user,
            self.loaded_page,
        )
        sm.register_shortcut(
            ActionID.JUMP_TO_FRAME,
            self.tbar.playback_container.frame_edit.show_focus_for_user,
            self.loaded_page,
        )
        sm.register_shortcut(ActionID.ZONE_PLAY, self.tbar.playback_container.zone_btn.click, self.loaded_page)
        sm.register_shortcut(
            ActionID.ZONE_SET_START,
            lambda: self.tbar.playback_container.set_zone_start(self.playback.state.current_frame),
            self.loaded_page,
        )
        sm.register_shortcut(
            ActionID.ZONE_SET_END,
            lambda: self.tbar.playback_container.set_zone_end(self.playback.state.current_frame),
            self.loaded_page,
        )

        # Render cache
        sm.register_shortcut(
            ActionID.CACHE_SET_START,
            lambda: self.render_cache.set_start(self.playback.state.current_frame),
            self.loaded_page,
        )
        sm.register_shortcut(
            ActionID.CACHE_SET_END,
            lambda: self.render_cache.set_end(self.playback.state.current_frame),
            self.loaded_page,
        )
        sm.register_shortcut(ActionID.CACHE_TOGGLE_RENDER, self.render_cache.toggle_render, self.loaded_page)
        sm.register_shortcut(ActionID.CACHE_CLEAR, self.render_cache.clear, self.loaded_page)

        sm.register_shortcut(ActionID.RELOAD, self.reload_content, self.loaded_page)
        sm.register_shortcut(ActionID.RELOAD, self.reload_btn.click, self.error_page)
        sm.register_shortcut(ActionID.COPY_CURRENT_FRAME, self._copy_current_frame_to_clipboard, self.loaded_page)
        sm.register_shortcut(ActionID.COPY_CURRENT_TIME, self._copy_current_time_to_clipboard, self.loaded_page)

        for i, action in enumerate(act for act in ActionID if act.name.startswith("SWITCH_TAB_")):
            sm.register_shortcut(action, partial(self.tab_manager.switch_tab, i), self)

        sm.register_shortcut(ActionID.SWITCH_PREVIOUS_TAB, lambda: self.tab_manager.switch_tab(delta=-1), self)
        sm.register_shortcut(ActionID.SWITCH_NEXT_TAB, lambda: self.tab_manager.switch_tab(delta=1), self)

    @override
    def clear_env_cache_if_alive(self) -> None:
        if self.lifecycle.phase not in (Phase.LOADING, Phase.REPLACING, Phase.CLOSING, Phase.CLOSED):
            super().clear_env_cache_if_alive()

    @override
    def on_teardown_started(self) -> None:
        super().on_teardown_started()
        self._cancel_tab_disable_timer()

    @override
    def _finish_tasks(self) -> Sequence[Future[Any]]:
        assert_main_thread("LoaderWorkspace._finish_tasks")
        self._cancel_tab_disable_timer()
        self.playback.stop()
        self.playback.invalidate_renders(clear_pending=True)
        render_cache_release = self.render_cache.release()
        self.plugin_controller.on_workspace_destroy()

        return [
            *(task.future for task in self.task_scope.pending_tasks()),
            *self.playback.state.pending_cleanup_futures(),
            render_cache_release,
        ]

    @override
    def _release_content(self) -> Sequence[Future[Any]]:
        assert_main_thread("LoaderWorkspace._release_content")
        pending_futures = list[Future[Any]]()
        render_cache_release = self.render_cache.release()
        if not render_cache_release.done():
            pending_futures.append(render_cache_release)

        with self._env_lock:
            env = self._env

        if env is None or env.disposed:
            # Their run's environment is gone, and VapourSynth calls made outside an environment are undefined.
            self._unload_callbacks.take_all()
        else:
            with env.use():
                for cb in self._release_callbacks.snapshot():
                    if isinstance(owner := getattr(cb, "__self__", None), QObject) and not Shiboken.isValid(owner):
                        continue
                    try:
                        result = cb()
                    except Cancelled as exc:
                        logger.debug("Release callback %r of %r was cancelled: %s", cb, self, exc)
                    except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception]
                        self._notify(
                            f"A release callback failed: {exc}",
                            Notification.Severity.ERROR,
                            title="Workspace",
                            exc_info=exc,
                        )
                    else:
                        if isinstance(result, Future):
                            pending_futures.append(result)
                        elif isinstance(result, Iterable) and not isinstance(result, (str, bytes, enum.Flag)):
                            pending_futures.extend(item for item in result if isinstance(item, Future))

        self.outputs_manager.clear()

        return [*pending_futures, *super()._release_content()]

    @override
    def _before_disposal(self, env: ManagedEnvironment) -> None:
        with env.use():
            self._unload_callbacks.run_callbacks(self, take_all=True, reverse=True)

    def register_on_release(self, cb: Callable[[], Future[Any] | Iterable[Future[Any]] | Any]) -> CallbackHandle:
        """
        Register a callback run each time this workspace releases its environment,
        before each reload, after a failed load and when it closes,
        on the GUI thread inside the environment, in FIFO order.

        If the callback returns a `Future` or an iterable of `Future`s,
        they are awaited off the GUI thread before the environment is disposed.

        Toolpanels and tooldocks use this through the controller and API.
        """
        return self._release_callbacks.add(cb)

    def register_on_unload[**P](self, cb: Callable[P, Any], *args: P.args, **kwargs: P.kwargs) -> CallbackHandle:
        """
        Register a callback run once, the next time this workspace releases its environment,
        on the releasing thread inside the environment, in LIFO order.
        """
        return self._unload_callbacks.add(cb, *args, **kwargs)

    def get_output_metadata(self) -> dict[int, Any]:
        """
        Get metadata for VapourSynth outputs.

        Returns:
            A dictionary mapping output index to metadata string.
        """
        return {}

    @abstractmethod
    def loader(self) -> None: ...

    def init_load(self, frame: int | None = None, time: float | None = None, tab_index: int | None = None) -> None:
        assert_main_thread("LoaderWorkspace.init_load")
        from ..plugins.manager import PluginManager

        self.render_cache.set_ranges({})
        self.render_cache.set_concurrency_override(None)

        if frame is not None:
            self.playback.state.current_frame = frame
        if time is not None:
            self.playback.state.current_time = Time(seconds=time)
        if tab_index is not None:
            self.outputs_manager.current_video_index = tab_index

        try:
            PluginManager.wait_for_loaded()
        except Exception as e:  # ruff: ignore[catch-exception-or-base-exception]
            self._notify(
                f"Plugin loading failed ({e}); loading the content with the plugins that loaded",
                Notification.Severity.WARNING,
                title="Plugins",
            )

    def on_views_created(self, views: Sequence[GraphicsView]) -> None:
        """Lifecycle hook called when views have been created for video outputs."""

    def on_before_reload(self) -> None:
        """Lifecycle hook called before content reload begins."""

    def on_content_loaded(self) -> None:
        """Lifecycle hook called when initial content loading and rendering completes."""
        self.tab_manager.set_global_autofit(self.tab_manager.autofit_btn.isChecked())
        self.on_content_ready(is_reload=False)

    def on_content_reloaded(self) -> None:
        """Lifecycle hook called when content reload and rendering completes."""
        self.on_content_ready(is_reload=True)

    def on_content_ready(self, *, is_reload: bool = False) -> None:
        """Lifecycle hook called when content is ready (either initial load or reload)."""

    def on_shown(self) -> None:
        """Replay the plugin updates that were skipped while this workspace was not the current page."""
        if self.lifecycle.phase is Phase.LOADED:
            with self.env.use():
                self.plugin_controller.on_workspace_shown()

    def load_content(
        self,
        content: T,
        /,
        frame: int | None = None,
        time: float | None = None,
        tab_index: int | None = None,
    ) -> QtFuture[LoadResult]:
        """
        Load `content`. A workspace that holds loaded content releases it first, as a reload does.

        Raises:
            Cancelled: When the workspace keeps its loaded content
                when the load had not released it yet, and fails otherwise.
        """

        def start(f: QtFuture[LoadResult]) -> None:
            if not Shiboken.isValid(self):
                f.try_set_result(LoadResult.STOPPED)
                return

            logger.debug("load_content called: path=%r, frame=%r, tab_index=%r", content, frame, tab_index)

            if (phase := self.lifecycle.try_begin_load()) is None:
                self._warn_refused(f"load {content!r}")
                f.try_set_result(LoadResult.STOPPED)
                return

            run = LoadRun(
                content=content,
                reload=False,
                replacing=phase is Phase.REPLACING,
                result_fut=f,
                frame=frame,
                time=time,
                tab_index=tab_index,
            )
            self._start_run(run)

        fut = QtFuture[LoadResult]()
        self.loop.from_thread(start, fut).catch(fut.try_set_exception)
        return fut

    @Slot()
    def reload_content(self) -> QtFuture[LoadResult]:
        """
        Reload the loaded content, and keep the current tab, frame and view.

        Raises:
            Cancelled: When the workspace keeps its loaded content
                when the reload had not released it yet, and fails otherwise.
        """

        def start(f: QtFuture[LoadResult]) -> None:
            if not Shiboken.isValid(self):
                f.try_set_result(LoadResult.STOPPED)
                return

            if not self.lifecycle.try_begin_reload():
                self._warn_refused("reload content")
                f.try_set_result(LoadResult.STOPPED)
                return

            logger.debug("Reloading content: %r", self.content)
            run = LoadRun(content=self.content, reload=True, replacing=True, result_fut=f)
            self._start_run(run)

        fut = QtFuture[LoadResult]()
        self.loop.from_thread(start, fut).catch(fut.try_set_exception)
        return fut

    def _start_run(self, run: LoadRun[T]) -> None:
        assert_main_thread("LoaderWorkspace._start_run")

        if run.reload and getenv_bool("VSVIEW_DEBUG"):
            run.ui.enter_context(measure_memory())

        def step() -> None:
            if run.replacing:
                # Disable UI interaction so the user can't fuck this up
                self.playback.stop()
                self.playback.commit_seek()
                if run.reload:
                    self.on_before_reload()
                    run.content = self.content
                    self.statusLoadingStarted.emit("Reloading Content...")
                self.content_area.setDisabled(True)
                if run.reload:
                    run.ui.callback(self._destroy_freeze_screenshot, self._create_freeze_screenshot())
                self.tbar.disable()

                def wait_for_replacement() -> list[TaskInfo]:
                    assert_not_main_thread("LoaderWorkspace.wait_for_replacement_bg")

                    self.playback.state.wait_for_cleanup(
                        0.25,
                        stall_cb=lambda: self.statusLoadingStarted.emit("Clearing buffer..."),
                        max_wait=self.task_timeout_ms / 1000,
                    )
                    self.env_scope.wait(self.task_timeout_ms)
                    self.loop.next_cycle().result()
                    return self.env_scope.pending_tasks()

                def commit_replacement(still_running: list[TaskInfo]) -> None:
                    assert_main_thread("LoaderWorkspace._commit_replacement")

                    # If there was still running tasks we refuse the (re)load
                    if still_running:
                        run.ui.close()
                        self._refuse_replacement(still_running, reload=run.reload)
                        run.resolve(LoadResult.STOPPED)
                        return

                    # Set the status again since it could have been changed by the stall cb above
                    if run.reload:
                        self.statusLoadingStarted.emit("Reloading Content...")

                    if not self.lifecycle.commit_replacement():
                        raise StaleGenerationError(f"The loaded content of {type(self).__name__} cannot be released")

                    if run.reload:
                        run.saved_view = self._capture_reload_ui_state()
                        self._clear_reload_views()

                    run.generation = self.lifecycle.next_generation()

                    disposal = self.release_environment(strict=False, timeout=self.task_timeout_ms / 1000)
                    self._continue_run(run, disposal, lambda _: self._after_disposal(run))

                fut = self.loop.to_thread_in_lane(TaskLane.WAITER, self.env_scope, run.task_name, wait_for_replacement)
                self._continue_run(run, fut, commit_replacement)
                return

            run.generation = self.lifecycle.next_generation()
            self.set_loading_page()
            self.statusLoadingStarted.emit("Loading...")
            self.content = run.content

            def begin_after_disposals(_: None = None) -> None:
                assert run.generation is not None
                run.generation.check()
                self._continue_run(run, self._ensure_plugins(run), lambda _: self._launch_init_load(run))

            self._continue_run(
                run,
                self.pending_disposals_future(timeout=self.task_timeout_ms / 1000),
                begin_after_disposals,
            )

        self._run_stage(run, step)

    def _run_stage(self, run: LoadRun[T], fn: Callable[[], None]) -> None:
        try:
            fn()
        except (StaleGenerationError, Cancelled, Exception) as exc:  # ruff: ignore[catch-exception-or-base-exception]
            self._handle_stage_error(run, exc)

    def _handle_stage_error(self, run: LoadRun[T], exc: BaseException) -> None:
        if isinstance(exc, StaleGenerationError):
            logger.debug("The load of %r stopped because the workspace is closing", run.content)
            run.ui.close()
            run.resolve(LoadResult.STOPPED)
        elif isinstance(exc, Cancelled):
            logger.debug("The load of %r was cancelled", run.content)

            with suppress(Cancelled):
                run.ui.close()
                if self._keep_loaded_content():
                    self.statusLoadingErrored.emit("Reload cancelled" if run.reload else "Load cancelled")
                else:
                    self.clear_failed_load()
            run.reject(exc)
        elif isinstance(exc, Exception):
            logger.error("Failed to load content: %r", run.content)
            run.ui.close()
            self.clear_failed_load()
            run.reject(exc)
        else:
            raise exc

    def _continue_run[R](self, run: LoadRun[T], fut: UnifiedFuture[R], on_ok: Callable[[R], None]) -> None:
        def handle_ok(result: R) -> None:
            if not Shiboken.isValid(self):
                run.resolve(LoadResult.STOPPED)
                return
            on_ok(result)

        def handle_error(exc: BaseException) -> None:
            if not Shiboken.isValid(self):
                run.resolve(LoadResult.STOPPED)
                return
            self._handle_stage_error(run, exc)

        def on_unhandled(done: UnifiedFuture[Any]) -> None:
            if done.cancelled():
                self.loop.from_thread(lambda: handle_error(Cancelled())).catch(run.result_fut.try_set_exception)
            elif (exc := done.exception()) is not None:
                run.reject(exc)

        fut.map(handle_ok, on_loop=True).catch(handle_error, on_loop=True).add_done_callback(on_unhandled)

    def _after_disposal(self, run: LoadRun[T]) -> None:
        assert_main_thread("LoaderWorkspace._after_disposal")
        assert run.generation is not None
        run.generation.check()

        gc.collect()
        if getenv_bool("VSVIEW_DEBUG"):
            logger.debug("Memory after environment cleanup: %s", ProcessMemorySnapshot())

        if run.reload:
            self.reload_count += 1
            self._launch_outputs_load(run)
        else:
            self.set_loading_page()
            self.statusLoadingStarted.emit("Loading...")
            self.content = run.content
            self._continue_run(run, self._ensure_plugins(run), lambda _: self._launch_init_load(run))

    def _ensure_plugins(self, run: LoadRun[T]) -> QtFuture[None]:
        assert_main_thread("LoaderWorkspace._ensure_plugins_then_load")
        from ..plugins.manager import PluginManager

        fut = QtFuture[None]()

        def finish_init() -> None:
            if not Shiboken.isValid(self):
                run.resolve(LoadResult.STOPPED)
                fut.cancel()
                return
            fut.try_set_result(None)

        PluginManager.call_when_loaded(finish_init)
        return fut

    def _launch_init_load(self, run: LoadRun[T]) -> None:
        assert_main_thread("LoaderWorkspace._launch_init_load")
        assert run.generation is not None
        run.generation.check()
        self.init_load(run.frame, run.time, run.tab_index)
        self._launch_outputs_load(run)

    def _launch_outputs_load(self, run: LoadRun[T]) -> None:
        assert_main_thread("LoaderWorkspace._launch_outputs_load")
        assert run.generation is not None
        run.generation.check()

        last_frame = self.playback.state.current_frame
        audio_delay = self.tbar.playback_container.audio_delay

        def load_outputs() -> tuple[list[VideoOutput], list[AudioOutput]] | ScriptLoadError | None:
            if run.reload:
                with loader_lock:
                    if local_packages := find_local_packages():
                        evict_packages(local_packages)
                        logger.info("Local packages reloaded: %r", sorted(local_packages))
            else:
                unset_environment()

            return self._get_outputs(last_frame=last_frame, audio_delay=audio_delay)

        fut = self.env_scope.to_thread_named("LoadOutputs", load_outputs)
        self._continue_run(run, fut, lambda outputs: self._commit_outputs(run, outputs))

    def _commit_outputs(
        self,
        run: LoadRun[T],
        outputs: tuple[list[VideoOutput], list[AudioOutput]] | ScriptLoadError | None,
    ) -> None:
        assert_main_thread("LoaderWorkspace._commit_outputs")
        assert run.generation is not None
        generation = run.generation
        generation.check()

        # The workspace can't be in a state where there is no video output.
        if not outputs or isinstance(outputs, ScriptLoadError):
            run.ui.close()
            if isinstance(outputs, ScriptLoadError):
                self.statusLoadingErrored.emit(outputs.status_message)
            self.clear_failed_load()
            if isinstance(outputs, ScriptLoadError) and Shiboken.isValid(self) and not self.lifecycle.closing:
                show_error(
                    outputs.error,
                    self,
                    outputs.user_script_path,
                    header_suffix=outputs.header_suffix,
                    phase=outputs.phase,
                )
            run.resolve(LoadResult.FAILED)
            return

        voutputs, aoutputs = outputs

        if run.saved_view is not None:
            tabs = self.tab_manager.create_tabs(voutputs, enabled=False)
        else:
            self.outputs_manager.current_video_index = clamp(
                self.outputs_manager.current_video_index, 0, len(voutputs) - 1
            )
            tabs = self.tab_manager.create_tabs(voutputs)

        # PERF: Check if a subclass implemented `on_views_created`
        if has_overriding_method(LoaderWorkspace, self, "on_views_created"):
            self.on_views_created(list(tabs.views()))

        if run.saved_view is not None:
            current_tab_i = self._restore_reload_tabs(tabs, voutputs, *run.saved_view)
        else:
            with QSignalBlocker(self.tab_manager):
                self.tab_manager.swap_tabs(tabs, self.outputs_manager.current_video_index)
            current_tab_i = self.tab_manager.tabs.currentIndex()

        self.tbar.playback_container.set_audio_outputs(aoutputs, self.outputs_manager.current_audio_index)

        if not self.lifecycle.begin_rendering():
            raise StaleGenerationError(f"The new outputs of {type(self).__name__} cannot render")

        # Plugins are built once the outputs exist, so they can use the new environment.
        self.load_plugins()
        generation.check()
        self.plugin_controller.on_workspace_loaded()

        def on_complete(f: Future[int]) -> None:
            assert_main_thread("LoaderWorkspace._commit_outputs.on_complete")
            if not Shiboken.isValid(self):
                return
            run.ui.close()

            if not generation.is_current():
                return

            if f.cancelled() or f.exception():
                logger.error("Failed to load content: %r", self.content)
                self.clear_failed_load()
                return

            if not self.lifecycle.finish(generation):
                logger.warning(
                    "Workspace is %s, the load of %r cannot end",
                    self.lifecycle.phase.name.lower(),
                    self.content,
                )
                return

            self.content_area.setEnabled(True)
            self.tab_manager.tabs.setEnabled(True)
            self.tbar.enable()
            self.render_cache.on_outputs_ready(is_reload=run.reload)

            if run.reload:
                self.content_area.setFocus()
                logger.info("Content reloaded successfully: %r", self.content)
                self.on_content_reloaded()
            else:
                logger.info("Content loaded successfully: %r", self.content)
                self.on_content_loaded()
                self.statusLoadingFinished.emit("Completed")

        # The workspace's own render must not be stopped by a busy plugin, or the load would never end.
        self._on_tab_changed(
            current_tab_i,
            seamless=run.reload,
            cb_render=on_complete,
            refresh_plugins=run.reload,
            check_busy=False,
        )

        run.resolve(LoadResult.RENDERING)

    def _notify(
        self,
        message: str,
        severity: Notification.Severity = Notification.Severity.INFO,
        title: str = "",
        key: str | None = None,
        log: bool | None = None,
        exc_info: bool | BaseException = False,
    ) -> None:
        Notification.log(message, severity, log=log, exc_info=exc_info, stacklevel=3)
        self.notificationRequested.emit(Notification(message, severity, title, key))

    def _warn_refused(self, action: str) -> None:
        if self.lifecycle.phase is Phase.LOADED and self.lifecycle.busy:
            message = f"At least one plugin is busy, cannot {action}"
        else:
            message = f"Workspace is {self.lifecycle.phase.name.lower()}, cannot {action}"
        self._notify(message, Notification.Severity.WARNING, key="vsview.workspace.refused")

    def _keep_loaded_content(self) -> bool:
        """Return False when the loaded content was already released, and is no longer kept."""
        assert_main_thread("LoaderWorkspace._keep_loaded_content")
        if not self.lifecycle.cancel_reload():
            return False

        self.content_area.setEnabled(True)
        self.tbar.enable()

        # Finish the seek that the (re)load interrupted
        if (voutput := self.outputs_manager.current_voutput) and voutput.needs_render:
            self.playback.seek_to_frame_coalesced(Frame(self.playback.state.current_frame))
        return True

    def _refuse_replacement(self, still_running: list[TaskInfo], *, reload: bool) -> None:
        assert_main_thread("LoaderWorkspace._refuse_replacement")
        self._keep_loaded_content()

        if reload:
            kind, outcome = "Reload", "The content was not reloaded"
        else:
            kind, outcome = "Load", "The new content was not loaded"

        names = ", ".join(sorted({task.name for task in still_running}))
        message = (
            f"{outcome}: {len(still_running)} task(s) of this workspace are still running "
            f"({names}). Try again when they have finished."
        )
        logger.warning(message)
        self.statusLoadingErrored.emit(f"{kind} refused")
        show_warning(self, message, title=f"{kind} Refused")

    def _capture_reload_ui_state(self) -> tuple[ViewState, int, bool]:
        assert_main_thread("LoaderWorkspace._capture_reload_ui_state")
        return (
            self.tab_manager.current_view.state,
            self.tab_manager.tabs.currentIndex(),
            self.tab_manager.autofit_btn.isChecked(),
        )

    def _clear_reload_views(self) -> None:
        assert_main_thread("LoaderWorkspace._clear_reload_views")
        for view in self.tab_manager.tabs.views():
            view.clear_scene()

    def _restore_reload_tabs(
        self,
        tabs: TabViewWidget,
        voutputs: list[VideoOutput],
        saved_state: ViewState,
        current_tab_index: int,
        autofit_enabled: bool,
    ) -> int:
        assert_main_thread("LoaderWorkspace._restore_reload_tabs")
        for view, voutput in zip(tabs.views(), voutputs, strict=True):
            saved_state.apply_pixmap(view, (voutput.vs_output.clip.width, voutput.vs_output.clip.height))
            saved_state.apply_frozen_state(view)

        resolved_index = clamp(current_tab_index, 0, len(voutputs) - 1)

        with QSignalBlocker(self.tab_manager):
            self.tab_manager.swap_tabs(tabs, resolved_index)

        self.tab_manager.set_global_autofit(autofit_enabled, under_reload=True)

        return resolved_index

    def _create_freeze_screenshot(self) -> QLabel:
        assert_main_thread("LoaderWorkspace._create_freeze_screenshot")
        viewport = self.tab_manager.current_view.viewport()
        screenshot = QLabel(self)
        screenshot.setPixmap(viewport.grab())  # Grab just the viewport, no frame/scrollbars

        pos = viewport.mapTo(self, viewport.rect().topLeft())
        screenshot.setGeometry(pos.x(), pos.y(), viewport.width(), viewport.height())
        screenshot.raise_()
        screenshot.show()
        return screenshot

    def _destroy_freeze_screenshot(self, screenshot: QLabel) -> None:
        assert_main_thread("LoaderWorkspace._destroy_freeze_screenshot")
        if Shiboken.isValid(screenshot):
            screenshot.setVisible(False)
            screenshot.deleteLater()

    def clear_failed_load(self, *, loaded_only: bool = False) -> bool:
        """
        Mark the workspace as failed, release its environment and show the error page.

        Args:
            loaded_only: Fail only loaded content. A frame of the loaded content that fails to render sets it,
                because a load or reload that runs reports its own failure.

        Returns:
            True when the workspace moved to the failed phase.
            False when it has already failed, is closing, or holds no loaded content while `loaded_only` is set.
        """
        assert_main_thread("LoaderWorkspace.clear_failed_load")
        if not self.lifecycle.fail(loaded_only=loaded_only):
            logger.debug("Workspace is %s, skipping clear_failed_load...", self.lifecycle.phase.name.lower())
            return False

        self._cancel_tab_disable_timer()
        self.loaded_page.setEnabled(True)
        self.playback.stop()
        self.playback.invalidate_renders(clear_pending=True)

        still_running = [
            *(task.future for task in self.env_scope.pending_tasks()),
            *self.playback.state.pending_cleanup_futures(),
            *self._release_content(),
        ]
        self._dispose_environment(after=still_running, timeout=self.task_timeout_ms / 1000)

        with QSignalBlocker(self.tab_manager.tabs):
            self.tab_manager.tabs.clear()

        self.statusLoadingErrored.emit("Error while loading content")
        self.set_error_page()
        self.tbar.enable()
        gc.collect()

        return True

    def init_timeline(self) -> None:
        assert_main_thread("LoaderWorkspace.init_timeline")
        if not (voutput := self.outputs_manager.current_voutput):
            logger.debug("No voutput available")
            return

        fps = voutput.vs_output.clip.fps
        total_frames = voutput.vs_output.clip.num_frames

        self.tbar.timeline.reset_interaction()
        self.tbar.set_data(total_frames, voutput.cum_durations)

        # Use configured FPS history size, or auto-calculate from FPS when set to 0
        if (fps_history_size := self.global_settings.playback.fps_history_size) <= 0:
            fps_history_size = (
                round(fps)
                if fps > 0
                else round(1 / (sum(voutput.framedurs) / len(voutput.framedurs)))
                if voutput.framedurs
                else 25
            )

        self.playback.state.fps_history = deque(maxlen=clamp(fps_history_size, 1, total_frames))

    @Slot(int)
    def update_timeline_cursor(self, n: int) -> None:
        assert_main_thread("LoaderWorkspace.update_timeline_cursor")
        if self.playback.has_pending_frame:
            return

        self._set_cursor(n, force=False)

    @Slot(int)
    def restore_timeline_cursor(self, n: int) -> None:
        self._set_cursor(n, force=True)

    def _set_cursor(self, n: int, *, force: bool) -> None:
        if not (voutput := self.outputs_manager.current_voutput):
            return

        frame = Frame(n)

        if force:
            self.tbar.timeline.force_cursor(frame)
        else:
            self.tbar.timeline.cursor_x = frame

        with QSignalBlocker(self.tbar.playback_container.frame_edit):
            self.tbar.playback_container.frame_edit.setValue(frame)

        with QSignalBlocker(self.tbar.playback_container.time_edit):
            self.tbar.playback_container.time_edit.setTime(voutput.frame_to_time(frame).to_qtime())

    def set_loaded_page(self) -> None:
        assert_main_thread("LoaderWorkspace.set_loaded_page")
        self.stack.setCurrentWidget(self.loaded_page)
        self.content_area.setFocus()

    def set_loading_page(self) -> None:
        assert_main_thread("LoaderWorkspace.set_loading_page")
        logger.debug("Switching to loading page")
        self.stack.setCurrentWidget(self.loading_page)

    def set_empty_page(self) -> None:
        assert_main_thread("LoaderWorkspace.set_empty_page")
        self.stack.setCurrentWidget(self.empty_page)

    def set_error_page(self) -> None:
        assert_main_thread("LoaderWorkspace.set_error_page")
        self.stack.setCurrentWidget(self.error_page)

    def calculate_target_frame(self, state: PlayHeadToolButton.State | None = None) -> int:
        if not (voutput := self.outputs_manager.current_voutput):
            raise NotImplementedError

        match s := fallback(state, self.tab_manager.sync_playhead_state):
            case PlayHeadToolButton.State.UNLINK:
                # It can be past the end if a reload made the clip shorter
                target_frame = clamp(voutput.last_frame, 0, voutput.vs_output.clip.num_frames - 1)
                logger.debug("Sync playhead %r, using last frame %d", s, target_frame)
                return target_frame
            case PlayHeadToolButton.State.LINK_TIME:
                target_frame = clamp(
                    self.outputs_manager.current_voutput.time_to_frame(self.playback.state.current_time),
                    0,
                    self.outputs_manager.current_voutput.vs_output.clip.num_frames - 1,
                )

                logger.debug(
                    "Sync playhead %r, targeting frame %d (from time %.3fs)",
                    s,
                    target_frame,
                    self.playback.state.current_time.total_seconds(),
                )
                return target_frame
            case PlayHeadToolButton.State.LINK_FRAME:
                target_frame = clamp(
                    self.playback.state.current_frame,
                    0,
                    self.outputs_manager.current_voutput.vs_output.clip.num_frames - 1,
                )
                logger.debug(
                    "Sync playhead %r, targeting frame %d (from frame %d)",
                    s,
                    target_frame,
                    self.playback.state.current_frame,
                )
                return target_frame
            case PlayHeadToolButton.State.LINK_ADAPT as s:
                logger.debug("Sync playhead %r", s)
                resolved_state = {
                    "frame": PlayHeadToolButton.State.LINK_FRAME,
                    "time": PlayHeadToolButton.State.LINK_TIME,
                }[self.tbar.timeline.mode]
                return self.calculate_target_frame(resolved_state)
            case _:
                assert_never(s)

    def _get_outputs(
        self,
        *,
        last_frame: int | None = None,
        audio_delay: float | None = None,
    ) -> tuple[list[VideoOutput], list[AudioOutput]] | ScriptLoadError | None:
        try:
            with self.prepare_environment().use():
                self.loader()

                voutputs = self.outputs_manager.create_voutputs(
                    self.content,
                    self.video_outputs,
                    self.get_output_metadata(),
                    self.plugin_controller.api,
                    last_frame=self.playback.state.current_frame if last_frame is None else last_frame,
                )

                if not voutputs:
                    raise RuntimeError

                aoutputs = self.outputs_manager.create_aoutputs(
                    self.content,
                    self.audio_outputs,
                    self.get_output_metadata(),
                    self.plugin_controller.api,
                    delay_s=self.tbar.playback_container.audio_delay if audio_delay is None else audio_delay,
                )

                return voutputs, aoutputs
        except ScriptLoadError as err:
            return err
        except Cancelled:
            raise
        except Exception:
            logger.debug("Full traceback:", exc_info=True)
            return None

    @Slot(int)
    def _on_tab_changed(
        self,
        index: int,
        seamless: bool = False,
        cb_render: Callable[[Future[int]], None] | None = None,
        refresh_plugins: bool = False,
        check_busy: bool = True,
    ) -> bool:
        assert_main_thread("LoaderWorkspace._on_tab_changed")
        self._cancel_tab_disable_timer()
        self._tab_switch_token += 1
        tab_token = self._tab_switch_token
        self.plugin_controller.reset_viewport_cursor()
        self.playback.stop()
        self.playback.commit_seek()
        self.outputs_manager.current_video_index = index

        if not (current_voutput := self.outputs_manager.current_voutput):
            logger.debug("Invalid tab index %d, ignoring", index)
            if cb_render:
                f = Future[int]()
                f.set_exception(RuntimeError(f"No video output at tab index {index}"))
                cb_render(f)
            return True

        logger.debug("Switching to video output: clip=%r", current_voutput.vs_output.clip)

        target_frame = self.calculate_target_frame()
        # A workspace can replace the output while it works out the frame
        current_voutput = self.outputs_manager.current_voutput or current_voutput
        # Until the frame is rendered, these would still be those of the previous output
        self.playback.state.current_frame = target_frame
        self.playback.state.current_time = current_voutput.frame_to_time(target_frame)
        self.init_timeline()
        self.update_timeline_cursor(target_frame)
        self._emit_output_info()

        previous_voutput = self.outputs_manager.voutputs[self.tab_manager.tabs.previous_tab_index]

        timer_disable: QTimer | None = None
        if (
            not (previous_voutput.last_frame == current_voutput.last_frame == target_frame)
            or current_voutput.needs_render
        ):
            if not seamless:
                if (prev_pixmap := self.tab_manager.previous_view.pixmap_item.pixmap()).isNull():
                    self.set_loading_page()
                else:
                    self.loaded_page.blocked = True
                    if (duration := self.global_settings.loaded_page_disable_duration) < 500:
                        # Disable the loaded page if the frame takes too much time to render
                        timer_disable = QTimer(self, singleShot=True, timerType=Qt.TimerType.PreciseTimer)
                        self._tab_disable_timer = timer_disable
                        timer_disable.timeout.connect(
                            lambda: self.loaded_page.setDisabled(True) if Shiboken.isValid(self) else None
                        )
                        timer_disable.start(duration)
                    self.tab_manager.update_current_view(prev_pixmap)
                    # Its view now shows the previous output's pixmap until this render finishes
                    current_voutput.needs_render = True

            def on_complete(f: Future[int]) -> None:
                if not Shiboken.isValid(self):
                    return
                stop_and_delete_timer(timer_disable)
                if self._tab_disable_timer is timer_disable:
                    self._tab_disable_timer = None

                if tab_token == self._tab_switch_token:
                    self.loaded_page.setEnabled(True)

                if (
                    not f.cancelled()
                    and not f.exception()
                    and tab_token == self._tab_switch_token
                    and not self.lifecycle.closing
                ):
                    self.set_loaded_page()

                    if f.result() == 0:
                        with self._env_lock:
                            has_env = self._env is not None and not self._env.disposed
                        if has_env:
                            with self.env.use():
                                self.plugin_controller.on_current_voutput_changed(refresh_plugins)

                if cb_render:
                    cb_render(f)

            logger.debug("Requesting frame %d", target_frame)
            return self.playback.request_frame(target_frame, on_complete, notify_plugins=False, check_busy=check_busy)

        with self.env.use():
            self.plugin_controller.on_current_voutput_changed(refresh_plugins)

        if cb_render:
            f = Future[int]()
            f.set_result(0)
            cb_render(f)

        return True

    def _emit_output_info(self) -> None:
        if not (voutput := self.outputs_manager.current_voutput):
            logger.warning("No current video output, ignoring")
            return

        self.statusOutputChanged.emit(voutput.info._replace(sar=self.tab_manager.current_view.display_sar))

    def _cancel_tab_disable_timer(self) -> None:
        if (timer := self._tab_disable_timer) is not None:
            self._tab_disable_timer = None
            stop_and_delete_timer(timer)

    @Slot()
    def _on_reload_failed(self) -> None:
        self.load_content(self.content)

    @Slot()
    def _on_render_failed(self) -> None:
        self.clear_failed_load(loaded_only=True)

    @Slot()
    def _on_render_cache_changed(self) -> None:
        r = self.render_cache.current_range() or CacheRange()
        parts = self.render_cache.range_parts()

        self.tbar.timeline.set_cache_notches(r.start, r.end, " · ".join(parts), self.render_cache.cached_runs())

        title, *details = parts or ["Cache"]
        self.tbar.timeline.set_cache_summary(title, " · ".join(details))
        self.tbar.playback_container.zone_editor.set_cache_state(r.frames, self.render_cache.unavailable_reason())

    @Slot(object)
    def _on_timeline_context_menu(self, frame: Frame) -> None:
        r = self.render_cache.current_range()

        match self.render_cache.render_state():
            case JobState.PAUSED:
                render = CacheRenderAction.RESUME
            case JobState.RUNNING | JobState.WAITING:
                render = CacheRenderAction.PAUSE
            case _:
                render = CacheRenderAction.RENDER

        self.tbar.timeline.set_cache_actions(
            render,
            can_render=r is not None and r.frames is not None,
            can_clear=r is not None or bool(self.render_cache.cached_runs()),
            concurrency=self.render_cache.concurrency,
            concurrency_overridden=self.render_cache.concurrency_override is not None,
            unavailable_reason=self.render_cache.unavailable_reason(),
        )

    @Slot()
    def _on_zone_to_cache_requested(self) -> None:
        if not (voutput := self.outputs_manager.current_voutput):
            return

        self.render_cache.set_range(
            *self.tbar.playback_container.zone_editor.settings.bounds(
                self.playback.state.current_frame,
                voutput.vs_output.clip.num_frames,
            )
        )

    def seek_to_notch(self, *, forward: bool, starts_only: bool = False) -> None:
        """
        Seek to the nearest seekable timeline notch after or before the current frame.

        Args:
            forward: Seek to the next notch, or to the previous one when False.
            starts_only: Seek only to the start of each notch, and skip the ends of ranges.
        """
        if not (voutput := self.outputs_manager.current_voutput):
            return

        points = (
            p if isinstance(p, Frame) else voutput.time_to_frame(p)
            for p in self.tbar.timeline.seek_points(starts_only=starts_only)
        )
        self.playback.seek_to_neighbor(points, forward=forward)

    @Slot()
    def _copy_current_frame_to_clipboard(self) -> None:
        frame = self.tbar.playback_container.frame_edit.value()

        QApplication.clipboard().setText(str(frame))

        self.statusLoadingFinished.emit(f"Copied frame {frame}")
        logger.info("Copied frame %d to clipboard", frame)

    @Slot()
    def _copy_current_time_to_clipboard(self) -> None:
        timestamp = self.tbar.playback_container.time_edit.time().toString("H:mm:ss.zzz")

        QApplication.clipboard().setText(timestamp)

        self.statusLoadingFinished.emit(f"Copied time {timestamp}")
        logger.info("Copied time %s to clipboard", timestamp)

    def load_plugins(self) -> None:
        assert_main_thread("LoaderWorkspace.load_plugins")
        # Plugins built during the teardown would never receive on_workspace_destroy.
        if not self.plugins_loaded and not self.lifecycle.closing:
            tabs = self.plugin_splitter.plugin_tabs

            for dock in self.docks:
                self.dock_container.removeDockWidget(dock)
                dock.deleteLater()

            for plugin in self.plugins:
                if (index := tabs.indexOf(plugin)) != -1:
                    tabs.removeTab(index)
                    plugin.deleteLater()

            self.plugins.clear()
            self.docks.clear()

            with self.env.use():
                self._setup_docks()
                self._setup_panels()

            self.plugins_loaded = True
            self.plugin_controller.update_subscribers()

    def _setup_docks(self) -> None:
        from ..plugins.manager import PluginManager

        for plugin in PluginManager.tooldocks:
            dock = PluginDock(plugin.display_name, plugin.identifier, self.dock_container)

            try:
                plugin_obj = plugin(dock, self.plugin_controller.api)
            except Exception:  # ruff: ignore[catch-exception-or-base-exception]
                self._notify(
                    f"Failed to create the tool dock {plugin.identifier!r}, skipping it",
                    Notification.Severity.ERROR,
                    title="Plugins",
                    exc_info=True,
                )
                dock.deleteLater()
                continue

            dock.setWidget(plugin_obj)
            dock.visibilityChanged.connect(self._on_dock_visibility_changed)

            self.plugins.append(plugin_obj)
            self.docks.append(dock)

            self.dock_container.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, dock)

            if len(self.docks) > 1:
                self.dock_container.tabifyDockWidget(self.docks[0], dock)

        # Docks are hidden by default, so toggle button starts unchecked
        self.dock_toggle_btn.setChecked(False)

    def _setup_panels(self) -> None:
        from ..plugins.manager import PluginManager

        tabs = self.plugin_splitter.plugin_tabs

        for plugin in PluginManager.toolpanels:
            children_before = {Shiboken.getCppPointer(child)[0] for child in tabs.children()}

            try:
                plugin_obj = plugin(tabs, self.plugin_controller.api)
            except Exception:  # ruff: ignore[catch-exception-or-base-exception]
                self._notify(
                    f"Failed to create the tool panel {plugin.identifier!r}, skipping it",
                    Notification.Severity.ERROR,
                    title="Plugins",
                    exc_info=True,
                )
                for child in tabs.children():
                    if Shiboken.getCppPointer(child)[0] not in children_before and isinstance(child, QWidget):
                        child.deleteLater()
                continue

            self.plugins.append(plugin_obj)
            self.plugin_splitter.add_plugin(plugin_obj, plugin.display_name)
            tabs.setTabVisible(
                tabs.indexOf(plugin_obj),
                self.global_settings.view_tools.panels.get(plugin.identifier, plugin.default_visible_as_panel),
            )

    def _hide_plugin(self, plugin: WidgetPluginBase[Any, Any]) -> None:
        try:
            plugin.on_hide()
        except Exception:  # ruff: ignore[catch-exception-or-base-exception]
            self._notify(
                f"{plugin.on_hide.__qualname__} failed for plugin {plugin.identifier!r}",
                Notification.Severity.ERROR,
                title="Plugins",
                exc_info=True,
            )

    def _dock_visible_by_setting(self, dock: PluginDock) -> bool:
        widget = dock.widget()
        default = widget.default_visible_as_dock if isinstance(widget, WidgetPluginBase) else True
        return self.global_settings.view_tools.docks.get(dock.objectName(), default)

    @Slot(bool)
    def _on_dock_toggle(self, checked: bool) -> None:
        for dock in self.docks:
            dock.setVisible(checked and self._dock_visible_by_setting(dock))

        with QSignalBlocker(self.dock_toggle_btn), QSignalBlocker(self.tab_manager.toggle_tooldock_btn):
            self.dock_toggle_btn.setChecked(checked)
            self.tab_manager.toggle_tooldock_btn.setChecked(checked)

    @Slot(bool)
    def _on_dock_visibility_changed(self, visible: bool) -> None:
        if not isinstance(dock := self.sender(), PluginDock):
            logger.warning("Calling '_on_dock_visibility_changed' but the sender isn't a PluginDock")
            return

        if not isinstance(w := dock.widget(), WidgetPluginBase):
            return

        if visible:
            if self.lifecycle.phase is Phase.LOADED:
                with self.env.use():
                    self.plugin_controller.init_plugin(w)

            dock.truly_visible = True
        elif dock.truly_visible:
            self._hide_plugin(w)
            dock.truly_visible = False

    @Slot(bool)
    def _sync_toolpanel_btn(self, visible: bool) -> None:
        with QSignalBlocker(self.tab_manager.toggle_toolpanel_btn):
            self.tab_manager.toggle_toolpanel_btn.setChecked(visible)

    @Slot(bool)
    def _on_splitter_visibility_changed(self, visible: bool = True) -> None:
        if not isinstance(w := self.plugin_splitter.plugin_tabs.currentWidget(), WidgetPluginBase):
            return

        if visible:
            if self.lifecycle.phase is Phase.LOADED:
                with self.env.use():
                    self.plugin_controller.init_plugin(w)
        else:
            self._hide_plugin(w)

    @Slot(int, int)
    def _on_splitter_tab_changed(self, new_index: int, old_index: int) -> None:
        if (
            isinstance(w := self.plugin_splitter.plugin_tabs.widget(new_index), WidgetPluginBase)
            and self.lifecycle.phase is Phase.LOADED
        ):
            with self.env.use():
                self.plugin_controller.init_plugin(w)

        if isinstance(w := self.plugin_splitter.plugin_tabs.widget(old_index), WidgetPluginBase):
            self._hide_plugin(w)


class VSEngineWorkspace[T](LoaderWorkspace[T]):
    """Base workspace for script execution."""

    content_type: ClassVar[Literal["script", "code"]]
    """The type of content to load."""

    script: Script[ManagedEnvironment]  # pyrefly: ignore[uninitialized-instance-variable]
    """The loaded script. Available only after loader() is called."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.vsargs = dict[str, Any]()
        self.persistent_state = State()
        self.script_scenes = dict[str, ScriptScene]()
        self._output_metadata = dict[int, VideoMetadata | AudioMetadata]()

    @property
    def _script_content(self) -> Any:
        """Return the content to be loaded by the script engine."""
        return self.content

    @property
    def _script_kwargs(self) -> dict[str, Any]:
        """Return additional keyword arguments for vsengine.vpy.load_{content_type}()."""
        return {}

    @property
    def _user_script_path(self) -> str:
        """Return the user script path/filename for error reporting."""
        return (
            str(self._script_content)
            if self.content_type == "script"
            else self._script_kwargs.get("filename", repr(self.content))
        )

    @override
    def on_teardown_finished(self) -> None:
        super().on_teardown_finished()
        self.persistent_state.clear()
        self.persistent_state = State()
        self._output_metadata.clear()

    @override
    def get_output_metadata(self) -> dict[int, VideoMetadata | AudioMetadata]:
        return self._output_metadata

    @override
    def loader(self) -> None:
        # New mappings per run, so a reload drops the scenes and metadata of the previous run.
        self.script_scenes = scenes = dict[str, ScriptScene]()
        self._output_metadata = output_meta = dict[int, VideoMetadata | AudioMetadata]()
        script_content = self._script_content
        script_kwargs = self._script_kwargs
        user_script_path = self._user_script_path

        def add_script_scene(scene: ScriptScene) -> None:
            if scene.name in scenes:
                self._notify(
                    f"Scene {scene.name!r} was already declared; replacing it.",
                    Notification.Severity.WARNING,
                    title="Scenes",
                    key=f"vsview.scene.duplicate.{scene.name}",
                )
            scenes[scene.name] = scene

        ctx = Context(
            reload_count=self.reload_count,
            is_reload=self.reload_count > 0,
            persistent_state=self.persistent_state,
            on_workspace_destroy=self.register_on_destroy,
            on_unload=self.register_on_unload,
            add_script_scene=add_script_scene,
            output_metadata=output_meta,
        )

        module = ModuleType("__vsview__")
        module.__dict__.update(self.vsargs)
        module.__dict__.update(__vsview_context__=ctx)

        load_err: SyntaxError | OSError | ValueError | None = None
        execution_err: ExecutionError | None = None

        with loader_lock:
            match self.content_type:
                case "script":
                    chdir = Path(user_script_path).parent if self.global_settings.chdir else None
                    loader = load_script
                case "code":
                    chdir = None
                    loader = load_code
                case _:
                    assert_never(self.content_type)

            try:
                loaded_script = loader(script_content, self.env, module=module, chdir=chdir, **script_kwargs)
            except (SyntaxError, OSError, ValueError) as skill_issue:
                load_err = skill_issue
            except TypeError as e:
                raise RuntimeError("Script loading failed") from e
            else:
                with self._env_lock:
                    self.script = loaded_script
                logger.debug("Running Script...")

                try:
                    loaded_script.result()
                    logger.debug("%s execution completed successfully", self.content_type.title())
                except ExecutionError as e:
                    execution_err = e

        if load_err is not None:
            info = resolve_error_location(load_err, user_script_path)
            resolved = ResolvedScriptError(
                exc_type=info.exc_type,
                exc_msg=info.exc_msg,
                filename=info.filename,
                lineno=info.lineno,
                code_line=info.code_line,
            )
            status_msg = re.sub(r"(?<=\w)([A-Z])", r" \1", load_err.__class__.__name__)
            raise ScriptLoadError(resolved, user_script_path, status_msg, phase="loading") from None

        if execution_err is not None:
            info = resolve_error_location(execution_err, user_script_path)
            resolved = ResolvedScriptError(
                exc_type=info.exc_type,
                exc_msg=info.exc_msg,
                filename=info.filename,
                lineno=info.lineno,
                code_line=info.code_line,
            )
            # Clear traceback immediately to release VS core references held in the exception chain
            execution_err.parent_error.__traceback__ = None
            execution_err.__traceback__ = None
            raise ScriptLoadError(resolved, user_script_path, "Execution error", phase="running") from None

    @override
    def _take_environment(self) -> ManagedEnvironment | Script[ManagedEnvironment] | None:
        with self._env_lock:
            if not hasattr(self, "script"):
                env, self._env = self._env, None
                return env

            script = self.script
            del self.script
            self._env = None
            return script
