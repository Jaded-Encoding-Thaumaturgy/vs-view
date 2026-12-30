---
icon: lucide/flask-conical
title: Testing Plugins
---

# Testing Plugins

VSView includes an opt-in pytest plugin, `vsview.testing`, for testing plugins against real Qt widgets,
Pydantic settings, secrets, shortcuts, and VapourSynth clips. It removes the need to mock `PluginAPI` or access `vsview` internals.

## Setup

Install the `testing` optional extra in your test dependency group:

=== "uv"
    ```bash
    uv add --group test "vsview[testing]"
    ```
=== "pip"
    ```bash
    pip install "vsview[testing]"
    ```

Enable the plugin explicitly in your test suite. `vsview` does **not** register a global `pytest11` entry point,
so installing it in a shared environment does not affect unrelated pytest suites.

=== "conftest.py"
    ```python title="tests/conftest.py"
    pytest_plugins = ["vsview.testing"]
    ```
=== "pyproject.toml"
    ```toml title="pyproject.toml"
    [tool.pytest]
    addopts = ["-p", "vsview.testing"]
    ```

!!! tip "Headless Qt runs"
    Set `QT_QPA_PLATFORM=offscreen` in CI (or via `pytest-env`) to run PySide6 widgets without a display server.

---

## Automatic Isolation & Guardrails

Once `vsview.testing` is enabled, every test gets the following:

* **Sandboxed settings:** Global and local `SettingsManager` paths point to a per-test temp directory.
* **In-memory secrets (`vsview_secrets`):** An `InMemoryKeyring` replaces the OS keyring and can be inspected.
* **Shortcut isolation:** `ShortcutManager.definitions` is restored after each test.
* **Test module protection:** Workspace hot-reload does not remove imported test modules from `sys.modules`.
* **Qt thread-affinity guard:** Emits `QtThreadAffinityWarning` when project code touches Qt UI objects from a background thread.
* **Main-thread GC cleanup:** Cyclic GC runs on the main thread at teardown, which avoids PySide6 crashes from collection on worker threads.
* **VSView `vpy` policy:** `@pytest.mark.vpy(...)` tests run under the app's `CustomPolicy`.

Each of these can be toggled in `pyproject.toml`:

```toml title="pyproject.toml"
[tool.pytest]
vsview_vpy_policy = true          # Register VSView's CustomPolicy for @pytest.mark.vpy tests
vsview_manage_gc = true           # Main-thread GC teardown safety for PySide6
vsview_qt_thread_guard = true     # Emit QtThreadAffinityWarning on background Qt UI calls
vsview_qt_thread_guard_paths = [] # Extra directories to monitor beyond rootpath
```

---

## Testing Widget Plugins

Request the `vsview_harness` fixture (`PluginTestHarness`).
It binds `QtEventLoop` (`vsview_event_loop`) and attaches a VapourSynth environment
when the test has `@pytest.mark.vpy(...)`. Tests without the marker do not use VapourSynth.

```python title="tests/test_my_plugin.py"
import pytest
import vapoursynth as vs

from my_plugin import MyPlugin
from vsview.testing import PluginTestHarness, make_video_output


@pytest.mark.vpy("no-core")
def test_my_plugin_reacts_to_frame_and_settings(vsview_harness: PluginTestHarness) -> None:
    with vsview_harness.vs_context():
        vsview_harness.set_voutput(make_video_output(format=vs.YUV420P8, width=64, height=64, num_frames=20))

    plugin = vsview_harness.create_plugin(MyPlugin)

    vsview_harness.set_frame(5)
    assert plugin.current_frame_label.text() == "5"

    plugin.update_global_settings(threshold=0.5)
    vsview_harness.emit_global_settings_changed()
    assert plugin.threshold_spin.value() == pytest.approx(0.5)
```

### `PluginGraphicsView` Plugins

`PluginTestHarness.init_view` discovers child `PluginGraphicsView` widgets, calls `get_node(clip)`,
packs the output with `packer_sdr`, and renders frames **synchronously** during `create_plugin`, `set_voutput` / `set_clip`, `set_frame`,
and `view.refresh()`, so tests don't need polling or sleeps:

