from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

import pytest
import vapoursynth as vs
from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QContextMenuEvent, QMouseEvent
from PySide6.QtWidgets import QApplication, QBoxLayout, QCheckBox, QFrame, QLineEdit, QSpinBox, QToolButton
from pytest_mock import MockerFixture
from pytestqt.qtbot import QtBot
from vsengine.policy import ManagedEnvironment

from vsview.app.outputs.video import VideoOutput
from vsview.app.packing import Packer
from vsview.app.settings import SettingsManager
from vsview.app.tools.colorpicker.plugin import ColorPickerPlugin, TrackingState
from vsview.app.tools.cropping.plugin import RegionSelectorPlugin
from vsview.app.tools.frame_strip.constants import MAX_NEIGHBOR_COUNT
from vsview.app.tools.frame_strip.plugin import FrameStripPlugin
from vsview.app.tools.frameprops.plugin import FramePropPreviewGraphicsView, FramePropsModel, FramePropsPlugin
from vsview.app.views.notifications import Notification

if TYPE_CHECKING:
    from tests.harness import HarnessGraphicsViewProxy, HarnessPluginController

pytestmark = [pytest.mark.unit, pytest.mark.qt, pytest.mark.vpy("no-core")]


@pytest.fixture(autouse=True)
def _use_qt_event_loop(qt_event_loop: Any) -> Any:
    return qt_event_loop


@pytest.fixture
def plugin_controller(
    plugin_controller: HarnessPluginController,
    vpy_env_factory: Callable[[], ManagedEnvironment],
    create_test_video_output: Callable[[int], VideoOutput],
) -> HarnessPluginController:
    env = vpy_env_factory()
    with env.use():
        voutput = create_test_video_output(100)
    plugin_controller.env = env
    plugin_controller.set_current_voutput(voutput)
    return plugin_controller


# RegionSelectorPlugin Tests
def _set_crop_rect(plugin: RegionSelectorPlugin, rect: QRect, *, finished: bool = False) -> None:
    # Simulates the user editing the crop rect in the view, so the harness notifies the hook
    view = cast("HarnessGraphicsViewProxy", plugin.api.current_view)
    view.add_rect_selection(
        plugin, rect, rect_id=RegionSelectorPlugin.RECT_SELECTION_ID, finished=finished, from_user=True
    )


def _crop_rect_is_enabled(plugin_controller: HarnessPluginController, plugin: RegionSelectorPlugin) -> bool:
    # The harness exposes the fake view's raw armed target for assertions
    armed = plugin_controller.current_view_proxy.testing._editable_selection
    return armed == (plugin_controller.plugin_keys.key(plugin), RegionSelectorPlugin.RECT_SELECTION_ID)


