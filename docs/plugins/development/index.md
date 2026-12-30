---
icon: lucide/terminal
title: Getting Started
---

# Plugin Development

This guide covers how to build plugins for VSView, from registering your entry point to handling background threads safely,
integrating settings and shortcuts, and implementing real-world VapourSynth tools.

!!! tip "Plugin Template"
    A template repository is available with a standard project layout and starter code:

    [:fontawesome-brands-github: Ichunjo/vs-view-plugin-template](https://github.com/Ichunjo/vs-view-plugin-template)

## Architecture & Entry Points

VSView uses [pluggy](https://pluggy.readthedocs.io/) for plugin discovery and registration.
Plugins are discovered via Python entry points declared in `pyproject.toml` under `project.entry-points."vsview"`:

```toml title="pyproject.toml"
[project.entry-points."vsview"]
my_plugin = "my_package.plugin:MyPluginHooks"
```

When VSView starts, it loads each registered entry point and queries its `@hookimpl` methods.
See [Hook Specifications](../../api/developer/hooks.md) for the complete list of supported hooks and their precedence rules.

## Plugin Types

VSView supports three plugin categories:

- [**Widget plugins**](../../api/developer/index.md#vsview.api.WidgetPluginBase): Custom Qt UI panels or docks registered
  via [`vsview_register_toolpanel`](../../api/developer/hooks.md#vsview.app.plugins.specs.vsview_register_toolpanel)
  and/or [`vsview_register_tooldock`](../../api/developer/hooks.md#vsview.app.plugins.specs.vsview_register_tooldock).
- [**Node processors**](../../api/developer/index.md#vsview.api.NodeProcessor): Non-UI hooks that intercept and transform raw `vs.VideoNode` or `vs.AudioNode` outputs before playback
  via [`vsview_get_video_processor`](../../api/developer/hooks.md#vsview.app.plugins.specs.vsview_get_video_processor)
  or [`vsview_get_audio_processor`](../../api/developer/hooks.md#vsview.app.plugins.specs.vsview_get_audio_processor).
- [**Workspace plugins**](workspaces.md) *(experimental)*: Custom workspaces registered via
  [`vsview_register_workspace`](../../api/developer/hooks.md#vsview.app.plugins.specs.vsview_register_workspace).

## Minimal Widget Plugin

Every plugin class must define a unique `identifier` and a human-readable `display_name`.

!!! warning "Identifier rules"
    `identifier` must not contain a `.` (VSView skips plugins whose identifier contains `.`).
    If two third-party plugins declare the same `identifier`, VSView skips both.
    Prefixing with a vendor/author namespace (for example `myorg_myplugin`) avoids collisions.

```python title="plugin.py"
from typing import Any

from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

from vsview.api import PluginAPI, WidgetPluginBase, hookimpl


class MyPlugin(WidgetPluginBase):
    identifier = "myorg_myplugin"
    display_name = "My Plugin"
    default_visible_as_panel = True  # (1)!
    default_visible_as_dock = False

    def __init__(self, parent: QWidget, api: PluginAPI) -> None:
        super().__init__(parent, api)
        layout = QVBoxLayout(self)
        self.label = QLabel("Hello from my plugin!", self)
        layout.addWidget(self.label)


class MyPluginHooks:
    @hookimpl
    def vsview_register_toolpanel(self) -> type[WidgetPluginBase[Any, Any]]:
        return MyPlugin
```

1. `default_visible_as_panel` and `default_visible_as_dock` set the initial View menu visibility before the user saves a preference. Both default to `True`.

## `PluginAPI` & Event Hooks

Every `WidgetPluginBase` instance receives a [`PluginAPI`](../../api/developer/index.md#vsview.api.PluginAPI) object stored on `self.api`.
It is your gateway to workspace state, VapourSynth outputs, the timeline, playback controls, scoped background tasks, and notifications.

To react to workspace events (frame changes, output switches, playback, view mouse/keyboard events, or rect selections),
override the corresponding hooks on [`WidgetPluginBase`](../../api/developer/index.md#vsview.api.WidgetPluginBase).

!!! note "Visibility gating"
    Lifecycle and interaction hooks are only invoked while your plugin widget is truly visible
    (not hidden, collapsed in a splitter, or placed on an inactive dock tab).
    When a hidden plugin becomes visible again, `on_current_voutput_changed` is replayed automatically.

See the [Developer API Overview](../../api/developer/index.md) for the full list of hooks, proxies, and each hook's execution thread contract.

## Next Steps

<div class="grid cards" markdown>

- :lucide-cpu:{ .lg .middle } **Threading & Lifecycle**

    ---

    Run VapourSynth and I/O work off the GUI thread safely with `TaskScope`, `QtFuture`, `vs_context`, and teardown hooks.

    [:octicons-arrow-right-24: Threading & Lifecycle](threading.md)

- :lucide-sliders-horizontal:{ .lg .middle } **UI, Settings & Shortcuts**

    ---

    Add Pydantic settings, configurable shortcuts, notifications, timeline notches, contextual help, and secret storage.

    [:octicons-arrow-right-24: UI, Settings & Shortcuts](ui-and-settings.md)

- :lucide-code-xml:{ .lg .middle } **Examples & Patterns**

    ---

    Real-world recipes for async frame analysis, `PluginGraphicsView`, playback prefetching, view overlays, and `NodeProcessor`.

    [:octicons-arrow-right-24: Examples & Patterns](examples.md)

- :lucide-flask-conical:{ .lg .middle } **Testing Plugins**

    ---

    Write deterministic pytest suites with `vsview.testing`, `PluginTestHarness`, output factories, and contract validators.

    [:octicons-arrow-right-24: Testing Plugins](testing.md)

- :lucide-layout-grid:{ .lg .middle } **Workspace Plugins** *(experimental)*

    ---

    Overview of `vsview_register_workspace`, `vsview.api.workspace`, and in-tree workspace examples.

    [:octicons-arrow-right-24: Workspace Plugins](workspaces.md)

</div>
