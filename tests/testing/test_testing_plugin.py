from __future__ import annotations

import os
import subprocess
import sys
import threading
import warnings
from collections.abc import Iterator, Mapping
from datetime import timedelta
from fractions import Fraction
from io import BytesIO
from pathlib import Path
from typing import Annotated, Any, BinaryIO, override

import pytest
import vapoursynth as vs
from pydantic import BaseModel
from PySide6.QtCore import QPoint, QPointF, QRect, Qt, QTimer
from PySide6.QtGui import QColor, QContextMenuEvent, QImage, QKeyEvent, QMouseEvent, QPixmap
from PySide6.QtWidgets import QApplication, QLabel, QTabWidget, QVBoxLayout, QWidget
from pytestqt.qtbot import QtBot

from tests.scripts import script_source
from vsview.api import (
    ActionDefinition,
    BlockerRefusedError,
    Checkbox,
    Dropdown,
    FilePicker,
    Frame,
    LocalSettingsModel,
    NoCurrentVideoOutputError,
    NoCurrentViewError,
    NodeProcessor,
    NoEnvironmentError,
    PluginAPI,
    PluginGraphicsView,
    VideoOutputProxy,
    WidgetPluginBase,
    action,
    hookimpl,
)
from vsview.app.tools.frameprops.api import CategoryMatcher, FormatterProperty
from vsview.app.tools.frameprops.api import hookimpl as frameprops_hookimpl
from vsview.app.tools.frameprops.categories import CategoryRegistry
from vsview.app.tools.frameprops.formatters import FormatterRegistry
from vsview.app.tools.scening.api import FileFilter, Parser, RangeFrame, RangeTime, SceneRow, Serializer, UnifiedRange
from vsview.app.tools.scening.api import hookimpl as scening_hookimpl
from vsview.testing import (
    FramePropsTestHarness,
    InMemoryKeyring,
    PluginTestHarness,
    QtThreadAffinityWarning,
    assert_valid_frameprops_module,
    assert_valid_plugin,
    assert_valid_plugin_module,
    assert_valid_scening_module,
    make_audio_output,
    make_video_output,
    run_scening_parser,
    run_scening_serializer,
)

pytestmark = [pytest.mark.unit]


class _SampleGlobal(BaseModel):
    enabled: Annotated[bool, Checkbox(label="Enabled", text="Enable")] = True


class _SampleLocal(LocalSettingsModel):
    enabled: bool | None = None


class _SampleView(PluginGraphicsView):
    def __init__(self, parent: QWidget, api: PluginAPI) -> None:
        super().__init__(parent, api)
        self.rendered_frames = list[int]()
        self.get_node_calls = 0

    @override
    def get_node(self, clip: vs.VideoNode) -> vs.VideoNode:
        self.get_node_calls += 1
        return clip.std.Invert()

    @override
    def on_current_frame_changed(self, n: int, f: vs.VideoFrame) -> None:
        self.rendered_frames.append(n)
        super().on_current_frame_changed(n, f)


class _SamplePlugin(WidgetPluginBase[_SampleGlobal, _SampleLocal]):
    identifier = "testing_sample"
    display_name = "Testing Sample"
    shortcuts = (ActionDefinition("testing_sample.ping", "Ping", "Ctrl+P"),)

    def __init__(self, parent: QWidget, api: PluginAPI) -> None:
        super().__init__(parent, api)
        self.events = list[str]()
        self.received_playback_frames = list[tuple[int, dict[str, tuple[int, int]]]]()
        self.captured_frames = list[vs.VideoFrame]()
        self.init_shortcut_key = self.api.get_shortcut_key_sequence("testing_sample.ping").toString()
        self.view = _SampleView(self, api)
        layout = QVBoxLayout(self)
        layout.addWidget(self.view)

    @action("trigger", "Trigger", "Ctrl+Shift+T")
    def on_trigger(self) -> None:
        self.events.append("triggered")

    @override
    def on_current_voutput_changed(self, voutput: VideoOutputProxy, tab_index: int) -> None:
        self.events.append(f"voutput:{tab_index}")

    @override
    def on_current_frame_changed(self, n: int) -> None:
        self.events.append(f"frame:{n}")

    @override
    def on_frame_displayed(self, n: int) -> None:
        self.events.append(f"displayed:{n}")

    @override
    def on_hide(self) -> None:
        self.events.append("hide")

    @override
    def on_playback_started(self) -> None:
        self.events.append("playback_start")

    @override
    def on_playback_stopped(self) -> None:
        self.events.append("playback_stop")

    @override
    def get_playback_nodes(self) -> Mapping[str, vs.VideoNode]:
        clip = self.api.current_voutput.vs_output.clip
        with self.api.vs_context():
            return {"full": clip, "short": clip[:2]}

    @override
    def on_playback_frame(self, n: int, frames: Mapping[str, vs.VideoFrame]) -> None:
        self.captured_frames.extend(frames.values())
        self.received_playback_frames.append((n, {k: (f.width, f.height) for k, f in frames.items()}))

    @override
    def on_view_rect_selection_changed(self, group: str, rect: QRect) -> None:
        self.events.append(f"rect_changed:{group}:{rect.width()}x{rect.height()}")

    @override
    def on_view_rect_selection_finished(self, group: str, rect: QRect) -> None:
        self.events.append(f"rect_finished:{group}:{rect.width()}x{rect.height()}")


