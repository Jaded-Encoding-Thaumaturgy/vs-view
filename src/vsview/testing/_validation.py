from __future__ import annotations

import inspect
import warnings
from types import ModuleType
from typing import Any

import pluggy
from jetpytools import flatten
from pydantic import BaseModel
from PySide6.QtWidgets import QApplication, QComboBox, QWidget
from shiboken6 import Shiboken

from vsview.app.plugins import specs as plugin_specs
from vsview.app.plugins.api import NodeProcessor, WidgetPluginBase
from vsview.app.plugins.api_wk import PluginBaseWorkspace
from vsview.app.plugins.contracts import LocalSettingsModel
from vsview.app.settings.dialog import PLUGIN_PREFIX
from vsview.app.settings.metadata import Dropdown, SecretWidgetMetadata, WidgetMetadataWithDependency
from vsview.app.settings.models import BaseSettings, GlobalSettings, LocalSettings, SettingEntry, extract_settings
from vsview.app.tools.frameprops import specs as frameprops_specs
from vsview.app.tools.frameprops.categories import CategoryMatcher
from vsview.app.tools.frameprops.formatters import FormatterProperty
from vsview.app.tools.scening import specs as scening_specs
from vsview.app.tools.scening.api import FileFilter, Parser, Serializer

from ._isolation import sandbox_secrets


def assert_valid_plugin_module(plugin_or_module: object, *, check_settings_widgets: bool = True) -> list[type[Any]]:
    """
    Validate a VSView entry-point plugin object or module (group `"vsview"`).

    Registers `plugin_or_module` on a fresh `pluggy.PluginManager("vsview")` with VSView's hookspecs,
    verifies hook signatures via `check_pending()`, invokes each hook, checks returned plugin classes,
    ensures distinct classes do not share an `identifier`, and runs `assert_valid_plugin` on each class.

    Returns:
        The deduplicated list of validated plugin classes returned by the module.
    """
    pm = _create_validated_plugin_manager("vsview", plugin_specs, plugin_or_module)

    hook_expectations: tuple[tuple[str, type[Any], bool], ...] = (
        ("vsview_register_tooldock", WidgetPluginBase, False),
        ("vsview_register_toolpanel", WidgetPluginBase, False),
        ("vsview_get_video_processor", NodeProcessor, True),
        ("vsview_get_audio_processor", NodeProcessor, True),
        ("vsview_register_workspace", PluginBaseWorkspace, False),
    )

    discovered = list[type[Any]]()
    for hook_name, expected_base, is_firstresult in hook_expectations:
        caller = getattr(pm.hook, hook_name)
        raw = caller()
        results: list[Any] = [raw] if is_firstresult else list(raw)
        for cls in results:
            if cls is None:
                continue
            hook_msg = f"Hook {hook_name!r} returned {cls!r}, expected a subclass of {expected_base.__name__}."
            assert isinstance(cls, type), hook_msg
            assert issubclass(cls, expected_base), hook_msg
            if cls not in discovered:
                discovered.append(cls)

    if not discovered:
        raise AssertionError(f"{plugin_or_module!r} did not register any plugins through vsview hooks.")

    seen_ids = dict[str, type[Any]]()
    for cls in discovered:
        assert_valid_plugin(cls, check_settings_widgets=check_settings_widgets)
        if (existing := seen_ids.get(cls.identifier)) is not None and existing is not cls:
            raise AssertionError(
                f"Duplicate plugin identifier {cls.identifier!r} shared by {existing.__name__} and {cls.__name__}."
            )
        seen_ids[cls.identifier] = cls

    return discovered


