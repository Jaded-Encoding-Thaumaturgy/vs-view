from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from concurrent.futures import Future
from contextlib import suppress
from functools import wraps
from importlib.util import find_spec
from logging import DEBUG, getLogger
from pathlib import Path
from typing import Any, ClassVar, Concatenate, NamedTuple, overload, override

from jetpytools import cachedproperty, to_arr
from PySide6.QtCore import QSignalBlocker, Qt, QTimer, Slot
from PySide6.QtGui import QDragEnterEvent, QDragMoveEvent, QDropEvent
from PySide6.QtWidgets import QFileDialog, QWidget
from vapoursynth import VideoNode

from ...assets import IconName
from ...types import PathLike, Time
from ...vsenv import QtFuture, assert_main_thread, is_main_thread
from ..settings import SettingsManager
from ..settings.models import LocalSettings
from ..views import Notification
from .lifecycle import LoadResult, Phase
from .loader import LoaderWorkspace, VSEngineWorkspace

logger = getLogger(__name__)


@overload
def requires_content[W: BaseGenericFileWorkspace[Any], **P, R](
    func: Callable[Concatenate[W, P], R],
) -> Callable[Concatenate[W, P], R | None]: ...


@overload
def requires_content[W: BaseGenericFileWorkspace[Any], **P, R0, R1](
    *,
    return_fallback: Callable[[], R1],
) -> Callable[[Callable[Concatenate[W, P], R0]], Callable[Concatenate[W, P], R0 | R1]]: ...


def requires_content[W: BaseGenericFileWorkspace[Any], **P, R0, R1](
    func: Callable[Concatenate[W, P], R0] | None = None,
    return_fallback: Callable[[], R1 | None] | None = None,
) -> (
    Callable[Concatenate[W, P], R0 | None]
    | Callable[[Callable[Concatenate[W, P], R0]], Callable[Concatenate[W, P], R0 | R1]]
):
    """Decorator that checks if the 'content' attribute exists before executing the method."""

    def decorator(func: Callable[Concatenate[W, P], Any]) -> Callable[Concatenate[W, P], Any]:
        @wraps(func)
        def wrapper(self: W, *args: P.args, **kwargs: P.kwargs) -> Any:
            if hasattr(self, "content"):
                logger.log(DEBUG - 1, "Content is available for %s", func)
                return func(self, *args, **kwargs)

            if return_fallback:
                logger.log(DEBUG - 1, "Content is not available for %s, returning fallback value", func)
                return return_fallback()

            return None

        return wrapper

    return decorator if func is None else decorator(func)