class _SampleProcessor(NodeProcessor[vs.VideoNode, _SampleGlobal]):
    identifier = "testing_sample_proc"
    display_name = "Sample Processor"

    @override
    def prepare(self, node: vs.VideoNode, /) -> vs.VideoNode:
        return node.std.Invert() if self.settings.global_.enabled else node


# PluginTestHarness behavioral tests
@pytest.mark.qt
def test_harness_stays_vs_free_and_raises_no_current_view_without_output(vsview_harness: PluginTestHarness) -> None:
    assert vsview_harness.env is None
    with pytest.raises(NoEnvironmentError, match="ManagedEnvironment"), vsview_harness.vs_context():
        pass
    with pytest.raises(NoCurrentViewError, match="No current view"):
        _ = vsview_harness.api.current_view

    view = vsview_harness.ensure_view(size=(32, 32))
    assert (view.pixmap.width(), view.pixmap.height()) == (32, 32)


@pytest.mark.qt
def test_harness_create_plugin_registers_shortcuts_before_init(vsview_harness: PluginTestHarness) -> None:
    plugin = vsview_harness.create_plugin(_SamplePlugin)

    assert plugin.init_shortcut_key == "Ctrl+P"
    assert plugin.registered_actions["trigger"].shortcut().toString() == "Ctrl+Shift+T"
    assert plugin.parentWidget() is not None


@pytest.mark.qt
@pytest.mark.vpy("no-core")
def test_harness_visibility_gating_and_plugin_graphics_view(vsview_harness: PluginTestHarness) -> None:
    vsview_harness.visibility_gating = True
    with vsview_harness.vs_context():
        vsview_harness.set_voutput(make_video_output(width=32, height=32, num_frames=5))

    plugin = vsview_harness.create_plugin(_SamplePlugin, show=False)
    assert plugin.events == []
    assert plugin.view.rendered_frames == []

    vsview_harness.set_frame(2)
    assert plugin.events == []

    vsview_harness.show_plugin(plugin)
    assert plugin.events == ["voutput:0"]
    assert plugin.view.rendered_frames == [2]
    pixmap = plugin.view.pixmap_item.pixmap()
    assert (pixmap.width(), pixmap.height()) == (32, 32)
    # _SampleView inverts a black BlankClip -> white pixels
    assert pixmap.toImage().pixelColor(16, 16) == QColor(255, 255, 255)

    vsview_harness.set_frame(4)
    assert plugin.events == ["voutput:0", "frame:4", "displayed:4"]
    assert plugin.view.rendered_frames == [2, 4]

    # Refresh while hidden defers node rebuild until show_plugin()
    vsview_harness.hide_plugin(plugin)
    assert plugin.events[-1] == "hide"
    calls_before = plugin.view.get_node_calls
    plugin.view.refresh()
    assert plugin.view.get_node_calls == calls_before

    vsview_harness.show_plugin(plugin)
    assert plugin.view.get_node_calls == calls_before + 1


