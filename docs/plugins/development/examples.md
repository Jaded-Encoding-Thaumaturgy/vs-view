---
icon: lucide/code-xml
title: Examples & Patterns
---

# Examples & Patterns

These recipes show complete, idiomatic implementations of the most common VSView plugin architectures.

## Async Frame & Clip Analysis

This pattern computes VapourSynth frame metrics off the main thread without freezing the UI, skips work during playback,
discards stale results on rapid seeks or reloads, and cleans up cached clips when the environment is released.

```python title="luma_stats/plugin.py"
from typing import Any, override

import vapoursynth as vs
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

from vsview.api import (
    NotificationSeverity,
    PluginAPI,
    VideoOutputProxy,
    WidgetPluginBase,
    assert_main_thread,
    assert_not_main_thread,
    from_thread,
    hookimpl,
)


class LumaStatsPlugin(WidgetPluginBase):
    identifier = "myorg_lumastats"
    display_name = "Luma Stats"

    def __init__(self, parent: QWidget, api: PluginAPI) -> None:
        super().__init__(parent, api)
        self._request_id = 0
        self._stats_clips: dict[int, vs.VideoNode] = {}

        layout = QVBoxLayout(self)
        self.label = QLabel("Average luma: -", self)
        layout.addWidget(self.label)

        self.api.register_on_destroy(self._on_env_release)  # (1)!

    @override
    def on_current_voutput_changed(self, voutput: VideoOutputProxy, tab_index: int) -> None:
        from_thread(self._schedule_update, self.api.current_frame)

    @override
    def on_current_frame_changed(self, n: int) -> None:
        if not self.api.is_playing:
            from_thread(self._schedule_update, n)

    @override
    def on_playback_stopped(self) -> None:
        self._schedule_update(self.api.current_frame)

    def _on_env_release(self) -> None:
        self._request_id += 1
        self._stats_clips.clear()

    def _schedule_update(self, frame_n: int) -> None:
        assert_main_thread("LumaStatsPlugin._schedule_update")
        if self.api.is_playing:
            return

        self._request_id += 1
        req_id = self._request_id
        env_gen = self.api.generation
        voutput = self.api.current_voutput
        cached_clip = self._stats_clips.get(voutput.vs_index)

        def compute() -> tuple[vs.VideoNode, float]:
            assert_not_main_thread("LumaStatsPlugin.compute")
            if cached_clip is None:
                with self.api.vs_context():  # (2)!
                    stats_clip = voutput.vs_output.clip.std.PlaneStats()
            else:
                stats_clip = cached_clip

            with stats_clip.get_frame(frame_n) as frame:  # (3)!
                return stats_clip, float(frame.props["PlaneStatsAverage"])

        def apply(result: tuple[vs.VideoNode, float]) -> None:
            stats_clip, avg = result
            self._stats_clips[voutput.vs_index] = stats_clip
            self.label.setText(f"Frame {frame_n}: Average luma: {avg:.4f}")

        def on_error(exc: BaseException) -> None:
            self.api.notify(
                f"Failed to compute stats: {exc}",
                NotificationSeverity.ERROR,
                self.display_name,
                key=f"{self.identifier}.error",
            )

        self.api.env_scope.to_thread_named("ComputeLumaStats", compute).then(  # (4)!
            apply,
            on_error,
            on_loop=True,
            owner=self,
            when=lambda: req_id == self._request_id and env_gen == self.api.generation,
            ignore_cancelled=True,
        )


class LumaStatsHooks:
    @hookimpl
    def vsview_register_toolpanel(self) -> type[WidgetPluginBase[Any, Any]]:
        return LumaStatsPlugin
```

1. Clears cached `vs.VideoNode`s and invalidates in-flight requests whenever the workspace reloads or closes.
2. `self.api.vs_context()` activates the workspace's VapourSynth environment before building a new filter node.
3. `vs.VideoFrame`s should be closed deterministically with `with`.
4. `env_scope` ties the task to the VapourSynth environment;
   `on_loop=True, owner=self, when=...` ensures `apply` only runs on the main thread if the widget is still alive
   and the request has not been superseded.

## Custom Video Preview (`PluginGraphicsView`)

