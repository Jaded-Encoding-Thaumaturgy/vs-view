---
icon: lucide/webhook
---

# Hook Specifications

VSView uses `pluggy` for its plugin system.
The hooks defined here are the ones that plugin implementations are registered with.

---

[:lucide-layout-panel-left:{ .middle } **UI Hooks**](#ui-hooks)

[:lucide-layers:{ .middle } **Processing Hooks**](#processing-hooks)

[:lucide-layout-grid:{ .middle } **Workspace Hooks**](#workspace-hooks)

[:lucide-webhook:{ .middle } **Hook**](#hook)

---

## UI Hooks

::: vsview.app.plugins.specs
    options:
        heading_level: 3
        members:
           - vsview_register_tooldock
           - vsview_register_toolpanel

## Processing Hooks

::: vsview.app.plugins.specs
    options:
        heading_level: 3
        members:
           - vsview_get_video_processor
           - vsview_get_audio_processor


## Workspace Hooks

::: vsview.app.plugins.specs
    options:
        heading_level: 3
        members:
           - vsview_register_workspace


## Hook

::: vsview.app.plugins.specs
    options:
        heading_level: 3
        members:
           - hookimpl