def test_region_selector_instantiation(plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(RegionSelectorPlugin)
    assert plugin.api is plugin_controller.api
    assert plugin.crop_rect.isEmpty()
    assert plugin.enable_btn.isChecked() is False
    assert plugin_controller.current_view_proxy.testing._editable_selection is None

    assert plugin.left_box.value() == 0
    assert plugin.right_box.value() == 0
    assert plugin.top_box.value() == 0
    assert plugin.bottom_box.value() == 0
    assert plugin.width_box.value() == 0
    assert plugin.height_box.value() == 0


def test_region_selector_selection_update_and_mod_clamping(plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(RegionSelectorPlugin)

    # 1. Even coordinates on 64x64 video (already mod 2 aligned)
    aligned_rect = QRect(10, 10, 30, 30)
    _set_crop_rect(plugin, aligned_rect)

    assert plugin.crop_rect == aligned_rect
    assert plugin.left_box.value() == 10
    assert plugin.top_box.value() == 10
    assert plugin.width_box.value() == 30
    assert plugin.height_box.value() == 30
    assert plugin.right_box.value() == 24  # 64 - (10 + 30)
    assert plugin.bottom_box.value() == 24  # 64 - (10 + 30)

    # Also verify spinbox direct references
    assert plugin.left_spin.value() == 10
    assert plugin.top_spin.value() == 10
    assert plugin.width_spin.value() == 30
    assert plugin.height_spin.value() == 30

    # 2. Odd coordinates requiring modulus clamping (mod 2)
    # x=9 -> x0=8, y=7 -> y0=6, x+w=40 -> x1=40, y+h=32 -> y1=32
    # w=32, h=26
    unaligned_rect = QRect(9, 7, 31, 25)
    _set_crop_rect(plugin, unaligned_rect)

    expected_clamped = QRect(8, 6, 32, 26)
    assert plugin.crop_rect == expected_clamped
    assert plugin.left_box.value() == 8
    assert plugin.top_box.value() == 6
    assert plugin.width_box.value() == 32
    assert plugin.height_box.value() == 26
    assert plugin.right_box.value() == 24  # 64 - 40
    assert plugin.bottom_box.value() == 32  # 64 - 32


def test_region_selector_aspect_ratio_and_command_labels(plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(RegionSelectorPlugin)

    # Before selection, the command labels show a placeholder, not the raw template
    assert [label.text() for label in plugin.cmd_labels] == ["No selection"] * 3

    # Set selection and verify crop script label formatting
    test_rect = QRect(10, 10, 30, 30)
    _set_crop_rect(plugin, test_rect)

    assert plugin.command_label.text() == "std.Crop(10, 24, 10, 24)"
    assert len(plugin.cmd_labels) == 3
    assert plugin.cmd_labels[0].text() == "std.Crop(10, 24, 10, 24)"
    assert plugin.cmd_labels[1].text() == "std.CropRel(10, 24, 10, 24)"
    assert plugin.cmd_labels[2].text() == "std.CropAbs(30, 30, 10, 10)"

    # Simulate 16:9 aspect ratio preset calculation (32x18 on 64x64)
    rect_16_9 = QRect(16, 22, 32, 18)
    _set_crop_rect(plugin, rect_16_9)
    assert plugin.command_label.text() == "std.Crop(16, 16, 22, 24)"

    # Simulate 4:3 aspect ratio preset calculation (32x24 on 64x64)
    rect_4_3 = QRect(16, 20, 32, 24)
    _set_crop_rect(plugin, rect_4_3)
    assert plugin.command_label.text() == "std.Crop(16, 16, 20, 20)"

    # Clear selection shows the placeholder again
    plugin.clear_btn.click()
    assert plugin.crop_rect.isEmpty()
    assert plugin.command_label.text() == "No selection"


def test_region_selector_copy_buttons_follow_the_selection(plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(RegionSelectorPlugin)
    copy_buttons = [row.copy_btn for row in plugin.cmd_rows]
    assert [btn.isEnabled() for btn in copy_buttons] == [False] * 3

    _set_crop_rect(plugin, QRect(10, 10, 30, 30))
    assert [btn.isEnabled() for btn in copy_buttons] == [True] * 3

    plugin.clear_btn.click()
    assert [btn.isEnabled() for btn in copy_buttons] == [False] * 3


@pytest.mark.parametrize(
    ("fmt", "mod", "selection", "expected", "expected_steps"),
    [
        (vs.YUV420P8, 1, QRect(9, 7, 31, 25), QRect(8, 6, 32, 26), (2, 2)),
        (vs.YUV422P8, 1, QRect(9, 7, 31, 25), QRect(8, 7, 32, 25), (2, 1)),
        (vs.YUV411P8, 2, QRect(10, 7, 31, 25), QRect(8, 6, 36, 26), (4, 2)),
        (vs.YUV420P8, 3, QRect(9, 7, 31, 25), QRect(6, 6, 36, 30), (6, 6)),
        (vs.YUV444P8, 1, QRect(9, 7, 31, 25), QRect(9, 7, 31, 25), (1, 1)),
    ],
    ids=["420-mod1", "422-mod1", "411-mod2", "420-mod3", "444-mod1"],
)
def test_region_selector_mod_follows_the_clip_subsampling(
    plugin_controller: HarnessPluginController,
    fmt: vs.PresetVideoFormat,
    mod: int,
    selection: QRect,
    expected: QRect,
    expected_steps: tuple[int, int],
) -> None:
    assert plugin_controller.env

    voutput = _make_colored_voutput(plugin_controller.env, fmt, [16, 128, 128], _Matrix=vs.MATRIX_BT709)
    plugin_controller.set_current_voutput(voutput)
    plugin = plugin_controller.create_plugin(RegionSelectorPlugin)
    plugin.update_global_settings(mod=mod)

    _set_crop_rect(plugin, selection)

    assert plugin.crop_rect == expected
    assert (plugin.left_spin.singleStep(), plugin.top_spin.singleStep()) == expected_steps


def test_region_selector_toggle_action_and_shortcut(plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(RegionSelectorPlugin)

    def is_rect_selection_enabled() -> bool:
        return _crop_rect_is_enabled(plugin_controller, plugin)

    # Initial state
    assert plugin.enable_btn.isChecked() is False
    assert is_rect_selection_enabled() is False

    # Toggle via button click
    plugin.enable_btn.click()
    assert plugin.enable_btn.isChecked() is True
    assert is_rect_selection_enabled() is True

    plugin.enable_btn.click()
    assert plugin.enable_btn.isChecked() is False
    assert is_rect_selection_enabled() is False

    # Toggle via button toggle
    plugin.enable_btn.toggle()
    assert plugin.enable_btn.isChecked() is True
    assert is_rect_selection_enabled() is True

    # on_hide turns off selection
    plugin.on_hide()
    assert plugin.enable_btn.isChecked() is False
    assert is_rect_selection_enabled() is False


def test_region_selector_spinbox_edits_update_view(plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(RegionSelectorPlugin)

    # Set initial selection
    _set_crop_rect(plugin, QRect(10, 10, 30, 30))

    # Edit left_spin: value changed triggers view rect selection update
    plugin.left_spin.setValue(12)
    stored = plugin_controller.current_view_proxy.testing._rect_selections[plugin_controller.plugin_keys.key(plugin)]
    assert stored[RegionSelectorPlugin.RECT_SELECTION_ID].x() == 12
    assert plugin.left_box.value() == 12


# ColorPickerPlugin Tests
def test_color_picker_instantiation(plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(ColorPickerPlugin)
    assert plugin.tracking == TrackingState.INACTIVE
    assert plugin.eyedropper_btn.isChecked() is False
    assert plugin.position_label.text() == "Pos: —, —"
    assert plugin.position_label.cursor_pos == QPoint(0, 0)


def test_color_picker_tracking_state_transitions(plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(ColorPickerPlugin)

    # Inactive -> Active via eyedropper button
    plugin.eyedropper_btn.click()
    assert plugin.tracking == TrackingState.ACTIVE
    assert plugin.eyedropper_btn.isChecked() is True

    assert plugin_controller.current_view_proxy.viewport.testing._cursor == Qt.CursorShape.CrossCursor

    # Active -> Deactivating via Right Mouse Button Press
    press_event = QMouseEvent(
        QEvent.Type.MouseButtonPress,
        QPointF(10, 10),
        QPointF(10, 10),
        Qt.MouseButton.RightButton,
        Qt.MouseButton.RightButton,
        Qt.KeyboardModifier.NoModifier,
    )
    plugin.on_view_mouse_pressed(press_event)
    assert plugin.tracking == TrackingState.DEACTIVATING
    assert plugin_controller.current_view_proxy.viewport.testing._cursor == Qt.CursorShape.OpenHandCursor

    # Deactivating -> Inactive via Context Menu Event
    context_event = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, QPoint(10, 10), QPoint(10, 10))
    plugin.on_view_context_menu(context_event)
    assert plugin.tracking == TrackingState.INACTIVE
    assert plugin.eyedropper_btn.isChecked() is False


def test_color_picker_mouse_move_and_position_label(qtbot: QtBot, plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(ColorPickerPlugin)
    plugin.eyedropper_btn.setChecked(True)

    # Simulate mouse movement to (15, 25)
    move_event = QMouseEvent(
        QEvent.Type.MouseMove,
        QPointF(15, 25),
        QPointF(15, 25),
        Qt.MouseButton.NoButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )
    plugin.on_view_mouse_moved(move_event)
    qtbot.waitUntil(lambda: plugin.position_label.cursor_pos == QPoint(15, 25))

    assert plugin.position_label.cursor_pos == QPoint(15, 25)
    assert plugin.position_label.text() == "Pos: 15, 25"

    # Verify black frame source and rendered values
    assert plugin.src_labels["Dec"][0].text().strip() == "0"
    assert plugin.src_labels["Hex"][0].text().strip() == "0"
    assert plugin.src_labels["Norm"][0].text() == f"{0.0:.5f}"

    assert plugin.rgb_labels["Dec"][0].text() == "0"
    assert plugin.rgb_labels["Hex"][0].text() == "00"
    assert plugin.rgb_labels["Norm"][0].text() == f"{0.0:.5f}"
    assert plugin.rgb_labels["HLS"][0].text() == "0°"
    assert plugin.rgb_labels["HSV"][0].text() == "0°"


def test_color_picker_decimals_nb_setting_update(qtbot: QtBot, plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(ColorPickerPlugin)
    plugin.eyedropper_btn.setChecked(True)

    # Trigger initial update
    move_event = QMouseEvent(
        QEvent.Type.MouseMove,
        QPointF(10, 10),
        QPointF(10, 10),
        Qt.MouseButton.NoButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )
    plugin.on_view_mouse_moved(move_event)
    qtbot.waitUntil(lambda: plugin.position_label.cursor_pos == QPoint(10, 10))

    # Verify default 5 decimals
    assert plugin.settings.global_.decimals_nb == 5
    assert plugin.src_labels["Norm"][0].text() == "0.00000"
    assert plugin.rgb_labels["Norm"][0].text() == "0.00000"

    # A global change reaches the plugin when the settings are saved, as on Apply in the Settings dialog
    plugin.update_global_settings(decimals_nb=2)
    SettingsManager.save_global()
    qtbot.waitUntil(lambda: plugin.rgb_labels["Norm"][0].text() == "0.00")

    assert plugin.settings.global_.decimals_nb == 2
    assert plugin.src_labels["Norm"][0].text() == "0.00"
    assert plugin.rgb_labels["Norm"][0].text() == "0.00"

    plugin.update_global_settings(decimals_nb=4)
    SettingsManager.save_global()
    qtbot.waitUntil(lambda: plugin.rgb_labels["Norm"][0].text() == "0.0000")

    assert plugin.settings.global_.decimals_nb == 4
    assert plugin.src_labels["Norm"][0].text() == "0.0000"
    assert plugin.rgb_labels["Norm"][0].text() == "0.0000"


def test_color_picker_copy_row(qtbot: QtBot, plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(ColorPickerPlugin)
    plugin.eyedropper_btn.setChecked(True)

    move_event = QMouseEvent(
        QEvent.Type.MouseMove,
        QPointF(5, 5),
        QPointF(5, 5),
        Qt.MouseButton.NoButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )
    plugin.on_view_mouse_moved(move_event)
    qtbot.waitUntil(lambda: plugin.position_label.cursor_pos == QPoint(5, 5))

    notifications = list[Notification]()
    plugin_controller.notificationRequested.connect(notifications.append)

    # Click copy button via user interaction with qtbot
    copy_btn = plugin.src_copy_btns["Dec"]
    qtbot.mouseClick(copy_btn, Qt.MouseButton.LeftButton)

    assert QApplication.clipboard().text() == "0  , 0  , 0  "
    assert notifications == [Notification("Copied '0  , 0  , 0  ' to clipboard", Notification.Severity.SUCCESS)]


def _make_colored_voutput(
    env: ManagedEnvironment, fmt: vs.PresetVideoFormat, color: list[int], **props: int
) -> VideoOutput:
    with env.use():
        clip = env.core.std.BlankClip(length=10, width=64, height=64, format=fmt, fpsnum=24, fpsden=1, color=color)
        clip = env.core.std.SetFrameProps(clip, _Primaries=vs.PRIMARIES_BT709, _Transfer=vs.TRANSFER_BT709, **props)
        packer = Packer()
        voutput = VideoOutput(vs.VideoOutputTuple(clip, None, 0), 0, packer)
        voutput.prepared_clip = packer.pack_clip(clip, None)
        return voutput


@pytest.mark.parametrize(
    ("fmt", "color", "props", "expected_norm"),
    [
        (vs.RGB24, [0, 0, 0], {"_Matrix": vs.MATRIX_RGB}, ["0.00000", "0.00000", "0.00000"]),
        (vs.RGB24, [128, 128, 128], {"_Matrix": vs.MATRIX_RGB}, ["0.50196", "0.50196", "0.50196"]),
        (vs.RGB24, [255, 0, 255], {"_Matrix": vs.MATRIX_RGB}, ["1.00000", "0.00000", "1.00000"]),
        (vs.RGB48, [0, 32768, 65535], {"_Matrix": vs.MATRIX_RGB}, ["0.00000", "0.50001", "1.00000"]),
        (vs.YUV444P8, [235, 128, 128], {"_Matrix": vs.MATRIX_BT709}, ["1.00000", "0.50000", "0.50000"]),
        (vs.YUV444P8, [16, 16, 240], {"_Matrix": vs.MATRIX_BT709}, ["0.00000", "0.00000", "1.00000"]),
    ],
    ids=["rgb24-black", "rgb24-grey", "rgb24-magenta", "rgb48", "yuv-white", "yuv-chroma-bounds"],
)
def test_color_picker_source_norm_row(
    qtbot: QtBot,
    plugin_controller: HarnessPluginController,
    fmt: vs.PresetVideoFormat,
    color: list[int],
    props: dict[str, int],
    expected_norm: list[str],
) -> None:
    assert plugin_controller.env is not None
    plugin_controller.set_current_voutput(_make_colored_voutput(plugin_controller.env, fmt, color, **props))
    plugin = plugin_controller.create_plugin(ColorPickerPlugin)
    plugin.eyedropper_btn.setChecked(True)

    plugin.on_view_mouse_moved(
        QMouseEvent(
            QEvent.Type.MouseMove,
            QPointF(5, 5),
            QPointF(5, 5),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
    )
    qtbot.waitUntil(lambda: plugin.position_label.cursor_pos == QPoint(5, 5))

    assert [label.text() for label in plugin.src_labels["Norm"]] == expected_norm


# FramePropsPlugin Tests
def test_frameprops_instantiation(plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(FramePropsPlugin)
    assert plugin.api is plugin_controller.api
    assert plugin.categorize_toggle.isChecked() is True
    assert plugin.stack.currentIndex() == 1  # categorize_tree
    assert isinstance(plugin.search_box, QLineEdit)
    assert plugin.search_box.placeholderText() == "Filter properties..."
    assert plugin.search_box.isClearButtonEnabled() is True


def test_frameprops_load_properties_on_frame_change(plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(FramePropsPlugin)

    # Load frame 0 props
    plugin_controller.set_current_frame(0)

    assert plugin.history_combo.count() == 1
    assert "Frame 0 (Current)" in plugin.history_combo.currentText()

    # Raw table inspection
    table_model = plugin.raw_table.model()
    raw_keys = [str(table_model.index(r, 0).data()) for r in range(table_model.rowCount())]
    assert "_Matrix" in raw_keys
    assert "_Primaries" in raw_keys
    assert "_Transfer" in raw_keys

    # Categorize tree inspection
    tree_model = plugin.categorize_tree.current_model
    category_names = [str(tree_model.index(r, 0).data()) for r in range(tree_model.rowCount())]
    assert "Video" in category_names

    # Check formatted values under Video category
    video_item = tree_model.category_items["Video"]
    video_props = {video_item.child(r, 0).text(): video_item.child(r, 2).text() for r in range(video_item.rowCount())}
    assert video_props.get("_Primaries") == "BT.709"
    assert video_props.get("_Transfer") == "BT.709"

    # Move to frame 1
    plugin_controller.set_current_frame(1)
    assert plugin.history_combo.count() == 2
    assert "Frame 1 (Current)" in plugin.history_combo.currentText()


def test_frameprops_destroy_clears_both_models(plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(FramePropsPlugin)
    plugin_controller.set_current_frame(0)
    assert plugin.raw_table.current_model.rowCount() > 0
    assert plugin.categorize_tree.current_model.rowCount() > 0

    plugin_controller.destroy()

    assert plugin.raw_table.current_model.rowCount() == 0
    assert plugin.categorize_tree.current_model.rowCount() == 0


def test_frameprops_column_width_is_saved_once_after_a_resize(
    qtbot: QtBot, plugin_controller: HarnessPluginController, mocker: MockerFixture
) -> None:
    plugin = plugin_controller.create_plugin(FramePropsPlugin)
    plugin.categorize_toggle.setChecked(True)
    spy = mocker.spy(plugin, "update_local_settings")
    header = plugin.categorize_tree.header()

    for width in (120, 130, 140):
        header.resizeSection(0, width)

    assert spy.call_count == 0
    qtbot.waitUntil(lambda: spy.call_count == 1, timeout=2000)
    assert plugin.settings.local_.tree_column_widths == {0: 140}


def test_frameprops_search_filter_box(plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(FramePropsPlugin)
    plugin_controller.set_current_frame(0)

    table = plugin.raw_table
    model = table.model()
    total_rows = model.rowCount()
    assert total_rows == 5

    # Initially, no rows hidden
    assert all(not table.isRowHidden(r) for r in range(total_rows))

    # Filter for "_Matrix"
    plugin.search_box.setText("_Matrix")

    matrix_rows = [r for r in range(total_rows) if str(model.index(r, 0).data()) == "_Matrix"]
    other_rows = [r for r in range(total_rows) if str(model.index(r, 0).data()) != "_Matrix"]

    assert len(matrix_rows) == 1
    assert not table.isRowHidden(matrix_rows[0])
    assert all(table.isRowHidden(r) for r in other_rows)

    # Filter with case-insensitivity: "matrix"
    plugin.search_box.setText("matrix")
    assert not table.isRowHidden(matrix_rows[0])
    assert all(table.isRowHidden(r) for r in other_rows)

    # Also check categorized tree filtering
    tree = plugin.categorize_tree
    tree_model = tree.current_model
    video_item = tree_model.category_items["Video"]
    video_cat_index = tree_model.indexFromItem(video_item)

    child_keys = [video_item.child(r, 0).text() for r in range(video_item.rowCount())]
    for r, k in enumerate(child_keys):
        if "matrix" in k.lower():
            assert not tree.isRowHidden(r, video_cat_index)
        else:
            assert tree.isRowHidden(r, video_cat_index)

    # Clear filter restores visibility
    plugin.search_box.clear()
    assert all(not table.isRowHidden(r) for r in range(total_rows))
    assert all(not tree.isRowHidden(r, video_cat_index) for r in range(video_item.rowCount()))


def test_frameprops_categorize_and_format_toggles(plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(FramePropsPlugin)
    plugin_controller.set_current_frame(0)

    # Categorize toggle
    assert plugin.categorize_toggle.isChecked() is True
    assert plugin.stack.currentIndex() == 1  # categorize_tree

    plugin.categorize_toggle.setChecked(False)
    assert plugin.stack.currentIndex() == 0  # raw_table
    assert plugin.formatted_toggle.isEnabled() is False

    plugin.categorize_toggle.setChecked(True)
    assert plugin.stack.currentIndex() == 1  # categorize_tree
    assert plugin.formatted_toggle.isEnabled() is True

    # Format toggle shows/hides Formatted column in tree view
    plugin.formatted_toggle.setChecked(True)
    assert plugin.categorize_tree.header().isSectionHidden(FramePropsModel.FORMATTED_COLUMN) is False

    plugin.formatted_toggle.setChecked(False)
    assert plugin.categorize_tree.header().isSectionHidden(FramePropsModel.FORMATTED_COLUMN) is True


def test_frameprops_history_navigation_buttons(plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(FramePropsPlugin)

    # Populate frames 0, 1, 2 in history
    plugin_controller.set_current_frame(0)
    plugin_controller.set_current_frame(1)
    plugin_controller.set_current_frame(2)

    assert plugin.history_combo.count() == 3
    assert plugin.history_combo.currentIndex() == 2
    assert plugin.prev_btn.isEnabled() is True
    assert plugin.next_btn.isEnabled() is False

    # Navigate backward using prev_btn
    plugin.prev_btn.click()
    assert plugin.history_combo.currentIndex() == 1
    assert plugin.prev_btn.isEnabled() is True
    assert plugin.next_btn.isEnabled() is True

    plugin.prev_btn.click()
    assert plugin.history_combo.currentIndex() == 0
    assert plugin.prev_btn.isEnabled() is False
    assert plugin.next_btn.isEnabled() is True

    # Navigate forward using next_btn
    plugin.next_btn.click()
    assert plugin.history_combo.currentIndex() == 1


def test_frameprops_videoframe_preview_lifecycle(qtbot: QtBot, plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(FramePropsPlugin)
    plugin_controller.set_current_frame(0)

    # Create dummy VideoFrame property
    assert plugin_controller.env is not None
    with plugin_controller.env.use():
        dummy_clip = plugin_controller.env.core.std.BlankClip(width=32, height=32, format=vs.RGB24, length=1)
        dummy_frame = dummy_clip.get_frame(0)

    # Show preview via public signal contract
    plugin.raw_table.previewRequested.emit(dummy_frame, "_AlphaFrame")
    assert plugin.preview_label.text() == "Preview: '_AlphaFrame'"
    assert plugin.splitter.sizes()[1] > 0

    # Hide preview via close button user click
    close_btns = [b for b in plugin.preview_container.findChildren(QToolButton) if b.toolTip() == "Close preview"]
    assert len(close_btns) == 1
    close_btn = close_btns[0]
    close_btn.click()

    qtbot.waitUntil(lambda: plugin.splitter.sizes()[1] == 0)
    assert plugin.splitter.sizes()[1] == 0
    assert plugin.current_preview_key is None


@pytest.mark.parametrize("format_id", [vs.RGB24, vs.GRAY8, vs.YUV420P8], ids=lambda fmt: fmt.name)
def test_frameprop_preview_graphics_view_set_frame_does_not_close_frame(
    qtbot: QtBot,
    plugin_controller: HarnessPluginController,
    format_id: vs.ColorFamily | int,
) -> None:
    # Arrange: instantiate graphics view with harness api
    assert plugin_controller.env is not None
    view = FramePropPreviewGraphicsView(None, plugin_controller.api)
    qtbot.addWidget(view)

    with plugin_controller.env.use():
        clip = vs.core.std.BlankClip(width=32, height=32, format=format_id, length=1)
        matrix = vs.MATRIX_RGB if format_id == vs.RGB24 else vs.MATRIX_BT709
        clip = vs.core.std.SetFrameProps(
            clip, _Matrix=matrix, _Primaries=vs.PRIMARIES_BT709, _Transfer=vs.TRANSFER_BT709
        )
        frame = clip.get_frame(0)

    def is_frame_closed() -> bool:
        return frame.closed

    assert is_frame_closed() is False

    # Act: set frame in preview graphics view
    view.set_frame(frame)

    # Assert: contract invariant that set_frame does not close the passed VideoFrame
    assert is_frame_closed() is False


# FrameStripPlugin Tests
def _frame_strip_settings_controls(plugin: FrameStripPlugin) -> tuple[QSpinBox, QSpinBox, QCheckBox]:
    menu = plugin.slots[1].context_menu
    count_spin, step_spin = menu.findChildren(QSpinBox)
    current_check = menu.findChild(QCheckBox)
    assert current_check is not None
    return count_spin, step_spin, current_check


def test_frame_strip_settings_and_slots(qtbot: QtBot, plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(FrameStripPlugin)
    plugin.show()

    def is_show_current_frame() -> bool:
        return plugin.show_current_frame

    # Initial defaults
    assert plugin.neighbor_count == 2
    assert plugin.step == 1
    assert is_show_current_frame() is False
    assert set(plugin.slots.keys()) == {-2, -1, 1, 2}
    assert plugin.separator.isVisible() is True

    # Expand neighbor count and enable current frame slot
    count_spin, step_spin, current_check = _frame_strip_settings_controls(plugin)
    count_spin.setValue(3)
    current_check.setChecked(True)
    assert plugin.neighbor_count == 3
    assert is_show_current_frame() is True
    assert set(plugin.slots.keys()) == {-3, -2, -1, 0, 1, 2, 3}
    assert plugin.separator.isVisible() is False

    # Update step stride and verify target frames reflect offset * step
    plugin_controller.set_current_frame(50)
    step_spin.setValue(5)
    qtbot.waitUntil(lambda: not any(s.is_loading for s in plugin.slots.values()))

    assert plugin.step == 5
    assert {offset: slot.target_frame for offset, slot in plugin.slots.items()} == {
        -3: 35,
        -2: 40,
        -1: 45,
        0: 50,
        1: 55,
        2: 60,
        3: 65,
    }


def test_frame_strip_settings_apply_without_a_file_path(plugin_controller: HarnessPluginController) -> None:
    plugin_controller.set_file_path(None)
    plugin = plugin_controller.create_plugin(FrameStripPlugin)
    plugin.show()
    count_spin, _, current_check = _frame_strip_settings_controls(plugin)

    count_spin.setValue(3)
    current_check.setChecked(True)

    assert (plugin.neighbor_count, plugin.show_current_frame) == (3, True)
    assert set(plugin.slots.keys()) == {-3, -2, -1, 0, 1, 2, 3}


def test_frame_strip_playback_stop_keeps_up_to_date_slots(
    qtbot: QtBot, plugin_controller: HarnessPluginController
) -> None:
    plugin = plugin_controller.create_plugin(FrameStripPlugin)
    plugin.show()
    plugin_controller.set_current_frame(50)
    qtbot.waitUntil(lambda: all(s.target_frame is not None and not s.is_loading for s in plugin.slots.values()))
    request_gens = {offset: slot.request_gen for offset, slot in plugin.slots.items()}

    plugin.on_playback_stopped()
    qtbot.wait(50)

    assert {offset: slot.request_gen for offset, slot in plugin.slots.items()} == request_gens
    assert {offset: slot.target_frame for offset, slot in plugin.slots.items()} == {-2: 48, -1: 49, 1: 51, 2: 52}


def test_frame_strip_frame_navigation_and_bounds(qtbot: QtBot, plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(FrameStripPlugin)
    plugin.show()

    # Lower boundary (frame 0): negative offsets are out of bounds
    plugin_controller.set_current_frame(0)
    qtbot.waitUntil(lambda: not any(s.is_loading for s in plugin.slots.values()))

    assert plugin.slots[-2].target_frame == -2
    assert plugin.slots[-2].is_valid_frame is False
    assert plugin.slots[-2].pixmap_item.pixmap().isNull() is True
    assert plugin.slots[-1].target_frame == -1
    assert plugin.slots[-1].is_valid_frame is False
    assert plugin.slots[-1].pixmap_item.pixmap().isNull() is True

    assert plugin.slots[1].target_frame == 1
    assert plugin.slots[1].is_valid_frame is True
    assert plugin.slots[2].target_frame == 2
    assert plugin.slots[2].is_valid_frame is True

    # Middle frame (50): all slots in bounds and rendered
    plugin_controller.set_current_frame(50)
    qtbot.waitUntil(lambda: not any(s.is_loading for s in plugin.slots.values()))

    assert {offset: slot.target_frame for offset, slot in plugin.slots.items()} == {-2: 48, -1: 49, 1: 51, 2: 52}
    assert all(slot.is_valid_frame for slot in plugin.slots.values())


def test_frame_strip_click_to_seek(qtbot: QtBot, plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(FrameStripPlugin)
    plugin.show()
    _frame_strip_settings_controls(plugin)[2].setChecked(True)

    plugin_controller.set_current_frame(20)
    qtbot.waitUntil(lambda: not any(s.is_loading for s in plugin.slots.values()))

    # Clicking center slot (offset 0) does not seek
    assert plugin.slots[0].cursor().shape() == Qt.CursorShape.ArrowCursor
    qtbot.mouseClick(plugin.slots[0].viewport(), Qt.MouseButton.LeftButton)
    assert plugin_controller.api.current_frame == 20

    # Clicking valid neighbor slot (+1 -> frame 21) seeks
    qtbot.mouseClick(plugin.slots[1].viewport(), Qt.MouseButton.LeftButton)
    assert plugin_controller.api.current_frame == 21

    # Clicking out-of-bounds slot (-1 at frame 0) does not seek
    plugin_controller.set_current_frame(0)
    qtbot.waitUntil(lambda: not any(s.is_loading for s in plugin.slots.values()))
    qtbot.mouseClick(plugin.slots[-1].viewport(), Qt.MouseButton.LeftButton)
    assert plugin_controller.api.current_frame == 0


def test_frame_strip_responsive_resize(plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(FrameStripPlugin)
    plugin.show()

    # Horizontal (width >= height)
    plugin.resize(500, 150)
    assert plugin.strip_layout.direction() == QBoxLayout.Direction.LeftToRight
    assert plugin.separator.frameShape() == QFrame.Shape.VLine

    # Vertical (height > width)
    plugin.resize(150, 500)
    assert plugin.strip_layout.direction() == QBoxLayout.Direction.TopToBottom
    assert plugin.separator.frameShape() == QFrame.Shape.HLine


def test_frame_strip_playback_guard(qtbot: QtBot, plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(FrameStripPlugin)
    plugin.show()

    plugin_controller.set_current_frame(10)
    qtbot.waitUntil(lambda: not any(s.is_loading for s in plugin.slots.values()))
    assert plugin.slots[1].target_frame == 11

    # Frame changes during active playback are ignored
    plugin_controller.playback_proxy.testing._state.is_playing = True
    plugin_controller.set_current_frame(30)
    assert plugin.slots[1].target_frame == 11

    # Stopping playback refreshes slots to current frame
    plugin_controller.playback_proxy.testing._state.is_playing = False
    plugin.on_playback_stopped()

    qtbot.waitUntil(lambda: not any(s.is_loading for s in plugin.slots.values()))
    assert plugin.slots[1].target_frame == 31


def test_frame_strip_loading_and_error_states(qtbot: QtBot, plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(FrameStripPlugin)
    plugin.show()

    plugin_controller.set_current_frame(10)
    qtbot.waitUntil(lambda: not any(s.is_loading for s in plugin.slots.values()))

    slot = plugin.slots[1]

    def is_loading() -> bool:
        return slot.is_loading

    def is_valid_frame() -> bool:
        return slot.is_valid_frame

    def get_pending_frame() -> int | None:
        return slot.pending_frame

    assert is_loading() is False
    assert is_valid_frame() is True
    assert slot.cursor().shape() == Qt.CursorShape.PointingHandCursor

    # Entering loading state updates pending_frame, disables seeking, and resets cursor
    slot.set_loading(25)
    assert is_loading() is True
    assert slot.pending_frame == 25
    assert is_valid_frame() is False
    assert slot.cursor().shape() == Qt.CursorShape.ArrowCursor

    # Clicking while loading must not seek
    qtbot.mouseClick(slot.viewport(), Qt.MouseButton.LeftButton)
    assert plugin_controller.api.current_frame == 10

    # Frame error clears loading state and blanks the slot pixmap
    slot.set_frame_error(25)
    assert is_loading() is False
    assert slot.show_loading_overlay is False
    assert get_pending_frame() is None
    assert slot.target_frame == 25
    assert slot.pixmap_item.pixmap().isNull() is True
    assert is_valid_frame() is False


def test_frame_strip_teardown_cleans_resources(qtbot: QtBot, plugin_controller: HarnessPluginController) -> None:
    plugin = plugin_controller.create_plugin(FrameStripPlugin)
    plugin.show()

    plugin_controller.set_current_frame(10)
    qtbot.waitUntil(lambda: not any(s.is_loading for s in plugin.slots.values()))

    assert plugin.active_voutput is not None
    assert len(plugin.outputs) > 0

    # Trigger destroy: must clear active_voutput and outputs, but preserve pixmaps across reload
    plugin_controller.destroy()

    assert plugin.active_voutput is None
    assert len(plugin.outputs) == 0
    assert all(not slot.is_loading for slot in plugin.slot_pool.values())
    # Existing pixmaps are retained so the strip doesn't blank/flicker during reload
    assert all(not slot.pixmap_item.pixmap().isNull() for slot in plugin.slots.values())


def test_frame_strip_neighbor_count_cache_invalidation(
    qtbot: QtBot, plugin_controller: HarnessPluginController
) -> None:
    plugin = plugin_controller.create_plugin(FrameStripPlugin)
    plugin.show()

    plugin_controller.set_current_frame(10)
    qtbot.waitUntil(lambda: not any(s.is_loading for s in plugin.slots.values()))

    vo = plugin_controller.api.current_voutput
    assert vo in plugin.outputs
    old_cached_node = plugin.outputs[vo]
    assert plugin.neighbor_count_cached == 2

    # Changing neighbor count invalidates old cache and creates a newly sized cache node
    # Every thumbnail menu has the same "Neighbors" spin box.
    count_spin = next(s for s in plugin.findChildren(QSpinBox) if s.maximum() == MAX_NEIGHBOR_COUNT)
    count_spin.setValue(3)
    assert plugin.neighbor_count_cached == 3
    assert plugin.outputs[vo] is not old_cached_node

    qtbot.waitUntil(lambda: not any(s.is_loading for s in plugin.slots.values()))


def test_frame_strip_conversion_exception_clears_loading(
    qtbot: QtBot, plugin_controller: HarnessPluginController, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin = plugin_controller.create_plugin(FrameStripPlugin)
    plugin.show()

    vo = plugin_controller.api.current_voutput
    orig_frame_to_qimage = vo.packer_sdr.frame_to_qimage

    # Allow main view frame render (first call), then fail thumbnail conversions
    calls = 0

    def fail_neighbor_conversion(frame: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls > 1:
            raise RuntimeError("Simulated conversion crash")
        return orig_frame_to_qimage(frame, **kwargs)

    monkeypatch.setattr(vo.packer_sdr, "frame_to_qimage", fail_neighbor_conversion)

    plugin_controller.set_current_frame(20)
    # Must cleanly complete and clear loading state instead of freezing in spinner
    qtbot.waitUntil(lambda: not any(s.is_loading for s in plugin.slots.values()))
    assert any(slot.pixmap_item.pixmap().isNull() for slot in plugin.slots.values())