class BaseGenericFileWorkspace[PathLikeT: PathLike](LoaderWorkspace[PathLikeT]):
    """A base workspace for managing and viewing files."""

    class FileFilter(NamedTuple):
        """Named tuple representing a file filter for dialogs."""

        label: str
        """The display label for the filter."""
        suffix: str | Sequence[str]
        """The file extension suffix."""

    caption: ClassVar[str]
    filters: ClassVar[Sequence[FileFilter]]

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        self._autosave_timer = QTimer(self, timerType=Qt.TimerType.VeryCoarseTimer)
        self._autosave_timer.timeout.connect(self._on_autosave_timer_timeout)

        self.tbar.playback_container.settingsChanged.connect(self._on_playback_settings_changed)

        SettingsManager.signals.connect_about_local_weak(self.snapshot_settings)
        SettingsManager.signals.connect_local_weak(self._sync_sync_container)

    @override
    def on_teardown_started(self) -> None:
        super().on_teardown_started()
        self._autosave_timer.stop()

    @override
    def on_teardown_finished(self) -> None:
        # Saved last, so writes made by plugins while the workspace releases its resources are kept.
        if hasattr(self, "content"):
            if (path := self.current_file_path) is not None:
                SettingsManager.save_local(path, self.local_settings)
            del self.content

        super().on_teardown_finished()

    @property
    def current_file_path(self) -> PathLike | None:
        """Return the current file path for local settings persistence."""
        return getattr(self, "content", None)

    @property
    @requires_content(return_fallback=lambda: SettingsManager.default_local_settings)
    def local_settings(self) -> LocalSettings:
        """Return the local settings for this workspace."""
        return (
            SettingsManager.get_local_settings(path)
            if (path := self.current_file_path) is not None
            else SettingsManager.default_local_settings
        )

    @cachedproperty
    def supported_suffixes(self) -> frozenset[str]:
        return frozenset(
            suffix.lower() for file_filter in self.filters for suffix in to_arr(file_filter.suffix) if suffix != "*"
        )

    @requires_content
    def snapshot_settings(self, _: Any) -> None:
        self.local_settings.last_frame = self.playback.state.current_frame
        self.local_settings.last_time = self.playback.state.current_time
        self.local_settings.last_output_tab_index = self.tab_manager.tabs.currentIndex()
        self.local_settings.synchronization.sync_playhead = self.tab_manager.sync_playhead_state
        self.local_settings.synchronization.sync_zoom = self.tab_manager.is_sync_zoom_enabled
        self.local_settings.synchronization.sync_scroll = self.tab_manager.is_sync_scroll_enabled
        self.local_settings.synchronization.autofit_all_views = self.tab_manager.autofit_btn.isChecked()

        self.local_settings.playback.seek_step = self.tbar.playback_container.settings.seek_step
        self.local_settings.playback.speed = self.tbar.playback_container.settings.speed
        self.local_settings.playback.uncapped = self.tbar.playback_container.settings.uncapped
        self.local_settings.playback.zone = self.tbar.playback_container.zone_editor.settings.model_copy()

        self.local_settings.playback.last_audio_index = self.outputs_manager.current_audio_index
        self.local_settings.playback.current_volume = self.tbar.playback_container.raw_volume
        self.local_settings.playback.muted = self.tbar.playback_container.is_muted
        self.local_settings.playback.audio_delay = self.tbar.playback_container.audio_delay

        self.local_settings.timeline.mode = self.tbar.timeline.mode

        self.local_settings.render_cache.ranges = self.render_cache.ranges
        self.local_settings.render_cache.concurrency = self.render_cache.concurrency_override

        # Save view state
        with suppress(TypeError):
            view = self.tab_manager.current_view
            self.local_settings.view.last_zoom = view.current_zoom
            self.local_settings.view.last_center = view.mapToScene(view.viewport().rect().center())

            # Save layout state
            self.local_settings.layout.plugin_splitter_sizes = self.plugin_splitter.sizes()
            self.local_settings.layout.plugin_tab_index = self.plugin_splitter.plugin_tabs.currentIndex()
            self.local_settings.layout.dock_state = bytes(self.dock_container.saveState().data())

    @override
    def init_load(self, frame: int | None = None, time: float | None = None, tab_index: int | None = None) -> None:
        from ..plugins.manager import PluginManager

        super().init_load(frame, time, tab_index)

        self._sync_sync_container()

        self.tbar.playback_container.settings.seek_step = self.local_settings.playback.seek_step
        self.tbar.playback_container.settings.speed = self.local_settings.playback.speed
        self.tbar.playback_container.settings.uncapped = self.local_settings.playback.uncapped
        self.tbar.playback_container.zone_editor.settings = self.local_settings.playback.zone.model_copy()

        self._sync_timeline_mode()
        self._sync_audio_controls()

        self.outputs_manager.current_audio_index = self.local_settings.playback.last_audio_index

        if frame is None:
            self.playback.state.current_frame = self.local_settings.last_frame
        if time is None:
            self.playback.state.current_time = Time(seconds=self.local_settings.last_time.total_seconds())

        if tab_index is None:
            self.outputs_manager.current_video_index = self.local_settings.last_output_tab_index

        self.render_cache.set_ranges(self.local_settings.render_cache.ranges)
        self.render_cache.set_concurrency_override(self.local_settings.render_cache.concurrency)

        if not PluginManager.load_failed:
            self.plugin_controller.populate_local_settings()

    @override
    def on_content_loaded(self) -> None:
        v = self.tab_manager.current_view
        if (z := self.local_settings.view.last_zoom) and not math.isclose(z, 1.0):
            with QSignalBlocker(v.slider):
                v.slider.setValue(v.zoom_to_slider(z))
            v.set_zoom(z)

        super().on_content_loaded()

        if not v.autofit and (c := self.local_settings.view.last_center):
            v.update_center(c.toTuple())

    @override
    def load_content(
        self,
        content: PathLikeT,
        /,
        frame: int | None = None,
        time: float | None = None,
        tab_index: int | None = None,
    ) -> QtFuture[LoadResult]:
        if is_main_thread():
            remaining_time = self._stop_autosave()
        else:
            remaining_time = -1
            self.loop.from_thread(self._autosave_timer.stop)
        return (
            super()
            .load_content(content, frame, time, tab_index)
            .add_loop_callback(
                lambda f: self._start_autosave(f, remaining_time),
                owner=self,
                when=lambda: not self.lifecycle.closing,
            )
        )

    @override
    def reload_content(self) -> QtFuture[LoadResult]:
        if is_main_thread():
            remaining_time = self._stop_autosave()
        else:
            remaining_time = -1
            self.loop.from_thread(self._autosave_timer.stop)
        return (
            super()
            .reload_content()
            .add_loop_callback(
                lambda f: self._start_autosave(f, remaining_time),
                owner=self,
                when=lambda: not self.lifecycle.closing,
            )
        )

    @override
    def clear_failed_load(self, *, loaded_only: bool = False) -> bool:
        # A refused failure must not stop the autosave of content that is still loaded.
        if failed := super().clear_failed_load(loaded_only=loaded_only):
            self._autosave_timer.stop()
        return failed

    @override
    def load_plugins(self) -> None:
        if not self.plugins_loaded:
            super().load_plugins()
            self._restore_layout()

    def _start_autosave(self, f: Future[LoadResult], remaining_time: int) -> None:
        if (
            f.cancelled()
            or f.exception() is not None
            or (result := f.result()) is LoadResult.FAILED
            or (result is LoadResult.STOPPED and self.lifecycle.phase is not Phase.LOADED)
        ):
            return

        autosave = self.global_settings.autosave
        full_interval = (autosave.minute * 60 + autosave.second) * 1000

        if full_interval <= 0:
            return

        self._autosave_timer.start(remaining_time if remaining_time > 0 else full_interval)

    def _stop_autosave(self) -> int:
        assert_main_thread("BaseGenericFileWorkspace._stop_autosave")
        remaining_time = self._autosave_timer.remainingTime()
        self._autosave_timer.stop()
        return remaining_time

    def _restore_layout(self) -> None:
        layout = self.local_settings.layout

        with QSignalBlocker(self.plugin_splitter), QSignalBlocker(self.plugin_splitter.plugin_tabs):
            if layout.plugin_splitter_sizes:
                self.plugin_splitter.setSizes(layout.plugin_splitter_sizes)

        self.plugin_splitter.plugin_tabs.setCurrentIndex(layout.plugin_tab_index)

        # Sync toolpanel button state manually since signals were blocked
        self._sync_toolpanel_btn(self.plugin_splitter.is_right_panel_visible)

        if layout.dock_state:
            self.dock_container.restoreState(layout.dock_state)

        # restoreState resurrects docks that were visible at save time, so re-apply the View menu settings.
        for dock in self.docks:
            if not self._dock_visible_by_setting(dock):
                with QSignalBlocker(dock):
                    dock.setVisible(False)

        dock_visible = any(not dock.isHidden() for dock in self.docks)
        self.dock_toggle_btn.setChecked(dock_visible)

    @Slot(int, float, bool)
    def _on_playback_settings_changed(self, seek_step: int, speed: float, uncapped: bool) -> None:
        self.local_settings.playback.seek_step = seek_step
        self.local_settings.playback.speed = speed
        self.local_settings.playback.uncapped = uncapped

    @requires_content
    def _sync_sync_container(self, *_: Any) -> None:
        self.tab_manager.sync_playhead_btn.set_state(state=self.local_settings.synchronization.sync_playhead)
        self.tab_manager.sync_zoom_btn.setChecked(self.local_settings.synchronization.sync_zoom)
        self.tab_manager.sync_scroll_btn.setChecked(self.local_settings.synchronization.sync_scroll)
        self.tab_manager.autofit_btn.setChecked(self.local_settings.synchronization.autofit_all_views)

    def _sync_timeline_mode(self) -> None:
        self.tbar.timeline.mode = self.local_settings.timeline.mode

    def _sync_audio_controls(self) -> None:
        self.tbar.playback_container.volume = self.local_settings.playback.current_volume
        self.tbar.playback_container.is_muted = self.local_settings.playback.muted
        self.tbar.playback_container.audio_delay = self.local_settings.playback.audio_delay

    @Slot()
    @requires_content
    def _on_autosave_timer_timeout(self) -> None:
        if (path := self.current_file_path) is not None:
            SettingsManager.save_local(path, self.local_settings)

        # Reset the timer to the full interval if it was running with a temporary remaining_time
        autosave = self.global_settings.autosave
        full_interval = (autosave.minute * 60 + autosave.second) * 1000
        if full_interval > 0:
            if self._autosave_timer.interval() != full_interval:
                self._autosave_timer.start(full_interval)
        else:
            self._autosave_timer.stop()


