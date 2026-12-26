from collections.abc import Callable, Sequence
from concurrent.futures import Future, wait
from logging import getLogger
from threading import Lock
from typing import Any, ClassVar, final, override

from jetpytools import CustomTypeError
from PySide6.QtCore import QObject
from PySide6.QtWidgets import QFrame, QMainWindow, QVBoxLayout, QWidget
from vapoursynth import AudioNode, VideoOutputTuple
from vsengine import UnifiedFuture
from vsengine.loops import get_loop
from vsengine.policy import ManagedEnvironment
from vsengine.vpy import Script

from ...assets import IconName
from ...vsenv import QtEventLoop, TaskLane, TaskScope, clear_environment, create_environment, is_main_thread
from ..plugins.exceptions import NoEnvironmentError
from ..settings import SettingsManager
from ..settings.models import GlobalSettings
from ..utils import Disposable
from .callbacks import CallbackHandle, CallbackRegistry
from .lifecycle import WorkspaceLifecycle

logger = getLogger(__name__)


class BaseWorkspace(QMainWindow):
    """Base class for all workspaces."""

    title: ClassVar[str]
    """The display title for this workspace type."""

    icon: ClassVar[IconName]
    """The icon for this workspace type."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        self._central_widget = QFrame(self)
        self._central_widget.setFrameStyle(QFrame.Shape.StyledPanel | QFrame.Shadow.Sunken)
        self.setCentralWidget(self._central_widget)

        self.current_layout = QVBoxLayout(self._central_widget)
        self.current_layout.setContentsMargins(0, 0, 0, 0)

        self.lifecycle = WorkspaceLifecycle()
        self._task_scope = TaskScope(f"workspace:{type(self).__name__}")
        self._env_scope = self._task_scope.child("env")
        self._ui_scope = self._task_scope.child("ui")
        self._env_lock = Lock()
        self._env: ManagedEnvironment | None = None
        self._destroy_callbacks = CallbackRegistry()
        self._disposals_lock = Lock()
        self._pending_disposals = set[UnifiedFuture[None]]()

    @property
    def loop(self) -> QtEventLoop:
        """Return the global event loop."""
        if not isinstance(loop := get_loop(), QtEventLoop):
            raise CustomTypeError("The current running loop isn't QtEventLoop")
        return loop

    @property
    def task_scope(self) -> TaskScope:
        """Root task scope for this workspace (covers both environment and UI tasks)."""
        return self._task_scope

    @property
    def env_scope(self) -> TaskScope:
        """Task scope for background tasks that use this workspace's VapourSynth environment."""
        return self._env_scope

    @property
    def ui_scope(self) -> TaskScope:
        """Task scope for workspace-lifetime background tasks that do not use the VapourSynth environment."""
        return self._ui_scope

    @property
    def env(self) -> ManagedEnvironment:
        """
        Return the managed VapourSynth environment of this workspace.
        Only `prepare_environment` creates it.

        Raises:
            NoEnvironmentError: The workspace holds no environment.
                For a loader workspace: nothing is loaded, the last load failed,
                a reload is between two environments, or the workspace is closing.
        """
        with self._env_lock:
            env = self._env
        if env is None or env.disposed:
            raise NoEnvironmentError(f"{type(self).__name__} holds no VapourSynth environment")
        return env

    @property
    def outputs(self) -> dict[int, VideoOutputTuple | AudioNode]:
        """Return a copy of all outputs in the environment."""
        return self.env.outputs.copy()

    @property
    def video_outputs(self) -> dict[int, VideoOutputTuple]:
        """Return a dictionary of video outputs."""
        return {k: v for k, v in self.env.outputs.items() if isinstance(v, VideoOutputTuple)}

    @property
    def audio_outputs(self) -> dict[int, AudioNode]:
        """Return a dictionary of audio outputs."""
        return {k: v for k, v in self.env.outputs.items() if isinstance(v, AudioNode)}

    @property
    def global_settings(self) -> GlobalSettings:
        """Return the global settings for this workspace."""
        return SettingsManager.global_settings

    @override
    def deleteLater(self) -> None:
        self.teardown()
        super().deleteLater()

    def new_environment(self) -> ManagedEnvironment:
        """Create a new VapourSynth environment for this workspace. Subclasses may override it."""
        return create_environment()

    def prepare_environment(self) -> ManagedEnvironment:
        """
        Return the environment of this workspace, and create it when the workspace holds none.

        A loader workspace calls it before `loader`.

        Raises:
            NoEnvironmentError: The workspace is closing.
        """
        with self._env_lock:
            if self.lifecycle.closing:
                raise NoEnvironmentError(f"{type(self).__name__} is closing and creates no VapourSynth environment")

            if (env := self._env) is not None and not env.disposed:
                return env

        created = self.new_environment()

        with self._env_lock:
            if self.lifecycle.closing:
                orphan: ManagedEnvironment | None = created
                result: ManagedEnvironment | None = None
            elif (existing := self._env) is not None and not existing.disposed:
                orphan = created
                result = existing
            else:
                self._env = created
                orphan = None
                result = created

        if orphan is not None:
            if is_main_thread():
                self.loop.to_thread_in_lane(TaskLane.CLEANUP, None, "DiscardOrphanEnv", clear_environment, orphan)
            else:
                clear_environment(orphan)

        if result is None:
            raise NoEnvironmentError(f"{type(self).__name__} is closing and creates no VapourSynth environment")

        return result

    def pending_disposals_future(self, *, timeout: float | None = None) -> UnifiedFuture[None]:
        """Return a future that completes once all currently queued environment disposals finish."""
        with self._disposals_lock:
            pending = [f for f in self._pending_disposals if not f.done()]

        if not pending:
            return UnifiedFuture.resolve(None)

        def wait_disposals() -> None:
            futs = wait(pending, timeout=timeout)
            if futs.not_done:
                logger.warning("Timed out waiting for %d pending environment disposal(s)", len(futs.not_done))

        return self.loop.to_thread_in_lane(TaskLane.WAITER, None, "WaitEnvironmentDisposals", wait_disposals)

    def clear_env_cache_if_alive(self) -> None:
        """Clear the VapourSynth core cache if the workspace holds a live environment and is not closing."""
        with self._env_lock:
            if self.lifecycle.closing:
                return
            env = self._env
        if env is not None and not env.disposed and env.vs_environment.alive:
            logger.debug("Leaving environment %r", env._data)
            env.core.clear_cache()

    def register_on_destroy[**P](self, cb: Callable[P, Any], *args: P.args, **kwargs: P.kwargs) -> CallbackHandle:
        """
        Register a callback to run once, when this workspace closes.

        Registering the same callable with the same arguments again is ignored,
        unless an argument cannot be hashed.
        The callbacks run on the GUI thread, in LIFO order, once the workspace has dropped its environment..
        """
        return self._destroy_callbacks.add(cb, *args, **kwargs)

    def unregister_on_destroy[**P, R](self, cb: Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> bool:
        """
        Unregister a callback registered with `register_on_destroy` and the same arguments.

        Returns:
            True when the callback was registered or False when an argument cannot be hashed.
        """
        return self._destroy_callbacks.remove(cb, *args, **kwargs)

    def on_teardown_started(self) -> None:
        """
        Lifecycle hook called first in the teardown, before playback stops and the workspace's tasks end.

        Stop timers and save state here. Subclasses must call `super()`.
        """

    def on_teardown_finished(self) -> None:
        """
        Lifecycle hook called last in the teardown, once the workspace has dropped its environment..

        Subclasses must call `super()`.
        """

    def on_connected(self) -> None:
        """Lifecycle hook called when this workspace is activated and brought into focus."""

    def on_disconnected(self) -> None:
        """Lifecycle hook called when this workspace is deactivated or removed from focus."""

    def confirm_close(self) -> bool:
        """Confirm if workspace can be closed. Returns True to proceed, False to cancel."""
        return True

    def release_environment(self, *, strict: bool = True, timeout: float | None = None) -> UnifiedFuture[None]:
        """
        Release what this workspace built from its environment, then dispose the environment.

        - When `strict` is True, waits for any pending release futures on the calling thread
          and raises if the environment is not disposed immediately.
        - When `strict` is False, disposal is deferred off the calling thread until those futures complete.
        """
        pending = self._release_content()

        if not strict:
            return self._dispose_environment(after=pending, timeout=timeout)

        if pending:
            futs = wait(pending, timeout=timeout)
            if futs.not_done:
                logger.warning(
                    "Timed out waiting for %d release future(s) before disposing the environment",
                    len(futs.not_done),
                )
        fut = self._dispose_environment()
        if not fut.done():
            raise RuntimeError("Environment isn't disposed yet")
        return fut

    @final
    def teardown(self) -> UnifiedFuture[None]:
        """
        Release everything this workspace holds: its tasks, its environment and its destroy callbacks.

        It runs once, and `deleteLater` calls it too.
        Subclasses override `on_teardown_started` and `on_teardown_finished` instead.

        Returns:
            A future that is done once the environment is disposed.
            When tasks of this workspace still run, the environment is disposed after they end,
            on a background thread. Otherwise, the future is already done.
        """
        if self.lifecycle.begin_close() is None:
            return UnifiedFuture.resolve(None)

        logger.debug("%s teardown started", type(self).__name__)

        self.on_teardown_started()
        still_running = [*self._finish_tasks(), *self._release_content()]
        disposal = self._dispose_environment(after=still_running)
        self._destroy_callbacks.run_callbacks(self, take_all=True, reverse=True)

        for child in self.findChildren(QObject):
            if isinstance(child, Disposable):
                child.dispose()

        self.on_teardown_finished()
        self.lifecycle.mark_closed()

        return disposal

    def _finish_tasks(self) -> Sequence[Future[Any]]:
        """Stop the workspace's work, and return the tasks that are still running afterwards."""
        return []

    def _release_content(self) -> Sequence[Future[Any]]:
        """
        Release what this workspace built from its environment, right before the environment is disposed.

        Returns any futures that should finish before the environment is disposed.

        Subclasses must call `super()` and include its returned futures.
        """
        return ()

    def _dispose_environment(
        self, after: Sequence[Future[Any]] = (), *, timeout: float | None = None
    ) -> UnifiedFuture[None]:
        """
        Dispose the environment, or only once every task in `after` has ended.

        Returns:
            A future that is done once the environment is disposed.
            It is already done when the environment was disposed at once or there was none.
        """
        with self._disposals_lock:
            pending_disposals = [f for f in self._pending_disposals if not f.done()]

        target = self._take_environment()
        wait_targets = [*after, *pending_disposals]

        def dispose_target(item: ManagedEnvironment | Script[ManagedEnvironment]) -> None:
            self._before_disposal(item.environment if not isinstance(item, ManagedEnvironment) else item)
            clear_environment(item)

        def dispose() -> None:
            if wait_targets:
                futs = wait(wait_targets, timeout=timeout)
                if futs.not_done:
                    logger.warning(
                        "Timed out waiting for %d release future(s) before disposing the environment",
                        len(futs.not_done),
                    )
            if target is not None:
                dispose_target(target)
            elif (late_target := self._take_environment()) is not None:
                dispose_target(late_target)

        if not wait_targets or all(f.done() for f in wait_targets):
            if target is None and (target := self._take_environment()) is None:
                return UnifiedFuture.resolve(None)
            dispose_target(target)
            return UnifiedFuture.resolve(None)

        # Disposing a script waits on the lock its still-running body holds, so it must not block the GUI thread.
        logger.debug("Disposing the environment after %d running task(s) end", len(wait_targets))
        fut = self.loop.to_thread_in_lane(TaskLane.WAITER, None, "ReleaseEnvironment", dispose)

        def discard_disposal(_: object) -> None:
            with self._disposals_lock:
                self._pending_disposals.discard(fut)

        with self._disposals_lock:
            self._pending_disposals.add(fut)
        fut.add_done_callback(discard_disposal)
        return fut

    def _take_environment(self) -> ManagedEnvironment | Script[ManagedEnvironment] | None:
        with self._env_lock:
            env, self._env = self._env, None
            return env

    def _before_disposal(self, env: ManagedEnvironment) -> None:
        """Run on the background thread, after the remaining tasks ended and right before `env` is disposed."""
