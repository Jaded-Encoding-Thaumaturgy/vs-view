from __future__ import annotations

import asyncio
import hashlib
import math
import random
import re
import sys
import threading
import time
from bisect import bisect_left
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import CancelledError, Future, wait
from contextlib import suppress
from datetime import UTC, datetime
from http.cookiejar import CookieJar
from logging import DEBUG, getLogger
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, Protocol

import niquests
import niquests.cookies
import PySide6
from jetpytools import cachedproperty, clamp, ndigits
from pathvalidate import sanitize_filepath
from PySide6.QtCore import QObject, QThreadPool
from PySide6.QtGui import QImage
from vapoursynth import GRAY8, VideoNode
from vstools import clip_data_gather, core, depth, get_prop, remap_frames, vs

from vsview.api import (
    NotificationSeverity,
    Packer,
    PluginAPI,
    PluginSecrets,
    PluginSettings,
    TaskLane,
    Time,
    run_in_background,
)

from ._metadata import COOKIE_KEY, LOGIN_CONTEXT, PLUGIN_DISPLAY, PLUGIN_ID
from .models import (
    ExtractedOutput,
    ExtractFramesConfig,
    FrameSourceProvider,
    SelectedFrame,
    SelectFrameConfig,
    SlowPicsSources,
    SlowPicsUploadResponse,
    TMDBPayload,
    TMDBTitle,
    TMDBTitleData,
)
from .utils import (
    LogNiquestsErrors,
    UploadError,
    asymmetric_gaussian,
    build_cdf,
    get_probability_cdf,
    get_slowpics_headers,
    parse_retry_after,
)

if TYPE_CHECKING:
    from .plugin import GlobalSettings

REV_CONF = niquests.RevocationConfiguration(niquests.RevocationStrategy.PREFER_CRL)

logger = getLogger(__name__)

if sys.version_info >= (3, 15) and PySide6.__version_info__[:3] <= (6, 12, 0):
    import concurrent.futures.thread

    setattr(concurrent.futures, "ThreadPoolExecutor", concurrent.futures.thread.ThreadPoolExecutor)


class ProgressCallback(Protocol):
    def __call__(
        self,
        *,
        value: int | None = None,
        range: tuple[int, int] | None = None,
        fmt: str | None = None,
        increment: int | None = None,
    ) -> None: ...


