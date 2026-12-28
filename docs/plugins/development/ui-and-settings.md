---
icon: lucide/sliders-horizontal
title: UI, Settings & Shortcuts
---

# UI, Settings & Shortcuts

VSView provides built-in integration for persistent Pydantic settings, user-configurable shortcuts,
notifications, timeline notches, contextual help, local storage, and OS keyring secrets.

## Settings Management

Define global and/or per-script local settings with [Pydantic](https://docs.pydantic.dev/) models
and pass them as generic type arguments to [`WidgetPluginBase`](../../api/developer/index.md#vsview.api.WidgetPluginBase)
or [`NodeProcessor`](../../api/developer/index.md#vsview.api.NodeProcessor):

```python
from typing import Annotated, override

from pydantic import BaseModel

from vsview.api import (
    Checkbox,
    Dropdown,
    LocalSettingsModel,
    PluginAPI,
    WidgetPluginBase,
    format_whats_this,
)


class GlobalSettings(BaseModel):
    __section__ = "General"  # (1)!
    __section_whats_this__ = format_whats_this(
        "Configure default display options for My Plugin.",
        title="My Plugin Settings",
    )

    mode: Annotated[  # (2)!
        str,
        Dropdown(
            label="Mode",
            items=[("Horizontal", "h"), ("Vertical", "v")],
            tooltip="Stacking direction",
        ),
    ] = "h"
    threshold: int = 50


class LocalSettings(LocalSettingsModel):
    enabled: bool = True
    threshold: int | None = None  # (3)!


class MyPlugin(WidgetPluginBase[GlobalSettings, LocalSettings]):  # (4)!
    identifier = "myorg_myplugin"
    display_name = "My Plugin"

    def __init__(self, parent: QWidget, api: PluginAPI) -> None:
        super().__init__(parent, api)

        # LocalSettingsModel resolves None fields from global_ automatically
        threshold = self.settings.local_.threshold

    @override
    def on_global_settings_changed(self, changed: frozenset[str]) -> None:
        if "mode" in changed:
            self._update_layout_mode()
        if "threshold" in changed:
            self._refresh_from_settings()
```

1. Optional `__section__` groups fields under `Plugin - <display_name> - <section>`. Without `__section__`, fields appear under `Plugin - <display_name>` (nested `BaseModel` fields inherit their parent's section unless they define their own).
2. `Annotated[..., <WidgetMetadata>]` registers a control in VSView's Settings dialog. See [UI Settings](../../api/developer/index.md#ui-settings) for all available widgets.
3. Inheriting from [`LocalSettingsModel`](../../api/developer/index.md#vsview.api.LocalSettingsModel) makes `None` fields on `self.settings.local_` automatically fall back to the matching field on `self.settings.global_`. Writes always update the local value.
4. Passing the model types as generic arguments registers them with the Settings manager and types `self.settings`.

### Reacting to Settings Changes

Override `on_global_settings_changed(self, changed: frozenset[str])` and/or `on_local_settings_changed(self, changed: frozenset[str])` on [`WidgetPluginBase`](../../api/developer/index.md#vsview.api.WidgetPluginBase) (or `PluginWorkspace`):

- Both hooks run on the **Main** thread and are **not visibility-gated** (they fire immediately even while hidden).
- They fire **only** when at least one field of your own plugin's model changed
  (and for `on_local_settings_changed`, only for the active workspace's script).
- `changed` contains the modified Python field names, using dotted paths for nested `BaseModel` fields (for example, `"options.theme"`).
- Scopes are strictly separated.
  Editing a global setting that a `LocalSettingsModel` field falls back to fires `on_global_settings_changed` only,
  not `on_local_settings_changed`.

```python
    @override
    def on_global_settings_changed(self, changed: frozenset[str]) -> None:
        if "mode" in changed:
            self._apply_mode(self.settings.global_.mode)
        if "threshold" in changed:
            self._refresh_from_settings()


    @override
    def on_local_settings_changed(self, changed: frozenset[str]) -> None:
        if "enabled" in changed or "threshold" in changed:
            self._refresh_from_settings()
```

!!! note "Broadcast signals for shortcuts, core settings, and secrets"
    `self.api.globalSettingsChanged` and `self.api.localSettingsChanged` remain available as workspace-wide broadcast signals that fire
    whenever **any** global or local settings are saved (including other plugins and scripts).

    Use them when reacting to state stored outside your plugin's settings model,
    such as rebound keyboard shortcuts (`get_shortcut_key_sequence`), core settings, or OS keyring secrets (`SecretLineEdit` / `Login`).

Direct attribute assignments (`self.settings.local_.enabled = False`) are validated and persisted automatically.

See [`PluginSettings`](../../api/developer/index.md#vsview.api.PluginSettings) for details on mutable containers and `update_global_settings()` / `update_local_settings()`.

## Keyboard Shortcuts

VSView supports user-configurable, hot-reloadable keyboard shortcuts with two complementary APIs that can be used alone or mixed on the same plugin.

### Declarative Decorators

For shortcuts bound directly to methods on your plugin or workspace, decorate the methods with:

- [`@action`](../../api/developer/index.md#vsview.api.action) (creates and registers a `QAction`, keeps its tooltip shortcut in sync, and adds it to `self`)
- [`@shortcut`](../../api/developer/index.md#vsview.api.shortcut) (creates and registers a `QShortcut` scoped to `self`):

```python
from PySide6.QtWidgets import QWidget

from vsview.api import PluginAPI, WidgetPluginBase, action, shortcut


class MyPlugin(WidgetPluginBase):
    identifier = "myorg_myplugin"
    display_name = "My Plugin"

    def __init__(self, parent: QWidget, api: PluginAPI) -> None:
        super().__init__(parent, api)

        # Auto-created QAction / QShortcut instances are exposed by local name
        self.registered_actions["reload"].setEnabled(False)

    @action("reload", "Reload analysis", "Ctrl+R", tooltip="Reload analysis")
    def reload(self) -> None:
        ...

    @shortcut("clear", "Clear results", "Delete")
    def clear(self) -> None:
        ...
```

Namespaced [`ActionDefinition`](../../api/developer/index.md#vsview.api.ActionDefinition) entries (`"{identifier}.{name}"`)
are built automatically and exposed in VSView's Settings dialog.

### Enum Definitions

When shortcuts need to be shared across child widgets, added to custom menus, bound to widget slots (like `button.click`), or queried by ID,
subclass [`ShortcutEnum`](../../api/developer/index.md#vsview.api.ShortcutEnum):

```python hl_lines="9 10 11 12 13 19"
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QWidget

from vsview.api import PluginAPI, ShortcutEnum, WidgetPluginBase

PLUGIN_ID = "myorg_myplugin"


class MyShortcut(ShortcutEnum):
    __action_prefix__ = PLUGIN_ID

    RELOAD = "reload", "Reload analysis", "Ctrl+R"
    CLEAR = "clear", "Clear results", "Delete"


class MyPlugin(WidgetPluginBase):
    identifier = PLUGIN_ID
    display_name = "My Plugin"
    shortcuts = MyShortcut  # (1)!

    def __init__(self, parent: QWidget, api: PluginAPI) -> None:
        super().__init__(parent, api)

        self.reload_action = QAction("Reload", self)
        self.reload_action.triggered.connect(self.reload)
        self.addAction(self.reload_action)

        # Bind to an existing QAction (keeps its tooltip shortcut in sync)
        self.api.register_action(MyShortcut.RELOAD, self.reload_action)

        # Or bind directly to a callback scoped to any parent QWidget
        self.api.register_shortcut(MyShortcut.CLEAR, self.clear, self)
```

1. Exposes the shortcuts in VSView's Settings dialog so users can rebind them.
Every manual shortcut ID must start with `"{identifier}."` (validated at class definition time).

## Notifications

[`self.api.notify(...)`](../../api/developer/index.md#vsview.api.PluginAPI.notify) displays a notification card in the bottom-right corner of the main window and is safe to call from any thread:

```python
from vsview.api import NotificationSeverity


def export(self, files: list[str]) -> None:
    key = f"{self.identifier}.export"

    for i, file in enumerate(files, 1):
        self.api.notify(f"Exporting {i}/{len(files)}: {file}", key=key)  # (1)!

    self.api.notify("Export complete", NotificationSeverity.SUCCESS, key=key)
```

1. Reusing the same `key` updates the existing notification card in place. Keys are shared across plugins, so prefix them with `self.identifier`.

## Timeline Notches

Add markers or frame/time ranges to the timeline with [`self.api.timeline`](../../api/developer/index.md#vsview.api.TimelineProxy):

```python
# Single frames or (start, end) range spans
self.api.timeline.add_notch(self, [100, (250, 320)], color="#FFAA00", label="Match", group="matches")

# Clear when they no longer apply
self.api.timeline.clear_notches(self, group="matches")
```

Notches are automatically namespaced to your plugin instance and survive workspace reloads.

## Contextual Help, Storage & Secrets

- **What's This? help**: Use [`format_whats_this`](../../api/developer/index.md#vsview.api.format_whats_this)
  on widgets (`widget.setWhatsThis(...)`) and settings metadata (`whats_this=...`)
  so users get formatted rich help via Shift+F1 / the Help button.
- **Per-script local storage**: [`self.api.get_local_storage(self)`](../../api/developer/index.md#vsview.api.PluginAPI.get_local_storage)
  returns a plugin-namespaced `Path` next to the loaded script (creating it automatically),
  or `None` when the workspace has no file path.
- **Secrets**: `self.secrets` ([`PluginSecrets`](../../api/developer/index.md#vsview.api.PluginSecrets)) stores credentials and JSON blobs in the OS keyring,
  automatically scoped to `self.identifier` (requires `vsview[secrets]`).