@pytest.mark.qt
@pytest.mark.vpy("no-core")
def test_harness_discovers_active_view_in_tab_widget_and_refreshes_on_voutput_replace(
    vsview_harness: PluginTestHarness,
) -> None:
    class _TabbedViewPlugin(WidgetPluginBase[Any, Any]):
        identifier = "tabbed_view_sample"
        display_name = "Tabbed View Sample"

        def __init__(self, parent: QWidget, api: PluginAPI) -> None:
            super().__init__(parent, api)
            self.tabs = QTabWidget(self)
            page0 = QWidget(self.tabs)
            page1 = QWidget(self.tabs)
            self.view0 = _SampleView(page0, api)
            self.view1 = _SampleView(page1, api)
            self.tabs.addTab(page0, "First")
            self.tabs.addTab(page1, "Second")

    with vsview_harness.vs_context():
        vsview_harness.set_voutput(make_video_output(width=16, height=16, num_frames=4))

    plugin = vsview_harness.create_plugin(_TabbedViewPlugin, show=False)
    assert plugin.view0.rendered_frames == [0]
    assert plugin.view1.rendered_frames == []
    assert (plugin.view0.pixmap_item.pixmap().width(), plugin.view0.pixmap_item.pixmap().height()) == (16, 16)

    # Replacing tab 0 with a differently sized clip must evict the stale view output node
    with vsview_harness.vs_context():
        vsview_harness.set_voutput(make_video_output(width=40, height=24, num_frames=4), tab_index=0)

    assert (plugin.view0.pixmap_item.pixmap().width(), plugin.view0.pixmap_item.pixmap().height()) == (40, 24)


@pytest.mark.qt
@pytest.mark.vpy("no-core")
def test_harness_playback_nodes_prefetch_and_close_frames(vsview_harness: PluginTestHarness) -> None:
    with vsview_harness.vs_context():
        vsview_harness.set_voutput(make_video_output(width=32, height=32, num_frames=5))

    plugin = vsview_harness.create_plugin(_SamplePlugin)
    vsview_harness.start_playback()
    assert vsview_harness.is_playing
    assert "playback_start" in plugin.events

    vsview_harness.step_playback_frame(0)
    vsview_harness.step_playback_frame(3)
    vsview_harness.stop_playback()

    assert not vsview_harness.is_playing
    assert plugin.events[-1] == "playback_stop"
    assert plugin.received_playback_frames == [
        (0, {"full": (32, 32), "short": (32, 32)}),
        (3, {"full": (32, 32)}),
    ]
    assert all(frame.closed for frame in plugin.captured_frames)


@pytest.mark.qt
@pytest.mark.vpy("no-core")
def test_harness_step_playback_frame_closes_frames_on_exception(vsview_harness: PluginTestHarness) -> None:
    captured = list[vs.VideoFrame]()

    class _RaisingPlaybackPlugin(WidgetPluginBase[Any, Any]):
        identifier = "raising_playback"
        display_name = "Raising Playback"

        @override
        def get_playback_nodes(self) -> Mapping[str, vs.VideoNode]:
            return {"main": self.api.current_voutput.vs_output.clip}

        @override
        def on_playback_frame(self, n: int, frames: Mapping[str, vs.VideoFrame]) -> None:
            captured.extend(frames.values())
            raise RuntimeError("boom during playback")

    with vsview_harness.vs_context():
        vsview_harness.set_voutput(make_video_output(width=16, height=16, num_frames=4))

    vsview_harness.create_plugin(_RaisingPlaybackPlugin)
    vsview_harness.start_playback()
    with pytest.raises(RuntimeError, match="boom during playback"):
        vsview_harness.step_playback_frame(0)

    assert len(captured) == 1
    assert captured[0].closed


@pytest.mark.qt
@pytest.mark.vpy("no-core")
def test_harness_node_processor_applies_settings_to_pixels(vsview_harness: PluginTestHarness) -> None:
    with vsview_harness.vs_context():
        voutput = make_video_output(format=vs.GRAY8, width=16, height=16, num_frames=4)
        vsview_harness.set_voutput(voutput)
        vsview_harness.set_aoutput(make_audio_output(length=4000))
        proc = vsview_harness.create_node_processor(_SampleProcessor)

        inverted = proc.prepare(voutput.vs_output.clip)
        with inverted.get_frame(0) as f_inv:
            assert memoryview(f_inv[0])[0, 0] == 255

        proc.update_global_settings(enabled=False)
        passthrough = proc.prepare(voutput.vs_output.clip)
        with passthrough.get_frame(0) as f_raw:
            assert memoryview(f_raw[0])[0, 0] == 0

    assert vsview_harness.current_aoutput is not None
    assert vsview_harness.current_aoutput.vs_output.num_samples == 4000


