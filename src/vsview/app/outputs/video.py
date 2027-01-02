from __future__ import annotations

from bisect import bisect_right
from collections.abc import Mapping, Sequence
from contextlib import suppress
from datetime import timedelta
from fractions import Fraction
from itertools import accumulate
from logging import getLogger
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

import vapoursynth as vs
from jetpytools import KwargsNotNone, cround

from ...types import Frame, Time
from ..cache import OutputCache
from ..packing import Packer
from ..settings import SettingsManager
from ..utils import LRUCache, cache_clip, download_clip

if TYPE_CHECKING:
    from ..plugins import PluginAPI, VideoOutputProxy
    from ..views.status import OutputInfo


logger = getLogger(__name__)


class VideoMetadata(NamedTuple):
    name: str
    framedurs: Sequence[float] | None = None
    alpha_prop: Literal[True] | None = None
    hdr: bool | None = None
    kwargs: Mapping[str, Any] | None = None


class VideoOutput:
    def __init__(
        self,
        vs_output: vs.VideoOutputTuple,
        vs_index: int,
        packer: Packer,
        metadata: VideoMetadata | None = None,
    ) -> None:
        self.vs_output = vs_output
        self.vs_index = vs_index
        self.packer = packer
        self.vs_name = metadata.name if metadata else f"Clip {vs_index}"  # Matches vsview.set_output
        self.framedurs = metadata.framedurs if metadata else None
        self.kwargs = metadata.kwargs if metadata and metadata.kwargs else {}
        self._alpha_prop: Literal[True] | None = metadata.alpha_prop if metadata else None

        if self._alpha_prop:
            try:
                alpha_plane = self.vs_output.clip.std.PropToClip("_Alpha")
            except vs.Error:
                logger.warning("Alpha plane not found")
            else:
                self.vs_output = self.vs_output._replace(alpha=alpha_plane)

        self.source_clip = self.vs_output.clip
        self.cache: OutputCache | None = None
        self.cache_unavailable_reason: str | None = None

        if SettingsManager.global_settings.render_cache.enabled:
            if self.vs_output.alpha is not None or self._alpha_prop:
                self.cache_unavailable_reason = "alpha plane"
            elif self.vs_output.clip.format.id == vs.NONE:
                self.cache_unavailable_reason = "variable format"
            else:
                self.cache = OutputCache(self.vs_output.clip)
                self.vs_output = self.vs_output._replace(clip=self.cache.clip)

        self.cum_durations, self.midpoints = compute_output_timing(self.vs_output.clip, self.framedurs)

        self.props = LRUCache[int, Mapping[str, Any]](
            cache_size=SettingsManager.global_settings.playback.buffer_size * 2
        )

        self.last_frame = 0
        self.needs_render = True

    @property
    def info(self) -> OutputInfo:
        return build_output_info(self.vs_output.clip, self.cum_durations, self.props.get(self.last_frame))

    def prepare_video(self, api: PluginAPI) -> None:
        from ..plugins.manager import PluginManager

        if PluginManager.video_processor:
            clip = PluginManager.video_processor(api).prepare(self.vs_output.clip)
        else:
            clip = self.vs_output.clip

        clip = download_clip(clip)
        clip = clip.std.ModifyFrame(clip, self._get_props_on_render)

        if clip.format.id == vs.GRAY32:
            self.prepared_clip = clip
        else:
            try:
                self.prepared_clip = self.packer.pack_clip(
                    clip,
                    self.vs_output.alpha or self._alpha_prop,
                    **KwargsNotNone(transfer=self.kwargs.get("transfer"), primaries=self.kwargs.get("primaries")),
                )
            except Exception as e:
                raise RuntimeError(f"Failed to pack clip with the message: '{e}'") from e

        if cache_size := SettingsManager.global_settings.playback.cache_size:
            try:
                self.prepared_clip = cache_clip(self.prepared_clip, cache_size)
            except Exception as e:
                raise RuntimeError(f"Failed to cache clip with the message: '{e}'") from e
        else:
            self.prepared_clip.std.SetVideoCache(0)

    def clear(self) -> None:
        """Clear VapourSynth resources."""
        self.props.clear()

        if self.cache is not None and (store := self.cache.detach_store()) is not None:
            store.close()
        self.cache = None

        for attr in ["vs_output", "source_clip", "prepared_clip", "kwargs"]:
            with suppress(AttributeError):
                delattr(self, attr)

    def time_to_frame(self, time: timedelta, fps: VideoOutput | Fraction | None = None) -> Frame:
        # So VideoOutputProxy can get this method
        fps, _, midpoints = VideoOutput._get_clip_times(self, fps)

        if (fps == 0 or self.framedurs) and midpoints:
            return Frame(bisect_right(midpoints, time.total_seconds()))

        return Frame(cround(time.total_seconds() * fps) if fps > 0 else 0)

    def frame_to_time(self, frame: int, fps: VideoOutput | Fraction | None = None) -> Time:
        # So VideoOutputProxy can get this method
        fps, cum_durations, _ = VideoOutput._get_clip_times(self, fps)

        if (fps == 0 or self.framedurs) and cum_durations:
            return Time(seconds=cum_durations[frame - 1] if frame > 0 else 0)

        return Time(seconds=frame * fps.denominator / fps.numerator if fps > 0 else 0)

    def to_proxy(self) -> VideoOutputProxy:
        from ..plugins import VideoOutputProxy

        return VideoOutputProxy(
            self.vs_index,
            self.vs_name,
            self.vs_output,
            self.source_clip,
            self.props,
            self.framedurs,
            self.cum_durations,
            self.midpoints,
            self.kwargs,
            self.info,
            self.packer,
        )

    def _get_clip_times(
        self, fps: VideoOutput | Fraction | None
    ) -> tuple[Fraction, Sequence[float] | None, Sequence[float] | None]:
        if fps is None:
            return self.vs_output.clip.fps, self.cum_durations, self.midpoints

        if isinstance(fps, Fraction):
            return fps, self.cum_durations, self.midpoints

        return fps.vs_output.clip.fps, fps.cum_durations, fps.midpoints

    def _get_props_on_render(self, n: int, f: vs.VideoFrame) -> vs.VideoFrame:
        self.props[n] = f.props.copy()
        return f

    def __del__(self) -> None:
        self.clear()


