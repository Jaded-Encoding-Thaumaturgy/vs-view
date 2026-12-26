from __future__ import annotations

from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Callable, Generator, Iterable, Sequence
from concurrent.futures import Future, wait
from functools import partial
from itertools import cycle, islice
from logging import getLogger
from threading import Condition, Lock
from typing import TYPE_CHECKING, Any, NamedTuple, override

import vapoursynth as vs
from vsengine import UnifiedFuture

from ...vsenv import TaskLane, TaskScope, to_thread_in_lane
from ..settings import SettingsManager

if TYPE_CHECKING:
    from .audio import AudioOutput
    from .video import VideoOutput

logger = getLogger(__name__)


class _PluginNode(NamedTuple):
    node: vs.VideoNode
    allow_shorter: bool = False


class FrameBundle(NamedTuple):
    n: int
    main_future: Future[vs.VideoFrame]
    plugin_futures: dict[str, Future[vs.VideoFrame]]


class AudioBundle(NamedTuple):
    n: int
    future: Future[vs.AudioFrame]


def on_error(e: BaseException, msg: str) -> None:
    logger.error(msg)
    logger.debug("Full traceback:", exc_info=e)


class _BaseBuffer[B, Ctx](ABC):
    """Shared thread-safe prefetch buffer machinery for video and audio playback."""

    __slots__ = ("_abandoned", "_bundles", "_idle", "_in_flight", "_invalidated", "_play_frames", "_scope", "_size")

    def __init__(self, size: int, scope: TaskScope | None = None) -> None:
        self._size = size
        self._scope = scope
        self._bundles = deque[B]()
        self._abandoned = list[B]()
        self._play_frames: Generator[int] | None = None
        self._invalidated = False
        self._in_flight = 0
        self._idle = Condition(Lock())

    @property
    def is_invalidated(self) -> bool:
        with self._idle:
            return self._invalidated

    def allocate(self, play_range: range, loop: bool = False) -> None:
        with self._idle:
            if self._invalidated:
                return
            self._play_frames = self._create_play_frames(play_range, loop)

        for _ in range(self._size):
            if not self._prefetch_one():
                break

    def wait_for_first_frame(self, timeout: float | None = None, stall_cb: Callable[[], None] | None = None) -> None:
        with self._idle:
            if self._invalidated or not self._bundles:
                return
            first = self._bundles[-1]

        futures = self._bundle_futures(first)
        _, undone = wait(futures, timeout)

        if undone and stall_cb:
            stall_cb()

        for f in futures:
            f.result()

    def invalidate(self) -> Future[None]:
        with self._idle:
            self._invalidated = True
        return self.clear()

    @abstractmethod
    def clear(self) -> Future[None]: ...

    @abstractmethod
    def _create_play_frames(self, play_range: Iterable[int], loop: bool) -> Generator[int]: ...

    @abstractmethod
    def _snapshot_request_context(self) -> Ctx: ...

    @abstractmethod
    def _request_bundle(self, n: int, ctx: Ctx) -> B: ...

    @abstractmethod
    def _bundle_futures(self, bundle: B) -> Sequence[Future[Any]]: ...

    @abstractmethod
    def _cleanup_pending_for(self, bundle: B) -> Iterable[UnifiedFuture[None]]: ...

    def _is_ready(self, bundle: B) -> bool:
        return True

    def _pop_and_refill(self, *, require_ready: bool = False) -> B | None:
        prefetch: tuple[int, Ctx] | None = None

        with self._idle:
            if self._invalidated or not self._bundles:
                return None

            if require_ready and not self._is_ready(self._bundles[-1]):
                return None

            bundle = self._bundles.pop()

            if self._play_frames is not None and (next_frame := next(self._play_frames, None)) is not None:
                prefetch = next_frame, self._snapshot_request_context()
                self._in_flight += 1

        if prefetch is not None:
            self._complete_prefetch(*prefetch)

        return bundle

    def _prefetch_one(self) -> bool:
        with self._idle:
            if self._invalidated or self._play_frames is None:
                return False

            if (next_frame := next(self._play_frames, None)) is None:
                return False

            req_ctx = self._snapshot_request_context()
            self._in_flight += 1

        return self._complete_prefetch(next_frame, req_ctx)

    def _complete_prefetch(self, n: int, ctx: Ctx) -> bool:
        bundle: B | None = None
        try:
            bundle = self._request_bundle(n, ctx)
        finally:
            with self._idle:
                stored = False
                if bundle is not None:
                    if self._invalidated:
                        self._abandoned.append(bundle)
                    else:
                        self._bundles.appendleft(bundle)
                        stored = True
                self._in_flight -= 1
                self._idle.notify_all()
        return stored

    def _clear_sync(self, label: str) -> None:
        with self._idle:
            if self._play_frames is not None:
                self._play_frames.close()
                self._play_frames = None

            self._idle.wait_for(lambda: self._in_flight == 0)

            bundles = [*self._bundles, *self._abandoned]
            self._bundles.clear()
            self._abandoned.clear()

        pending = list[UnifiedFuture[None]]()
        for b in bundles:
            pending.extend(self._cleanup_pending_for(b))

        _, undone = wait(pending, timeout=10.0)

        if undone:
            logger.warning(
                "%s cleanup timed out after 10 seconds: %s of %s frame(s) remain pending",
                label,
                len(undone),
                len(pending),
            )

        del bundles
        logger.debug("%s cleared", label)


