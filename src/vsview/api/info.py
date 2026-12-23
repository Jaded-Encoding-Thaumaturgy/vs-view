from __future__ import annotations

import sys
from collections.abc import Callable, MutableMapping
from typing import TYPE_CHECKING, Any, NamedTuple, Self

if TYPE_CHECKING:
    from ..app.outputs import AudioMetadata, VideoMetadata
    from .scening import ScriptScene


def is_preview() -> bool:
    """Check if the current script is running in a preview environment (VSView only)."""
    return bool(sys.modules.get("__vsview__"))


class Context(NamedTuple):
    """Internal context injected into scripts running inside VSView."""

    reload_count: int
    is_reload: bool
    persistent_state: MutableMapping[Any, Any]
    on_workspace_destroy: Callable[..., Any]
    on_unload: Callable[..., Any]
    add_script_scene: Callable[[ScriptScene], Any]
    output_metadata: MutableMapping[int, VideoMetadata | AudioMetadata]

    @classmethod
    def get(cls) -> Self | None:
        """Get the VSView context, or None if outside VSView."""
        return getattr(mod, "__vsview_context__", None) if (mod := sys.modules.get("__vsview__")) is not None else None


def register_on_workspace_destroy[**P, R](cb: Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> Callable[P, R]:
    """
    Register a callback to run once when the workspace closes (ignored on reload).

    Use for resources persisting across reloads (e.g., via `get_cached`).
    Duplicate registrations with identical arguments are ignored, when all arguments can be hashed.

    Note:
        Functions defined inside the script create new objects on each reload
        and will execute with cleared globals at close.
        Use `register_on_unload` for per-run resources instead.

    Args:
        cb: Callable to invoke on workspace close.
        *args: Positional arguments forwarded to `cb`.
        **kwargs: Keyword arguments forwarded to `cb`.

    Returns:
        The registered callback (allows use as a decorator).
    """
    if (ctx := Context.get()) is not None:
        ctx.on_workspace_destroy(cb, *args, **kwargs)
    return cb


def register_on_unload[**P, R](cb: Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> Callable[P, R]:
    """
    Register a one-time callback to run when the current script run is released
    (before the next reload or on workspace close).

    Use for resources created fresh on each run. The callback is removed after execution.

    Args:
        cb: Callable to invoke on release.
        *args: Positional arguments forwarded to `cb`.
        **kwargs: Keyword arguments forwarded to `cb`.

    Returns:
        The registered callback (allows use as a decorator).
    """
    if (ctx := Context.get()) is not None:
        ctx.on_unload(cb, *args, **kwargs)
    return cb


def is_reload() -> bool | None:
    """
    Check if the current script run is a reload inside VSView.
    """
    return ctx.is_reload if (ctx := Context.get()) is not None else None


def get_reload_count() -> int | None:
    """
    Return how many times the current script has been reloaded in VSView
    (0 if initial load or None outside preview).
    """
    return ctx.reload_count if (ctx := Context.get()) is not None else None


def get_state() -> MutableMapping[Any, Any] | None:
    """
    Return the persistent state dictionary shared across script reloads, or None if outside VSView.

    Note:
        Objects stored in this dictionary survive script reloads within the same workspace.

        - DO NOT store VapourSynth clips, frames, or script closures capturing 'globals()'.
        - DO store heavy external resources (e.g. PyTorch models, ONNX sessions, lookup tables).
    """
    return ctx.persistent_state if (ctx := Context.get()) is not None else None


def get_cached[**P, R](key: str, loader: Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> R:
    """
    Get a cached value from the persistent state, or compute and cache it if not present.

    If running outside VSView, the loader is called directly without caching.

    Args:
        key: The key to look up or store in the persistent state.
        loader: A callable to produce the value if key is not found.
        *args: Positional arguments forwarded to loader.
        **kwargs: Keyword arguments forwarded to loader.

    Returns:
        The cached or newly computed value.
    """
    if (state := get_state()) is None:
        return loader(*args, **kwargs)
    if key not in state:
        state[key] = loader(*args, **kwargs)
    return state[key]
