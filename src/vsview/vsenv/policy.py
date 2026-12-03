from __future__ import annotations

from collections.abc import Callable
from logging import DEBUG, ERROR, FATAL, INFO, WARNING, getLogger
from typing import override

from jetpytools import fallback
from vapoursynth import (
    DISABLE_LIBRARY_UNLOADING,
    ENABLE_GRAPH_INSPECTION,
    CoreCreationFlags,
    EnvironmentData,
    MessageType,
    VideoOutputTuple,
    has_policy,
)
from vapoursynth import clear_outputs as vs_clear_outputs
from vsengine.policy import ManagedEnvironment, Policy, ThreadLocalStore
from vsengine.vpy import Script

DEFAULT_FLAGS = ENABLE_GRAPH_INSPECTION | DISABLE_LIBRARY_UNLOADING

_policy: CustomPolicy | None = None
_logger = getLogger(__name__)


class CustomPolicy(Policy):
    @override
    def register(self) -> None:
        global _policy
        super().register()
        _policy = self

    @override
    def unregister(self) -> None:
        global _policy
        super().unregister()
        if _policy is self:
            _policy = None

    @override
    def new_environment(
        self,
        flags_creation: int | None = None,
        logger: bool | Callable[[int, str], None] | None = None,
    ) -> ManagedEnvironment:
        if callable(logger) or callable(self._logger):
            raise NotImplementedError

        _logger.debug("Creating new VS environment")
        data = self.api.create_environment(fallback(flags_creation, self.flags_creation))
        _logger.debug("Wrapping VapourSynth environment %r", data)
        env = self.api.wrap_environment(data)

        if logger:
            _logger.debug("Creating log handler for environment %r", data)
            self.api.set_logger(data, get_vs_log_handler(data))

        menv = ManagedEnvironment(env, data, self)
        _logger.debug("Successfully created new environment %r", data)
        return menv


def new_policy(flags: CoreCreationFlags = DEFAULT_FLAGS) -> CustomPolicy:
    """Create an unregistered policy. Registering it makes it the policy of `get_policy`."""
    return CustomPolicy(ThreadLocalStore(), flags)


def get_policy(flags: CoreCreationFlags = DEFAULT_FLAGS) -> CustomPolicy:
    if _policy is not None:
        return _policy

    if has_policy():
        raise RuntimeError("A Policy already exists")

    policy = new_policy(flags)
    policy.register()
    return policy


def unregister_policy() -> None:
    global _policy
    if _policy is not None:
        if _policy.is_registered:
            _policy.unregister()
        _policy = None


def create_environment(*, set_logger: bool = True) -> ManagedEnvironment:
    env = get_policy().new_environment(logger=set_logger)
    env.core.timings.enabled = True
    return env


def unset_environment() -> None:
    """Unset the current environment in the global policy."""
    # Since we're not storing the previous environments when switching workspaces,
    # when creating a new environment, it would result in vsengine trying to restore
    # the old environment reference from the store, resolving to a dead object.
    # Setting the current environment to None here ensures to remove it from the store.
    if _policy is not None:
        _policy.managed.set_environment(None)


def clear_environment(
    env: Script[ManagedEnvironment] | ManagedEnvironment,
    *,
    clear_caches: bool = False,
    clear_outputs: bool = False,
) -> None:
    _logger.debug("Clearing VS environment")

    unset_environment()

    menv = env.environment if not isinstance(env, ManagedEnvironment) else env

    if menv.disposed:
        _logger.debug("VS environment already disposed, skipping clear")
        env.dispose()
        return

    if not menv.vs_environment.alive:
        _logger.debug("VS environment not alive, skipping clear")
        env.dispose()
        return

    if clear_caches or clear_outputs:
        _logger.debug("Clearing VS environment caches")

    try:
        with menv.use():
            if clear_outputs:
                vs_clear_outputs()
            if clear_caches:
                for node in menv.outputs.values():
                    if isinstance(node, VideoOutputTuple):
                        node.clip.clear_cache()
                    else:
                        node.clear_cache()
            menv.core.clear_cache()
    finally:
        env.dispose()

    _logger.debug("VS environment cleared and deleted")


vs_log_lvl_logging_map = {
    MessageType.MESSAGE_TYPE_DEBUG: DEBUG,
    MessageType.MESSAGE_TYPE_INFORMATION: INFO,
    MessageType.MESSAGE_TYPE_WARNING: WARNING,
    MessageType.MESSAGE_TYPE_CRITICAL: ERROR,
    MessageType.MESSAGE_TYPE_FATAL: FATAL,
}


def get_vs_log_handler(data: EnvironmentData) -> Callable[[int, str], None]:
    vslogger = getLogger("vapoursynth")

    def vs_log_handler(mt: int, msg: str) -> None:
        vslogger.log(DEBUG - 1, "vs logger called from %r", data, stacklevel=2)
        vslogger.log(
            vs_log_lvl_logging_map[MessageType(mt)],
            msg,
            exc_info=mt >= MessageType.MESSAGE_TYPE_CRITICAL,
            stacklevel=2,
        )

    return vs_log_handler