def assert_valid_plugin(plugin_cls: type[Any], *, check_settings_widgets: bool = True) -> None:
    """
    Validate a VSView plugin class against the contracts enforced by `PluginManager` and `SettingsDialog`.

    Checks:
    - Concrete subclass of `WidgetPluginBase`, `NodeProcessor`, or `PluginBaseWorkspace`.
    - Defines `identifier` and `display_name` (and `title` / `icon` for `PluginBaseWorkspace`);
      `NodeProcessor` subclasses override `prepare()`.
    - `global_settings_model` and `local_settings_model` instantiate cleanly with defaults, round-trip
      through JSON Pydantic validation, resolve cleanly for `LocalSettingsModel`, and (when a `QApplication`
      is active and `check_settings_widgets=True`) build, populate dependent widgets, and round-trip their
      `SettingsDialog` widgets back through model validation.
    """
    msg = f"Expected a WidgetPluginBase, NodeProcessor, or PluginBaseWorkspace subclass, got {plugin_cls!r}."
    assert isinstance(plugin_cls, type), msg
    assert issubclass(plugin_cls, (WidgetPluginBase, NodeProcessor, PluginBaseWorkspace)), msg

    if plugin_cls.__dict__.get("__plugin_base__", False):
        raise AssertionError(f"{plugin_cls.__name__} is an abstract plugin base class (__plugin_base__ = True).")
    if inspect.isabstract(plugin_cls):
        raise AssertionError(f"{plugin_cls.__name__} is abstract and cannot be instantiated.")

    if (identifier := getattr(plugin_cls, "identifier", None)) is None:
        raise AssertionError(f"Plugin {plugin_cls.__name__} must define 'identifier'.")

    if (display_name := getattr(plugin_cls, "display_name", None)) is None:
        raise AssertionError(f"Plugin {plugin_cls.__name__} must define 'display_name'.")

    if issubclass(plugin_cls, PluginBaseWorkspace):
        if getattr(plugin_cls, "title", None) is None:
            raise AssertionError(f"Workspace plugin {plugin_cls.__name__} must define 'title'.")
        if getattr(plugin_cls, "icon", None) is None:
            raise AssertionError(f"Workspace plugin {plugin_cls.__name__} must define 'icon'.")

    if issubclass(plugin_cls, NodeProcessor) and plugin_cls.prepare is NodeProcessor.prepare:
        raise AssertionError(f"NodeProcessor {plugin_cls.__name__} must override prepare().")

    global_model_cls = getattr(plugin_cls, "global_settings_model", None)
    local_model_cls = getattr(plugin_cls, "local_settings_model", None)

    global_instance: BaseModel | None = None
    if global_model_cls is not None:
        global_instance = _validate_settings_model(
            global_model_cls,
            scope="global",
            plugin_id=identifier,
            display_name=display_name,
            check_settings_widgets=check_settings_widgets,
        )

    if local_model_cls is not None:
        local_instance = _validate_settings_model(
            local_model_cls,
            scope="local",
            plugin_id=identifier,
            display_name=display_name,
            check_settings_widgets=check_settings_widgets,
        )
        if isinstance(local_instance, LocalSettingsModel) and global_instance is not None:
            try:
                local_instance.resolve(global_instance)
            except Exception as exc:
                raise AssertionError(
                    f"Plugin {identifier!r} local_settings_model failed resolve() against global_settings_model: {exc}"
                ) from exc


def _validate_settings_model(
    model_cls: type[BaseModel],
    *,
    scope: str,
    plugin_id: str,
    display_name: str,
    check_settings_widgets: bool,
) -> BaseModel:
    try:
        instance = model_cls()
    except Exception as exc:
        raise AssertionError(
            f"Plugin {plugin_id!r} {scope}_settings_model ({model_cls.__name__}) "
            f"could not be instantiated with defaults: {exc}"
        ) from exc

    try:
        model_cls.model_validate_json(instance.model_dump_json())
    except Exception as exc:
        raise AssertionError(
            f"Plugin {plugin_id!r} {scope}_settings_model ({model_cls.__name__}) "
            f"failed JSON dump/validate round-trip: {exc}"
        ) from exc

    section_prefix = f"{PLUGIN_PREFIX} - {display_name}"
    entries: list[SettingEntry[Any]] = extract_settings(model_cls, section_prefix=section_prefix)

    if check_settings_widgets and entries:
        if QApplication.instance() is None:
            warnings.warn(
                f"Skipping SettingsDialog widget validation for plugin {plugin_id!r} ({scope}) "
                "because no QApplication is active.",
                UserWarning,
                stacklevel=3,
            )
            return instance

        parent = QWidget()
        created_widgets = list[QWidget]()
        round_trip_data = instance.model_dump()
        try:
            with sandbox_secrets():
                for entry in entries:
                    widget = entry.metadata.create_widget(parent)
                    created_widgets.append(widget)

                    if (
                        isinstance(entry.metadata, WidgetMetadataWithDependency)
                        and entry.metadata.depends_on is not None
                    ):
                        parent_value = _resolve_dependency_value(
                            instance,
                            scope=scope,
                            plugin_id=plugin_id,
                            depends_on=entry.metadata.depends_on,
                        )
                        entry.metadata.populate(widget, parent_value)

                    default_value = _resolve_dotted_value(instance, entry.key)
                    if isinstance(entry.metadata, SecretWidgetMetadata):
                        entry.metadata.load_value(widget, default_value)
                        value = entry.metadata.read_value(widget)
                    else:
                        entry.metadata.load_value(widget, default_value)
                        if (
                            isinstance(entry.metadata, Dropdown)
                            and isinstance(widget, QComboBox)
                            and widget.currentIndex() == -1
                        ):
                            continue
                        value = entry.metadata.get_value(widget)

                    BaseSettings.set_nested_value(round_trip_data, entry.key, value)

            model_cls.model_validate(round_trip_data)
        except AssertionError:
            raise
        except Exception as exc:
            raise AssertionError(
                f"Plugin {plugin_id!r} {scope}_settings_model widget metadata failed during UI round-trip: {exc}"
            ) from exc
        finally:
            for widget in created_widgets:
                if Shiboken.isValid(widget) and widget.parent() is None:
                    Shiboken.delete(widget)
            if Shiboken.isValid(parent):
                Shiboken.delete(parent)

    return instance


