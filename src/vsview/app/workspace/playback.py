from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable
from concurrent.futures import CancelledError, Future, wait
from logging import getLogger
from threading import Lock
from time import perf_counter_ns
from typing import TYPE_CHECKING, Any, NamedTuple

from jetpytools import clamp, cround
from PySide6.QtCore import QObject, QPoint, Qt, QTime, QTimer, Signal, Slot
from PySide6.QtGui import QColor, QFontMetrics, QImage, QPainter, QPolygon
from PySide6.QtWidgets import QMessageBox, QWidget
from shiboken6 import Shiboken
from vsengine.futures import UnifiedFuture
from vsengine.loops import Cancelled

from ...assets import get_monospace_font
from ...types import Frame, Time
from ...vsenv import QtFuture, TaskLane, TaskScope, assert_main_thread, to_thread_in_lane
from ..garbage import GarbageCollector
from ..outputs import AudioBuffer, FrameBuffer
from ..settings import SettingsManager
from ..utils import WorkTracker
from ..views import Notification
from ..views.timeline import TimelineControlBar

if TYPE_CHECKING:
    from vsengine.policy import ManagedEnvironment

    from ...vsenv import QtEventLoop
    from ..outputs import AudioOutput, OutputsManager, VideoOutput
    from ..plugins._controller import PluginWorkspaceController, _PluginFrameTarget
    from .tab_manager import TabManager

logger = getLogger(__name__)

# Module constants
MIN_FRAME_DELAY_NS = 1_000_000  # 1ms minimum scheduling delay


class _PreparedAudio(NamedTuple):
    aoutput: AudioOutput
    start_s: float
    stop_s: float
    speed: float


class _BufferedPlayback(NamedTuple):
    video_buffer: FrameBuffer
    audio_buffer: AudioBuffer | None
    audio_num_frames: int
    audio_num_samples: int
    audio_sample_rate: int
    audio_speed: float
    loop: bool


class _FrameRenderOutcome(NamedTuple):
    code: int
    image: QImage
    sar: float
    error_msg: str = ""


class _PlaybackFrameResult(NamedTuple):
    frame_n: int
    image: QImage
    sar: float


class PlaybackState(QObject):
    """
    Manages playback-related state.

    Attributes:
        current_frame: Current frame being played.
        is_playing: Whether playback is currently active.

        last_fps_update_ns: Timestamp (ns) of last FPS display update.
        fps_history: Rolling window of frame timestamps for FPS averaging.

        buffer: Frame buffer for async pre-fetching during playback.
        frame_interval_ns: Target frame interval in nanoseconds for FPS limiting.
        next_frame_time_ns: Target time (ns) when next frame should start.

        audio_buffer: Audio buffer for async audio frame pre-fetching.
        audio_frame_interval_ns: Target audio frame interval in nanoseconds.
        next_audio_frame_time_ns: Target time (ns) when next audio frame should be pushed.
        played_audio_frame: Index of the last audio frame pushed to the sink, -1 before the first one.
        last_audio_frame: Index of the last audio frame to play, or None when the audio loops.

        video_timer: Timer for video frame scheduling.
        audio_timer: Timer for audio frame scheduling.
    """

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)

        self.current_frame = 0
        self.current_time = Time()
        self.is_playing = False

        self.last_fps_update_ns = 0
        self.fps_history = deque[int](maxlen=25)

        # Video playback state
        self.buffer: FrameBuffer | None = None
        self.frame_interval_ns = 0
        self.next_frame_time_ns = 0

        # Audio playback state
        self.audio_buffer: AudioBuffer | None = None
        self.audio_frame_interval_ns = 0
        self.next_audio_frame_time_ns = 0
        self.played_audio_frame = -1
        self.last_audio_frame: int | None = -1

        self.video_timer = QTimer(self, timerType=Qt.TimerType.PreciseTimer, singleShot=True)
        self.audio_timer = QTimer(self, timerType=Qt.TimerType.PreciseTimer, singleShot=True)

        self._cleanup_lock = Lock()
        self._cleanup_futures = set[Future[None]]()

    @property
    def has_pending_cleanup(self) -> bool:
        with self._cleanup_lock:
            return any(not f.done() for f in self._cleanup_futures)

    def reset(self) -> None:
        self.last_fps_update_ns = 0
        self.fps_history.clear()

        self.frame_interval_ns = 0
        self.next_frame_time_ns = 0

        self.audio_frame_interval_ns = 0
        self.next_audio_frame_time_ns = 0

        self.video_timer.stop()
        self.audio_timer.stop()

        if self.buffer:
            self.track_cleanup(self.buffer.invalidate())
            self.buffer = None

        if self.audio_buffer:
            self.track_cleanup(self.audio_buffer.invalidate())
            self.audio_buffer = None

    def reset_audio(self) -> None:
        self.next_audio_frame_time_ns = 0
        self.audio_frame_interval_ns = 0
        self.played_audio_frame = -1
        self.last_audio_frame = -1
        self.audio_timer.stop()

        if self.audio_buffer:
            self.track_cleanup(self.audio_buffer.invalidate())
            self.audio_buffer = None

    def track_cleanup(self, future: Future[None]) -> None:
        with self._cleanup_lock:
            self._cleanup_futures.add(future)

        def discard(done: Future[None]) -> None:
            with self._cleanup_lock:
                self._cleanup_futures.discard(done)

        future.add_done_callback(discard)

    def pending_cleanup_futures(self) -> set[Future[None]]:
        with self._cleanup_lock:
            return {f for f in self._cleanup_futures if not f.done()}

    def wait_for_cleanup(
        self,
        timeout: float | None = None,
        stall_cb: Callable[[], None] | None = None,
        *,
        max_wait: float | None = None,
    ) -> bool:
        if not (futures := self.pending_cleanup_futures()):
            return True

        if timeout is not None and stall_cb:
            _, undone = wait(futures, timeout=timeout)
            if not undone:
                return True
            stall_cb()
            remaining = None if max_wait is None else max(0.0, max_wait - timeout)
            _, still_undone = wait(undone, timeout=remaining)
            return not still_undone

        _, still_undone = wait(futures, timeout=max_wait)
        return not still_undone