@pytest.mark.qt
@pytest.mark.vpy("no-core")
def test_harness_view_timeline_and_playback_seek_contracts(vsview_harness: PluginTestHarness) -> None:
    with pytest.raises(NoCurrentVideoOutputError, match="No video output"):
        vsview_harness.playback_proxy.seek(0)

    with vsview_harness.vs_context():
        vsview_harness.set_voutput(make_video_output(width=16, height=16, num_frames=4))

    plugin = vsview_harness.create_plugin(_SamplePlugin)

    # Rect selections clamp to image bounds and dispatch hooks only on simulated user edits
    vsview_harness.current_view_proxy.simulate_rect_selection(
        plugin, QRect(-4, -4, 14, 16), group="crop", finished=True
    )
    assert vsview_harness.current_view_proxy.rect_selections(plugin, "crop")
    assert "rect_changed:crop:10x12" in plugin.events
    assert "rect_finished:crop:10x12" in plugin.events

    # Timeline notches normalize sequences and discard_notch removes only the targeted notch
    vsview_harness.timeline_proxy.add_notch(plugin, [1, 3], color=QColor("red"), label="marks", group="s1")
    vsview_harness.timeline_proxy.discard_notch(plugin, 1, group="s1")
    remaining = vsview_harness.timeline_proxy.notches(plugin, "s1")
    assert [(n.data, n.end_data) for n in remaining] == [(Frame(3), None)]
    assert list(vsview_harness.timeline_proxy.all_notches(plugin)) == ["s1"]

    # Playback seek enforces bounds, busy, and playing guards
    assert vsview_harness.playback_proxy.seek(-1) is False
    assert vsview_harness.playback_proxy.seek(4) is False
    assert vsview_harness.playback_proxy.seek(2) is True
    assert vsview_harness.current_frame == Frame(2)

    with vsview_harness.api.blocker(plugin):
        assert vsview_harness.playback_proxy.seek(1) is False

    vsview_harness.start_playback()
    assert vsview_harness.playback_proxy.seek(1) is False
    vsview_harness.stop_playback()


@pytest.mark.qt
def test_harness_view_input_simulation_helpers(vsview_harness: PluginTestHarness) -> None:
    class _InputRecorderPlugin(WidgetPluginBase[Any, Any]):
        identifier = "input_recorder"
        display_name = "Input Recorder"

        def __init__(self, parent: QWidget, api: PluginAPI) -> None:
            super().__init__(parent, api)
            self.recorded = list[tuple[Any, ...]]()

        @override
        def on_view_mouse_moved(self, event: QMouseEvent) -> None:
            self.recorded.append(("move", event.position().toPoint(), event.buttons(), event.modifiers()))

        @override
        def on_view_mouse_pressed(self, event: QMouseEvent) -> None:
            self.recorded.append(
                ("press", event.position().toPoint(), event.button(), event.buttons(), event.modifiers())
            )
            event.accept()

        @override
        def on_view_mouse_released(self, event: QMouseEvent) -> None:
            self.recorded.append(
                ("release", event.position().toPoint(), event.button(), event.buttons(), event.modifiers())
            )

        @override
        def on_view_key_press(self, event: QKeyEvent) -> None:
            self.recorded.append(("key_press", event.key(), event.modifiers(), event.text()))

        @override
        def on_view_key_release(self, event: QKeyEvent) -> None:
            self.recorded.append(("key_release", event.key(), event.modifiers(), event.text()))

        @override
        def on_view_context_menu(self, event: QContextMenuEvent) -> None:
            self.recorded.append(("context", event.pos(), event.reason(), event.modifiers()))
            event.ignore()

    view = vsview_harness.ensure_view(size=(64, 64))
    plugin = vsview_harness.create_plugin(_InputRecorderPlugin)

    view.simulate_mouse_move(
        QPointF(12.0, 18.0),
        buttons=Qt.MouseButton.LeftButton,
        modifiers=Qt.KeyboardModifier.ShiftModifier,
    )
    assert view.viewport.cursor_pos == QPoint(12, 18)

    press = view.simulate_mouse_press(
        QPoint(20, 24),
        button=Qt.MouseButton.RightButton,
        modifiers=Qt.KeyboardModifier.ControlModifier,
    )
    assert press.isAccepted()
    assert view.viewport.cursor_pos == QPoint(20, 24)

    view.simulate_mouse_release(QPoint(22, 26), button=Qt.MouseButton.RightButton)
    assert view.viewport.cursor_pos == QPoint(22, 26)

    view.simulate_key_press(Qt.Key.Key_A, modifiers=Qt.KeyboardModifier.AltModifier, text="a")
    view.simulate_key_release(Qt.Key.Key_A, modifiers=Qt.KeyboardModifier.AltModifier, text="a")

    ctx = view.simulate_context_menu(
        QPoint(30, 32),
        reason=QContextMenuEvent.Reason.Keyboard,
        modifiers=Qt.KeyboardModifier.ShiftModifier,
    )
    assert not ctx.isAccepted()
    assert view.viewport.cursor_pos == QPoint(30, 32)

    assert plugin.recorded == [
        ("move", QPoint(12, 18), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ShiftModifier),
        (
            "press",
            QPoint(20, 24),
            Qt.MouseButton.RightButton,
            Qt.MouseButton.RightButton,
            Qt.KeyboardModifier.ControlModifier,
        ),
        (
            "release",
            QPoint(22, 26),
            Qt.MouseButton.RightButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        ),
        ("key_press", Qt.Key.Key_A, Qt.KeyboardModifier.AltModifier, "a"),
        ("key_release", Qt.Key.Key_A, Qt.KeyboardModifier.AltModifier, "a"),
        ("context", QPoint(30, 32), QContextMenuEvent.Reason.Keyboard, Qt.KeyboardModifier.ShiftModifier),
    ]

    # Visibility gating suppresses simulated events while hidden
    vsview_harness.visibility_gating = True
    plugin.recorded.clear()
    view.simulate_mouse_move(QPoint(40, 40))
    view.simulate_key_press(Qt.Key.Key_Escape)
    assert plugin.recorded == []
    assert view.viewport.cursor_pos == QPoint(40, 40)


