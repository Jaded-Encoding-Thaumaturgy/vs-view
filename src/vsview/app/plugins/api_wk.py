from collections.abc import Sequence
from typing import Any, ClassVar, Generic

from PySide6.QtWidgets import QWidget

from vsview.app.settings.action import ActionDefinition
from vsview.app.workspace import BaseWorkspace, LoaderWorkspace

from ._controller import get_controller
from ._interface import _PluginBaseMeta
from .api import PluginSecrets, PluginSettings, TGlobalSettings, TLocalSettings


class PluginBaseWorkspace(BaseWorkspace, Generic[TGlobalSettings, TLocalSettings], metaclass=_PluginBaseMeta):  # ruff: ignore[non-pep695-generic-class]
    __plugin_base__ = True

    identifier: ClassVar[str]
    """
    Unique identifier for the plugin.

    Must not contain "." or conflict with another third-party or built-in identifier.
    Otherwise, the plugin is not loaded.
    """

    display_name: ClassVar[str]
    """Display name for the plugin."""

    shortcuts: ClassVar[Sequence[ActionDefinition]] = ()
    """
    Keyboard shortcuts for this workspace.

    Each ActionDefinition ID must start with "{identifier}." prefix.
    """


class PluginWorkspace(
    LoaderWorkspace[Any],
    PluginBaseWorkspace[TGlobalSettings, TLocalSettings],
    metaclass=_PluginBaseMeta,
):
    __plugin_base__ = True

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.api = self.plugin_controller.api
        self.plugin_controller.register_settings_subscriber(self)

    @property
    def settings(self) -> PluginSettings[TGlobalSettings, TLocalSettings]:
        """Get the settings wrapper for lazy, always-fresh access."""
        return PluginSettings(self)

    @property
    def secrets(self) -> PluginSecrets:
        """Get a namespaced secure secrets API for this plugin."""
        return PluginSecrets(self)

    def update_global_settings(self, **updates: Any) -> None:
        """Update specific global settings fields and trigger persistence."""
        get_controller(self.api).update_settings(self, "global", **updates)

    def update_local_settings(self, **updates: Any) -> None:
        """Update specific local settings fields and trigger persistence."""
        get_controller(self.api).update_settings(self, "local", **updates)

    def on_global_settings_changed(self, changed: frozenset[str]) -> None:
        """
        Called when one or more fields of this workspace's global settings change.

        Only called when this workspace defines a global settings model and at least one field changed.

        Execution Thread: **Main**.

        Args:
            changed: Dotted field paths that changed (e.g. `frozenset({"options.theme"})`).
        """

    def on_local_settings_changed(self, changed: frozenset[str]) -> None:
        """
        Called when one or more fields of this workspace's local settings change for the active script.

        Only called when this workspace defines a local settings model
        and at least one field changed for this workspace's script.
        Changes to global fallback values fire `on_global_settings_changed` only.

        Execution Thread: **Main**.

        Args:
            changed: Dotted field paths that changed (e.g. `frozenset({"step"})`).
        """
