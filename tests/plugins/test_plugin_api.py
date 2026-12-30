from __future__ import annotations

import threading
from datetime import timedelta

import pytest
from pytestqt.qtbot import QtBot

from vsview.app.settings import SettingsManager
from vsview.app.workspace import PythonScriptWorkspace
from vsview.testing import PluginTestHarness, make_video_output
from vsview.types import Frame
from vsview.vsenv.loop import QtEventLoop

pytestmark = [pytest.mark.unit, pytest.mark.qt, pytest.mark.vpy("no-core")]


@pytest.fixture
def harness(vsview_harness: PluginTestHarness) -> PluginTestHarness:
    with vsview_harness.vs_context():
        vsview_harness.set_voutput(make_video_output(num_frames=100))
    return vsview_harness


def test_settings_snapshot_shows_app_settings_without_plugin_settings(harness: PluginTestHarness) -> None:
    assert harness.file_path is not None
    SettingsManager.global_settings.playback.buffer_size = 42
    SettingsManager.get_local_settings(harness.file_path).last_frame = 7

    settings = harness.api.settings

    assert settings.global_.playback.buffer_size == 42
    assert settings.local_.last_frame == 7
    assert hasattr(settings.global_, "plugins") is False
    assert hasattr(settings.local_, "plugins") is False


@pytest.mark.parametrize(("seconds", "expected"), [(0.0, 0), (1.0, 24), (2.5, 60)])
def test_video_output_proxy_converts_time_to_frame(harness: PluginTestHarness, seconds: float, expected: int) -> None:
    assert harness.current_voutput.time_to_frame(timedelta(seconds=seconds)) == Frame(expected)


def test_plugin_api_task_scopes_nest_under_workspace_scopes(qtbot: QtBot, vsview_event_loop: QtEventLoop) -> None:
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