@pytest.mark.qt
def test_harness_blockers_notifications_and_idempotent_destroy(vsview_harness: PluginTestHarness) -> None:
    destroy_calls = 0

    def on_destroy() -> None:
        nonlocal destroy_calls
        destroy_calls += 1

    vsview_harness.register_on_destroy(on_destroy)

    # Concurrent blockers keep busy True until all holds release
    vsview_harness.refuse_next_blocker()
    with pytest.raises(BlockerRefusedError), vsview_harness.api.blocker():
        pass

    b1 = vsview_harness.api.blocker()
    b2 = vsview_harness.api.blocker()
    assert b1.acquire() is True
    assert b2.acquire() is True
    b1.release()
    assert vsview_harness.busy
    b2.release()
    assert not vsview_harness.busy

    vsview_harness.api.notify("hello")
    vsview_harness.api.statusMessage.emit("status")
    assert [n.message for n in vsview_harness.notifications] == ["hello"]
    assert vsview_harness.status_messages == ["status"]

    # destroy() is idempotent and refuses subsequent blockers
    vsview_harness.destroy()
    vsview_harness.destroy()
    assert destroy_calls == 1
    with pytest.raises(BlockerRefusedError), vsview_harness.api.blocker():
        pass


# Isolation helpers
def test_vsview_secrets_in_memory_keyring_contract(vsview_secrets: InMemoryKeyring) -> None:
    vsview_secrets.set_password("svc", "alice", "secret123")
    assert vsview_secrets.get_password("svc", "alice") == "secret123"
    assert vsview_secrets.stored == {("svc", "alice"): "secret123"}

    cred_any = vsview_secrets.get_credential("svc")
    assert cred_any is not None
    assert (cred_any.username, cred_any.password) == ("alice", "secret123")

    cred_named = vsview_secrets.get_credential("svc", "alice")
    assert cred_named is not None
    assert cred_named.password == "secret123"
    assert vsview_secrets.get_credential("svc", "bob") is None

    vsview_secrets.delete_password("svc", "alice")
    assert vsview_secrets.get_password("svc", "alice") is None
    with pytest.raises(vsview_secrets.errors.PasswordDeleteError, match="svc:alice"):
        vsview_secrets.delete_password("svc", "alice")


