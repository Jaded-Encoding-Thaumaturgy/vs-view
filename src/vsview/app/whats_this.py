import html
from logging import getLogger
from typing import Final, override

from PySide6.QtCore import QEvent, QObject, QUrl
from PySide6.QtGui import QDesktopServices, QWhatsThisClickedEvent

DOCS_BASE_URL: Final[str] = "https://jaded-encoding-thaumaturgy.github.io/vs-view/"
ALLOWED_SCHEMES: Final[frozenset[str]] = frozenset({"https", "http"})

logger = getLogger(__name__)


class WhatsThisLinkFilter(QObject):
    """Application-level event filter opening validated links clicked inside QWhatsThis popups."""

    @override
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.WhatsThisClicked and isinstance(event, QWhatsThisClickedEvent):
            url = QUrl(event.href().strip())
            if url.isValid() and url.scheme().lower() in ALLOWED_SCHEMES and url.host():
                QDesktopServices.openUrl(url)
            else:
                logger.warning("Blocked invalid or unsupported What's This link: %r", event.href())
            return True

        return super().eventFilter(watched, event)


def docs_url(path: str = "") -> str:
    return f"{DOCS_BASE_URL}{cleaned}" if (cleaned := path.lstrip("/")) else DOCS_BASE_URL


def format_whats_this(
    body: str,
    title: str | None = None,
    doc_path: str | None = None,
    doc_label: str = "Read more in the documentation",
) -> str:
    """Format a help tooltip as HTML with an optional title and doc link."""
    parts = list[str]()

    if title:
        parts.append(f"<p><b>{html.escape(title)}</b></p>")

    if stripped := body.strip():
        if stripped.startswith("<"):
            parts.append(stripped)
        else:
            for paragraph in stripped.split("\n\n"):
                lines = paragraph.strip().replace("\n", "<br>")
                if lines:
                    parts.append(f"<p>{lines}</p>")

    if doc_path:
        url = doc_path if doc_path.startswith(("https://", "http://")) else docs_url(doc_path)
        parts.append(f'<p><a href="{html.escape(url, quote=True)}">{html.escape(doc_label)}</a></p>')

    return "".join(parts)