def compute_output_timing(
    clip: vs.VideoNode, framedurs: Sequence[float] | None
) -> tuple[tuple[float, ...] | None, tuple[float, ...] | None]:
    """Compute `(cum_durations, midpoints)` for a clip and optional VFR frame durations."""
    if framedurs:
        cum_durations = tuple(accumulate(framedurs))
    elif clip.fps > 0:
        # PERF: The division is a Fraction, far slower than the multiplication, so it must stay out of the loop
        duration = float(1 / clip.fps)
        cum_durations = tuple(duration * i for i in range(1, clip.num_frames + 1))
    else:
        cum_durations = None

    if (framedurs or clip.fps == 0) and cum_durations:
        midpoints = tuple(
            ((cum_durations[k - 1] if k > 0 else 0.0) + cum_durations[k]) / 2 for k in range(len(cum_durations) - 1)
        )
    else:
        midpoints = None

    return cum_durations, midpoints


def parse_sar(props: Mapping[str, Any] | None) -> float:
    """Extract sample aspect ratio from frame properties, defaulting to `1.0`."""
    if props:
        sar_num, sar_den = props.get("_SARNum"), props.get("_SARDen")
        # A zero or negative SAR (unknown or broken metadata) is shown as square pixels.
        if isinstance(sar_num, int) and isinstance(sar_den, int) and sar_num > 0 and sar_den > 0:
            return sar_num / sar_den
    return 1.0


def build_output_info(
    clip: vs.VideoNode,
    cum_durations: Sequence[float] | None,
    props: Mapping[str, Any] | None = None,
) -> OutputInfo:
    """Build an `OutputInfo` snapshot from clip metadata, cumulative durations, and optional frame props."""
    from ..views.status import OutputInfo

    if clip.fps.numerator > 0:
        total_duration = Time(seconds=float(clip.num_frames * 1 / clip.fps))
        fps = clip.fps
    elif cum_durations:
        total_duration = Time(seconds=cum_durations[-1])
        seconds = total_duration.total_seconds()
        fps = clip.num_frames / seconds if seconds > 0 else 0
    else:
        total_duration = Time()
        fps = 0

    return OutputInfo(
        total_duration=total_duration,
        total_frames=clip.num_frames,
        width=clip.width,
        height=clip.height,
        format_name=clip.format.name if clip.format else "NONE",
        fps=fps,
        sar=parse_sar(props),
    )