If your plugin displays a transformed VapourSynth clip (such as separated planes, an FFT spectrum, or a luma scope),
you can subclass [`PluginGraphicsView`](../../api/developer/index.md#vsview.api.PluginGraphicsView) and override `get_node`.
VSView discovers any `PluginGraphicsView` parented inside your plugin and manages packing, rendering, and playback prefetching automatically.

```python title="invert_view/plugin.py"
from typing import Annotated, Any, override

import vapoursynth as vs
from pydantic import BaseModel
from PySide6.QtWidgets import QVBoxLayout, QWidget

from vsview.api import (
    Checkbox,
    PluginAPI,
    PluginGraphicsView,
    PluginSettings,
    WidgetPluginBase,
    hookimpl,
)


class GlobalSettings(BaseModel):
    invert: Annotated[bool, Checkbox(label="Invert clip", text="Invert pixel values")] = True


class InvertView(PluginGraphicsView):
    def __init__(self, parent: QWidget, api: PluginAPI, settings: PluginSettings[GlobalSettings, None]) -> None:
        super().__init__(parent, api)
        self.settings = settings

    @override
    def get_node(self, clip: vs.VideoNode) -> vs.VideoNode:  # (1)!
        return clip.std.Invert() if self.settings.global_.invert else clip


class InvertViewPlugin(WidgetPluginBase[GlobalSettings]):
    identifier = "myorg_invertview"
    display_name = "Invert View"

    def __init__(self, parent: QWidget, api: PluginAPI) -> None:
        super().__init__(parent, api)
        self.view = InvertView(self, api, self.settings)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.view)

    @override
    def on_global_settings_changed(self, changed: frozenset[str]) -> None:
        self.view.refresh()  # (2)!


class InvertViewHooks:
    @hookimpl
    def vsview_register_toolpanel(self) -> type[WidgetPluginBase[Any, Any]]:
        return InvertViewPlugin
```

1. `get_node` already runs inside the workspace's VapourSynth environment, so no `vs_context()` is needed.
2. `self.view.refresh()` should be called from the main thread when parameters change.
   Calling `refresh()` inside `on_current_voutput_changed` or `on_current_frame_changed` is best avoided, as it causes an infinite loop.

## Playback-Aware Prefetching

If your plugin needs VapourSynth frames **during active playback** (for example, a live scope or real-time analyzer),
you can override `get_playback_nodes` and `on_playback_frame` on [`WidgetPluginBase`](../../api/developer/index.md#vsview.api.WidgetPluginBase).
VSView's `FrameBuffer` prefetches your nodes in parallel with the main clip.

```python
from collections.abc import Mapping
from typing import override

import vapoursynth as vs

from vsview.api import WidgetPluginBase, run_in_loop


class LiveMeterPlugin(WidgetPluginBase):
    identifier = "myorg_livemeter"
    display_name = "Live Meter"

    @override
    def get_playback_nodes(self) -> Mapping[str, vs.VideoNode]:  # (1)!
        with self.api.vs_context():
            return {"stats": self.api.current_voutput.vs_output.clip.std.PlaneStats()}

    @override
    def on_playback_frame(self, n: int, frames: Mapping[str, vs.VideoFrame]) -> None:  # (2)!
        if (frame := frames.get("stats")) is None:
            return
        avg = float(frame.props["PlaneStatsAverage"])
        self._update_meter(n, avg)

    @run_in_loop
    def _update_meter(self, n: int, avg: float) -> None:
        self.label.setText(f"Frame {n}: {avg:.4f}")
```

1. Runs on the **Main** thread when playback starts.
   If your parameters change mid-playback, call `self.api.playback.refresh_nodes()` so `FrameBuffer` re-queries `get_playback_nodes()`.
2. Runs on a **Background** thread during playback instead of `on_current_frame_changed`.
   Every `VideoFrame` in `frames` is closed immediately after `on_playback_frame` returns; extract any values before returning or marshaling to the main thread.

## View Overlays & Pointer Events

The active video canvas is available through [`self.api.current_view`](../../api/developer/index.md#vsview.api.GraphicsViewProxy).
It is best not to cache `self.api.current_view` across tab switches and to query it fresh instead.

```python
from typing import override

from PySide6.QtCore import QRect
from PySide6.QtGui import QMouseEvent

from vsview.api import WidgetPluginBase


class RegionPickerPlugin(WidgetPluginBase):
    identifier = "myorg_regionpicker"
    display_name = "Region Picker"

    def highlight_region(self, rect: QRect) -> None:
        self.api.current_view.add_rect_selection(
            self,
            rect,
            group="roi",
            editable=True,  # (1)!
        )

    @override
    def on_view_mouse_moved(self, event: QMouseEvent) -> None:
        # Map viewport coordinates to source image pixel coordinates
        pixel_pos = self.api.current_view.map_to_image(event.position())
        self.pos_label.setText(f"({pixel_pos.x():.1f}, {pixel_pos.y():.1f})")

    @override
    def on_view_rect_selection_finished(self, group: str, rect: QRect) -> None:
        if group == "roi" and not rect.isEmpty():
            self.roi_label.setText(f"{rect.x()}, {rect.y()} ({rect.width()}x{rect.height()})")

    @override
    def on_frame_displayed(self, n: int) -> None:  # (2)!
        # Runs on the main thread after a seek, once the new frame is on screen
        image = self.api.current_view.image
        ...
```

1. Only one editable rect selection can be active app-wide.
   All rect selections and overlay layers (`set_overlay_layer`) are namespaced to your plugin and optional `group`.
2. `on_frame_displayed` is preferable to `on_current_frame_changed` when reading `self.api.current_view.image` or `pixmap`,
   because `on_current_frame_changed` runs before the new frame is drawn.

## Audio / Video `NodeProcessor`

To transform raw audio or video outputs before playback without adding a UI panel,
you can subclass [`NodeProcessor`](../../api/developer/index.md#vsview.api.NodeProcessor)
and register it via [`vsview_get_audio_processor`](../../api/developer/hooks.md#vsview.app.plugins.specs.vsview_get_audio_processor)
or [`vsview_get_video_processor`](../../api/developer/hooks.md#vsview.app.plugins.specs.vsview_get_video_processor):

```python title="gain_processor/plugin.py"
from typing import Annotated, override

import vapoursynth as vs
from pydantic import BaseModel

from vsview.api import DoubleSpin, NodeProcessor, hookimpl


class GlobalSettings(BaseModel):
    gain_db: Annotated[float, DoubleSpin(label="Gain", min=-24.0, max=24.0, suffix=" dB")] = 0.0


class AudioGainProcessor(NodeProcessor[vs.AudioNode, GlobalSettings]):
    identifier = "myorg_audiogain"
    display_name = "Audio Gain"

    @override
    def prepare(self, node: vs.AudioNode) -> vs.AudioNode:
        return node.std.AudioGain(gain=self.settings.global_.gain_db)


@hookimpl
def vsview_get_audio_processor() -> type[AudioGainProcessor]:
    return AudioGainProcessor
```

!!! note "Single active processor"
    Only one video processor and one audio processor can be active at a time.
    See [Hook Specifications](../../api/developer/hooks.md#processing-hooks) for precedence rules.
