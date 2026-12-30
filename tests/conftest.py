from __future__ import annotations

import faulthandler
import importlib.metadata
import logging
import os
import sys
import threading
from collections.abc import Callable, Generator, Mapping, Sequence
from concurrent.futures import Future
from contextlib import suppress
from importlib.metadata import EntryPoint, EntryPoints
from itertools import count
from pathlib import Path
from types import ModuleType
from typing import Any, override
from unittest.mock import MagicMock

import pytest
import vapoursynth as vs
from PySide6.QtCore import QObject, qInstallMessageHandler
from shiboken6 import Shiboken

from vsview.api import Context
from vsview.app.outputs.audio import AudioOutput
from vsview.app.outputs.video import VideoOutput
from vsview.app.packing import Packer
from vsview.app.plugins import specs
from vsview.app.plugins.manager import PluginManager
from vsview.app.settings.manager import SettingsManager
from vsview.testing._isolation import isolate_category_registry as _isolate_category_registry
from vsview.testing._isolation import isolate_formatter_registry as _isolate_formatter_registry
from vsview.testing._isolation import reset_settings_manager
from vsview.testing._outputs import _make_blank_clip

pytest_plugins = ["vsview.testing"]

faulthandler_fd_key = pytest.StashKey[int]()


class MockQObject(QObject):
    """
    Dynamic mock adapter satisfying PySide6 C++ QObject pointer checks.

    Delegates non-Qt attribute lookups, assignments, and method invocations
    to an internal MagicMock while presenting a real QObject identity to PySide6.
    """

    def __init__(self, parent: QObject | None = None, **kwargs: Any) -> None:
        super().__init__(parent)
        super().__setattr__("_mock", MagicMock(**kwargs))

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._mock, name)

    @override
    def __setattr__(self, name: str, value: Any) -> None:
        if name.startswith("_"):
            super().__setattr__(name, value)
        else:
            setattr(self._mock, name, value)
            super().__setattr__(name, value)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self._mock(*args, **kwargs)


def pytest_configure(config: pytest.Config) -> None:
    config.stash[faulthandler_fd_key] = os.dup(sys.stderr.fileno())


def pytest_unconfigure(config: pytest.Config) -> None:
    os.close(config.stash[faulthandler_fd_key])


# Logging Isolation
@pytest.fixture(autouse=True)
def isolate_logging(request: pytest.FixtureRequest) -> Generator[None]:
    """Isolate logging configuration so tests that call setup_logging don't pollute subsequent tests."""
    root_logger = logging.getLogger()
    orig_handlers = root_logger.handlers[:]
    orig_level = root_logger.level

    try:
        yield
    finally:
        # setup_logging points faulthandler at the captured stderr, which is lost when the process crashes
        faulthandler.enable(file=request.config.stash[faulthandler_fd_key])

        for h in root_logger.handlers[:]:
            if h not in orig_handlers:
                root_logger.removeHandler(h)
                with suppress(Exception):
                    h.close()

        root_logger.handlers = orig_handlers[:]
        root_logger.setLevel(orig_level)
        qInstallMessageHandler(None)
        logging.captureWarnings(False)


@pytest.fixture
def fresh_settings_manager() -> Generator[Callable[[], SettingsManager]]:
    """Factory fixture to safely re-instantiate SettingsManager singleton with guaranteed teardown."""
    original: SettingsManager | None = type(SettingsManager)._instances.get(SettingsManager)

    def reinit() -> SettingsManager:
        type(SettingsManager)._instances.pop(SettingsManager, None)
        return SettingsManager()

    try:
        yield reinit
    finally:
        # Restore the original singleton so existing signal connections stay valid
        current: SettingsManager | None = type(SettingsManager)._instances.pop(SettingsManager, None)
        if current is not None and current is not original and Shiboken.isValid(current._signals):
            Shiboken.delete(current._signals)

        if original is not None:
            type(SettingsManager)._instances[SettingsManager] = original
            reset_settings_manager()


