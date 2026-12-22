from __future__ import annotations

from collections import deque
from collections.abc import Callable, Generator, Iterable
from concurrent.futures import Future, wait
from functools import partial
from itertools import cycle, islice
from logging import getLogger
from threading import Lock
from typing import TYPE_CHECKING, NamedTuple

import vapoursynth as vs
from vsengine import UnifiedFuture
from vsengine.policy import ManagedEnvironment

from ...vsenv import run_in_background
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


class FrameBuffer:
    """Manages async pre-fetching of video frames during playback."""

    __slots__ = (
        "_bundles",
        "_invalidated",
        "_lock",
        "_play_frames",
        "_plugin_nodes",
        "_size",
        "env",
        "video_output",
    )

    def __init__(self, video_output: VideoOutput, env: ManagedEnvironment) -> None:
        self.video_output = video_output
        self.env = env

        self._size = SettingsManager.global_settings.playback.buffer_size
        self._bundles = deque[FrameBundle]()
        self._play_frames: Generator[int] | None = None
        self._invalidated = False
        self._plugin_nodes = dict[str, _PluginNode]()
        self._lock = Lock()

    def register_plugin_node(self, identifier: str, node: vs.VideoNode, *, allow_shorter: bool = False) -> None:
        self._plugin_nodes[identifier] = _PluginNode(node, allow_shorter)
        logger.debug("Registered plugin node: %s (allow_shorter=%s)", identifier, allow_shorter)

    def allocate(self, play_range: range, loop: bool = False) -> None:
        logger.debug(
            "Allocating buffer: %s, buffering up to %d frames, %d plugins",
            play_range,
            self._size,
            len(self._plugin_nodes),
        )

        with self._lock:
            self._play_frames = self._create_play_frames(play_range, loop)

            for _ in range(self._size):
                if self._invalidated:
                    break

                if (next_frame := next(self._play_frames, None)) is None:
                    break

                self._bundles.appendleft(self._request_bundle(next_frame))

    def wait_for_first_frame(self, timeout: float | None = None, stall_cb: Callable[[], None] | None = None) -> None:
        with self._lock:
            if self._invalidated or not self._bundles:
                return

            first_frame = self._bundles[-1]

        # Wait for both main frame and all registered plugin frames
        _, undone = wait([first_frame.main_future, *first_frame.plugin_futures.values()], timeout)

        if undone and stall_cb:
            stall_cb()

        for f in [first_frame.main_future, *first_frame.plugin_futures.values()]:
            f.result()

    def invalidate(self) -> Future[None]:
        with self._lock:
            self._invalidated = True
        return self.clear()

    def get_next_frame(self) -> tuple[int, vs.VideoFrame, dict[str, vs.VideoFrame]] | None:
        """
        Get the next buffered frame set (main + plugins) and request a new one at the front.

        Returns None if the buffer is empty.
        """
        with self._lock:
            if self._invalidated or not self._bundles:
                return None

            bundle = self._bundles.pop()

            if self._play_frames is not None and (next_frame := next(self._play_frames, None)) is not None:
                self._bundles.appendleft(self._request_bundle(next_frame))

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

    @run_in_background(name="ClearBuffer")
    def clear(self) -> None:
        """Clear all buffered frames and trigger garbage collection."""
        with self._lock:
            self._plugin_nodes.clear()

            if self._play_frames is not None:
                self._play_frames.close()
                self._play_frames = None

            bundles = list(self._bundles)
            self._bundles.clear()

        pending = list[UnifiedFuture[None]]()

        for b in bundles:
            fail_get = partial(on_error, msg=f"Failed to get main frame {b.n} for cleanup")
            fail_close = partial(on_error, msg=f"Failed to close frame {b.n} during cleanup")
            f = UnifiedFuture.from_future(b.main_future).then(lambda frame: frame.close(), fail_get).catch(fail_close)
            pending.append(f)

            for ns, pf in b.plugin_futures.items():
                fail_get = partial(on_error, msg=f"Failed to get plugin frame {ns}:{b.n} for cleanup")
                fail_close = partial(on_error, msg=f"Failed to close frame {ns}:{b.n} during cleanup")
                f = UnifiedFuture.from_future(pf).then(lambda frame: frame.close(), fail_get).catch(fail_close)
                pending.append(f)

        _, undone = wait(pending, timeout=10.0)

        if undone:
            logger.warning(
                "Frame cleanup timed out after 10 seconds: %s of %s frame(s) remain pending",
                len(undone),
                len(pending),
            )

        del bundles
        logger.debug("Buffer cleared")

    def _request_bundle(self, n: int) -> FrameBundle:
        plugin_futures = dict[str, Future[vs.VideoFrame]]()

        with self.env.use():
            main_future = self.video_output.prepared_clip.get_frame_async(n)

            for identifier, plugin_node in self._plugin_nodes.items():
                if plugin_node.allow_shorter and n >= plugin_node.node.num_frames:
                    continue
                plugin_futures[identifier] = plugin_node.node.get_frame_async(n)

        return FrameBundle(n, main_future, plugin_futures)

    @staticmethod
    def _create_play_frames(play_range: Iterable[int], loop: bool) -> Generator[int]:
        play_range = cycle(play_range) if loop else play_range
        # Skip the first frame (already displayed).
        # If loop=True, the cycle above will display the first frame
        yield from islice(play_range, 1, None)