class PlaybackManager(QObject):
    """
    Manages video and audio playback.

    This class encapsulates all playback logic including buffering, frame timing,
    seeking, and audio synchronization. It communicates with the UI via signals.
    """

    # Signals for UI communication
    frameRendered = Signal(QImage, float)  # image, sar
    timelineCursorChanged = Signal(int)  # frame number
    seekRefused = Signal(int)  # frame number still shown

    audioOutputChanged = Signal(int)  # index

    statusLoadingStarted = Signal(str)  # message
    statusLoadingFinished = Signal(str)  # completed message
    statusLoadingErrored = Signal(str)  # error message

    loadFailed = Signal()  # error during frame render

    playbackStateChanged = Signal(bool)  # is playing

    # Notification signal
    notificationRequested = Signal(object)  # Notification

    def __init__(
        self,
        loop: QtEventLoop,
        get_env: Callable[[], ManagedEnvironment],
        controller: PluginWorkspaceController,
        outputs_manager: OutputsManager,
        tab_manager: TabManager,
        tbar: TimelineControlBar,
        parent: QObject | None = None,
        scope: TaskScope | None = None,
    ) -> None:
        super().__init__(parent)

        self._loop = loop
        self._get_env = get_env
        self._scope = scope or TaskScope("playback")

        self._controller = controller
        self._outputs_manager = outputs_manager
        self._tab_manager = tab_manager
        self._tbar = tbar

        # Playback buttons signals
        self._tbar.playback_container.seek_n_back_btn.clicked.connect(lambda: self.seek_n_frames(-1))
        self._tbar.playback_container.seek_1_back_btn.clicked.connect(lambda: self.seek_frame(-1))
        self._tbar.playback_container.play_pause_btn.clicked.connect(self.toggle_playback)
        self._tbar.playback_container.seek_1_fwd_btn.clicked.connect(lambda: self.seek_frame(1))
        self._tbar.playback_container.seek_n_fwd_btn.clicked.connect(lambda: self.seek_n_frames(1))

        # Custom context menu signals
        self._tbar.playback_container.settingsChanged.connect(self._on_playback_settings_changed)
        self._tbar.playback_container.playZone.connect(self._on_play_zone)
        self._tbar.playback_container.audioDelayChanged.connect(self._on_audio_delay_changed)
        self._tbar.playback_container.audio_output_combo.currentIndexChanged.connect(self._on_audio_output_changed)

        # Connect Frame/Time Edit signals
        self._tbar.playback_container.frame_edit.frameChanged.connect(self._on_frame_changed)
        self._tbar.playback_container.time_edit.valueChanged.connect(self._on_time_changed)

        # Speaker and slider signals
        self._tbar.playback_container.volumeChanged.connect(self._on_volume_changed)
        self._tbar.playback_container.muteChanged.connect(self._on_mute_changed)

        # Timeline signal
        self._tbar.timeline.clicked.connect(self._on_timeline_clicked)

        # Playback state
        self.state = PlaybackState(self)
        self.state.video_timer.timeout.connect(self._on_video_timer_timeout)
        self.state.audio_timer.timeout.connect(self._on_audio_timer_timeout)

        self._rendering_frame: Frame | None = None
        self._pending_frame: Frame | None = None

        self._render_epoch = 0
        self._playback_epoch = 0
        self._work = WorkTracker()

    @property
    def has_pending_frame(self) -> bool:
        """Check if a frame seek request is pending or currently coalescing."""
        return self._pending_frame is not None

    @property
    def is_rendering(self) -> bool:
        """Check whether a timeline frame render request is currently in-flight."""
        return self._rendering_frame is not None

    @property
    def is_idle(self) -> bool:
        """Check whether no frame render and no playback start is running."""
        return self._work.is_idle

    @property
    def _env(self) -> ManagedEnvironment:
        return self._get_env()

    @property
    def _seek_base(self) -> int:
        return self._rendering_frame if self._rendering_frame is not None else self.state.current_frame

    @property
    def _step_queued(self) -> bool:
        return self._pending_frame is not None

    def render_pending_frame(self) -> None:
        """Dispatch rendering for the current pending coalesced frame, if one exists."""
        assert_main_thread("PlaybackManager.render_pending_frame")
        if self._pending_frame is None:
            self._rendering_frame = None
            return

        frame = self._pending_frame

        self._pending_frame = None
        self._rendering_frame = frame

        def on_render_complete(f: Future[int]) -> None:
            if not Shiboken.isValid(self):
                return
            self.render_pending_frame()

        if not self.request_frame(frame, cb_render=on_render_complete):
            self._rendering_frame = None
            self.seekRefused.emit(self.state.current_frame)

    def request_frame(
        self,
        n: int,
        cb_render: Callable[[Future[int]], None] | None = None,
        notify_plugins: bool = True,
        check_busy: bool = True,
    ) -> bool:
        """
        Request a specific frame to be rendered and displayed.

        `cb_render` is always called, also when no frame is requested.
        `check_busy=False` is for the workspace's own render at the end of a load, which a busy plugin must not stop.
        """
        assert_main_thread("PlaybackManager.request_frame")
        logger.debug("Frame requested: %d", n)

        if not (voutput := self._outputs_manager.current_voutput):
            if cb_render:
                fut = Future[int]()
                fut.set_exception(RuntimeError("No video output to render"))
                cb_render(fut)
            return False

        if check_busy and self._controller.busy:
            self._notify(
                "At least one plugin is busy, cannot request frame",
                Notification.Severity.WARNING,
                key="vsview.playback.busy",
            )

            if cb_render:
                fut = Future[int]()
                fut.set_result(2)
                cb_render(fut)
            return False

        n = clamp(n, 0, voutput.vs_output.clip.num_frames - 1)

        self.invalidate_renders()
        epoch = self._render_epoch
        is_playing = self.state.is_playing
        plugin_snapshot = self._controller.snapshot_frame_targets() if notify_plugins else None

        if is_playing:
            logger.warning("Slow rendering path; this shouldn't happen")
        else:
            self.statusLoadingStarted.emit(f"Rendering frame {n}...")

        self._work.increment()
        result_fut = UnifiedFuture[int]()
        callback_invoked = False

        def invoke_cb() -> None:
            nonlocal callback_invoked
            if callback_invoked:
                return
            callback_invoked = True
            if cb_render:
                cb_render(result_fut)

        def on_success(outcome: _FrameRenderOutcome) -> None:
            result_fut.try_set_result(outcome.code)
            if not Shiboken.isValid(self):
                invoke_cb()
                return

            if epoch == self._render_epoch and self._tab_manager.tabs.currentIndex() != -1:
                voutput.last_frame = n
                if outcome.code == 0:
                    voutput.needs_render = False
                self.state.current_frame = n
                self.state.current_time = voutput.frame_to_time(n)

                if not self.state.is_playing:
                    self.statusLoadingFinished.emit("Completed")

                self.frameRendered.emit(outcome.image, outcome.sar)
                self.timelineCursorChanged.emit(n)

                if outcome.code == 1:
                    show_warning(self._tbar.window(), outcome.error_msg)
                elif notify_plugins and outcome.code == 0:
                    self._controller.on_frame_displayed(n)
            else:
                logger.debug("Dropping the stale render of frame %d", n)

            invoke_cb()

        def on_error(exc: BaseException) -> None:
            result_fut.try_set_exception(exc)
            if not Shiboken.isValid(self):
                invoke_cb()
                return

            is_current = epoch == self._render_epoch
            if is_current and not isinstance(exc, (Cancelled, CancelledError)):
                self._notify(
                    f"Frame render failed: {exc}",
                    Notification.Severity.ERROR,
                    "Rendering",
                    key="vsview.playback.render_failed",
                )
                invoke_cb()
                self.loadFailed.emit()
                return

            invoke_cb()

        def on_finally_done(done: UnifiedFuture[Any]) -> None:
            if done.cancelled():
                result_fut.cancel()
                if not callback_invoked and cb_render is not None:
                    self._loop.from_thread(invoke_cb)
            self._work.decrement()

        raw_fut = self._loop.to_thread_in_lane(
            TaskLane.DEFAULT,
            self._scope,
            "RenderFrame",
            self._render_frame,
            n,
            voutput,
            plugin_snapshot,
        )
        raw_fut.then(on_success, on_error, on_loop=True).add_done_callback(on_finally_done)
        return True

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

    def _render_frame(
        self,
        n: int,
        voutput: VideoOutput,
        plugin_snapshot: tuple[_PluginFrameTarget, ...] | None,
    ) -> _FrameRenderOutcome:
        logger.debug("Rendering frame %d (background)", n)

        failed = False
        error_msg = ""

        try:
            with voutput.prepared_clip.get_frame(n) as frame:
                logger.debug("Frame %d rendered", n)
                image = voutput.packer.frame_to_qimage(frame)
        except Exception as e:
            if (
                isinstance(e, (TimeoutError, ConnectionError))  # no fmt
                # Check the string representations if the error was emitted from VapourSynth
                or any(err in str(e) for err in ("TimeoutError", "ConnectionError"))
            ):
                raise

            try:
                voutput.vs_output.clip.get_frame(n).close()
            except Exception as exc_user:
                raise exc_user from None

            error_msg = f"An error occurred during rendering or packing of frame {n}:\n({e.__class__.__qualname__}) {e}"
            image = create_failed_image(str(e), voutput.vs_output.clip.width, voutput.vs_output.clip.height)
            logger.error(error_msg)
            failed = True

        if plugin_snapshot is not None:
            self._controller.dispatch_frame_changed(n, plugin_snapshot, None)

        return _FrameRenderOutcome(
            code=int(failed),
            image=image,
            sar=self._get_sar_from_props(n, voutput),
            error_msg=error_msg,
        )

    @Slot(int)
    def seek_frame(self, delta: int) -> None:
        """Seek by a relative number of frames."""
        if not self._outputs_manager.current_voutput:
            logger.warning("No current video output, ignoring seek")
            return

        if self._step_queued:
            return

        self.seek_to_frame_coalesced(Frame(self._seek_base + delta))

    def seek_to_neighbor(self, points: Iterable[int], *, forward: bool) -> None:
        """
        Seek to the nearest of `points` after or before the current frame.

        Points outside the clip are skipped. Nothing happens when no point is in that direction.
        """
        if not (voutput := self._outputs_manager.current_voutput):
            logger.warning("No current video output, ignoring seek")
            return

        if self._step_queued:
            return

        num_frames = voutput.vs_output.clip.num_frames
        base = self._seek_base

        if forward:
            target = min((p for p in points if base < p < num_frames), default=None)
        else:
            target = max((p for p in points if 0 <= p < base), default=None)

        if target is not None:
            self.seek_to_frame_coalesced(Frame(target))

    @Slot(int)
    def seek_n_frames(self, direction: int) -> None:
        """Seek by N frames (configured step size)."""
        self.seek_frame(direction * self._tbar.playback_container.settings.seek_step)

    def seek_to_frame_coalesced(self, frame: Frame) -> None:
        """Seek to a frame using single-in-flight coalescing to avoid flooding render threads."""
        self.stop()

        # Relative seeks step from the pending frame, so it must be a real frame of the clip
        if voutput := self._outputs_manager.current_voutput:
            frame = Frame(clamp(frame, 0, voutput.vs_output.clip.num_frames - 1))

        self._pending_frame = frame

        if self._rendering_frame is None:
            self.render_pending_frame()

    @Slot()
    def toggle_playback(self) -> None:
        """Toggle between play and pause."""
        if self.state.is_playing:
            self._stop_playback()
        else:
            self._begin_playback()

    def stop(self) -> None:
        """Stop playback externally."""
        assert_main_thread("PlaybackManager.stop")
        if self.state.is_playing:
            self._stop_playback()

    def play_range(self, play_range: range, loop: bool = False) -> None:
        assert_main_thread("PlaybackManager.play_range")
        if not play_range or self.state.is_playing:
            return

        if play_range.start == self.state.current_frame:
            self._play(play_range, loop)
            return

        def on_rendered(f: Future[int]) -> None:
            if not Shiboken.isValid(self) or f.cancelled():
                return
            # A seek made while the first frame rendered replaces this playback.
            if f.exception() is None and f.result() == 0 and self.state.current_frame == play_range.start:
                self._play(play_range, loop)

        self.request_frame(play_range.start, on_rendered)

    def _play(self, play_range: range, loop: bool) -> None:
        self._tbar.playback_container.play_pause_btn.setChecked(True)
        self._begin_playback(play_range=play_range, loop=loop)

    def invalidate_renders(self, *, clear_pending: bool = False) -> None:
        """Drop the result of every frame render that is still running."""
        assert_main_thread("PlaybackManager.invalidate_renders")
        self._render_epoch += 1
        if clear_pending:
            self._pending_frame = None
            self._rendering_frame = None

    def commit_seek(self) -> None:
        """Make the frame that is being sought the current one, without waiting for its render, which is dropped."""
        assert_main_thread("PlaybackManager.commit_seek")
        target = self._rendering_frame if self._pending_frame is None else self._pending_frame
        self.invalidate_renders(clear_pending=True)

        if target is None or not (voutput := self._outputs_manager.current_voutput):
            return

        self.state.current_frame = target
        self.state.current_time = voutput.frame_to_time(target)
        voutput.last_frame = target
        # Its view still shows the frame from before the seek
        voutput.needs_render = True

    def _is_playback_current(self, epoch: int) -> bool:
        return epoch == self._playback_epoch and self.state.is_playing

    def _begin_playback(self, play_range: range | None = None, loop: bool = False) -> None:
        assert_main_thread("PlaybackManager._begin_playback")

        if self._rendering_frame is not None:
            self._tbar.playback_container.play_pause_btn.setChecked(False)
            return

        if self._outputs_manager.current_voutput is None:
            self._tbar.playback_container.play_pause_btn.setChecked(False)
            return

        if self._controller.busy:
            self._notify(
                "At least one plugin is busy, cannot request frame",
                Notification.Severity.WARNING,
                key="vsview.playback.busy",
            )
            self._tbar.playback_container.play_pause_btn.setChecked(False)
            return

        self._playback_epoch += 1
        epoch = self._playback_epoch
        self.invalidate_renders(clear_pending=True)
        self.state.is_playing = True
        self.playbackStateChanged.emit(True)
        GarbageCollector.defer_full_collections(self)

        logger.debug("Starting playback")

        self._tbar.set_playback_controls_enabled(False)
        self._tbar.timeline.is_events_blocked = True
        self._tbar.playback_container.play_pause_btn.setChecked(True)

        self._work.increment()
        if self.state.has_pending_cleanup:
            self._continue_startup(
                to_thread_in_lane(
                    TaskLane.WAITER,
                    self._scope,
                    "StartPlayback",
                    # Wait for any pending buffer cleanup before creating new buffer
                    # This prevents accumulation of buffers when user spams play/pause
                    self.state.wait_for_cleanup,
                    timeout=1.0,
                    stall_cb=lambda: self.statusLoadingStarted.emit("Clearing buffer..."),
                ),
                epoch,
                lambda _: self._prepare_and_buffer(epoch, play_range, loop),
                release_work_on_success=False,
            )
        else:
            self._prepare_and_buffer(epoch, play_range, loop)

    def _continue_startup[R](
        self,
        fut: QtFuture[R],
        epoch: int,
        on_ok: Callable[[R], None],
        *,
        release_work_on_success: bool = True,
    ) -> None:
        handed_off = False

        def handle_ok(result: R) -> None:
            nonlocal handed_off
            on_ok(result)
            handed_off = not release_work_on_success

        def handle_error(exc: BaseException) -> None:
            if not isinstance(exc, (Exception, Cancelled, CancelledError)):
                raise exc
            if not isinstance(exc, (Cancelled, CancelledError)):
                logger.warning("Playback startup failed", exc_info=exc)
            if self._is_playback_current(epoch):
                self._stop_playback()

        def handle_cancel() -> None:
            if self._is_playback_current(epoch):
                self._stop_playback()

        def release_work(_: UnifiedFuture[Any]) -> None:
            if not handed_off:
                self._work.decrement()

        fut.then(handle_ok, handle_error, handle_cancel, on_loop=True, owner=self).add_done_callback(release_work)

    def _prepare_and_buffer(self, epoch: int, play_range: range | None, loop: bool) -> None:
        assert_main_thread("PlaybackManager._prepare_and_buffer")

        if not self._is_playback_current(epoch):
            self._work.decrement()
            return

        try:
            self.state.reset()

            if not (voutput := self._outputs_manager.current_voutput):
                self._work.decrement()
                if self._is_playback_current(epoch):
                    self._stop_playback()
                return

            resolved_range = play_range or range(self.state.current_frame, voutput.vs_output.clip.num_frames)
            video_buffer = self._prepare_video(voutput, resolved_range)
            audio_prep = self._prepare_audio(voutput, resolved_range)
        except Exception:
            logger.warning("Playback preparation failed", exc_info=True)
            self._work.decrement()
            if self._is_playback_current(epoch):
                self._stop_playback()
            return

        buff_fut = self._loop.to_thread_in_lane(
            TaskLane.DEFAULT,
            self._scope,
            "StartPlayback",
            self._buffer_playback,
            video_buffer,
            resolved_range,
            loop,
            audio_prep,
        )
        self._continue_startup(buff_fut, epoch, lambda buff: self._finish_playback_start(epoch, buff))

    def _buffer_playback(
        self,
        v_buffer: FrameBuffer,
        play_range: range,
        loop: bool,
        audio_prep: _PreparedAudio | None,
    ) -> _BufferedPlayback:
        abuffer: AudioBuffer | None = None
        audio_num_frames = 0
        audio_num_samples = 0
        audio_sr = 0
        audio_speed = 1.0

        try:
            v_buffer.allocate(play_range=play_range, loop=loop)

            if audio_prep is not None:
                aoutput = audio_prep.aoutput
                with self._env.use():
                    has_audio = aoutput.prepare_playback_audio(audio_prep.start_s, audio_prep.stop_s)

                if has_audio:
                    audio_num_frames = aoutput.playback_audio.num_frames
                    audio_num_samples = aoutput.playback_audio.num_samples
                    audio_sr = aoutput.prepared_audio.sample_rate
                    audio_speed = audio_prep.speed
                    abuffer = AudioBuffer(aoutput, self._scope)
                    abuffer.allocate(play_range=range(audio_num_frames), loop=loop)
                else:
                    logger.info("Playback starts past the end of the audio, no audio will be played")

            if abuffer is not None:
                abuffer.wait_for_first_frame(
                    timeout=0.25,
                    stall_cb=lambda: self.statusLoadingStarted.emit("Buffering audio..."),
                )

            v_buffer.wait_for_first_frame(
                timeout=0.25,
                stall_cb=lambda: self.statusLoadingStarted.emit("Buffering..."),
            )
        except BaseException:
            self.state.track_cleanup(v_buffer.invalidate())
            if abuffer is not None:
                self.state.track_cleanup(abuffer.invalidate())
            raise

        return _BufferedPlayback(v_buffer, abuffer, audio_num_frames, audio_num_samples, audio_sr, audio_speed, loop)

    def _finish_playback_start(self, epoch: int, buffered: _BufferedPlayback) -> None:
        assert_main_thread("PlaybackManager._finish_playback_start")

        # A stop, or a stop followed by a newer start, replaced this start while it was buffering.
        if not self._is_playback_current(epoch):
            self.state.track_cleanup(buffered.video_buffer.invalidate())
            if buffered.audio_buffer is not None:
                self.state.track_cleanup(buffered.audio_buffer.invalidate())
            return

        self.state.buffer = buffered.video_buffer

        if buffered.audio_buffer is not None:
            self.state.audio_buffer = buffered.audio_buffer
            self.state.played_audio_frame = -1
            self.state.last_audio_frame = None if buffered.loop else buffered.audio_num_frames - 1

            # Calculate interval so that (num_frames x interval) = actual audio duration
            # This ensures timer and audio content stay in sync, especially for partial last frames
            audio_duration_ns = cround(1_000_000_000 * buffered.audio_num_samples / buffered.audio_sample_rate)
            self.state.audio_frame_interval_ns = cround(
                audio_duration_ns / (buffered.audio_num_frames * buffered.audio_speed)
            )
            logger.debug("Audio prepared: interval=%d ns", self.state.audio_frame_interval_ns)

        self._controller.on_playback_started()

        # Start both audio and video at the same time
        self.state.next_frame_time_ns = self.state.next_audio_frame_time_ns = perf_counter_ns()
        self.statusLoadingStarted.emit("Playing...")

        # Start the render chain.
        # Frame 0 is already on screen, so start audio immediately
        # and schedule the next video frame after 1 interval.
        self._on_audio_timer_timeout()
        self._schedule_or_continue(epoch)

    def _stop_playback(self) -> None:
        assert_main_thread("PlaybackManager._stop_playback")
        logger.debug("Stopping playback")
        self._playback_epoch += 1
        self._stop_audio()
        self.state.is_playing = False
        self.playbackStateChanged.emit(False)
        GarbageCollector.resume_full_collections(self)

        self.state.reset()

        self._tbar.set_playback_controls_enabled(True)
        self._tbar.timeline.is_events_blocked = False
        self._tbar.playback_container.play_pause_btn.setChecked(False)

        self._controller.on_playback_stopped()
        self.statusLoadingFinished.emit("Paused")

    def _stop_audio(self) -> None:
        assert_main_thread("PlaybackManager._stop_audio")
        self.state.audio_timer.stop()

        for aoutput in self._outputs_manager.aoutputs:
            if aoutput.sink is not None:
                aoutput.sink.reset()

        self.state.reset_audio()

    def _restart_playback(self) -> None:
        assert_main_thread("PlaybackManager._restart_playback")
        self._stop_playback()
        self._begin_playback()

    @Slot()
    def _on_video_timer_timeout(self) -> None:
        self._dispatch_next_playback_frame(self._playback_epoch)

    def _dispatch_next_playback_frame(self, epoch: int) -> None:
        assert_main_thread("PlaybackManager._dispatch_next_playback_frame")
        if not self._is_playback_current(epoch):
            return

        if not (voutput := self._outputs_manager.current_voutput):
            logger.error("No current video output during playback")
            self._stop_playback()
            return

        if (buffer := self.state.buffer) is None:
            return

        plugin_targets = self._controller.snapshot_frame_targets()
        expected_frame = self.state.current_frame + 1

        def on_frame(res: _PlaybackFrameResult | None) -> None:
            if res is None:
                if not buffer.is_invalidated:
                    self._stop_playback()
                return

            self._track_fps()
            self.state.current_frame = res.frame_n
            self.state.current_time = voutput.frame_to_time(res.frame_n)
            voutput.last_frame = res.frame_n
            voutput.needs_render = False

            self.frameRendered.emit(res.image, res.sar)
            self.timelineCursorChanged.emit(res.frame_n)

            self._schedule_or_continue(epoch)

        def on_error(exc: BaseException) -> None:
            self._notify(
                f"An error occurred during rendering of frame {expected_frame}: ({exc.__class__.__qualname__}) {exc}",
                Notification.Severity.ERROR,
                title="Rendering",
                key="vsview.playback.render_failed",
                exc_info=exc,
            )
            self.loadFailed.emit()

        fut = self._loop.to_thread_in_lane(
            TaskLane.DEFAULT,
            self._scope,
            "PlaybackNextFrame",
            self._fetch_playback_frame,
            buffer,
            voutput,
            plugin_targets,
        )
        fut.then(
            on_frame,
            on_error,
            on_loop=True,
            owner=self,
            when=lambda: self._is_playback_current(epoch) and self.state.buffer is buffer,
            ignore_cancelled=True,
        )

    def _fetch_playback_frame(
        self,
        buffer: FrameBuffer,
        voutput: VideoOutput,
        plugin_targets: tuple[_PluginFrameTarget, ...],
    ) -> _PlaybackFrameResult | None:
        if (result := buffer.get_next_frame()) is None:
            return None

        frame_n, frame, plugin_frames = result
        try:
            image = voutput.packer.frame_to_qimage(frame)
            self._controller.dispatch_frame_changed(frame_n, plugin_targets, plugin_frames)
            sar = self._get_sar_from_props(frame_n, voutput)
            return _PlaybackFrameResult(frame_n, image, sar)
        finally:
            for frame_to_close in plugin_frames.values():
                frame_to_close.close()
            frame.close()

    def _track_fps(self) -> None:
        assert_main_thread("PlaybackManager._track_fps")
        now = perf_counter_ns()

        self.state.fps_history.append(now)

        if (total_elapsed := self.state.fps_history[-1] - self.state.fps_history[0]) > 0 and (
            now - self.state.last_fps_update_ns
            >= SettingsManager.global_settings.playback.fps_update_interval * 1_000_000_000
        ):
            self.statusLoadingStarted.emit(
                f"Playing @ {(len(self.state.fps_history) - 1) * 1_000_000_000 / total_elapsed:.3f} fps"
            )
            self.state.last_fps_update_ns = now

    def _schedule_or_continue(self, epoch: int) -> None:
        assert_main_thread("PlaybackManager._schedule_or_continue")
        if not self._is_playback_current(epoch):
            return

        if self._tbar.playback_container.settings.uncapped:
            self._dispatch_next_playback_frame(epoch)
            return

        # VFR path
        if self.state.frame_interval_ns == 0 and (voutput := self._outputs_manager.current_voutput):
            # If framedurs has been provided
            if voutput.framedurs:
                self.state.next_frame_time_ns += cround(
                    1_000_000_000
                    * voutput.framedurs[self.state.current_frame]
                    / self._tbar.playback_container.settings.speed
                )
            # Fallback to frameprops for frame duration
            else:
                # Search from the end (most recent) for the closest available properties <= current frame
                props = next((voutput.props[n] for n in reversed(voutput.props) if n <= self.state.current_frame), None)

                if not props or not (dnum := props.get("_DurationNum")) or not (dden := props.get("_DurationDen")):
                    self._notify(
                        f"No duration props available for frame {self.state.current_frame}; playback stopped",
                        Notification.Severity.WARNING,
                        key="vsview.playback.no_duration",
                    )
                    self._stop_playback()
                    return

                self.state.next_frame_time_ns += cround(
                    1_000_000_000 * dnum / (dden * self._tbar.playback_container.settings.speed)
                )
        else:
            self.state.next_frame_time_ns += self.state.frame_interval_ns

        # Schedule timer only if delay is significant; avoids timer overhead for <1ms delays
        if (delay_ns := self.state.next_frame_time_ns - perf_counter_ns()) > MIN_FRAME_DELAY_NS:
            self.state.video_timer.start(cround(delay_ns / 1_000_000))
        else:
            self._dispatch_next_playback_frame(epoch)

    def _prepare_video(self, voutput: VideoOutput, play_range: range) -> FrameBuffer:
        assert_main_thread("PlaybackManager._prepare_video")

        # Calculate target frame interval for FPS limiting
        if self._tbar.playback_container.settings.uncapped:
            self.state.frame_interval_ns = 0
        elif voutput.vs_output.clip.fps > 0:
            self.state.frame_interval_ns = cround(
                1_000_000_000
                * voutput.vs_output.clip.fps.denominator
                / (voutput.vs_output.clip.fps.numerator * self._tbar.playback_container.settings.speed)
            )
        else:
            logger.debug("VFR detected")
            self.state.frame_interval_ns = 0

            if not voutput.framedurs:
                props = voutput.props[self.state.current_frame]

                if "_DurationNum" not in props or "_DurationDen" not in props:
                    raise RuntimeError(
                        "Both '_DurationNum' and '_DurationDen' props need to be available for VFR playback"
                    )

        buffer = FrameBuffer(voutput, self._scope)
        self._controller.register_plugin_nodes_to_buffer(buffer)

        logger.debug(
            "Target frame interval: %d ns (fps=%s), buffer_size=%d",
            self.state.frame_interval_ns,
            voutput.vs_output.clip.fps,
            buffer._size,
        )
        return buffer

    def _prepare_audio(self, voutput: VideoOutput, play_range: range) -> _PreparedAudio | None:
        assert_main_thread("PlaybackManager._prepare_audio")

        if self._tbar.playback_container.is_muted or not (aoutput := self._outputs_manager.current_aoutput):
            return None

        if self._tbar.playback_container.settings.uncapped:
            logger.info("Uncapped settings detected, no audio will be played")
            return None

        if play_range.step != 1:
            logger.info("Audio skipped due to non-standard step")
            return None

        speed = self._tbar.playback_container.settings.speed
        if not aoutput.setup_sink(speed, self._tbar.playback_container.volume):
            self._notify(
                "Failed to start audio sink - format may not be supported "
                f"({aoutput.qformat.sampleRate()} Hz, speed={speed:.2f}x)",
                Notification.Severity.ERROR,
                title="Audio",
                key="vsview.audio.sink",
            )
            return None

        # Audio can only be played reliably if there are frame durations
        if not voutput.cum_durations:
            self._notify(
                "No frame durations available, audio will not be played",
                Notification.Severity.WARNING,
                title="Audio",
                key="vsview.playback.no_frame_durations",
            )
            return None

        return _PreparedAudio(
            aoutput,
            start_s=voutput.frame_to_time(play_range.start).total_seconds(),
            stop_s=voutput.frame_to_time(play_range.stop).total_seconds(),
            speed=speed,
        )

    @Slot()
    def _on_audio_timer_timeout(self) -> None:
        while True:
            if (
                not self.state.is_playing
                or not (aoutput := self._outputs_manager.current_aoutput)
                or self._tbar.playback_container.is_muted
                or self.state.audio_frame_interval_ns <= 0
                or not self.state.audio_buffer
                or aoutput.sink is None
            ):
                self.state.audio_timer.stop()
                return

            # If audio sink is full, retry when space opens up without advancing audio clock
            if aoutput.sink.bytesFree() < aoutput.bytes_per_frame:
                delay_ms = max(
                    1,
                    cround((self.state.next_audio_frame_time_ns - perf_counter_ns()) / 1_000_000)
                    if self.state.next_audio_frame_time_ns > perf_counter_ns()
                    else cround(self.state.audio_frame_interval_ns / 4_000_000),
                )
                self.state.audio_timer.start(delay_ms)
                return

            if not (result := self.state.audio_buffer.get_next_frame()):
                self.state.audio_timer.stop()

                if self.state.played_audio_frame != self.state.last_audio_frame:
                    self._notify(
                        f"Audio stopped because audio frame {self.state.played_audio_frame + 1} was not ready in time. "
                        'Raise the "Audio Buffer Size" playback setting if this happens often.',
                        Notification.Severity.WARNING,
                        title="Audio",
                        key="vsview.playback.audio_late",
                    )
                return

            self.state.played_audio_frame = result[0]

            with (frame := result[1]):
                aoutput.render_raw_audio_frame(frame)

            # Use absolute targets to prevent clock drift; catch up immediately if lagging
            self.state.next_audio_frame_time_ns += self.state.audio_frame_interval_ns

            # Audio uses strict 0 to minimize jitter; any lag must be processed immediately
            if (delay_ns := self.state.next_audio_frame_time_ns - perf_counter_ns()) > 0:
                self.state.audio_timer.start(max(1, cround(delay_ns / 1_000_000)))
                return

    def _get_sar_from_props(self, n: int, voutput: VideoOutput | None = None) -> float:
        if not (voutput := voutput or self._outputs_manager.current_voutput):
            return 1.0

        props = voutput.props.get(n)

        if not props:
            return 1.0

        sar_num, sar_den = props.get("_SARNum"), props.get("_SARDen")

        if isinstance(sar_num, int) and isinstance(sar_den, int):
            if sar_den == 0:
                logger.warning("Frame property SARDen is equal to 0")
            elif sar_num > 0 and sar_den > 0:
                return sar_num / sar_den

        return 1.0

    # Signals
    @Slot(int, float, bool)
    def _on_playback_settings_changed(self, seek_step: int, speed: float, uncapped: bool) -> None:
        """Handle playback settings change from UI."""
        self._tbar.playback_container.settings.seek_step = seek_step
        self._tbar.playback_container.settings.speed = speed
        self._tbar.playback_container.settings.uncapped = uncapped

        if self.state.is_playing:
            self._restart_playback()

    @Slot()
    def _on_play_zone(self) -> None:
        if not (voutput := self._outputs_manager.current_voutput):
            return

        zone = self._tbar.playback_container.zone_editor.settings
        self.play_range(zone.frames(self.state.current_frame, voutput.vs_output.clip.num_frames), zone.loop)

    @Slot(float)
    def _on_audio_delay_changed(self, delay_s: float) -> None:
        """Handle audio delay change from UI."""
        if self.state.is_playing:
            self._stop_playback()

        with self._env.use():
            for aoutput in self._outputs_manager.aoutputs:
                try:
                    aoutput.prepare_audio(delay_s, self._controller.api)
                except Exception:  # ruff: ignore[catch-exception-or-base-exception]
                    self._notify(
                        f"Failed to apply an audio delay of {delay_s}s to {aoutput.vs_name!r}",
                        Notification.Severity.ERROR,
                        title="Audio",
                        key=f"vsview.audio_delay.{aoutput.vs_index}",
                        exc_info=True,
                    )

    @Slot(int)
    def _on_audio_output_changed(self, index: int) -> None:
        """Handle audio output selection change."""
        self.audioOutputChanged.emit(index)

        if self.state.is_playing:
            self._restart_playback()

    @Slot(Frame, Frame)
    def _on_frame_changed(self, frame: Frame, old_frame: Frame) -> None:
        logger.debug("Requesting frame %d", frame)
        self.seek_to_frame_coalesced(frame)

    @Slot(float)
    def _on_volume_changed(self, volume: float) -> None:
        if aoutput := self._outputs_manager.current_aoutput:
            aoutput.volume = volume

    @Slot(bool)
    def _on_mute_changed(self, is_muted: bool) -> None:
        if is_muted:
            self._stop_audio()
        elif self.state.is_playing:
            self._restart_playback()

    @Slot(QTime, QTime)
    def _on_time_changed(self, time: QTime, old_time: QTime) -> None:
        if not (voutput := self._outputs_manager.current_voutput):
            return

        frame = voutput.time_to_frame(Time.from_qtime(time))
        logger.debug("Requesting time %s, frame %s", time, frame)
        self.seek_to_frame_coalesced(frame)

    @Slot(Frame, Time)
    def _on_timeline_clicked(self, frame: Frame, time: Time) -> None:
        logger.debug("Timeline clicked: frame=%d, time=%s", frame, time)
        self.seek_to_frame_coalesced(frame)