@pytest.fixture
def isolate_windows_asyncio(monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    """Bypass TCP loopback self-pipe on Windows so asyncio can run in offline/sandboxed environments."""
    if sys.platform != "win32":
        yield
        return

    import _overlapped
    from asyncio.proactor_events import BaseProactorEventLoop

    def dummy_init(self: Any, proactor: Any) -> None:
        super(BaseProactorEventLoop, self).__init__()
        self._proactor = proactor
        self._selector = proactor
        self._self_reading_future = None
        self._accept_futures = dict[Any, Future[Any]]()
        proactor.set_loop(self)
        self._ssock = MagicMock()
        self._csock = MagicMock()
        self._internal_fds = 0

    def wake_proactor(self: Any) -> None:
        if (iocp := getattr(self._proactor, "_iocp", None)) is not None:
            with suppress(OSError):
                # Non-zero overlapped sentinel (GetQueuedCompletionStatus treats 0 as an error);
                # key=0 avoids CloseHandle in IocpProactor._poll.
                _overlapped.PostQueuedCompletionStatus(iocp, 0, 0, 1)

    monkeypatch.setattr(BaseProactorEventLoop, "__init__", dummy_init)
    monkeypatch.setattr(BaseProactorEventLoop, "_loop_self_reading", lambda self, f=None: None)
    monkeypatch.setattr(BaseProactorEventLoop, "_write_to_self", wake_proactor)
    monkeypatch.setattr(BaseProactorEventLoop, "_close_self_pipe", lambda self: None)
    yield


# Plugin Manager & Hookspecs
@pytest.fixture
def init_plugin_manager() -> Generator[PluginManager]:
    """Initialize a fresh PluginManager singleton and base hookspecs for tests."""
    original: PluginManager | None = type(PluginManager)._instances.pop(PluginManager, None)
    pm = PluginManager()
    pm._entry_points_loaded = True
    if not hasattr(pm.manager.hook, "vsview_get_video_processor"):
        pm.manager.add_hookspecs(specs)
    if pm._load_future is None:
        f = Future[None]()
        f.set_result(None)
        pm._load_future = f
    pm._notifier.notify()
    try:
        yield pm
    finally:
        type(PluginManager)._instances.pop(PluginManager, None)
        if original is not None:
            type(PluginManager)._instances[PluginManager] = original


class _LoadedEntryPoint(EntryPoint):
    # pyrefly: ignore[uninitialized-instance-variable]
    _target: Any

    def __init__(self, name: str, value: str, group: str, target: Any) -> None:
        super().__init__(name, value, group)
        vars(self)["_target"] = target

    @override
    def load(self) -> Any:
        return self._target


@pytest.fixture
def fake_entry_points(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[str, Mapping[str, Any] | Sequence[EntryPoint]], None]:
    """
    Replace installed entry points for selected groups.

    Entries may be a sequence of ``EntryPoint`` instances, or a mapping of names to
    ``EntryPoint`` instances, dotted import strings (loaded normally), or objects returned directly by ``load()``.
    """
    fakes = dict[str, EntryPoints]()
    real_entry_points = importlib.metadata.entry_points

    def entry_points(**params: Any) -> EntryPoints:
        if (group := params.get("group")) in fakes:
            return fakes[group]
        return real_entry_points(**params)

    monkeypatch.setattr(importlib.metadata, "entry_points", entry_points)

    def set_group(group: str, entries: Mapping[str, Any] | Sequence[EntryPoint]) -> None:
        if not isinstance(entries, Mapping):
            fakes[group] = EntryPoints(entries)
            return

        eps = [
            entry
            if isinstance(entry, EntryPoint)
            else EntryPoint(name=name, value=entry, group=group)
            if isinstance(entry, str)
            else _LoadedEntryPoint(name=name, value=f"test:{name}", group=group, target=entry)
            for name, entry in entries.items()
        ]
        fakes[group] = EntryPoints(eps)

    return set_group


@pytest.fixture
def entry_point_target(monkeypatch: pytest.MonkeyPatch) -> Callable[[object], str]:
    """Return an entry point value (`module:attr`) that loads the given object."""
    module = ModuleType("vsview_test_entry_point_targets")
    monkeypatch.setitem(sys.modules, module.__name__, module)
    counter = count()

    def target(obj: object) -> str:
        attr = f"target_{next(counter)}"
        setattr(module, attr, obj)
        return f"{module.__name__}:{attr}"

    return target


@pytest.fixture
def mock_api() -> MagicMock:
    """Mock PluginAPI instance with common default attributes."""
    api = MagicMock()
    api.busy = False
    api.blocker.return_value.__enter__.return_value = None
    api.vs_context.return_value.__enter__.return_value = None
    return api


@pytest.fixture
def mock_qobject() -> MockQObject:
    """Dynamic MockQObject adapter satisfying PySide6 C++ QObject checks."""
    return MockQObject()


@pytest.fixture
def mock_qobject_factory() -> Callable[..., MockQObject]:
    """Factory creating dynamic MockQObject adapters."""
    return MockQObject


@pytest.fixture
def vsview_context(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Context]:
    """
    Factory that runs the test inside a fake VSView script.

    Keyword arguments replace `Context` fields; the other fields get no-op defaults.
    """

    def install(**fields: Any) -> Context:
        ctx = Context(
            reload_count=0,
            is_reload=False,
            persistent_state={},
            on_workspace_destroy=lambda *_, **__: None,
            on_unload=lambda *_, **__: None,
            add_script_scene=lambda _: None,
            output_metadata={},
        )._replace(**fields)
        mod = ModuleType("__vsview__")
        setattr(mod, "__vsview_context__", ctx)
        monkeypatch.setitem(sys.modules, "__vsview__", mod)
        return ctx

    return install


# VapourSynth & Environment Fixtures
@pytest.fixture
def sample_video_clip() -> vs.VideoNode:
    """Standard 64x64 10-frame RGB24 BlankClip for video output tests."""
    return vs.core.std.BlankClip(format=vs.RGB24, width=64, height=64, length=10)


@pytest.fixture
def sample_audio_node() -> vs.AudioNode:
    """Standard 10000-sample BlankAudio for audio output tests."""
    return vs.core.std.BlankAudio(length=10000)


@pytest.fixture
def create_test_video_output() -> Callable[[int], VideoOutput]:
    """Factory fixture to create a valid packed VideoOutput with bt709 properties."""

    def create(num_frames: int = 100) -> VideoOutput:
        clip = _make_blank_clip(num_frames=num_frames)
        packer = Packer()
        voutput = VideoOutput(vs.VideoOutputTuple(clip, None, 0), 0, packer)
        voutput.prepared_clip = packer.pack_clip(clip, None)
        return voutput

    return create


@pytest.fixture
def create_test_audio_output() -> Callable[[int], AudioOutput]:
    """Factory fixture to create a valid AudioOutput."""

    def create(num_frames: int = 100) -> AudioOutput:
        clip = vs.core.std.BlankAudio(length=num_frames)
        voutput = AudioOutput(clip, 0)
        voutput.prepared_audio = clip
        return voutput

    return create


class FakeAudioSink:
    """Stands in for `AudioSink` so no audio device is opened. Records each call with the calling thread."""

    def __init__(self, fmt: Any) -> None:
        self.ready = False
        self.calls = list[tuple[str, str]]()
        self.written = list[bytes]()

    @property
    def io(self) -> FakeAudioSink:
        if not self.ready:
            raise RuntimeError("Device not ready")
        return self

    def setVolume(self, volume: float) -> None:
        return None

    def bytesFree(self) -> int:
        return 1 << 30

    def deleteLater(self) -> None:
        self._record("deleteLater")

    def setup(self, buffer_size: int, volume: float) -> None:
        self.ready = True
        self._record("setup")

    def write(self, data: bytes) -> None:
        self.written.append(data)

    def stop(self) -> None:
        self.ready = False
        self._record("stop")

    def reset(self) -> None:
        self.ready = False
        self._record("reset")

    def _record(self, name: str) -> None:
        self.calls.append((name, threading.current_thread().name))


@pytest.fixture
def fake_audio_sinks(monkeypatch: pytest.MonkeyPatch) -> list[FakeAudioSink]:
    """Replace the audio device with `FakeAudioSink`. Returns every sink created, in order."""
    created = list[FakeAudioSink]()

    def create(fmt: Any) -> FakeAudioSink:
        created.append(sink := FakeAudioSink(fmt))
        return sink

    monkeypatch.setattr("vsview.app.outputs.audio.AudioSink", create)
    return created


@pytest.fixture
def fixture_video_file() -> Path:
    """Path to the real video fixture tests/fixtures/鬼滅のRICKROLL.mp4."""
    video_path = Path(__file__).parent / "fixtures" / "鬼滅のRICKROLL.mp4"
    if not video_path.is_file():
        pytest.skip(f"Fixture video not found: {video_path}")
    return video_path


# Formatter Registry Isolation
@pytest.fixture
def isolate_formatter_registry() -> Generator[None]:
    """Isolate FormatterRegistry singleton between tests."""
    with _isolate_formatter_registry():
        yield


# Category Registry Isolation
@pytest.fixture
def isolate_category_registry() -> Generator[None]:
    """Isolate CategoryRegistry singleton between tests."""
    with _isolate_category_registry():
        yield