class AudioBuffer:
    """Manages async pre-fetching of audio frames during playback."""

    __slots__ = ("_bundles", "_invalidated", "_lock", "_play_frames", "_size", "audio_output", "env")

    def __init__(self, audio_output: AudioOutput, env: ManagedEnvironment) -> None:
        self.audio_output = audio_output
        self.env = env

        self._size = SettingsManager.global_settings.playback.audio_buffer_size
        self._bundles = deque[AudioBundle]()
        self._play_frames: Generator[int] | None = None
        self._invalidated = False
        self._lock = Lock()

    def allocate(self, play_range: range, loop: bool = False) -> None:
        logger.debug("Allocating audio buffer: %s, buffering up to %d frames", play_range, self._size)

        with self._lock:
            self._play_frames = self._create_play_frames(play_range, loop)

            for _ in range(self._size):
                if self._invalidated:
                    break

                if (next_frame := next(self._play_frames, None)) is None:
                    break

                self._bundles.appendleft(self._request_bundle(next_frame))

    def wait_for_first_frame(self, timeout: float | None = None, stall_cb: Callable[[], None] | None = None) -> None:
        with self._lock:
            if self._invalidated or not self._bundles:
                return

            first_frame = self._bundles[-1]

        _, undone = wait([first_frame.future], timeout)

        if undone and stall_cb:
            stall_cb()

        first_frame.future.result()

    def invalidate(self) -> Future[None]:
        with self._lock:
            self._invalidated = True
        return self.clear()

    def get_next_frame(self) -> tuple[int, vs.AudioFrame] | None:
        """
        Get the next buffered audio frame and request a new one at the front.

        Returns None if the buffer is empty or the next frame is not ready.
        """
        with self._lock:
            if self._invalidated or not self._bundles or not self._bundles[-1].future.done():
                return None

            bundle = self._bundles.pop()

            if self._play_frames is not None and (next_frame := next(self._play_frames, None)) is not None:
                self._bundles.appendleft(self._request_bundle(next_frame))

        try:
            return bundle.n, bundle.future.result()
        except Exception:
            logger.exception("Failed to get audio frame %d", bundle.n)
            return None

    @run_in_background(name="ClearAudioBuffer")
    def clear(self) -> None:
        """Clear all buffered frames and trigger garbage collection."""
        with self._lock:
            if self._play_frames is not None:
                self._play_frames.close()
                self._play_frames = None

            bundles = list(self._bundles)
            self._bundles.clear()

        pending = list[UnifiedFuture[None]]()

        for b in bundles:
            fail_get = partial(on_error, msg=f"Failed to get audio frame {b.n} for cleanup")
            fail_close = partial(on_error, msg=f"Failed to close audio frame {b.n} during cleanup")
            f = UnifiedFuture.from_future(b.future).then(lambda frame: frame.close(), fail_get).catch(fail_close)
            pending.append(f)

        _, undone = wait(pending, timeout=10.0)

        if undone:
            logger.warning(
                "Audio cleanup timed out after 10 seconds: %s of %s frame(s) remain pending",
                len(undone),
                len(pending),
            )

        del bundles
        logger.debug("Audio buffer cleared")

    def _request_bundle(self, n: int) -> AudioBundle:
        with self.env.use():
            future = self.audio_output.playback_audio.get_frame_async(n)
        return AudioBundle(n, future)

    @staticmethod
    def _create_play_frames(play_range: Iterable[int], loop: bool) -> Generator[int]:
        play_range = cycle(play_range) if loop else play_range

        # Do NOT skip the first frame
        yield from play_range