class GenericFileWorkspace(BaseGenericFileWorkspace[Path]):
    """A workspace for managing and viewing files."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)

        self.load_btn.clicked.connect(self._on_open_file_button_clicked)
        self.error_load_btn.clicked.connect(self._on_open_file_button_clicked)

    @override
    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if self._get_supported_drop_file(event) is not None:
            event.acceptProposedAction()
            return

        event.ignore()

    @override
    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        if self._get_supported_drop_file(event) is not None:
            event.acceptProposedAction()
            return

        event.ignore()

    @override
    def dropEvent(self, event: QDropEvent) -> None:
        if (dropped_file := self._get_supported_drop_file(event)) is None:
            event.ignore()
            return

        self.load_content(dropped_file)
        event.acceptProposedAction()

    def _get_supported_drop_file(self, event: QDropEvent) -> Path | None:
        if (mime_data := event.mimeData()).hasUrls():
            for url in mime_data.urls():
                file_path = Path(url.toLocalFile())
                if file_path.is_file() and file_path.suffix.lower().removeprefix(".") in self.supported_suffixes:
                    return file_path

        return None

    @Slot()
    def _on_open_file_button_clicked(self) -> None:
        file_path_str, _ = QFileDialog.getOpenFileName(
            self,
            self.caption,
            filter=";;".join(
                f"{f.label} (*.{' *.'.join(to_arr(f.suffix))})"
                for f in [*self.filters, self.FileFilter("All Files", "*")]
            ),
        )

        if not file_path_str:
            logger.info("No file selected")
            return

        self.load_content(Path(file_path_str))


class VideoFileWorkspace(GenericFileWorkspace):
    title = "File"
    icon = IconName.FILE_VIDEO
    caption = "Open Video File"
    filters = (
        GenericFileWorkspace.FileFilter(
            "Video & Image Files",
            [
                "mp4",
                "avi",
                "mkv",
                "mov",
                "webm",
                "flv",
                "wmv",
                "m2ts",
                "ts",
                "png",
                "jpg",
                "jpeg",
                "gif",
                "bmp",
                "tiff",
                "webp",
                "ico",
            ],
        ),
    )

    @override
    def loader(self) -> None:
        if not self.content.exists():
            msg = f"File not found: {self.content}"
            self._notify(msg, Notification.Severity.ERROR, title="Load")
            raise FileNotFoundError(msg)

        try:
            with self.env.use():
                self._source().set_output()
        except Exception as e:
            msg = f"Failed to load {self.content}: {e}"
            self._notify(msg, Notification.Severity.ERROR, title="Load", exc_info=True)
            raise

        logger.debug("Loaded file: %s", self.content)

    def _source(self, **kwargs: Any) -> VideoNode:
        if find_spec("vssource"):
            from vssource import BestSource

            from ...logging import console

            pr = BestSource.get_progress(console=console)
            task = pr.add_task("Indexing with BestSource...", total=100.0, visible=False)
            bs = BestSource(show_pretty_progress=lambda pct: pr.update(task, completed=pct, visible=True), **kwargs)
            return bs.source(self.content, 0)

        logger.debug("Using fallback bs.VideoSource...")
        return self.env.core.bs.VideoSource(str(self.content))


class PythonScriptWorkspace(GenericFileWorkspace, VSEngineWorkspace[Path]):
    title = "Script"
    icon = IconName.FILE_TEXT
    caption = "Open VapourSynth Script"
    filters = (GenericFileWorkspace.FileFilter("Python & VapourSynth Files", ["py", "vpy"]),)

    content_type = "script"

    @override
    def loader(self) -> None:
        if not self.content.exists():
            msg = f"File not found: {self.content}"
            self._notify(msg, Notification.Severity.ERROR, title="Load")
            raise FileNotFoundError(msg)

        return super().loader()
