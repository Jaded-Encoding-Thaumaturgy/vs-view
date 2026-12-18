# /// script
# requires-python = ">=3.14"
# dependencies = [
#     "pyside6>=6.11.1",
#     "qdarkstyle>=3.2.3",
# ]
# ///
import pathlib
import sys

import qdarkstyle  # pyrefly: ignore[missing-import]
from PySide6.QtWidgets import QApplication
from qdarkstyle.dark.palette import DarkPalette  # pyrefly: ignore[missing-import]
from qdarkstyle.light.palette import LightPalette  # pyrefly: ignore[missing-import]

app = QApplication(sys.argv)

# Dump dark theme
dark_stylesheet = qdarkstyle.load_stylesheet(palette=DarkPalette)
pathlib.Path("qdarkstyle_dark.qss").write_text(dark_stylesheet, encoding="utf-8")
print("Saved: qdarkstyle_dark.qss")

# Dump light theme
light_stylesheet = qdarkstyle.load_stylesheet(palette=LightPalette)
pathlib.Path("qdarkstyle_light.qss").write_text(light_stylesheet, encoding="utf-8")
print("Saved: qdarkstyle_light.qss")
