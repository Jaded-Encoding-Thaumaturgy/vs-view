from __future__ import annotations

import pytest
from PySide6.QtCore import QCoreApplication, QUrl
from PySide6.QtGui import QDesktopServices, QWhatsThisClickedEvent
from PySide6.QtWidgets import QWidget
from pytest_mock import MockerFixture
from pytestqt.qtbot import QtBot

from vsview.api import DOCS_BASE_URL, docs_url, format_whats_this
from vsview.app.whats_this import WhatsThisLinkFilter

pytestmark = [pytest.mark.unit]


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("", DOCS_BASE_URL),
        ("usage/overview/", f"{DOCS_BASE_URL}usage/overview/"),
        ("/usage/color-management/#required-properties", f"{DOCS_BASE_URL}usage/color-management/#required-properties"),
    ],
)
def test_docs_url_resolves_paths(path: str, expected: str) -> None:
    assert docs_url(path) == expected


def test_format_whats_this_escapes_title_splits_paragraphs_and_appends_doc_link() -> None:
    result = format_whats_this(
        "First paragraph.\n\nSecond line 1\nSecond line 2",
        title="A <B> & C",
        doc_path="usage/configuration/",
        doc_label='Docs "link"',
    )

    assert result == (
        "<p><b>A &lt;B&gt; &amp; C</b></p>"
        "<p>First paragraph.</p>"
        "<p>Second line 1<br>Second line 2</p>"
        f'<p><a href="{DOCS_BASE_URL}usage/configuration/">Docs &quot;link&quot;</a></p>'
    )


def test_format_whats_this_preserves_structured_html_and_absolute_url() -> None:
    result = format_whats_this(
        "<ul><li>Item A</li></ul>",
        doc_path="https://example.com/guide",
    )

    assert result == (
        '<ul><li>Item A</li></ul><p><a href="https://example.com/guide">Read more in the documentation</a></p>'
    )


@pytest.mark.qt
@pytest.mark.parametrize("href", [f"{DOCS_BASE_URL}usage/overview/", "http://example.com/docs#section"])
def test_whats_this_link_filter_opens_valid_http_urls(qtbot: QtBot, mocker: MockerFixture, href: str) -> None:
    open_url = mocker.patch.object(QDesktopServices, "openUrl", return_value=True)
    target = QWidget()
    qtbot.addWidget(target)
    link_filter = WhatsThisLinkFilter(target)
    target.installEventFilter(link_filter)

    handled = QCoreApplication.sendEvent(target, QWhatsThisClickedEvent(href))

    assert handled is True
    open_url.assert_called_once_with(QUrl(href))


@pytest.mark.qt
@pytest.mark.parametrize("href", ["file:///etc/passwd", "javascript:alert(1)", "not-a-url", "https://", ""])
def test_whats_this_link_filter_blocks_unsafe_or_invalid_urls(qtbot: QtBot, mocker: MockerFixture, href: str) -> None:
    open_url = mocker.patch.object(QDesktopServices, "openUrl", return_value=True)
    target = QWidget()
    qtbot.addWidget(target)
    link_filter = WhatsThisLinkFilter(target)
    target.installEventFilter(link_filter)

    handled = QCoreApplication.sendEvent(target, QWhatsThisClickedEvent(href))

    assert handled is True
    open_url.assert_not_called()
