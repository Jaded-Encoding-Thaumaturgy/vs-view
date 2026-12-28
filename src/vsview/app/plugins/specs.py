"""
Plugin hook specifications for vsview.

This module defines the interfaces that plugins should implement to extend the application's functionality.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pluggy

if TYPE_CHECKING:
    from vapoursynth import AudioNode, VideoNode

    from .api import NodeProcessor, WidgetPluginBase
    from .api_wk import PluginBaseWorkspace


hookspec = pluggy.HookspecMarker("vsview")
"""Marker to be used for hook specifications."""

hookimpl = pluggy.HookimplMarker("vsview")
"""Marker to be used for hook implementations."""


# UI Hooks
@hookspec
def vsview_register_tooldock() -> type[WidgetPluginBase[Any, Any]]:
    """
    Hook for registering a tool dock widget.

    Returns:
        A WidgetPluginBase subclass defining a QDockWidget-based tool.
    """
    raise NotImplementedError


@hookspec
def vsview_register_toolpanel() -> type[WidgetPluginBase[Any, Any]]:
    """
    Hook for registering a tool panel widget.

    Returns:
        A WidgetPluginBase subclass defining a panel-based tool.
    """
    raise NotImplementedError


@hookspec(firstresult=True)
def vsview_get_video_processor() -> type[NodeProcessor[VideoNode, Any, Any]]:
    """
    Hook for retrieving a processor for the video streams.

    Returns:
        A NodeProcessor[VideoNode] subclass.
        When several plugins return one, the plugin registered last takes precedence.
    """
    raise NotImplementedError


@hookspec(firstresult=True)
def vsview_get_audio_processor() -> type[NodeProcessor[AudioNode, Any, Any]]:
    """
    Hook for retrieving a processor for the audio streams.

    This hook allows for real-time processing of the raw audio stream before it reaches the output device.

    Note:
        The input is the untouched audio node from the source.
        If downmixing to stereo is required, it is performed automatically on the node returned by this hook.

    Returns:
        A NodeProcessor[AudioNode] subclass.
        A third-party processor takes precedence over the built-in one, so a plugin can replace it.
        When several third-party plugins return one, the plugin registered last takes precedence.
    """
    raise NotImplementedError


@hookspec
def vsview_register_workspace() -> type[PluginBaseWorkspace[Any, Any]]:
    """
    Hook for registering a new workspace.

    Returns:
        A PluginBaseWorkspace subclass.
    """
    raise NotImplementedError
