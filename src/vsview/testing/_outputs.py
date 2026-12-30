from __future__ import annotations

from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Any

import vapoursynth as vs

from vsview.app.outputs.video import build_output_info, compute_output_timing
from vsview.app.packing import Packer
from vsview.app.plugins.contracts import AudioOutputProxy, VideoOutputProxy

core = vs.core


def make_video_output(
    clip: vs.VideoNode | None = None,
    *,
    alpha: vs.VideoNode | None = None,
    format: vs.PresetVideoFormat = vs.RGB24,
    width: int = 64,
    height: int = 64,
    num_frames: int = 10,
    fps: tuple[int, int] = (24, 1),
    matrix: int | None = None,
    primaries: int = vs.PRIMARIES_BT709,
    transfer: int = vs.TRANSFER_BT709,
    index: int = 0,
    name: str | None = None,
    framedurs: Sequence[float] | None = None,
    kwargs: Mapping[str, Any] | None = None,
    packer: Packer | None = None,
) -> VideoOutputProxy:
    """
    Create a `VideoOutputProxy` backed by a real VapourSynth clip.

    When `clip` is omitted, creates a `BlankClip` with `format`, `width`, `height`, `num_frames`, `fps`,
    and BT.709 / RGB color frame properties.
    When `clip` is provided, wraps it directly without altering its format, frame properties, or render-cache wrapping.

    Must be called while a VapourSynth environment is active
    (for example in a `@pytest.mark.vpy` test or inside `with harness.vs_context():`).
    """
    if clip is None:
        clip = _make_blank_clip(
            format=format,
            width=width,
            height=height,
            num_frames=num_frames,
            fps=fps,
            matrix=matrix,
            primaries=primaries,
            transfer=transfer,
        )

    cum_durations, midpoints = compute_output_timing(clip, framedurs)

    return VideoOutputProxy(
        vs_index=index,
        vs_name=name if name is not None else f"Clip {index}",
        vs_output=vs.VideoOutputTuple(clip, alpha, 0),
        source_clip=clip,
        props=MappingProxyType({}),
        framedurs=framedurs,
        cum_durations=cum_durations,
        midpoints=midpoints,
        kwargs=dict(kwargs) if kwargs is not None else {},
        info=build_output_info(clip, cum_durations),
        packer=packer or Packer(),
    )


def make_audio_output(
    node: vs.AudioNode | None = None,
    *,
    length: int = 10000,
    sample_rate: int = 48000,
    index: int = 0,
    name: str | None = None,
    kwargs: Mapping[str, Any] | None = None,
) -> AudioOutputProxy:
    """
    Create an `AudioOutputProxy` backed by a real VapourSynth audio node.

    When `node` is omitted, creates a `BlankAudio` node with `length` samples and `sample_rate` Hz.
    Must be called while a VapourSynth environment is active.
    """
    if node is None:
        node = core.std.BlankAudio(length=length, samplerate=sample_rate)

    return AudioOutputProxy(
        vs_index=index,
        vs_name=name if name is not None else f"Audio {index}",
        vs_output=node,
        kwargs=dict(kwargs) if kwargs is not None else {},
    )


def _make_blank_clip(
    *,
    format: vs.PresetVideoFormat = vs.RGB24,
    width: int = 64,
    height: int = 64,
    num_frames: int = 10,
    fps: tuple[int, int] = (24, 1),
    matrix: int | None = None,
    primaries: int = vs.PRIMARIES_BT709,
    transfer: int = vs.TRANSFER_BT709,
) -> vs.VideoNode:
    clip = core.std.BlankClip(
        length=num_frames,
        width=width,
        height=height,
        format=format,
        fpsnum=fps[0],
        fpsden=fps[1],
    )
    resolved_matrix = (
        matrix if matrix is not None else (vs.MATRIX_RGB if clip.format.color_family == vs.RGB else vs.MATRIX_BT709)
    )
    return core.std.SetFrameProps(clip, _Matrix=resolved_matrix, _Primaries=primaries, _Transfer=transfer)
