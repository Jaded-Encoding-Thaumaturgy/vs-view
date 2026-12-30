"""
Pytest hooks and fixtures for `vsview.testing`.

PYTEST_DONT_REWRITE
"""

from __future__ import annotations

import gc
import sys
from collections.abc import Callable, Generator, Sequence
from contextlib import ExitStack, suppress
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from PySide6.QtWidgets import QApplication
    from pytestqt.qtbot import QtBot
    from vsengine.policy import ManagedEnvironment
    from vsengine.pytest import PolicyFactory

    from vsview.vsenv.loop import QtEventLoop

    from ._harness import PluginTestHarness
    from ._isolation import InMemoryKeyring
    from ._tools import FramePropsTestHarness

_gc_managed_key = pytest.StashKey[bool]()
_gc_was_enabled_key = pytest.StashKey[bool]()
_QAPP_CLS_PLUGIN_NAME = "vsview_testing_qapp_cls"


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addini(
        "vsview_vpy_policy",
        help="Register VSView's CustomPolicy via pytest_vpy_policies (default: true).",
        type="bool",
        default=True,
    )
    parser.addini(
        "vsview_manage_gc",
        help="Disable cyclic GC during tests and collect on the main thread at teardown (default: true).",
        type="bool",
        default=True,
    )
    parser.addini(
        "vsview_qt_thread_guard",
        help="Emit QtThreadAffinityWarning on background-thread Qt UI calls under rootpath (default: true).",
        type="bool",
        default=True,
    )
    parser.addini(
        "vsview_qt_thread_guard_paths",
        help="Additional directories to monitor for Qt UI thread-affinity violations.",
        type="paths",
        default=[],
    )


@pytest.hookimpl(trylast=True)
def pytest_configure(config: pytest.Config) -> None:
    if not config.pluginmanager.has_plugin(_QAPP_CLS_PLUGIN_NAME):
        # Register dynamically after pytest11 entrypoints so `-p vsview.testing` overrides pytest-qt's `qapp_cls`.
        config.pluginmanager.register(_make_qapp_cls_plugin(), name=_QAPP_CLS_PLUGIN_NAME)

    manage_gc = bool(config.getini("vsview_manage_gc"))
    config.stash[_gc_managed_key] = manage_gc
    if manage_gc:
        config.stash[_gc_was_enabled_key] = gc.isenabled()
        gc.disable()


def pytest_unconfigure(config: pytest.Config) -> None:
    if config.stash.get(_gc_managed_key, False):
        gc.unfreeze()
        if config.stash.get(_gc_was_enabled_key, True):
            gc.enable()


def pytest_collection_finish(session: pytest.Session) -> None:
    if session.config.stash.get(_gc_managed_key, False):
        # Objects alive after collection persist for the session, so per-test collections skip them.
        gc.collect()
        gc.freeze()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item: pytest.Item) -> Generator[None]:
    """Collect cyclic garbage post-teardown on the main thread to avoid QObject races on worker threads."""
    try:
        return (yield)
    finally:
        if item.config.stash.get(_gc_managed_key, False):
            if gc.isenabled():
                gc.disable()
            gc.collect()


@pytest.hookimpl(trylast=True, optionalhook=True)
def pytest_vpy_policies(config: pytest.Config, item: pytest.Item) -> dict[str, PolicyFactory] | None:
    if not config.getini("vsview_vpy_policy"):
        return None
    from vsview.vsenv import new_policy

    return {"vsview": new_policy}