def create_failed_image(text: str, width: int, height: int) -> QImage:
    image = QImage(width, height, QImage.Format.Format_RGB32)

    image.fill(QColor("#FF00FF"))

    with QPainter(image) as painter:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#39FF14"))

        step = 60
        for i in range(-max(width, height), width + height, step * 2):
            painter.drawPolygon(
                QPolygon(
                    [
                        QPoint(i, 0),
                        QPoint(i + step, 0),
                        QPoint(i + step + height, height),
                        QPoint(i + height, height),
                    ]
                )
            )

        margin = min(width, height) // 10
        rect = image.rect().adjusted(margin, margin, -margin, -margin)

        painter.setBrush(QColor(0, 0, 0))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRect(rect)

        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QColor(255, 255, 255))
        pen = painter.pen()
        pen.setWidth(clamp(min(width, height) // 60, 2, 10))
        painter.setPen(pen)
        painter.drawRect(rect)

        padding = max(5, margin // 2)
        text_rect = rect.adjusted(padding, padding, -padding, -padding)

        # Dynamically find the largest font size that fits without truncation
        font_size = clamp(min(width, height) // 12, 10, 72)
        flags = Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap

        font = get_monospace_font(font_size)
        font.setBold(True)

        while font_size > 6:
            font = get_monospace_font(font_size)
            font.setBold(True)
            metrics = QFontMetrics(font)
            if metrics.boundingRect(text_rect, flags, text).height() <= text_rect.height():
                break
            font_size -= 1

        painter.setFont(font)

        offset = max(1, font_size // 15)

        painter.setPen(QColor("#00FFFF"))
        painter.drawText(text_rect.translated(-offset, -offset), flags, text)

        painter.setPen(QColor("#FF0000"))
        painter.drawText(text_rect.translated(offset, offset), flags, text)

        painter.setPen(QColor(255, 255, 255))
        painter.drawText(text_rect, flags, text)

    return image


def show_warning(parent: QWidget, error_message: str, title: str = "Playback Error") -> None:
    msg = QMessageBox(
        parent,
        text=error_message,
        icon=QMessageBox.Icon.Warning,
        standardButtons=QMessageBox.StandardButton.Ok,
    )
    msg.setWindowTitle(title)
    msg.setModal(False)
    msg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    msg.show()