# Contract validators
@pytest.mark.qt
def test_assert_valid_plugin_and_module_accept_valid_plugins(qapp: QApplication) -> None:
    class _ValidModule:
        @hookimpl
        def vsview_register_toolpanel(self) -> type[WidgetPluginBase[Any, Any]]:
            return _SamplePlugin

        @hookimpl
        def vsview_get_video_processor(self) -> type[NodeProcessor[vs.VideoNode, Any, Any]]:
            return _SampleProcessor

    assert_valid_plugin(_SamplePlugin)
    assert_valid_plugin(_SampleProcessor)
    assert assert_valid_plugin_module(_ValidModule()) == [_SamplePlugin, _SampleProcessor]


@pytest.mark.qt
def test_assert_valid_plugin_rejects_contract_violations(qapp: QApplication) -> None:
    class _MissingIdPlugin(WidgetPluginBase[Any, Any]):
        display_name = "Missing Id"

    class _NoDefaultSettings(BaseModel):
        required_value: int

    class _BadSettingsPlugin(WidgetPluginBase[_NoDefaultSettings]):
        identifier = "bad_settings"
        display_name = "Bad Settings"

    class _UnimplementedProc(NodeProcessor[vs.VideoNode]):
        identifier = "unimpl_proc"
        display_name = "Unimpl"

    class _BadWidgetSettings(BaseModel):
        # FilePicker.get_value() returns None for empty text, which fails validation on non-optional str
        path: Annotated[str, FilePicker(label="Path")] = ""

    class _BadWidgetPlugin(WidgetPluginBase[_BadWidgetSettings]):
        identifier = "bad_widget"
        display_name = "Bad Widget"

    class _BadDependsSettings(BaseModel):
        child: Annotated[
            str,
            Dropdown(label="Child", items=lambda p: [(str(p), str(p))], depends_on="plugins.bad_dep.missing"),
        ] = "a"

    class _BadDependsPlugin(WidgetPluginBase[_BadDependsSettings]):
        identifier = "bad_dep"
        display_name = "Bad Dep"

    with pytest.raises(AssertionError, match="must define 'identifier'"):
        assert_valid_plugin(_MissingIdPlugin)
    with pytest.raises(AssertionError, match="could not be instantiated with defaults"):
        assert_valid_plugin(_BadSettingsPlugin)
    with pytest.raises(AssertionError, match=r"must override prepare\(\)"):
        assert_valid_plugin(_UnimplementedProc)
    with pytest.raises(AssertionError, match="widget metadata failed during UI round-trip"):
        assert_valid_plugin(_BadWidgetPlugin, check_settings_widgets=True)
    with pytest.raises(AssertionError, match="does not match any field"):
        assert_valid_plugin(_BadDependsPlugin, check_settings_widgets=True)


def test_assert_valid_plugin_module_rejects_bad_hook_empty_and_duplicate_ids() -> None:
    class _UnknownHookModule:
        @hookimpl
        def vsview_nonexistent_hook(self) -> None:
            return None

    class _EmptyModule:
        pass

    class _DupA(WidgetPluginBase[Any, Any]):
        identifier = "dup_id"
        display_name = "A"

    class _DupB(WidgetPluginBase[Any, Any]):
        identifier = "dup_id"
        display_name = "B"

    class _DupModule:
        @hookimpl
        def vsview_register_tooldock(self) -> type[WidgetPluginBase[Any, Any]]:
            return _DupA

        @hookimpl
        def vsview_register_toolpanel(self) -> type[WidgetPluginBase[Any, Any]]:
            return _DupB

    with pytest.raises(AssertionError, match="Invalid vsview hook implementation"):
        assert_valid_plugin_module(_UnknownHookModule(), check_settings_widgets=False)
    with pytest.raises(AssertionError, match="did not register any plugins"):
        assert_valid_plugin_module(_EmptyModule(), check_settings_widgets=False)
    with pytest.raises(AssertionError, match="Duplicate plugin identifier"):
        assert_valid_plugin_module(_DupModule(), check_settings_widgets=False)


