from __future__ import annotations

import threading
import time
from collections import deque
from concurrent.futures import Future
from contextlib import suppress
from enum import Enum, auto
from logging import getLogger
from typing import NamedTuple

import vapoursynth as vs
from jetpytools import clamp

from .node import OutputCache
from .storage import DiskFrameStore

logger = getLogger(__name__)


class JobState(Enum):
    RUNNING = auto()
    PAUSED = auto()  # Paused by the user
    WAITING = auto()  # Not started yet, or paused automatically (playback, another output is shown)
    DONE = auto()
    FAILED = auto()
    CANCELLED = auto()


ACTIVE_STATES = frozenset({JobState.RUNNING, JobState.PAUSED, JobState.WAITING})


class JobProgress(NamedTuple):
    state: JobState
    fps: float
    """Frames written per second over the last frames, or 0 when not known yet."""
    failed_frame: int | None
    error: str | None


class FrameRequest(NamedTuple):
    n: int
    frame: Future[vs.VideoFrame]


class RenderJob:
    """Renders a frame range of one output into its disk store."""

    FPS_WINDOW = 16
    MIN_CONCURRENCY = 1
    MAX_CONCURRENCY = 16

    def __init__(self, cache: OutputCache, store: DiskFrameStore, frames: range, concurrency: int) -> None:
        self.cache = cache
        self.store = store
        self.frames = frames
        self.concurrency = clamp(concurrency, RenderJob.MIN_CONCURRENCY, RenderJob.MAX_CONCURRENCY)

        self._lock = threading.Lock()
        self._idle = threading.Condition(self._lock)
        self._frames = iter(frames)
        self._requests = deque[FrameRequest]()
        self._writer: threading.Thread | None = None
        self._write_times = deque[float](maxlen=self.FPS_WINDOW)

        self._in_flight = 0
        self._exhausted = False
        self._started = False
        self._user_paused = False
        self._waiting = False
        self._cancelled = False
        self._failed_frame: int | None = None
        self._error: str | None = None

    @property
    def progress(self) -> JobProgress:
        with self._lock:
            times = self._write_times
            fps = (len(times) - 1) / (times[-1] - times[0]) if len(times) > 1 and times[-1] > times[0] else 0.0

            return JobProgress(self._state(), fps, self._failed_frame, self._error)

    def start(self) -> None:
        with self._lock:
            self._started = True
            batch = self._reserve_refill_locked()

        self._issue_reserved(batch)

    def pause(self) -> None:
        with self._lock:
            self._user_paused = True

    def resume(self) -> None:
        with self._lock:
            self._user_paused = False
            self._write_times.clear()
            batch = self._reserve_refill_locked()

        self._issue_reserved(batch)

    def set_concurrency(self, concurrency: int) -> None:
        with self._lock:
            self.concurrency = clamp(concurrency, RenderJob.MIN_CONCURRENCY, RenderJob.MAX_CONCURRENCY)
            batch = self._reserve_refill_locked()

        self._issue_reserved(batch)

    def set_waiting(self, waiting: bool) -> None:
        """Pause or resume the job automatically. This never ends a pause by the user."""
        with self._lock:
            self._waiting = waiting
            self._write_times.clear()
            batch = self._reserve_refill_locked()

        self._issue_reserved(batch)

    def cancel(self, timeout: float = 10.0) -> bool:
        """
        Stop requesting frames, then wait for the frames in flight. They are closed without being written.

        Returns:
            False if frames were still in flight after `timeout` seconds.
        """
        with self._lock:
            self._cancelled = True
            return self._idle.wait_for(lambda: self._in_flight == 0, timeout)

    def wait(self, timeout: float | None = None) -> bool:
        """
        Wait until no frame is in flight: the job is done, failed, cancelled, or paused.

        Returns:
            False on timeout.
        """
        with self._lock:
            return self._idle.wait_for(lambda: self._in_flight == 0 or not self._started, timeout)

    def _state(self) -> JobState:
        if self._cancelled:
            return JobState.CANCELLED
        if self._error is not None:
            return JobState.FAILED
        if self._exhausted and self._in_flight == 0:
            return JobState.DONE
        if self._user_paused:
            return JobState.PAUSED
        if self._waiting or not self._started:
            return JobState.WAITING
        return JobState.RUNNING

    def _reserve_refill_locked(self) -> list[int]:
        if (
            not self._started
            or self._user_paused
            or self._waiting
            or self._cancelled
            or self._error is not None
            or self._exhausted
        ):
            if self._in_flight == 0:
                self._idle.notify_all()
            return []

        batch = list[int]()
        while self._in_flight < self.concurrency:
            if (n := next((n for n in self._frames if n not in self.store), None)) is None:
                self._exhausted = True
                break
            batch.append(n)
            self._in_flight += 1

        if not batch and self._in_flight == 0:
            self._idle.notify_all()

        return batch

    def _issue_reserved(self, batch: list[int]) -> None:
        if not batch:
            return

        issued = list[FrameRequest]()
        failed_at: tuple[int, Exception] | None = None

        for n in batch:
            try:
                issued.append(FrameRequest(n, self.cache.source.get_frame_async(n)))
            except Exception as e:  # ruff: ignore[catch-exception-or-base-exception]
                failed_at = (n, e)
                break

        with self._lock:
            unissued = len(batch) - len(issued)
            if unissued:
                self._in_flight -= unissued
            if failed_at is not None:
                self._fail(*failed_at)
            if issued:
                self._requests.extend(issued)
                if self._writer is None:
                    self._writer = threading.Thread(target=self._write_loop, name="RenderCacheWriter", daemon=True)
                    self._writer.start()
            if self._in_flight == 0:
                self._idle.notify_all()

    def _write_loop(self) -> None:
        try:
            while True:
                with self._lock:
                    if not self._requests:
                        self._writer = None
                        return
                    request = self._requests.popleft()

                error: Exception | None = None
                try:
                    with request.frame.result() as frame:
                        with self._lock:
                            skip_write = self._cancelled or self._error is not None
                        if not skip_write:
                            self.store.write(request.n, frame)
                            with self._lock:
                                self._write_times.append(time.perf_counter())
                except Exception as e:  # ruff: ignore[catch-exception-or-base-exception]
                    error = e

                with self._lock:
                    self._in_flight -= 1
                    if error is not None:
                        self._fail(request.n, error)
                    batch = self._reserve_refill_locked()

                self._issue_reserved(batch)
        finally:
            remaining = list[FrameRequest]()
            with self._lock:
                if self._writer is threading.current_thread():
                    self._writer = None
                    if self._requests:
                        remaining = list(self._requests)
                        self._requests.clear()
                        self._in_flight = max(0, self._in_flight - len(remaining))
                    if self._in_flight == 0:
                        self._idle.notify_all()

            for req in remaining:
                with suppress(BaseException):
                    req.frame.result().close()

    def _fail(self, n: int, error: BaseException) -> None:
        if self._error is not None or self._cancelled:
            return
        self._failed_frame = n
        self._error = str(error) or type(error).__name__
        logger.error("The render cache stopped at frame %d: %s", n, self._error)
        logger.debug("Full traceback:", exc_info=error)
