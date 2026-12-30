"""
Pytest testing plugin and public test helpers for VSView plugins.

Enable in a plugin test suite via `pytest_plugins = ["vsview.testing"]` in the root `conftest.py`,
or by passing `-p vsview.testing` to `pytest`.

PYTEST_DONT_REWRITE
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ._harness import PluginTestHarness
    from ._isolation import InMemoryKeyring, QtThreadAffinityWarning
    from ._outputs import make_audio_output, make_video_output
    from ._proxies import (
        HarnessGraphicsViewProxy,
        HarnessPlaybackProxy,
        HarnessTimelineProxy,
        HarnessViewportProxy,
        TimelineNotch,
    )
    from ._tools import FramePropsTestHarness, run_scening_parser, run_scening_serializer
    from ._validation import (
        assert_valid_frameprops_module,
        assert_valid_plugin,
        assert_valid_plugin_module,
        assert_valid_scening_module,
    )

pytest_plugins = ["vsview.testing._plugin"]

__all__ = [
    "FramePropsTestHarness",
    "HarnessGraphicsViewProxy",
    "HarnessPlaybackProxy",
    "HarnessTimelineProxy",
    "HarnessViewportProxy",
    "InMemoryKeyring",
    "PluginTestHarness",
    "QtThreadAffinityWarning",
    "TimelineNotch",
    "assert_valid_frameprops_module",
    "assert_valid_plugin",
    "assert_valid_plugin_module",
    "assert_valid_scening_module",
    "make_audio_output",
    "make_video_output",
    "run_scening_parser",
    "run_scening_serializer",
]


def __getattr__(name: str) -> Any:
    if (module_name := _LAZY_EXPORTS.get(name)) is not None:
        module = importlib.import_module(module_name, __name__)
        value = getattr(module, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


_LAZY_EXPORTS = {
    "FramePropsTestHarness": "._tools",
    "HarnessGraphicsViewProxy": "._proxies",
    "HarnessPlaybackProxy": "._proxies",
    "HarnessTimelineProxy": "._proxies",
    "HarnessViewportProxy": "._proxies",
    "InMemoryKeyring": "._isolation",
    "PluginTestHarness": "._harness",
    "QtThreadAffinityWarning": "._isolation",
    "TimelineNotch": "._proxies",
    "assert_valid_frameprops_module": "._validation",
    "assert_valid_plugin": "._validation",
    "assert_valid_plugin_module": "._validation",
    "assert_valid_scening_module": "._validation",
    "make_audio_output": "._outputs",
    "make_video_output": "._outputs",
    "run_scening_parser": "._tools",
    "run_scening_serializer": "._tools",
}