# Tool extension helpers
def test_frameprops_harness_isolation_and_validator_rejections() -> None:
    class _DemoFramePropsModule:
        @frameprops_hookimpl
        def vsview_frameprops_register_category_matchers(self) -> CategoryMatcher:
            return CategoryMatcher(name="Demo", priority=10, exact_matches={"DemoProp"})

        @frameprops_hookimpl
        def vsview_frameprops_register_formatter_properties(self) -> FormatterProperty:
            return FormatterProperty(prop_key="DemoProp", value_formatter=lambda v: f"demo={v}")

    class _CrashingFramePropsModule:
        @frameprops_hookimpl
        def vsview_frameprops_register_category_matchers(self) -> CategoryMatcher:
            return CategoryMatcher(name="Ok", exact_matches={"OkProp"})

        @frameprops_hookimpl
        def vsview_frameprops_register_formatter_properties(self) -> list[FormatterProperty]:
            raise RuntimeError("broken formatter hook")

    cats, fmts = assert_valid_frameprops_module(_DemoFramePropsModule())
    assert [c.name for c in cats] == ["Demo"]
    assert [f.prop_key for f in fmts] == ["DemoProp"]

    with pytest.raises(AssertionError, match="broken formatter hook"):
        assert_valid_frameprops_module(_CrashingFramePropsModule())

    with FramePropsTestHarness() as fp:
        fp.load_builtins().register_module(_DemoFramePropsModule())
        assert fp.get_category("DemoProp") == "Demo"
        assert fp.format_value("DemoProp", 42) == "demo=42"
        with pytest.raises(RuntimeError, match="cannot be re-entered"), fp:
            pass

    # Global registries must not retain DemoProp after context exit
    assert CategoryRegistry.get_category("DemoProp") == "Other"
    assert not FormatterRegistry.has_formatter("DemoProp")


def test_scening_helpers_and_validator_rejections() -> None:
    class _DemoParser(Parser):
        filter = FileFilter("Demo", "demo")

        @override
        def parse(self, io: BinaryIO, name: str, fps: Fraction) -> SceneRow:
            lines = io.read().decode("utf-8").strip().splitlines()
            ranges = [RangeFrame(start=int(a), end=int(b)) for a, b in (line.split("-") for line in lines)]
            return SceneRow(name=name, color=self.get_color(), ranges=ranges)

    class _DemoSerializer(Serializer):
        filter = FileFilter("Demo", "demo")

        @override
        def serialize(self, io: BinaryIO, ranges: Iterator[UnifiedRange]) -> None:
            for item in ranges:
                start, end = item.as_frames()
                io.write(f"{start}-{end}\n".encode())

    class _DemoSceningModule:
        @scening_hookimpl
        def vsview_scening_register_parser(self) -> Parser:
            return _DemoParser()

        @scening_hookimpl
        def vsview_scening_register_serializer(self) -> Serializer:
            return _DemoSerializer()

    class _MissingFilterParser(Parser):
        @override
        def parse(self, io: BinaryIO, name: str, fps: Fraction) -> list[SceneRow]:
            return []

    class _BadSceningModule:
        @scening_hookimpl
        def vsview_scening_register_parser(self) -> Parser:
            return _MissingFilterParser()

    class _CrashingSceningModule:
        @scening_hookimpl
        def vsview_scening_register_parser(self) -> Parser:
            return _DemoParser()

        @scening_hookimpl
        def vsview_scening_register_serializer(self) -> Serializer:
            raise RuntimeError("serializer hook boom")

    parsers, serializers = assert_valid_scening_module(_DemoSceningModule())
    assert len(parsers) == 1
    assert len(serializers) == 1

    with pytest.raises(ValueError, match="without leading"):
        FileFilter("Bad", ".demo")
    with pytest.raises(AssertionError, match="must define a FileFilter"):
        assert_valid_scening_module(_BadSceningModule())
    with pytest.raises(AssertionError, match="serializer hook boom"):
        assert_valid_scening_module(_CrashingSceningModule())

    parser = parsers[0]
    for payload_in in ("10-20\n30-40\n", b"10-20\n30-40\n", BytesIO(b"10-20\n30-40\n")):
        rows = run_scening_parser(parser, payload_in, name="ep01")
        assert len(rows) == 1
        assert rows[0].name == "ep01"
        assert isinstance(rows[0].color, QColor)
        assert [(r.start, r.end) for r in rows[0].ranges] == [(10, 20), (30, 40)]
        assert not hasattr(parser, "get_color")

    assert run_scening_serializer(serializers[0], [RangeFrame(start=10, end=20)], fps=Fraction(24, 1)) == b"10-20\n"
    assert (
        run_scening_serializer(
            serializers[0],
            [RangeTime(start=timedelta(seconds=0.5), end=timedelta(seconds=1.0))],
            fps=Fraction(24, 1),
        )
        == b"12-24\n"
    )
    # VFR sentinel fps=0 must not raise ZeroDivisionError
    assert (
        run_scening_serializer(serializers[0], [RangeTime(start=timedelta(seconds=1.0))], fps=Fraction(0)) == b"0-0\n"
    )