```python
@pytest.mark.vpy("no-core")
def test_custom_view_renders_immediately(vsview_harness: PluginTestHarness) -> None:
    with vsview_harness.vs_context():
        vsview_harness.set_voutput(make_video_output(format=vs.RGB24, width=64, height=64))

    plugin = vsview_harness.create_plugin(MyGraphicsViewPlugin)

    pixmap = plugin.view.pixmap_item.pixmap()
    assert not pixmap.isNull()
    assert (pixmap.width(), pixmap.height()) == (64, 64)
```

### Visibility Gating

By default `create_plugin(MyPlugin)` uses `show=False` and dispatches hooks regardless of visibility.

Set `vsview_harness.visibility_gating = True` (or call `show_plugin` / `hide_plugin`)
to test deferred updates and `on_hide` / `on_current_voutput_changed` replay:

```python
vsview_harness.visibility_gating = True
plugin = vsview_harness.create_plugin(MyPlugin, show=False)

vsview_harness.set_frame(3)         # Skipped while hidden
vsview_harness.show_plugin(plugin)  # Shows widget and replays on_current_voutput_changed
vsview_harness.hide_plugin(plugin)  # Hides widget and invokes on_hide()
```

### Views, Selections & Playback

`api.current_view` raises `NoCurrentViewError` until a video output is loaded via `set_voutput` / `set_clip`
(or initialized in VS-free tests with `vsview_harness.ensure_view()`).

```python
proxy = vsview_harness.current_view_proxy
proxy.simulate_rect_selection(plugin, QRect(10, 10, 20, 20))
assert proxy.rect_selections(plugin)

vsview_harness.start_playback()
vsview_harness.step_playback_frame(1)  # Calls on_playback_frame, then closes the frames
vsview_harness.stop_playback()
```

The harness also exposes overlays, viewport input simulation, timeline notches, notifications and blocker refusal.
See the [Testing API Reference](../../api/developer/testing.md) for the full `PluginTestHarness` API.

---

## Testing Node Processors

Use `vsview_harness.create_node_processor(...)` to wire a `NodeProcessor` to real sandboxed settings, secrets, and notifications:

```python
@pytest.mark.vpy("initial-core")
def test_my_audio_processor(vsview_harness: PluginTestHarness) -> None:
    processor = vsview_harness.create_node_processor(MyAudioProcessor)
    processor.update_global_settings(gain=0.5)

    out = processor.prepare(vs.core.std.BlankAudio(length=4800))
    assert out.num_samples == 4800
```

---

## Testing Tool Extensions

### Frame Properties (`vsview.frameprops`)

Use the `vsview_frameprops` fixture (`FramePropsTestHarness`) to isolate `CategoryRegistry` and `FormatterRegistry`:

```python
import my_frameprops_plugin
from vsview.testing import FramePropsTestHarness


def test_custom_frameprops(vsview_frameprops: FramePropsTestHarness) -> None:
    vsview_frameprops.load_builtins().register_module(my_frameprops_plugin)

    assert vsview_frameprops.get_category("MyCustomProp") == "Metrics"
    assert vsview_frameprops.format_value("MyCustomProp", 42) == "42 units"
```

### Scening Parsers & Serializers (`vsview.scening`)

Use `run_scening_parser` (which binds `parser.get_color()` during `parse` just like the Scening tool) and
`run_scening_serializer`:

```python
from fractions import Fraction
from vsview.app.tools.scening.api import RangeFrame
from vsview.testing import run_scening_parser, run_scening_serializer


def test_scening_round_trip() -> None:
    rows = run_scening_parser(MyParser(), "0-100\n150-200\n", name="ep01", fps=Fraction(24000, 1001))
    assert len(rows) == 1

    raw = run_scening_serializer(MySerializer(), [RangeFrame(start=0, end=100)], fps=Fraction(24000, 1001))
    assert b"0-100" in raw
```

---

## Contract Validation Helpers

Check for registration mistakes with a single assertion:

```python
import my_plugin
from PySide6.QtWidgets import QApplication
from vsview.testing import (
    assert_valid_frameprops_module,
    assert_valid_plugin_module,
    assert_valid_scening_module,
)


def test_plugin_contract(qapp: QApplication) -> None:
    assert_valid_plugin_module(my_plugin)
```

`assert_valid_plugin_module` validates hook signatures against VSView's hookspecs, checks `identifier` (no `.`) and
`display_name`, instantiates and round-trips Pydantic default settings, and (when a `QApplication` is active) constructs
and round-trips every `SettingsDialog` `WidgetMetadata` widget.

See the [Testing API Reference](../../api/developer/testing.md) for the complete symbol reference.
