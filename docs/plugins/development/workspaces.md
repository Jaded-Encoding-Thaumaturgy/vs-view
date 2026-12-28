---
icon: lucide/layout-grid
title: Workspace Plugins
description: Experimental guide to registering custom workspaces via vsview_register_workspace.
---

# Workspace Plugins

In addition to tool widgets and node processors, VSView can load custom **workspaces** via the
[`vsview_register_workspace`](../../api/developer/hooks.md#vsview.app.plugins.specs.vsview_register_workspace) hook.

!!! warning "Experimental API"
    The workspace plugin API is unstable and significantly more complex than tool widget plugins.
    Expect breaking changes across releases while the base workspace contracts continue to evolve.

## Import Path

Workspace plugin base classes live in `vsview.api.workspace` rather than the top-level `vsview.api` module
to avoid circular imports:

```python
from vsview.api.workspace import PluginBaseWorkspace, PluginWorkspace
```

## Registration

Declare your entry point under `project.entry-points."vsview"` in `pyproject.toml`, just like any other plugin,
and return your workspace class from `vsview_register_workspace`:

```python title="my_workspace/__init__.py"
from typing import Any

from vsview.api import hookimpl
from vsview.api.workspace import PluginBaseWorkspace

from .workspace import MyWorkspace


@hookimpl
def vsview_register_workspace() -> type[PluginBaseWorkspace[Any, Any]]:
    return MyWorkspace
```

The same [identifier rules](index.md#minimal-widget-plugin) apply: `identifier` must not contain `.`
and must not collide with built-in or other third-party plugins.

## Minimal Skeleton

```python title="my_workspace/workspace.py"
from PySide6.QtWidgets import QWidget

from vsview.api.workspace import PluginWorkspace


class MyWorkspace(PluginWorkspace[None, None]):
    title = "My Workspace"
    caption = "Open My Workspace"

    identifier = "myorg_myworkspace"
    display_name = "My Workspace"

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
```

In practice, custom workspaces typically combine `PluginWorkspace` with an existing base workspace class
(such as `PythonScriptWorkspace` or `VSEngineWorkspace`) instead of implementing content loading,
previewing, and teardown from scratch.

## Reference Implementations

Because the workspace lifecycle is still evolving, the second-party workspace packages are the most
accurate reference for current patterns:

- [**`src/workspaces/remote`**](https://github.com/Jaded-Encoding-Thaumaturgy/vs-view/tree/main/src/workspaces/remote):
  Lighter example extending `PythonScriptWorkspace` and `PluginWorkspace` with global settings, secrets, and a custom `loader()`.
- [**`src/workspaces/editor`**](https://github.com/Jaded-Encoding-Thaumaturgy/vs-view/tree/main/src/workspaces/editor):
  More complex example combining `VSEngineWorkspace`, `BaseGenericFileWorkspace`, and `PluginWorkspace` with a Qt WebEngine dock.