class ExtractFramesWorker(QObject):
    def __init__(
        self, api: PluginAPI, cfg: ExtractFramesConfig, progress_cb: ProgressCallback, parent: QObject
    ) -> None:
        super().__init__(parent, objectName=self.__class__.__name__)
        self.api = api
        self.cfg = cfg
        self.progress_cb = progress_cb
        self.packer = Packer(8)
        self._cancel_event = threading.Event()

    @property
    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    @run_in_background(name="ExtractFrames", lane=TaskLane.WAITER)
    def run(self) -> list[ExtractedOutput]:
        with self.api.vs_context(), self.api.blocker():
            return self._extract()

    def cancel(self) -> None:
        self._cancel_event.set()

    def _extract(self) -> list[ExtractedOutput]:
        self.progress_cb(
            range=(0, len(self.cfg.frames_data) * len(self.cfg.voutputs)),
            fmt="Extracting frames %v / %m",
            value=0,
        )

        path = self.cfg.storage / datetime.now(tz=UTC).astimezone().strftime("%Y-%m-%d %H-%M-%S")
        workers = list[Future[None]]()
        extracted = list[ExtractedOutput]()

        with self.api.vs_context():
            is_fpng_available = hasattr(core, "fpng")

            for output in self.cfg.voutputs:
                if self.is_cancelled:
                    raise CancelledError("Extract frames cancelled")
                images_path = path / f"({output.vs_index}) ({output.vs_name})"
                images_path = sanitize_filepath(images_path, replacement_text="_")
                images_path.mkdir(parents=True, exist_ok=True)

                clip = self.packer.to_rgb_planar(output.vs_output.clip)
                alpha = depth(a, 8, dither_type=self.cfg.dither_type) if (a := output.vs_output.alpha) else None
                frames = [output.time_to_frame(t) for t in self.cfg.frames_data]
                name_pattern = f"%0{ndigits(max(frames))}d.png"
                clip_image_path = images_path / name_pattern
                pict_types = dict[int, str]()
                extracted.append(
                    ExtractedOutput(
                        output.vs_index,
                        images_path,
                        {n: images_path / (name_pattern % n) for n in frames},
                        pict_types,
                    )
                )

                if is_fpng_available:
                    f = self._fpng_extract(clip, alpha, clip_image_path, frames, pict_types)
                else:
                    f = self._qt_extract(clip, alpha, clip_image_path, frames, pict_types)

                workers.append(f)

            # Wait for workers to finish extracting
            while not all(w.done() for w in workers):
                if self.is_cancelled:
                    raise CancelledError("Extract frames cancelled")
                wait(workers, timeout=0.1)

            for w in workers:
                w.result()

        return extracted

    @run_in_background(name="ExtractFPNG")
    def _fpng_extract(
        self,
        clip: VideoNode,
        alpha: VideoNode | None,
        path: Path,
        frames: Sequence[int],
        pict_types: dict[int, str],
    ) -> None:
        with self.api.vs_context():
            clip = clip.fpng.Write(filename=str(path), compression=1, alpha=alpha)
            remapped = remap_frames(clip, frames)

            for n, vs_frame in zip(frames, remapped.frames(close=True)):
                if self.is_cancelled:
                    raise CancelledError("Extract frames cancelled")
                pict_types[n] = get_prop(vs_frame, "_PictType", str, default="?", func=self._fpng_extract)
                self.progress_cb(increment=1)

    @run_in_background(name="ExtractQt", lane=TaskLane.WAITER)
    def _qt_extract(
        self,
        clip: VideoNode,
        alpha: VideoNode | None,
        path: Path,
        frames: Sequence[int],
        pict_types: dict[int, str],
    ) -> None:
        with self.api.vs_context():
            clip = self.packer.to_rgb_packed(clip, alpha)
            remapped = remap_frames(clip, frames)

            sema = threading.Semaphore(QThreadPool.globalInstance().maxThreadCount() // 2)
            workers = list[Future[None]]()

            for n, vs_frame in zip(frames, remapped.frames(close=True)):
                if self.is_cancelled:
                    break
                pict_types[n] = get_prop(vs_frame, "_PictType", str, default="?", func=self._qt_extract)
                qimage = self.packer.frame_to_qimage(vs_frame)
                sema.acquire()
                f = self._qt_save(qimage, path.with_stem(path.stem % n))
                f.add_done_callback(lambda _: sema.release())
                workers.append(f)

            wait(workers)

    @run_in_background(name="QtSave")
    def _qt_save(self, qimage: QImage, path: Path) -> None:
        if self.is_cancelled:
            return
        if not qimage.save(str(path), "PNG", 75):  # type: ignore[pyrefly:no-matching-overload,ty:no-matching-overload]
            raise OSError(f"Could not write the image {path}")
        self.progress_cb(increment=1)


class _SourceInfo(NamedTuple):
    vs_index: int
    clip: VideoNode
    time_to_frame: Callable[[Time], int]


class SelectFrameWorker(QObject):
    # Asymmetric Gaussian curve parameters: (mu, sigma_left, sigma_right)
    DARK_CURVE_PARAMS = (0.065, 0.015, 0.15)
    LIGHT_CURVE_PARAMS = (0.75, 0.45, 0.90)

    def __init__(self, api: PluginAPI, cfg: SelectFrameConfig, progress_cb: ProgressCallback, parent: QObject) -> None:
        super().__init__(parent, objectName=self.__class__.__name__)
        self.api = api
        self.cfg = cfg
        self.progress_cb = progress_cb
        self.checked = list(cfg.checked)
        self._cancel_event = threading.Event()

    @property
    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    @run_in_background(name="SelectFrames")
    def run(self) -> list[SelectedFrame]:
        with self.api.blocker(), self.api.vs_context():
            return self.get()

    def cancel(self) -> None:
        self._cancel_event.set()

    def get(self) -> list[SelectedFrame]:
        if not (frame_range := self._get_frame_range()):
            return []

        start_frame, end_frame = frame_range
        cdf, total_weight = get_probability_cdf(start_frame, end_frame, self.cfg.curve_points)
        candidates = range(start_frame, end_frame + 1)

        found_frames = list[SelectedFrame]()

        if self.cfg.normal > 0:
            found_frames.extend(
                SelectedFrame(t, FrameSourceProvider.RANDOM, pict_types)
                for t, pict_types in self._sample_frames(
                    count=self.cfg.normal,
                    candidates=candidates,
                    cdf=cdf,
                    total_weight=total_weight,
                    progress_fmt="Selecting normal frames %v / %m",
                )
            )

        if self.cfg.dark > 0 or self.cfg.light > 0:
            # Sample candidate frames for brightness analysis using the temporal probability CDF
            dur = end_frame - start_frame + 1
            if c := self.cfg.brightness_candidates:
                num_candidates = min(c, dur)
            else:
                duration = self.api.current_voutput.frame_to_time(dur).total_seconds()
                avg_fps = dur / duration
                num_candidates = min(int(avg_fps * (duration**0.5) * 0.5), dur)

            candidate_frames = set[int]()
            self._itss_sample(
                count=num_candidates,
                candidates=candidates,
                cdf=cdf,
                total_weight=total_weight,
                is_valid_fn=lambda rnum: rnum not in candidate_frames,
                max_attempts=min(self.cfg.allowed_frame_searches, num_candidates),
                on_sample_added=candidate_frames.add,
            )

            frames_to_check = sorted(candidate_frames)
            clip_to_check = (
                remap_frames(self.api.current_voutput.vs_output.clip, frames_to_check)
                .resize.Point(format=vs.GRAYS)
                .std.PlaneStats()
            )
            self.progress_cb(range=(0, len(frames_to_check)), fmt="Checking frames light levels %v / %m", value=0)

            def progress_cb(*_: Any) -> None:
                if self.is_cancelled:
                    raise CancelledError("Select frames cancelled")
                self.progress_cb(increment=1)

            avg_levels = clip_data_gather(
                clip_to_check,
                progress_cb,
                lambda n, f: get_prop(f, "PlaneStatsAverage", float, func=self.get),
                async_requests=clamp(core.num_threads // 2, 2, clip_to_check.num_frames),
            )

            if self.cfg.dark > 0:
                found_frames.extend(
                    SelectedFrame(t, FrameSourceProvider.RANDOM_DARK, pict_types)
                    for t, pict_types in self._get_weighted_brightness_frames(
                        self.cfg.dark,
                        frames_to_check,
                        avg_levels,
                        self.DARK_CURVE_PARAMS,
                        "Selecting dark frames %v / %m",
                    )
                )

            if self.cfg.light > 0:
                found_frames.extend(
                    SelectedFrame(t, FrameSourceProvider.RANDOM_LIGHT, pict_types)
                    for t, pict_types in self._get_weighted_brightness_frames(
                        self.cfg.light,
                        frames_to_check,
                        avg_levels,
                        self.LIGHT_CURVE_PARAMS,
                        "Selecting light frames %v / %m",
                    )
                )

        return sorted(found_frames, key=lambda sf: sf.time)

    def _get_frame_range(self) -> tuple[int, int] | None:
        v = self.api.current_voutput
        start_frame, end_frame = v.time_to_frame(self.cfg.start), v.time_to_frame(self.cfg.end)

        min_clip_length = min(output.vs_output.clip.num_frames for output in self.cfg.voutputs)
        end_frame = min(end_frame, min_clip_length - 1)

        if start_frame > end_frame:
            self.api.notify(
                f"No valid frame range after clamping to all clips (start={start_frame}, end={end_frame})",
                NotificationSeverity.WARNING,
                title="Select Frames",
                key=f"{PLUGIN_ID}.select_frames",
            )
            return None

        return start_frame, end_frame

    def _sample_frames(
        self,
        count: int,
        candidates: Sequence[int],
        cdf: Sequence[float],
        total_weight: float,
        progress_fmt: str,
    ) -> list[tuple[Time, dict[int, str]]]:
        self.progress_cb(range=(0, count), fmt=progress_fmt, value=0)

        v = self.api.current_voutput
        base_clip = core.std.BlankClip(width=1, height=1, format=GRAY8, length=len(self.cfg.voutputs), keep=True)
        other_clips = [
            _SourceInfo(output.vs_index, output.vs_output.clip, output.time_to_frame) for output in self.cfg.voutputs
        ]
        pending_pict_types = dict[int, dict[int, str]]()

        def is_valid_fn(rnum: int) -> bool:
            if rnum in self.checked:
                return False

            if not (self.cfg.should_check_pict or self.cfg.should_check_combed):
                return True

            # Convert frame -> time, then use each clip's own time_to_frame to get a valid frame index
            # for that specific clip
            rtime = v.frame_to_time(rnum)
            sources = core.std.Splice([c.clip[c.time_to_frame(rtime)] for c in other_clips], mismatch=True)
            node_frames = base_clip.std.CopyFrameProps(sources, props=["_PictType", "_Combed"])
            frame_pict_types = dict[int, str]()

            for c, f in zip(other_clips, node_frames.frames(close=True)):
                if self.is_cancelled:
                    raise CancelledError("Select frames cancelled")

                pict_type = get_prop(f, "_PictType", str, default="?", func="__vsview__")
                is_pict_type_not_selected = self.cfg.should_check_pict and pict_type not in self.cfg.pict_types
                is_combed = (
                    self.cfg.should_check_combed  # No format
                    and get_prop(f, "_Combed", int, default=0, func="__vsview__")
                )

                if is_pict_type_not_selected or is_combed:
                    logger.log(
                        DEBUG - 1,
                        "Invalid frame found: %s. PictType not selected: %s. Combed: %s",
                        rnum,
                        is_pict_type_not_selected,
                        is_combed,
                    )
                    return False

                frame_pict_types[c.vs_index] = pict_type

            pending_pict_types[rnum] = frame_pict_types
            return True

        selected_frames = list[tuple[Time, dict[int, str]]]()

        def on_sample_added(rnum: int) -> None:
            self.checked.append(rnum)
            selected_frames.append((v.frame_to_time(rnum), pending_pict_types.pop(rnum, {})))
            logger.log(DEBUG - 1, "Valid frame found: %s", rnum)
            self.progress_cb(value=len(selected_frames))

        self._itss_sample(
            count=count,
            candidates=candidates,
            cdf=cdf,
            total_weight=total_weight,
            is_valid_fn=is_valid_fn,
            max_attempts=self.cfg.allowed_frame_searches,
            on_sample_added=on_sample_added,
        )

        return selected_frames

    def _itss_sample(
        self,
        count: int,
        candidates: Sequence[int],
        cdf: Sequence[float],
        total_weight: float,
        is_valid_fn: Callable[[int], bool],
        max_attempts: int,
        on_sample_added: Callable[[int], None],
    ) -> None:
        # Perform Inverse Transform Stratified Sampling (ITSS)
        for j in range(count):
            if self.is_cancelled:
                raise CancelledError("Select frames cancelled")

            lo_val = j * (total_weight / count)
            hi_val = (j + 1) * (total_weight / count)
            logger.log(DEBUG - 1, "lo_val: %.4f, hi_val: %.4f, total_weight: %.4f", lo_val, hi_val, total_weight)

            rnum = -1
            for k in range(max_attempts):
                logger.log(DEBUG - 1, "k: %s", k)

                u = random.uniform(lo_val, hi_val)
                idx = clamp(bisect_left(cdf, u), 0, len(cdf) - 1)
                rnum = candidates[idx]
                logger.log(DEBUG - 1, "u: %.4f, idx: %s, rnum: %s", u, idx, rnum)

                if is_valid_fn(rnum):
                    on_sample_added(rnum)
                    break
            else:
                logger.warning("Maximum number of attempts reached while searching for attempt %s", j)

    def _get_weighted_brightness_frames(
        self,
        count: int,
        frames_to_check: list[int],
        avg_levels: list[float],
        curve_params: tuple[float, float, float],
        progress_fmt: str,
    ) -> list[tuple[Time, dict[int, str]]]:
        weights = [asymmetric_gaussian(level, *curve_params) for level in avg_levels]
        cdf, total_weight = build_cdf(weights)

        return self._sample_frames(
            count=count,
            candidates=frames_to_check,
            cdf=cdf,
            total_weight=total_weight,
            progress_fmt=progress_fmt,
        )


class TMDBWorker(QObject):
    BASE_URL = "https://api.themoviedb.org/3"
    BASE_PARAMS: Mapping[str, str] = {"include_adult": "false", "language": "en-US"}
    API_KEY_PATH = Path(__file__).parent / "tmdb_api_key.txt"

    def __init__(self, parent: QObject) -> None:
        super().__init__(parent, objectName=self.__class__.__name__)
        self._movie_genres = dict[int, str]()
        self._tv_genres = dict[int, str]()

    @cachedproperty
    def api_key(self) -> str:
        return self.API_KEY_PATH.read_text().strip()

    @run_in_background(name="TMDBSearch")
    async def search(self, query: str) -> list[TMDBTitle]:
        titles = list[TMDBTitle]()

        async with (
            LogNiquestsErrors("TMDB search"),
            niquests.AsyncSession(
                base_url=self.BASE_URL,
                timeout=10,
                headers={"Authorization": f"Bearer {self.api_key}"},
                params=self.BASE_PARAMS,
                disable_http3=True,
                revocation_configuration=REV_CONF,
            ) as client,
        ):
            tv_resp = await client.get("/search/tv", params={"query": query})

            num_tv_task = None
            num_movie_task = None

            async with asyncio.TaskGroup() as tg:
                tg.create_task(self._ensure_genres_loaded(client))
                movie_task = tg.create_task(client.get("/search/movie", params={"query": query}))

                if query.isdecimal():
                    num_tv_task = tg.create_task(client.get(f"/tv/{query}"))
                    num_movie_task = tg.create_task(client.get(f"/movie/{query}"))

            movie_resp = movie_task.result()

            title_tasks = list[TMDBTitle]()

            tv_data = TMDBPayload.validate_logged(tv_resp.raise_for_status().json(), "TMDB /search/tv")
            if tv_data:
                title_tasks.extend(self._create_title(item, "tv") for item in tv_data.results)

            movie_data = TMDBPayload.validate_logged(movie_resp.raise_for_status().json(), "TMDB /search/movie")
            if movie_data:
                title_tasks.extend(self._create_title(item, "movie") for item in movie_data.results)

            titles.extend(title_tasks)

            if num_tv_task and num_movie_task:
                for res, genre_type in zip([num_tv_task.result(), num_movie_task.result()], ["tv", "movie"]):
                    if res.status_code != 200:
                        continue
                    item = TMDBTitleData.validate_logged(res.json(), f"TMDB /{genre_type}/{query}")
                    if item:
                        titles.append(self._create_title(item, genre_type))  # type: ignore[pyrefly:bad-argument-type,ty:invalid-argument-type]
        return titles

    async def _ensure_genres_loaded(self, client: niquests.AsyncSession) -> None:
        if not self._tv_genres or not self._movie_genres:
            tv_req = client.get("/genre/tv/list")
            movie_req = client.get("/genre/movie/list")

            tv_res, movie_res = await asyncio.gather(tv_req, movie_req, return_exceptions=True)

            if isinstance(tv_res, niquests.Response) and not self._tv_genres:
                data = TMDBPayload.validate_logged(tv_res.raise_for_status().json(), "TMDB /genre/tv/list")
                if data:
                    self._tv_genres = {g.id: g.name for g in data.genres}

            if isinstance(movie_res, niquests.Response) and not self._movie_genres:
                data = TMDBPayload.validate_logged(movie_res.raise_for_status().json(), "TMDB /genre/movie/list")
                if data:
                    self._movie_genres = {g.id: g.name for g in data.genres}

    def _create_title(self, item: TMDBTitleData, media_type: Literal["tv", "movie"]) -> TMDBTitle:
        genres_map = self._tv_genres if media_type == "tv" else self._movie_genres
        mapped_genres = [genres_map[g_id] for g_id in item.genre_ids if g_id in genres_map]
        inline_genres = [g.name for g in item.genres if g.name]
        genres = inline_genres or mapped_genres
        return TMDBTitle(data=item, media_type=media_type, genres=genres)


class Tag(NamedTuple):
    value: str
    label: str


class SlowPicsWorker(QObject):
    BASE_URL = "https://slow.pics"
    MAX_CONCURRENT_REQUESTS = 6
    _cooldown_until = 0.0

    def __init__(
        self, api: PluginAPI, settings: PluginSettings[GlobalSettings, None], secrets: PluginSecrets, parent: QObject
    ) -> None:
        super().__init__(parent, objectName=self.__class__.__name__)
        self.api = api
        self.settings = settings
        self.secrets = secrets
        self.headers = get_slowpics_headers()
        self._cancel_event = threading.Event()
        self._upload_task: asyncio.Task[Any] | None = None
        self._upload_loop: asyncio.AbstractEventLoop | None = None

    @classmethod
    def get_remaining_cooldown(cls) -> float:
        return max(0.0, cls._cooldown_until - time.monotonic())

    @classmethod
    def set_cooldown(cls, seconds: float) -> None:
        cls._cooldown_until = time.monotonic() + seconds

    @property
    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def cancel(self) -> None:
        self._cancel_event.set()
        if self._upload_task and self._upload_loop:
            with suppress(Exception):
                self._upload_loop.call_soon_threadsafe(self._upload_task.cancel)

    @run_in_background(name="SlowPicsTags")
    def get_tags(self) -> list[Tag]:
        with (
            LogNiquestsErrors("Slowpics Tags"),
            niquests.Session(base_url=self.BASE_URL, headers=self.headers) as client,
        ):
            tags = client.get("/api/tags").raise_for_status().json()
            return [Tag(tag["value"], tag["label"].strip()) for tag in tags]

    @run_in_background(name="SlowPicsLogin")
    async def get_cookies(self) -> dict[str, str]:
        if cookies := self.secrets.get_json(COOKIE_KEY, COOKIE_KEY):
            return cookies

        if not self.secrets.get_credential(LOGIN_CONTEXT):
            return {}

        if (remaining := self.get_remaining_cooldown()) > 0:
            logger.warning("Upload on cooldown. Please wait %ds before retrying.", math.ceil(remaining))
            raise asyncio.CancelledError(f"Upload on cooldown ({math.ceil(remaining)}s remaining).")

        async with (
            LogNiquestsErrors("Slowpics Login"),
            niquests.AsyncSession(
                base_url=self.BASE_URL,
                headers=self.headers,
                timeout=20,
                disable_http3=True,
                revocation_configuration=REV_CONF,
            ) as client,
        ):
            # Grab initial XSRF token
            resp = await client.get("/comparison")

            if resp.status_code == 429:
                retry_after = parse_retry_after(resp.headers)
                self.set_cooldown(retry_after)
                self.cancel()
                logger.warning(
                    "Slowpics login rate limit reached. Please retry after %ds.",
                    math.ceil(retry_after),
                )
                raise asyncio.CancelledError(f"Slowpics rate limited. Retry after {math.ceil(retry_after)}s.")

            resp.raise_for_status()

            return self._cookies_jar(client.cookies) if await self._login(client) else {}

    @run_in_background(name="SlowPicsUpload")
    async def upload(self, *, src: SlowPicsSources, cookies: dict[str, str], progress_cb: ProgressCallback) -> str:
        if (remaining := self.get_remaining_cooldown()) > 0:
            logger.warning("Upload on cooldown. Please wait %ds before retrying.", math.ceil(remaining))
            raise asyncio.CancelledError(f"Upload on cooldown ({math.ceil(remaining)}s remaining).")

        self._cancel_event.clear()
        self._upload_task = asyncio.current_task()
        self._upload_loop = asyncio.get_running_loop()
        self._sema = asyncio.Semaphore(self.MAX_CONCURRENT_REQUESTS)

        try:
            async with (
                LogNiquestsErrors("Slowpics Upload"),
                niquests.AsyncSession(
                    base_url=self.BASE_URL,
                    pool_maxsize=self.MAX_CONCURRENT_REQUESTS,
                    pool_connections=self.MAX_CONCURRENT_REQUESTS,
                    headers=self.headers,
                    cookies=cookies,
                    timeout=20,
                    disable_http3=True,
                    revocation_configuration=REV_CONF,
                ) as client,
            ):
                progress_cb(range=(0, 0))
                logger.debug("Setup client")
                await self._setup_client(client, cookies)

                logger.debug("Calculating image hashes")
                image_hashes = await self._hash_images(src)

                logger.debug("Starting upload of: %s", src.collection_name)
                start_resp = await client.post(
                    url=f"/upload/{src.upload_type}",
                    data=src.payload | {"browserId": self.settings.global_.browser_id} | image_hashes,
                    timeout=60,
                )
                comp_data = SlowPicsUploadResponse.model_validate(start_resp.raise_for_status().json())

                collection_url = f"https://slow.pics/c/{comp_data.key}"
                logger.debug("Starting upload of: %s", collection_url)

                # Upload images concurrently
                progress_cb(range=(0, src.total_images), fmt="Uploading images %v / %m", value=0)

                async def upload_with_progress(img_uuid: str, img_path: Path) -> None:
                    if self.is_cancelled:
                        raise asyncio.CancelledError("Slowpics upload cancelled")
                    logger.debug("Uploading image: %s", img_uuid)
                    await self._upload_image(client, comp_data.collection_uuid, img_uuid, img_path)
                    logger.debug("Finished uploading image: %s", img_uuid)
                    progress_cb(increment=1)

                async with asyncio.TaskGroup() as tg:
                    for img_uuid, image_path in src.get_images(comp_data):
                        if self.is_cancelled:
                            raise asyncio.CancelledError("Slowpics upload cancelled")
                        tg.create_task(upload_with_progress(img_uuid, image_path))

                logger.debug("Finished uploading all images")
                progress_cb(fmt="Finished uploading %v images")

                # Refresh cookies
                self.secrets.set_json(COOKIE_KEY, COOKIE_KEY, self._cookies_jar(client.cookies))
                logger.debug("Refreshed cookies")

                return collection_url
        finally:
            self._upload_task = None
            self._upload_loop = None

    async def _setup_client(self, client: niquests.AsyncSession, cookies: dict[str, str]) -> None:
        homepage = await client.get("/comparison")

        if homepage.status_code == 429:
            retry_after = parse_retry_after(homepage.headers)
            self.set_cooldown(retry_after)
            self.cancel()
            logger.warning("Slowpics comparison rate limit reached. Please retry after %ds.", math.ceil(retry_after))
            raise asyncio.CancelledError(f"Slowpics rate limited. Retry after {math.ceil(retry_after)}s.")

        homepage.raise_for_status()

        if not (browser_id := self._get_cookie(client.cookies, "BROWSER-ID")):
            niquests.cookies.cookiejar_from_dict(
                {"BROWSER-ID": self.settings.global_.browser_id},
                cookiejar=client.cookies,
            )
        else:
            self.settings.global_.browser_id = browser_id

        client.headers.update({"X-XSRF-TOKEN": self._get_cookie(client.cookies, "XSRF-TOKEN")})

        if cookies:
            if homepage.text is not None and 'id="logoutBtn"' in homepage.text:
                logger.debug("Cookies not stale, logged in.")
                self.secrets.set_json(COOKIE_KEY, COOKIE_KEY, self._cookies_jar(client.cookies))
            else:
                logger.info("Cookies have expired (or Logout button not found), attempting re-login...")
                self.secrets.delete_json(COOKIE_KEY, COOKIE_KEY)

                if await self._login(client):
                    logger.info("Re-login successful.")
                    client.headers.update({"X-XSRF-TOKEN": self._get_cookie(client.cookies, "XSRF-TOKEN")})
                else:
                    self.api.notify(
                        "Re-login failed, uploading as anonymous",
                        NotificationSeverity.WARNING,
                        title=PLUGIN_DISPLAY,
                        key=f"{PLUGIN_ID}.login",
                    )

    async def _login(self, client: niquests.AsyncSession) -> bool:
        if not (credentials := self.secrets.get_credential(LOGIN_CONTEXT)):
            return False

        try:
            client.headers.update({"X-XSRF-TOKEN": self._get_cookie(client.cookies, "XSRF-TOKEN")})

            login_page = await client.get("/login")
            login_page.raise_for_status()

            csrf_match = re.search(
                r'<input type="hidden" name="_csrf" value="([a-zA-Z0-9-_]+)"\/>',
                login_page.text or "",
            )
            if not csrf_match:
                self.api.notify(
                    "No CSRF token found on the login page; login failed",
                    NotificationSeverity.ERROR,
                    title=PLUGIN_DISPLAY,
                    key=f"{PLUGIN_ID}.login",
                )
                return False

            data = {
                "username": credentials.username,
                "password": credentials.password,
                "_csrf": csrf_match.group(1),
                "remember-me": "on",
            }
            login_resp = await client.post("/login", data=data, allow_redirects=True)
            login_resp.raise_for_status()

            self.secrets.set_json(COOKIE_KEY, COOKIE_KEY, self._cookies_jar(client.cookies))
            return True
        except Exception as e:
            self.api.notify(f"Login failed: {e}", NotificationSeverity.ERROR, title=PLUGIN_ID, key=f"{PLUGIN_ID}.login")
            logger.debug("Full traceback", exc_info=True)
            return False

    async def _upload_image(
        self,
        client: niquests.AsyncSession,
        collection: str,
        image_uuid: str,
        image_path: Path,
    ) -> None:
        url = f"/upload/image/{image_uuid}"
        data = {"collectionUuid": collection, "imageUuid": image_uuid, "browserId": self.settings.global_.browser_id}

        # Handle 429 "Too many requests"
        for retry in range(5):
            if self.is_cancelled:
                raise asyncio.CancelledError("Slowpics upload cancelled")
            try:
                async with self._sema:
                    response = await client.post(
                        url,
                        data=data,
                        files={"file": (image_path.name, await asyncio.to_thread(image_path.read_bytes), "image/png")},
                    )
                    if response.status_code == 400:
                        error_message = response.headers.get("X-Error-Message", "")
                        # Image exists on the server already
                        if error_message == "IMAGE_IS_COMPLETE":
                            logger.warning("Image %s already existed on the server.", image_path.name)
                            return
                        # Slowbro said any other errors should stop the upload
                        logger.warning("Image %s has an unhandled error %s", image_path.name, error_message)
                        raise UploadError("Upload has an unhandled error, stopping upload")
                    if response.status_code == 429:
                        wait_time = math.ceil(parse_retry_after(response.headers, (retry + 1) * 2))
                        logger.warning("Rate limited for %s. Waiting %ds...", image_path.name, wait_time)
                        await asyncio.sleep(wait_time)
                        continue

                response.raise_for_status()
                return
            except UploadError:
                self.cancel()
                raise
            except Exception as e:
                if retry == 4:
                    raise
                logger.error("Error uploading %s (attempt %d) '%s'", image_path.name, retry + 1, e)
                logger.debug("Traceback:", exc_info=True)
                await asyncio.sleep((retry + 1) * 2)

        raise UploadError(f"Image {image_path.name} was rate limited on every attempt")

    async def _hash_images(self, src: SlowPicsSources) -> dict[str, str]:
        payload = dict[str, str]()

        def _hash_image(file: Path, image_key: str) -> None:
            with file.open("rb") as f:
                payload[image_key] = hashlib.file_digest(f, "sha256").hexdigest()

        async with asyncio.TaskGroup() as tg:
            for j in range(len(src.sources[0].images)):
                for i, (_, images) in enumerate(src.sources):
                    tg.create_task(
                        asyncio.to_thread(
                            _hash_image,
                            images[j].path,
                            f"comparisons[{j}].images[{i}].hashSum" if src.is_comparison else f"images[{j}].hashSum",
                        )
                    )

        return payload

    @staticmethod
    def _cookies_jar(cookies: CookieJar) -> dict[str, str]:
        return {c.name: c.value or "" for c in cookies}

    @staticmethod
    def _get_cookie(jar: CookieJar, name: str) -> str:
        for cookie in jar:
            if cookie.name == name and cookie.value:
                return cookie.value
        return ""