@pytest.mark.qt
def test_qt_thread_affinity_guard_warns_on_background_ui_violations(qtbot: QtBot) -> None:
    class _HelperLabel(QLabel):
        def pure_python_helper(self) -> str:
            return "safe"

    label = _HelperLabel("ok")
    qtbot.addWidget(label)
    img = QImage(4, 4, QImage.Format.Format_RGB888)

    def run_worker_checks() -> None:
        # Allowed operations (must NOT warn)
        _ = label.thread()
        _ = label.pure_python_helper()
        worker_timer = QTimer()
        worker_timer.deleteLater()

        # Disallowed operations (each must warn)
        label.setText("bad")
        _ = QPixmap.fromImage(img)
        _ = QPixmap(4, 4)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", QtThreadAffinityWarning)
        worker = threading.Thread(target=run_worker_checks, name="TestAffinityWorker")
        worker.start()
        worker.join(timeout=2.0)

    messages = [str(w.message) for w in caught if issubclass(w.category, QtThreadAffinityWarning)]
    assert len(messages) == 3
    assert any("QLabel.setText" in m or "_HelperLabel.setText" in m for m in messages)
    assert any("QPixmap.fromImage" in m for m in messages)
    assert any("QPixmap() instantiated" in m for m in messages)


def _external_plugin_test_module() -> None:
    import gc
    from typing import Any

    import pytest
    from PySide6.QtWidgets import QApplication, QWidget

    from vsview.api import PluginAPI, WidgetPluginBase, hookimpl
    from vsview.app.main import Application
    from vsview.testing import InMemoryKeyring, PluginTestHarness, assert_valid_plugin_module, make_video_output

    class ExternalPlugin(WidgetPluginBase[Any, Any]):
        identifier = "ext_plugin"
        display_name = "External"

        def __init__(self, parent: QWidget, api: PluginAPI) -> None:
            assert isinstance(parent, QWidget)
            assert isinstance(api, PluginAPI)
            super().__init__(parent, api)

    class ExternalHooks:
        @hookimpl
        def vsview_register_toolpanel(self) -> type[WidgetPluginBase[Any, Any]]:
            return ExternalPlugin

    @pytest.mark.vpy("no-core")
    def test_external(
        qapp: QApplication,
        vsview_harness: PluginTestHarness,
        vsview_secrets: InMemoryKeyring,
    ) -> None:
        assert isinstance(qapp, QApplication)
        assert isinstance(qapp, Application)
        assert isinstance(vsview_harness, PluginTestHarness)
        assert isinstance(vsview_secrets, InMemoryKeyring)
        assert gc.isenabled() is False
        assert vsview_secrets.stored == {}
        assert assert_valid_plugin_module(ExternalHooks()) == [ExternalPlugin]

        with vsview_harness.vs_context():
            vsview_harness.set_voutput(make_video_output(width=16, height=16, num_frames=2))

        plugin = vsview_harness.create_plugin(ExternalPlugin)
        plugin.api.notify("ready")
        assert [n.message for n in vsview_harness.notifications] == ["ready"]


@pytest.mark.integration
@pytest.mark.qt
@pytest.mark.parametrize("mode", ["pytest_plugins", "cli_flag"])
def test_out_of_tree_plugin_activation(tmp_path: Path, mode: str) -> None:
    """Verify third-party repos can enable vsview.testing via pytest_plugins or -p without tests/conftest.py."""
    extra_args: list[str]
    if mode == "pytest_plugins":
        (tmp_path / "conftest.py").write_text('pytest_plugins = ["vsview.testing"]\n', encoding="utf-8")
        extra_args = []
    else:
        extra_args = ["-p", "vsview.testing"]

    (tmp_path / "test_third_party.py").write_text(script_source(_external_plugin_test_module), encoding="utf-8")

    clean_env = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS" and not k.startswith("COV_CORE_")}
    clean_env["QT_QPA_PLATFORM"] = "offscreen"

    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-o", "addopts=", *extra_args, "--color=no", "-q"],
        cwd=tmp_path,
        env=clean_env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert "1 passed" in result.stdout
