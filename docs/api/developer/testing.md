---
icon: lucide/flask-conical
title: Testing API
---

# Testing API

Public testing utilities exported by `vsview.testing` for third-party and second-party plugin test suites.

See the [Testing Plugins Guide](../../plugins/development/testing.md) for setup instructions, pytest fixtures, and ini options.

---

[:lucide-cpu:{ .middle } **Harness & Proxies**](#harness-proxies)

[:lucide-film:{ .middle } **Output Factories**](#output-factories)

[:lucide-shield-check:{ .middle } **Contract Validation**](#contract-validation)

[:lucide-wrench:{ .middle } **Tool Extensions**](#tool-extensions)

[:lucide-lock:{ .middle } **Isolation & Warnings**](#isolation-warnings)

---

## Harness & Proxies

::: vsview.testing.PluginTestHarness
    options:
        heading_level: 3
        show_root_heading: true
        show_root_toc_entry: true
        filters:
           - "!^_"
           - "!^current_view_proxy$"
           - "!^view_proxies$"
           - "!^timeline_proxy$"
           - "!^playback_proxy$"
           - "!^plugin_keys$"
           - "!^env_scope$"
           - "!^ui_scope$"
           - "!^create_blocker$"
           - "!^get_settings_proxy$"
           - "!^update_settings$"
           - "!^register_plugin_nodes_to_buffer$"
           - "!^snapshot_frame_targets$"
           - "!^dispatch_frame_changed$"
           - "!^on_current_frame_changed$"
           - "!^on_frame_displayed$"
           - "!^on_playback_started$"
           - "!^on_playback_stopped$"
           - "!^reset_viewport_cursor$"
           - "!^instances$"
           - "!^refused_holds$"
           - "!^destroy_callbacks$"
           - "!^managed_plugins$"

::: vsview.testing
    options:
        heading_level: 3
        members:
           - HarnessGraphicsViewProxy
           - HarnessViewportProxy
           - HarnessTimelineProxy
           - HarnessPlaybackProxy
           - TimelineNotch

## Output Factories

::: vsview.testing
    options:
        heading_level: 3
        members:
           - make_video_output
           - make_audio_output

## Contract Validation

::: vsview.testing
    options:
        heading_level: 3
        members:
           - assert_valid_plugin
           - assert_valid_plugin_module
           - assert_valid_frameprops_module
           - assert_valid_scening_module

## Tool Extensions

::: vsview.testing
    options:
        heading_level: 3
        members:
           - FramePropsTestHarness
           - run_scening_parser
           - run_scening_serializer

## Isolation & Warnings

::: vsview.testing
    options:
        heading_level: 3
        members:
           - InMemoryKeyring
           - QtThreadAffinityWarning
