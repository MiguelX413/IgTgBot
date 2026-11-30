import asyncio
import logging
import sqlite3
from asyncio import sleep
from collections.abc import Awaitable, Callable
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from time import monotonic, time
from types import TracebackType

import requests
from instagrapi.exceptions import (
    ClientConnectionError,
    ClientError,
    ClientIncompleteReadError,
    ClientJSONDecodeError,
    ClientRequestTimeout,
    ClientThrottledError,
    PleaseWaitFewMinutes,
    RateLimitError,
)
from instagrapi.types import Story, User
from telegram import InputFile

from igtgbot.cache import Cache
from igtgbot.instagram_models import Client, Media
from igtgbot.login import login_user

INSTAGRAM_CACHE_TTL = 600
logger = logging.getLogger(__name__)


class InstagramClient:
    client: Client

    def __init__(
        self,
        ig_user: str | None,
        delay_range: list[int] | None = None,
        *,
        cache_path: str | Path = "igtgbot-cache.sqlite3",
        metadata_ttl: int = INSTAGRAM_CACHE_TTL,
        media_retention: int | None = 604800,
        media_dir: str | Path = "igtgbot-media",
        bot_id: str = "",
        instagram_request_interval: float = 10.0,
        instagram_cooldown: float = 300.0,
    ) -> None:
        self.client = Client()

        if ig_user is not None:
            login_user(self.client, ig_user)

        self.client.delay_range = [1, 3] if delay_range is None else delay_range
        self.store = Cache(
            cache_path, (ig_user or "").casefold(), bot_id, media_dir, media_retention
        )
        self._cooldown = instagram_cooldown
        self._cooldown_until = 0.0
        self._request_interval = instagram_request_interval
        self._last_lookup: float | None = None
        self._lookup_lock = asyncio.Lock()
        self._metadata_ttl = metadata_ttl
        self._cleanup_task: asyncio.Task[None] | None = None
        self._closed = False
        self._downloads: dict[tuple[str, str], Future[InputFile]] = {}
        self._media_executor = ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="media"
        )
        self._executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="instagram"
        )

    def __enter__(self):
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        if not self._closed:
            self._closed = True
            self._media_executor.shutdown(wait=True, cancel_futures=True)
            self._executor.shutdown(wait=True, cancel_futures=True)
            self.store.close()

    async def _prune_media(self) -> None:
        try:
            await self.call(self.store.prune_media)
        except OSError, sqlite3.Error:
            logging.warning("Could not prune retained media files")

    async def start_cleanup(self) -> None:
        await self._prune_media()
        if self.store.retention is not None and self.store.retention > 0:
            self._cleanup_task = asyncio.create_task(self._cleanup_loop())

    async def _cleanup_loop(self) -> None:
        while True:
            await asyncio.sleep(min(60, self.store.retention or 60))
            await self._prune_media()

    async def stop_cleanup(self) -> None:
        if self._cleanup_task is not None:
            self._cleanup_task.cancel()
            try:
                await self._cleanup_task
            except asyncio.CancelledError:
                pass
            self._cleanup_task = None

    async def call[T](self, operation: Callable[[], T]) -> T:
        # A cancelled await cannot stop a running request. One worker keeps the
        # client serialized until that request actually finishes.
        return await asyncio.get_running_loop().run_in_executor(
            self._executor, operation
        )

    async def media_file(self, key: tuple[str, str], url: str) -> InputFile:
        future = self._downloads.get(key)
        if future is None:

            def prepare() -> InputFile:
                def pin() -> Path | None:
                    self.store.active_media.add(key)
                    return self.store.cached_media(key)

                def finish() -> None:
                    try:
                        if self.store.retention == 0:
                            self.store.delete_media(key)
                    except OSError:
                        logger.warning("Could not remove temporary media file")
                    finally:
                        self.store.active_media.discard(key)

                try:
                    path = self._executor.submit(pin).result()
                    if path is None:
                        path = self.store.download_media(key, url)
                        self._executor.submit(self.store.save_media, key, path).result()
                    return InputFile(path.read_bytes(), filename=path.name, attach=True)
                finally:
                    self._executor.submit(finish).result()

            future = self._media_executor.submit(prepare)
            self._downloads[key] = future
            loop = asyncio.get_running_loop()

            def forget(done: Future[InputFile]) -> None:
                loop.call_soon_threadsafe(self._downloads.pop, key, None)

            future.add_done_callback(forget)
        # Cancellation must not release the file while the worker still uses it.
        wrapped = asyncio.wrap_future(future)
        # Observe background failures even if every caller cancels its wait.
        wrapped.add_done_callback(
            lambda done: None if done.cancelled() else done.exception()
        )
        return await asyncio.shield(wrapped)

    async def _lookup[T](
        self, operation: Callable[[], T], *, kind: str, refresh: bool = False
    ) -> T:
        # Callers hold _lookup_lock. Read timing on the worker so a cancelled
        # caller's running lookup finishes before we calculate the next delay.
        remaining = await self.call(
            lambda: (
                max(
                    self._cooldown_until,
                    (self._last_lookup + self._request_interval)
                    if self._last_lookup is not None
                    else 0,
                )
                - monotonic()
            )
        )
        if remaining > 0:
            logger.debug("Instagram lookup waiting %.2fs: kind=%s", remaining, kind)
            await sleep(remaining)

        def request() -> T:
            started = monotonic()
            self._last_lookup = started
            try:
                result = operation()
            except Exception as error:
                if isinstance(
                    error, (ClientThrottledError, PleaseWaitFewMinutes, RateLimitError)
                ) or (isinstance(error, ClientError) and error.code == 429):
                    self._cooldown_until = monotonic() + self._cooldown
                    logger.warning(
                        "Instagram throttled requests; cooldown=%.2fs", self._cooldown
                    )
                logger.warning(
                    "Instagram lookup failed: kind=%s refresh=%s "
                    "duration=%.2fs error=%s",
                    kind,
                    refresh,
                    monotonic() - started,
                    type(error).__name__,
                )
                raise
            logger.info(
                "Instagram lookup completed: kind=%s refresh=%s duration=%.2fs",
                kind,
                refresh,
                monotonic() - started,
            )
            return result

        return await self.call(request)

    async def _cached[T: Media | Story | User](
        self, key: tuple[str, str], model: type[T], operation: Callable[[], T]
    ) -> T:
        def read() -> tuple[T | None, bool]:
            entry = self.store.metadata(key)
            if entry is not None:
                try:
                    cached = model.model_validate_json(entry[1])
                except ValueError:
                    self.store.delete_metadata(key)
                else:
                    fresh = time() - entry[0] < self._metadata_ttl
                    if fresh:
                        logger.debug("Metadata cache hit: kind=%s", key[0])
                    return cached, fresh
            return None, False

        cached, fresh = await self.call(read)
        if fresh and cached is not None:
            return cached
        async with self._lookup_lock:
            # Another caller may have fetched this key while we waited.
            cached, fresh = await self.call(read)
            if fresh and cached is not None:
                return cached

            def request() -> T:
                result = operation()
                self.store.save_metadata(key, result.model_dump_json())
                return result

            try:
                logger.debug("Metadata cache miss or expired: kind=%s", key[0])
                result = await self._lookup(request, kind=key[0])
            except (
                ClientError,
                requests.ConnectionError,
                requests.Timeout,
                TimeoutError,
                ConnectionError,
            ) as error:
                temporary = isinstance(
                    error,
                    (
                        ClientConnectionError,
                        ClientRequestTimeout,
                        ClientThrottledError,
                        ClientIncompleteReadError,
                        ClientJSONDecodeError,
                        PleaseWaitFewMinutes,
                        RateLimitError,
                        requests.ConnectionError,
                        requests.Timeout,
                        TimeoutError,
                        ConnectionError,
                    ),
                ) or (
                    isinstance(error, ClientError)
                    and error.code is not None
                    and 500 <= error.code < 600
                )
                if cached is None or not temporary:
                    raise
                logging.warning(
                    "Instagram unavailable; using cached %s metadata", key[0]
                )
                return cached
            return result

    async def media_info(self, shortcode: str) -> Media:
        return await self._cached(
            ("media", shortcode),
            Media,
            lambda: self.client.media_info(
                self.client.media_pk_from_code(shortcode), use_cache=False
            ),
        )

    async def story_info(self, media_id: str) -> Story:
        return await self._cached(
            ("story", media_id),
            Story,
            lambda: self.client.story_info(media_id, use_cache=False),
        )

    async def user_info(self, value: str, is_id: bool) -> User:
        return await self._cached(
            ("user_id" if is_id else "username", value if is_id else value.casefold()),
            User,
            lambda: (
                self.client.user_info(value, use_cache=False)
                if is_id
                else self.client.user_info_by_username(value, use_cache=False)
            ),
        )

    def url_refresher(
        self, key: tuple[str, str]
    ) -> Callable[[str, str], Awaitable[str | None]]:
        urls: dict[tuple[str, str], str | None] | None = None

        async def refresh(asset: str, media_type: str) -> str | None:
            nonlocal urls

            def fetch() -> dict[tuple[str, str], str | None]:
                kind, value = key
                if kind == "media":
                    result = self.client.media_info(
                        self.client.media_pk_from_code(value), use_cache=False
                    )
                    nodes = result.resources if result.media_type == 8 else [result]
                    prefix = "post"
                elif kind == "story":
                    result = self.client.story_info(value, use_cache=False)
                    nodes = [result]
                    prefix = "story"
                else:
                    result = (
                        self.client.user_info(value, use_cache=False)
                        if kind == "user_id"
                        else self.client.user_info_by_username(value, use_cache=False)
                    )
                    self.store.save_metadata(key, result.model_dump_json())
                    if not asset.startswith(f"profile:{result.pk}:"):
                        return {}
                    return {
                        ("photo", asset): str(result.profile_pic_url)
                        if result.profile_pic_url
                        else None
                    }
                self.store.save_metadata(key, result.model_dump_json())
                urls = {}
                if kind == "media":
                    music = (result.music_metadata or {}).get("music_info") or {}
                    track = music.get("music_asset_info") or {}
                    url = track.get("progressive_download_url")
                    if url:
                        music_asset = f"music:{result.pk}:{track.get('id') or url}"
                        urls[("audio", music_asset)] = url
                for node in nodes:
                    urls[("photo", f"{prefix}:{node.pk}")] = (
                        str(node.thumbnail_url) if node.thumbnail_url else None
                    )
                    urls[("video", f"{prefix}:{node.pk}")] = (
                        str(node.video_url) if node.video_url else None
                    )
                return urls

            if urls is None:
                urls = {}
                async with self._lookup_lock:
                    urls = await self._lookup(fetch, kind=key[0], refresh=True)
            url = urls.get((media_type, asset))
            if not url:
                logger.warning("CDN refresh has no matching media URL: kind=%s", key[0])
            return url

        return refresh