@pytest.fixture(autouse=True)
def vsview_isolate_settings(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Generator[None]:
    """Sandbox global and local `SettingsManager` paths to a per-test temporary directory."""
    from vsview.app.settings.manager import SettingsManager
    from vsview.app.settings.models import GlobalSettings
    from vsview.app.utils import path_to_hash
    from vsview.types import VPath

    from ._isolation import reset_settings_manager

    settings_root = VPath(tmp_path_factory.mktemp("vsview_settings"))
    fake_dir = VPath(settings_root / "vsview_config")
    fake_config = fake_dir / "global_settings.json"
    monkeypatch.setattr(GlobalSettings, "config_path", fake_dir)
    monkeypatch.setattr(GlobalSettings, "path", fake_config)
    monkeypatch.setattr(GlobalSettings, "path_env", fake_config)
    monkeypatch.setattr(
        SettingsManager,
        "local_settings_path",
        staticmethod(lambda p: settings_root / ".vsjet" / "vsview" / f"{path_to_hash(p)}.json"),
    )

    reset_settings_manager()
    try:
        yield
    finally:
        reset_settings_manager()


@pytest.fixture(autouse=True)
def vsview_secrets() -> Generator[InMemoryKeyring]:
    """Sandbox `SecretsManager` to an in-memory keyring fake and return it for assertions."""
    from ._isolation import sandbox_secrets

    with sandbox_secrets() as fake_keyring:
        yield fake_keyring


@pytest.fixture(autouse=True)
def vsview_isolate_shortcuts() -> Generator[None]:
    """Snapshot and restore `ShortcutManager.definitions` around each test."""
    from ._isolation import isolate_shortcut_definitions

    with isolate_shortcut_definitions():
        yield


@pytest.fixture(autouse=True)
def vsview_protect_test_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent workspace hot-reload eviction from removing already-imported test modules from `sys.modules`."""
    from vsview.app.workspace import utils as workspace_utils

    preexisting = frozenset(name.split(".")[0] for name in sys.modules)
    monkeypatch.setattr(workspace_utils, "NEVER_EVICTED", workspace_utils.NEVER_EVICTED | preexisting)


@pytest.fixture(autouse=True)
def vsview_delete_harnesses() -> Generator[None]:
    """Ensure any `PluginTestHarness` instances created during a test are destroyed and deleted on the main thread."""
    harness_mod = sys.modules.get("vsview.testing._harness")
    preexisting = set(harness_mod.PluginTestHarness.instances) if harness_mod is not None else set()
    try:
        yield
    finally:
        harness_mod = sys.modules.get("vsview.testing._harness")
        if harness_mod is not None:
            from shiboken6 import Shiboken

            from vsview.app.plugins._controller import unregister_controller

            for harness in list(harness_mod.PluginTestHarness.instances):
                if harness in preexisting:
                    continue
                if Shiboken.isValid(harness):
                    with suppress(Exception):
                        harness.destroy()
                    for container in harness._plugin_containers:
                        if Shiboken.isValid(container):
                            container.close()
                        if Shiboken.isValid(container):
                            Shiboken.delete(container)
                    harness._plugin_containers.clear()
                    unregister_controller(harness.api)
                    if Shiboken.isValid(harness):
                        Shiboken.delete(harness)


@pytest.fixture(autouse=True)
def vsview_qt_thread_guard(request: pytest.FixtureRequest) -> Generator[None]:
    """Warn on background-thread Qt UI calls under the test project's rootpath."""
    if not request.config.getini("vsview_qt_thread_guard"):
        yield
        return

    from ._isolation import qt_thread_affinity_guard

    extra_paths = list(request.config.getini("vsview_qt_thread_guard_paths"))
    watch_roots = [request.config.rootpath, *extra_paths]
    with qt_thread_affinity_guard(watch_roots):
        yield


@pytest.fixture
def vsview_event_loop(qapp: QApplication) -> Generator[QtEventLoop]:
    """Provide a `QtEventLoop` bound to `qapp` and registered with `vsengine`, resetting on teardown."""
    from shiboken6 import Shiboken
    from vsengine.loops import NO_LOOP, set_loop

    from vsview.vsenv.loop import QtEventLoop

    loop = QtEventLoop(qapp)
    set_loop(loop)

    with ExitStack() as stack:
        stack.callback(lambda: Shiboken.isValid(loop) and Shiboken.delete(loop))
        stack.callback(set_loop, NO_LOOP)
        stack.callback(loop.wait_for_threads, 5000)
        yield loop


@pytest.fixture
def vsview_harness(
    request: pytest.FixtureRequest,
    qtbot: QtBot,
    tmp_path: Path,
    vsview_event_loop: QtEventLoop,
) -> Generator[PluginTestHarness]:
    """
    Provide a `PluginTestHarness` wired to `qtbot` and `QtEventLoop`.

    Automatically attaches the active VapourSynth environment when the test is marked with `@pytest.mark.vpy(...)`
    (direct `vpy_env` for `initial-core`/`reloaded-core`/`unique-core`, or lazy `vpy_env_factory` for `no-core`),
    and stays VapourSynth-free when unmarked.
    """
    from ._harness import PluginTestHarness

    env: ManagedEnvironment | None = None
    env_factory: Callable[[], ManagedEnvironment] | None = None

    if request.node.get_closest_marker("vpy") is not None:
        stage: str = request.getfixturevalue("vpy_stage")
        if stage in ("initial-core", "reloaded-core", "unique-core"):
            env = request.getfixturevalue("vpy_env")
        elif stage == "no-core":
            env_factory = request.getfixturevalue("vpy_env_factory")

    harness = PluginTestHarness(qtbot, tmp_path, env=env, env_factory=env_factory)
    try:
        yield harness
    finally:
        # Leave container close/deletion and harness deletion to `vsview_delete_harnesses`
        # so `harness.destroy()` and `vsview_event_loop` teardown run while plugin widgets are still alive.
        harness.destroy()


@pytest.fixture
def vsview_frameprops() -> Generator[FramePropsTestHarness]:
    """Provide an isolated `FramePropsTestHarness` for testing `vsview.frameprops` extensions."""
    from ._tools import FramePropsTestHarness

    with FramePropsTestHarness() as harness:
        yield harness


def _make_qapp_cls_plugin() -> ModuleType:
    @pytest.fixture(scope="session")
    def qapp_cls() -> type[QApplication]:
        """Provide the VSView `Application` subclass for the session `qapp` instance."""
        from vsview.app.main import Application

        class TestApplication(Application):
            def __init__(self, arguments: Sequence[str], **kwargs: Any) -> None:
                super().__init__(arguments, no_settings=True, init_subsystems=False, **kwargs)

        return TestApplication

    plugin = ModuleType(_QAPP_CLS_PLUGIN_NAME)
    setattr(plugin, "qapp_cls", qapp_cls)
    return plugin
