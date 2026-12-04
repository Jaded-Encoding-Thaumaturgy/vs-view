from __future__ import annotations

import importlib.metadata
import itertools
import math
import threading
from bisect import bisect_right
from collections.abc import Sequence
from concurrent.futures import CancelledError
from contextlib import AbstractAsyncContextManager, AbstractContextManager, suppress
from functools import cache
from logging import DEBUG, LogRecord, getLogger
from types import TracebackType
from typing import override

import niquests.structures
from jetpytools import clamp
from PySide6.QtCore import QPointF

logger = getLogger(__name__)


@cache
def get_slowpics_headers() -> dict[str, str]:
    version = importlib.metadata.version("vsview-comp")
    return {
        "Accept": "*/*",
        "Accept-Encoding": "gzip, deflate",
        "Accept-Language": "en-US,en;q=0.9",
        "Origin": "https://slow.pics",
        "Referer": "https://slow.pics/comparison",
        "User-Agent": f"vs-view (https://github.com/Jaded-Encoding-Thaumaturgy/vs-view {version})",
    }


_DEMOTE_LOCK = threading.Lock()
_DEMOTE_SET = False


def demote_ssl_socket_logs() -> None:
    global _DEMOTE_SET
    qt_logger = getLogger("qt.default")

    def filter_func(record: LogRecord) -> bool:
        if "QIODevice::read (QSslSocket): device not open" in record.getMessage():
            record.levelno = DEBUG
            record.levelname = "DEBUG"
        return True

    with _DEMOTE_LOCK:
        if not _DEMOTE_SET:
            qt_logger.addFilter(filter_func)
            _DEMOTE_SET = True


class LogNiquestsErrors(AbstractContextManager[None], AbstractAsyncContextManager[None]):
    def __init__(self, ctx_message: str) -> None:
        self.ctx_message = ctx_message

    @override
    def __enter__(self) -> None:
        return None

    @override
    def __exit__(
        self,
        exc_t: type[BaseException] | None,
        exc_val: BaseException | None,
        tb: TracebackType | None,
    ) -> bool | None:
        self._log_error(exc_val)
        return None

    @override
    async def __aenter__(self) -> None:
        return None

    @override
    async def __aexit__(
        self,
        exc_t: type[BaseException] | None,
        exc_val: BaseException | None,
        tb: TracebackType | None,
    ) -> bool | None:
        self._log_error(exc_val)
        return None

    def _log_error(self, exc_val: BaseException | None) -> None:
        if isinstance(exc_val, Exception) and not isinstance(exc_val, CancelledError):
            logger.error("%s failed: %s", self.ctx_message, exc_val, stacklevel=3)
            logger.debug("Full traceback", exc_info=exc_val, stacklevel=3)


class UploadError(Exception): ...


def parse_retry_after(headers: niquests.structures.CaseInsensitiveDict[str, str], default: float = 60.0) -> float:
    if raw := headers.get("Retry-After"):
        with suppress(ValueError, TypeError):
            return max(0.0, float(raw))

    logger.debug("Fallback to default in parse_retry_after")
    return default


def get_probability_cdf(start_frame: int, end_frame: int, curve_points: Sequence[QPointF]) -> tuple[list[float], float]:
    """
    Computes the Cumulative Distribution Function (CDF) and total weight based on a probability curve.
    """
    num_frames = end_frame - start_frame + 1

    if num_frames <= 1:
        weights = [1.0]
    else:
        weights = [
            get_temporal_weight((f - start_frame) / (end_frame - start_frame), curve_points)
            for f in range(start_frame, end_frame + 1)
        ]

    return build_cdf(weights)


def build_cdf(weights: Sequence[float]) -> tuple[list[float], float]:
    """
    Accumulates weights into a CDF. Falls back to uniform distribution if total weight is near-zero.
    """
    cdf = list(itertools.accumulate(weights))
    total_weight = cdf[-1] if cdf else 0.0

    if total_weight <= 1e-6:
        cdf = list(itertools.accumulate([1.0] * len(weights)))
        total_weight = len(weights)

    return cdf, total_weight


def get_temporal_weight(x: float, curve_points: Sequence[QPointF]) -> float:
    """
    Interpolates the temporal probability weight for a normalized position x in [0.0, 1.0].
    """
    if not curve_points:
        return 1.0

    if len(curve_points) == 1:
        return curve_points[0].y()

    x = clamp(x, 0.0, 1.0)
    idx = bisect_right(curve_points, x, key=lambda pt: pt.x())

    # Ensure idx is mapped to a valid interval segment [idx-1, idx]
    idx = clamp(idx, 1, len(curve_points) - 1)
    l, r = curve_points[idx - 1], curve_points[idx]  # ruff: ignore[ambiguous-variable-name]

    # Linear interpolation
    w = l.y() if math.isclose(dx := r.x() - l.x(), 0.0, abs_tol=1e-9) else l.y() + (r.y() - l.y()) * (x - l.x()) / dx

    return max(0.0, w)


def asymmetric_gaussian(x: float, mu: float, sigma_left: float, sigma_right: float) -> float:
    """
    Computes weight using an asymmetric Gaussian curve.
    """
    sigma = sigma_left if x < mu else sigma_right

    if sigma <= 0.0:
        return 1.0 if x == mu else 0.0

    return math.exp(-((x - mu) ** 2) / (2 * (sigma**2)))