class FrameBuffer(_BaseBuffer[FrameBundle, tuple[tuple[str, _PluginNode], ...]]):
    __slots__ = ("_plugin_nodes", "video_output")

    def __init__(self, video_output: VideoOutput, scope: TaskScope | None = None) -> None:
        super().__init__(SettingsManager.global_settings.playback.buffer_size, scope)
        self.video_output = video_output
        self._plugin_nodes = dict[str, _PluginNode]()

    @override
    def allocate(self, play_range: range, loop: bool = False) -> None:
        with self._idle:
            plugin_count = len(self._plugin_nodes)
        logger.debug(
            "Allocating buffer: %s, buffering up to %d frames, %d plugins",
            play_range,
            self._size,
            plugin_count,
        )
        super().allocate(play_range, loop)

    def register_plugin_node(self, identifier: str, node: vs.VideoNode, *, allow_shorter: bool = False) -> None:
        with self._idle:
            if self._invalidated:
                return
            self._plugin_nodes[identifier] = _PluginNode(node, allow_shorter)
        logger.debug("Registered plugin node: %s (allow_shorter=%s)", identifier, allow_shorter)

    def get_next_frame(self) -> tuple[int, vs.VideoFrame, dict[str, vs.VideoFrame]] | None:
        """
        Get the next buffered frame set (main + plugins) and request a new one at the front.

        Returns None if the buffer is empty.
        """
        if (bundle := self._pop_and_refill()) is None:
            return None

        try:
            main_frame = bundle.main_future.result()
        except Exception as e:  # ruff: ignore[catch-exception-or-base-exception]
            exceptions = [e]
            # Main frame failed - clean up plugin futures to avoid leaks
            for identifier, fut in bundle.plugin_futures.items():
                try:
                    fut.result().close()
                except Exception as ep:  # ruff: ignore[catch-exception-or-base-exception]
                    exceptions.append(ep)
            raise (
                ExceptionGroup(f"Failed to render main frame '{e}'", exceptions)
                if len(exceptions) > 1
                else exceptions[0]
            )

        # Collect plugin frames (wait for them if not ready yet)
        plugin_frames = dict[str, vs.VideoFrame]()

        for identifier, future in bundle.plugin_futures.items():
            try:
                plugin_frames[identifier] = future.result()
            except Exception:
                logger.exception("Failed to get plugin frame %s for frame %d", identifier, bundle.n)

        return bundle.n, main_frame, plugin_frames

    @override
    def clear(self) -> UnifiedFuture[None]:
        """Clear all buffered frames and trigger garbage collection."""

        def worker() -> None:
            with self._idle:
                self._plugin_nodes.clear()
            self._clear_sync("Frame")

        return to_thread_in_lane(TaskLane.CLEANUP, self._scope or self, "ClearBuffer", worker)

    def _create_play_frames(self, play_range: Iterable[int], loop: bool) -> Generator[int]:
        play_range = cycle(play_range) if loop else play_range
        # Skip the first frame (already displayed).
        # If loop=True, the cycle above will display the first frame
        yield from islice(play_range, 1, None)

    def _snapshot_request_context(self) -> tuple[tuple[str, _PluginNode], ...]:
        return tuple(self._plugin_nodes.items())

    def _request_bundle(self, n: int, ctx: tuple[tuple[str, _PluginNode], ...]) -> FrameBundle:
        plugin_futures = dict[str, Future[vs.VideoFrame]]()
        main_future = self.video_output.prepared_clip.get_frame_async(n)

        for identifier, plugin_node in ctx:
            if plugin_node.allow_shorter and n >= plugin_node.node.num_frames:
                continue
            plugin_futures[identifier] = plugin_node.node.get_frame_async(n)

        return FrameBundle(n, main_future, plugin_futures)

    def _bundle_futures(self, bundle: FrameBundle) -> Sequence[Future[Any]]:
        return [bundle.main_future, *bundle.plugin_futures.values()]

    def _cleanup_pending_for(self, bundle: FrameBundle) -> Iterable[UnifiedFuture[None]]:
        fail_get = partial(on_error, msg=f"Failed to get main frame {bundle.n} for cleanup")
        fail_close = partial(on_error, msg=f"Failed to close frame {bundle.n} during cleanup")
        # fmt: off
        yield (
            UnifiedFuture.from_future(bundle.main_future)
            .then(lambda frame: frame.close(), fail_get)
            .catch(fail_close)
        )
        # fmt: on

        for ns, pf in bundle.plugin_futures.items():
            fail_get = partial(on_error, msg=f"Failed to get plugin frame {ns}:{bundle.n} for cleanup")
            fail_close = partial(on_error, msg=f"Failed to close frame {ns}:{bundle.n} during cleanup")
            yield UnifiedFuture.from_future(pf).then(lambda frame: frame.close(), fail_get).catch(fail_close)


