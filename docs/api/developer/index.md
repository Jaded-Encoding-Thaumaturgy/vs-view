---
icon: lucide/code
---

# Developer API Overview

This section covers the APIs available for developing plugins and extending VSView.

Most of these symbols are re-exported through the top-level `vsview.api` module for convenience.

---

[:lucide-cpu:{ .middle } **Core & Proxies**](#core-proxies)

[:lucide-layout-template:{ .middle } **Custom Widgets**](#custom-widgets)

[:lucide-settings:{ .middle } **UI Settings**](#ui-settings)

[:lucide-play-circle:{ .middle } **Timeline & Playback**](#timeline-playback)

[:lucide-wrench:{ .middle } **Utilities**](#utilities)

---

## Core & Proxies

::: vsview.api
    options:
        heading_level: 3
        members:
           - PluginAPI
           - VideoOutputProxy
           - AudioOutputProxy
           - GraphicsViewProxy
           - TimelineProxy
           - PlaybackProxy
           - PluginSettings
           - WidgetPluginBase
           - NodeProcessor
           - ActionDefinition
           - LocalSettingsModel
           - WorkspaceBlocker
           - NotificationSeverity


## Custom Widgets

::: vsview.api
    options:
        heading_level: 3
        members:
           - Accordion
           - AnimatedToggle
           - SegmentedControl
           - FrameEdit
           - TimeEdit
           - BaseGraphicsView
           - CustomSpinBox
           - PluginGraphicsView
           - ListEditWidget
           - LoginCredentialsInput
           - ColorPickerInput
           - FilePickerWidget
           - PathListEditWidget

## UI Settings

::: vsview.api
    options:
        heading_level: 3
        members:
           - WidgetMetadata
           - Checkbox
           - Dropdown
           - Spin
           - DoubleSpin
           - PlainTextEdit
           - ListEdit
           - WidgetTimeEdit
           - Login
           - SecretLineEdit
           - ColorPicker
           - FilePicker
           - PathListEdit


## Timeline & Playback

::: vsview.api
    options:
        heading_level: 3
        members:
           - Frame
           - Time


## Utilities

::: vsview.api
    options:
        heading_level: 3
        members:
           - hookimpl
           - Packer
           - TaskLane
           - assert_main_thread
           - assert_not_main_thread
           - is_main_thread
           - run_in_background
           - run_in_loop
           - from_thread
           - to_thread
           - to_thread_named
           - to_thread_scoped
           - to_thread_in_lane
           - wait_for_threads
           - IconName
           - IconReloadMixin
           - load_icon
           - app_icon
           - loading_icon
           - get_monospace_font
           - ObjectType
           - QObjectCounter
           - QObjectSet
           - ColorGenerator
           - cache_clip
           - path_to_hash
           - get_console_level
           - setup_web_logger
           - format_whats_this