def _resolve_dependency_value(instance: BaseModel, *, scope: str, plugin_id: str, depends_on: str) -> Any:
    plugin_prefix = f"plugins.{plugin_id}."
    if depends_on.startswith(plugin_prefix):
        subkey = depends_on[len(plugin_prefix) :]
        try:
            return _resolve_dotted_value(instance, subkey)
        except AttributeError as exc:
            raise AssertionError(
                f"Plugin {plugin_id!r} {scope} setting depends_on {depends_on!r} does not match any field on "
                f"{type(instance).__name__}."
            ) from exc

    host_settings: BaseSettings = GlobalSettings() if scope == "global" else LocalSettings()
    try:
        return host_settings.get_nested_value(depends_on)
    except (AttributeError, KeyError) as exc:
        raise AssertionError(
            f"Plugin {plugin_id!r} {scope} setting depends_on {depends_on!r} does not match any {scope} setting."
        ) from exc


def _resolve_dotted_value(model: BaseModel, dotted_key: str) -> Any:
    current: Any = model
    for part in dotted_key.split("."):
        current = getattr(current, part)
    return current


def assert_valid_frameprops_module(
    plugin_or_module: object,
) -> tuple[list[CategoryMatcher], list[FormatterProperty]]:
    """
    Validate a Frame Properties extension module (entry-point group `"vsview.frameprops"`).

    Checks hook signatures against `vsview.app.tools.frameprops.specs` and verifies all returned
    entries are `CategoryMatcher` or `FormatterProperty` instances.
    """
    pm = _create_validated_plugin_manager("vsview.frameprops", frameprops_specs, plugin_or_module)

    categories = _collect_strict_hook_results(
        pm.hook.vsview_frameprops_register_category_matchers, CategoryMatcher, source=plugin_or_module
    )
    formatters = _collect_strict_hook_results(
        pm.hook.vsview_frameprops_register_formatter_properties, FormatterProperty, source=plugin_or_module
    )

    if not categories and not formatters:
        raise AssertionError(f"{plugin_or_module!r} did not return any CategoryMatcher or FormatterProperty entries.")

    return categories, formatters


def assert_valid_scening_module(plugin_or_module: object) -> tuple[list[Parser], list[Serializer]]:
    """
    Validate a Scening extension module (entry-point group `"vsview.scening"`).

    Checks hook signatures against `vsview.app.tools.scening.specs` and verifies every returned
    `Parser` and `Serializer` defines a unique, valid `FileFilter`.
    """
    pm = _create_validated_plugin_manager("vsview.scening", scening_specs, plugin_or_module)

    parsers = _collect_strict_hook_results(pm.hook.vsview_scening_register_parser, Parser, source=plugin_or_module)
    serializers = _collect_strict_hook_results(
        pm.hook.vsview_scening_register_serializer, Serializer, source=plugin_or_module
    )

    if not parsers and not serializers:
        raise AssertionError(f"{plugin_or_module!r} did not return any Parser or Serializer instances.")

    for kind, items in (("Parser", parsers), ("Serializer", serializers)):
        seen_filters = set[tuple[str, tuple[str, ...]]]()
        for item in items:
            file_filter = getattr(item, "filter", None)
            assert isinstance(file_filter, FileFilter), (
                f"{type(item).__name__} must define a FileFilter 'filter', got {file_filter!r}."
            )
            suffixes = (file_filter.suffix,) if isinstance(file_filter.suffix, str) else tuple(file_filter.suffix)
            filter_key = (file_filter.label, suffixes)
            if filter_key in seen_filters:
                raise AssertionError(f"Duplicate {kind} FileFilter {file_filter!r} registered on {plugin_or_module!r}.")
            seen_filters.add(filter_key)

    return parsers, serializers


def _create_validated_plugin_manager(
    group: str, specs_mod: ModuleType | type[Any], plugin_or_module: object
) -> pluggy.PluginManager:
    pm = pluggy.PluginManager(group)
    pm.add_hookspecs(specs_mod)
    try:
        pm.register(plugin_or_module)
        pm.check_pending()
    except pluggy.PluginValidationError as exc:
        raise AssertionError(f"Invalid {group} hook implementation on {plugin_or_module!r}: {exc}") from exc
    return pm


def _collect_strict_hook_results[T](
    hook: pluggy.HookCaller,
    expected: type[T] | tuple[type[T], ...],
    *,
    source: object,
) -> list[T]:
    expected_types = expected if isinstance(expected, tuple) else (expected,)
    expected_names = " or ".join(t.__name__ for t in expected_types)
    results = list[T]()

    for impl in reversed(hook.get_hookimpls()):
        if impl.wrapper or impl.hookwrapper:
            continue

        try:
            raw = impl.function()
        except Exception as exc:
            raise AssertionError(f"Hook {hook.name!r} on {source!r} raised {type(exc).__name__}: {exc}") from exc

        for value in flatten([raw]):
            if value is None:
                continue
            assert isinstance(value, expected_types), (
                f"Hook {hook.name!r} on {source!r} returned {value!r}, expected {expected_names}."
            )
            results.append(value)

    return results