class AudioBuffer(_BaseBuffer[AudioBundle, None]):
    __slots__ = ("audio_output",)

    def __init__(self, audio_output: AudioOutput, scope: TaskScope | None = None) -> None:
        super().__init__(SettingsManager.global_settings.playback.audio_buffer_size, scope)
        self.audio_output = audio_output

    @override
    def allocate(self, play_range: range, loop: bool = False) -> None:
        logger.debug("Allocating audio buffer: %s, buffering up to %d frames", play_range, self._size)
        super().allocate(play_range, loop)

    def get_next_frame(self) -> tuple[int, vs.AudioFrame] | None:
        """
        Get the next buffered audio frame and request a new one at the front.

        Returns None if the buffer is empty or the next frame is not ready.
        """
        if (bundle := self._pop_and_refill(require_ready=True)) is None:
            return None

        try:
            return bundle.n, bundle.future.result()
        except Exception:
            logger.exception("Failed to get audio frame %d", bundle.n)
            return None

    @override
    def clear(self) -> UnifiedFuture[None]:
        """Clear all buffered frames and trigger garbage collection."""
        return to_thread_in_lane(TaskLane.CLEANUP, self._scope or self, "ClearAudioBuffer", self._clear_sync, "Audio")

    def _create_play_frames(self, play_range: Iterable[int], loop: bool) -> Generator[int]:
        play_range = cycle(play_range) if loop else play_range
        # Do NOT skip the first frame
        yield from play_range

    def _snapshot_request_context(self) -> None:
        return None

    def _request_bundle(self, n: int, ctx: None) -> AudioBundle:
        return AudioBundle(n, self.audio_output.playback_audio.get_frame_async(n))

    def _bundle_futures(self, bundle: AudioBundle) -> Sequence[Future[Any]]:
        return (bundle.future,)

    def _cleanup_pending_for(self, bundle: AudioBundle) -> Iterable[UnifiedFuture[None]]:
        fail_get = partial(on_error, msg=f"Failed to get audio frame {bundle.n} for cleanup")
        fail_close = partial(on_error, msg=f"Failed to close audio frame {bundle.n} during cleanup")
        yield UnifiedFuture.from_future(bundle.future).then(lambda frame: frame.close(), fail_get).catch(fail_close)

    @override
    def _is_ready(self, bundle: AudioBundle) -> bool:
        return bundle.future.done()
