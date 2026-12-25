from __future__ import annotations

from typing import Annotated, override

from pydantic import AfterValidator, BaseModel
from PySide6.QtWidgets import QWidget

from vsview.api import ColorPicker, ListEdit, ListEditWidget, Spin, format_whats_this

from .utils import CropValues


class CodeFormatListEdit(ListEdit[str]):
    @override
    def create_widget(self, parent: QWidget | None = None) -> ListEditWidget[str]:
        w = super().create_widget(parent)

        def _on_completer_activated(s: str) -> None:
            if not w.dialog_line_edit:
                return

            t, p = w.dialog_line_edit.text(), w.dialog_line_edit.cursorPosition()
            i = t.rfind("{", 0, p)
            w.dialog_line_edit.setText(f"{t[:i]}{{{s}}}{t[p:]}")
            w.dialog_line_edit.setCursorPosition(i + len(s) + 2)

        if w.completer:
            w.completer.activated.connect(_on_completer_activated)

        return w


DEFAULT_CODE_FORMAT = [
    "std.Crop({left}, {right}, {top}, {bottom})",
    "std.CropRel({left}, {right}, {top}, {bottom})",
    "std.CropAbs({width}, {height}, {left}, {top})",
]


def _validate_templates(v: list[str]) -> list[str]:
    sample = CropValues()._asdict()
    for fmt in v:
        try:
            fmt.format(**sample)
        except Exception as exc:
            raise ValueError(f"Invalid crop code format template {fmt!r}: {exc}") from exc
    return v


class GlobalSettings(BaseModel):
    __section_whats_this__ = format_whats_this(
        "", title="Region Selector Settings", doc_path="plugins/first-party/#region-selector"
    )

    mod: Annotated[
        int,
        Spin(
            label="Mod",
            min=1,
            max=64,
            tooltip="Snap crop coordinates to this modulus",
            whats_this=format_whats_this(
                "Coordinate snapping increment (modulus) used when dragging or stepping crop bounds. "
                "Combined with the clip's chroma subsampling alignment so subsampled YUV crops stay valid.",
                title="Crop Modulus",
                doc_path="plugins/first-party/#region-selector",
            ),
        ),
    ] = 2

    code_format: Annotated[
        list[str],
        AfterValidator(_validate_templates),
        CodeFormatListEdit(
            label="Code Format",
            value_type=str,
            default_value=DEFAULT_CODE_FORMAT,
            dialog_label_text="Enter code format",
            tooltip="Format templates for generated crop commands",
            whats_this=format_whats_this(
                "Python format strings used to render copyable crop snippets in the Region Selector panel.\n\n"
                "Available placeholders: <code>{left}</code>, <code>{right}</code>, <code>{top}</code>, "
                "<code>{bottom}</code>, <code>{width}</code>, and <code>{height}</code>.",
                title="Code Format Templates",
                doc_path="plugins/first-party/#region-selector",
            ),
        ),
    ] = DEFAULT_CODE_FORMAT

    selection_outline_color: Annotated[
        str,
        ColorPicker(
            label="Selection Outline Color",
            tooltip="Color of the selection rectangle outline",
            whats_this=format_whats_this(
                "Border color used to highlight the active crop region in the video viewer.",
                title="Selection Outline Color",
                doc_path="plugins/first-party/#region-selector",
            ),
        ),
    ] = "#FFD64F"

    selection_outline_width: Annotated[
        int,
        Spin(
            label="Selection Outline Width",
            min=0,
            max=20,
            suffix=" px",
            tooltip="Outline thickness in pixels (0 hides the outline)",
            whats_this=format_whats_this(
                "Stroke width (in pixels) of the crop rectangle outline drawn over the video viewer. "
                "Set to <code>0</code> to hide the border while keeping the shaded mask.",
                title="Selection Outline Width",
                doc_path="plugins/first-party/#region-selector",
            ),
        ),
    ] = 2
