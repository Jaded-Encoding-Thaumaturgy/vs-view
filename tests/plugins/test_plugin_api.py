from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import timedelta

import pytest
from pytestqt.qtbot import QtBot
from vsengine import ManagedEnvironment

from tests.harness import HarnessPluginController
from vsview.app.outputs.video import VideoOutput
from vsview.app.settings import SettingsManager
from vsview.app.tools.cropping.plugin import RegionSelectorPlugin
from vsview.app.workspace import PythonScriptWorkspace
from vsview.types import Frame
from vsview.vsenv.loop import QtEventLoop

pytestmark = [pytest.mark.unit, pytest.mark.qt, pytest.mark.vpy("no-core")]


@pytest.fixture
def harness(
    plugin_controller: HarnessPluginController,
    vpy_env_factory: Callable[[], ManagedEnvironment],
    create_test_video_output: Callable[[int], VideoOutput],
) -> HarnessPluginController:
    plugin_controller.env = vpy_env_factory()
    with plugin_controller.env.use():
        plugin_controller.set_current_voutput(create_test_video_output(100))
    return plugin_controller


def test_settings_snapshot_shows_app_settings_without_plugin_settings(harness: HarnessPluginController) -> None:
    assert harness.file_path is not None
    SettingsManager.global_settings.playback.buffer_size = 42
    SettingsManager.get_local_settings(harness.file_path).last_frame = 7

    settings = harness.api.settings

    assert settings.global_.playback.buffer_size == 42
    assert settings.local_.last_frame == 7
    assert hasattr(settings.global_, "plugins") is False
    assert hasattr(settings.local_, "plugins") is False


@pytest.mark.parametrize(
    ("scope", "match"),
    [("unsupported_scope", "Invalid settings scope"), ("local", "no local_settings_model")],
)
def test_update_settings_rejects_a_scope_the_plugin_cannot_store(
    qt_event_loop: QtEventLoop, harness: HarnessPluginController, scope: str, match: str
) -> None:
    plugin = harness.create_plugin(RegionSelectorPlugin)

    with pytest.raises(ValueError, match=match):
        harness.update_settings(plugin, scope)


@pytest.mark.parametrize(("seconds", "expected"), [(0.0, 0), (1.0, 24), (2.5, 60)])
def test_video_output_proxy_converts_time_to_frame(
    harness: HarnessPluginController, seconds: float, expected: int
) -> None:
    assert harness.current_voutput.time_to_frame(timedelta(seconds=seconds)) == Frame(expected)


def test_plugin_api_task_scopes_nest_under_workspace_scopes(qtbot: QtBot, qt_event_loop: QtEventLoop) -> None:
    ws = PythonScriptWorkspace()
    qtbot.addWidget(ws)
    api = ws.plugin_controller.api

    env_started = threading.Event()
    ui_started = threading.Event()
    release = threading.Event()

    def hold(started: threading.Event) -> None:
        started.set()
        release.wait(5.0)

    env_child = api.env_scope.child("test.env")
    env_fut = env_child.to_thread_named("PluginEnvTask", hold, env_started)
    ui_fut = api.ui_scope.to_thread_named("PluginUiTask", hold, ui_started)
    try:
        assert env_started.wait(2.0)
        assert ui_started.wait(2.0)
        assert [t.name for t in ws.env_scope.pending_tasks()] == ["PluginEnvTask"]
        assert [t.name for t in ws.ui_scope.pending_tasks()] == ["PluginUiTask"]
        assert {t.name for t in ws.task_scope.pending_tasks()} == {"PluginEnvTask", "PluginUiTask"}
    finally:
        release.set()

    assert ws.task_scope.wait(timeout_ms=2000) == 0
    assert env_fut.done()
    assert ui_fut.done()
