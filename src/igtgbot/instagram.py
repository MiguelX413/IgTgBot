#!/usr/bin/env python3
import asyncio
import logging
import sqlite3
from asyncio import sleep
from collections.abc import Awaitable, Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from itertools import batched
from pathlib import Path
from time import monotonic, time
from types import TracebackType
from uuid import uuid4

import requests
from instagrapi import Client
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
from instagrapi.types import Media, Story, User
from telegram import (
    InlineQueryResult,
    InlineQueryResultArticle,
    InlineQueryResultCachedPhoto,
    InlineQueryResultCachedVideo,
    InlineQueryResultPhoto,
    InlineQueryResultVideo,
    InputFile,
    InputMediaPhoto,
    InputMediaVideo,
    InputTextMessageContent,
    Message,
    Update,
)
from telegram.constants import MediaGroupLimit, MessageLimit
from telegram.error import BadRequest
from telegram.ext import CallbackContext

from igtgbot.cache import Cache
from igtgbot.captions import MediaCaptions, StoryCaptions, UserCaptions
from igtgbot.exceptions import MediaUnavailable
from igtgbot.formatted_text import shorten_formatted_text
from igtgbot.login import login_user

MAX_CAPTION_LENGTH = MessageLimit.CAPTION_LENGTH
INSTAGRAM_CACHE_TTL = 600

logger = logging.getLogger(__name__)


def _invalid_file_id(error: BadRequest) -> bool:
    return any(
        text in str(error).lower()
        for text in ("file identifier", "file_id", "file reference", "file_reference")
    )


class InstagramHandler:
    client: Client
    whitelist: set[int] | None

    def __init__(
        self,
        ig_user: str | None,
        whitelist: set[int] | None,
        delay_range: list[int] | None = None,
        *,
        cache_path: str | Path = "igtgbot-cache.sqlite3",
        metadata_ttl: int = INSTAGRAM_CACHE_TTL,
        media_retention: int | None = 604800,
        media_dir: str | Path = "igtgbot-media",
        bot_id: str = "",
        instagram_request_interval: float = 10.0,
    ) -> None:
        self.whitelist = whitelist

        self.client = Client()

        if ig_user is not None:
            login_user(self.client, ig_user)

        self.client.delay_range = [1, 3] if delay_range is None else delay_range
        self._store = Cache(
            cache_path, (ig_user or "").casefold(), bot_id, media_dir, media_retention
        )
        self._request_interval = instagram_request_interval
        self._last_lookup: float | None = None
        self._lookup_lock = asyncio.Lock()
        self._metadata_ttl = metadata_ttl
        self._cleanup_task: asyncio.Task[None] | None = None
        self._closed = False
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
            self._executor.shutdown(wait=True, cancel_futures=True)
            self._store.close()

    async def _prune_media(self) -> None:
        try:
            await self._call(self._store.prune_media)
        except OSError, sqlite3.Error:
            logging.warning("Could not prune retained media files")

    async def start_cleanup(self) -> None:
        await self._prune_media()
        if self._store.retention is not None and self._store.retention > 0:
            self._cleanup_task = asyncio.create_task(self._cleanup_loop())

    async def _cleanup_loop(self) -> None:
        while True:
            await asyncio.sleep(min(60, self._store.retention or 60))
            await self._prune_media()

    async def stop_cleanup(self) -> None:
        if self._cleanup_task is not None:
            self._cleanup_task.cancel()
            try:
                await self._cleanup_task
            except asyncio.CancelledError:
                pass
            self._cleanup_task = None

    async def _call[T](self, operation: Callable[[], T]) -> T:
        # A cancelled await cannot stop a running request. One worker keeps the
        # client serialized until that request actually finishes.
        return await asyncio.get_running_loop().run_in_executor(
            self._executor, operation
        )

    async def _lookup[T](
        self, operation: Callable[[], T], *, kind: str, refresh: bool = False
    ) -> T:
        # Callers hold _lookup_lock. Read timing on the worker so a cancelled
        # caller's running lookup finishes before we calculate the next delay.
        remaining = await self._call(
            lambda: (
                0
                if self._last_lookup is None
                else self._request_interval - (monotonic() - self._last_lookup)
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

        return await self._call(request)

    async def _cached[T: Media | Story | User](
        self, key: tuple[str, str], model: type[T], operation: Callable[[], T]
    ) -> T:
        def read() -> tuple[T | None, bool]:
            entry = self._store.metadata(key)
            if entry is not None:
                try:
                    cached = model.model_validate_json(entry[1])
                except ValueError:
                    self._store.delete_metadata(key)
                else:
                    fresh = time() - entry[0] < self._metadata_ttl
                    if fresh:
                        logger.debug("Metadata cache hit: kind=%s", key[0])
                    return cached, fresh
            return None, False

        cached, fresh = await self._call(read)
        if fresh and cached is not None:
            return cached
        async with self._lookup_lock:
            # Another caller may have fetched this key while we waited.
            cached, fresh = await self._call(read)
            if fresh and cached is not None:
                return cached

            def request() -> T:
                result = operation()
                self._store.save_metadata(key, result.model_dump_json())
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

    async def _media_info(self, shortcode: str) -> Media:
        return await self._cached(
            ("media", shortcode),
            Media,
            lambda: self.client.media_info(
                self.client.media_pk_from_code(shortcode), use_cache=False
            ),
        )

    async def _story_info(self, media_id: str) -> Story:
        return await self._cached(
            ("story", media_id),
            Story,
            lambda: self.client.story_info(media_id, use_cache=False),
        )

    async def _user_info(self, value: str, is_id: bool) -> User:
        return await self._cached(
            ("user_id" if is_id else "username", value if is_id else value.casefold()),
            User,
            lambda: (
                self.client.user_info(value, use_cache=False)
                if is_id
                else self.client.user_info_by_username(value, use_cache=False)
            ),
        )

    def _url_refresher(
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
                    self._store.save_metadata(key, result.model_dump_json())
                    if not asset.startswith(f"profile:{result.pk}:"):
                        return {}
                    return {
                        ("photo", asset): str(result.profile_pic_url)
                        if result.profile_pic_url
                        else None
                    }
                self._store.save_metadata(key, result.model_dump_json())
                urls = {}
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

    async def _file_id(self, key: tuple[str, str]) -> str | None:
        file_id = await self._call(lambda: self._store.file_id(key))
        if file_id is not None:
            logger.debug("Telegram file ID cache hit: kind=%s", key[0])
        return file_id

    async def _prepare_media(
        self,
        items: Sequence[tuple[str, InputMediaPhoto | InputMediaVideo]],
        *,
        use_cache: bool = True,
        refresh: Callable[[str, str], Awaitable[str | None]] | None = None,
    ) -> tuple[list[InputMediaPhoto | InputMediaVideo], list[tuple[str, str]]]:
        media = []
        cached_keys = []
        for asset, item in items:
            key = (item.type, asset)
            file_id = await self._file_id(key) if use_cache else None
            source: str | InputFile = file_id or str(item.media)
            if file_id is None:
                url = str(item.media) if item.media else ""

                def prepare_file() -> InputFile:
                    try:
                        path = self._store.local_media(key, url)
                        return InputFile(
                            path.read_bytes(), filename=path.name, attach=True
                        )
                    finally:
                        if self._store.retention == 0:
                            try:
                                self._store.delete_media(key)
                            except OSError:
                                logging.warning("Could not remove temporary media file")

                try:
                    try:
                        source = await self._call(prepare_file)
                    except requests.RequestException, ValueError:
                        if refresh is None:
                            raise
                        url = await refresh(asset, item.type) or ""
                        if not url:
                            raise MediaUnavailable() from None
                        source = await self._call(prepare_file)
                except OSError, requests.RequestException, ValueError:
                    if not url:
                        raise MediaUnavailable() from None
                    source = url
                    logging.warning(
                        "Could not download Instagram media; using fallback"
                    )
            if file_id is not None:
                cached_keys.append(key)
            media.append(
                type(item)(
                    media=source,
                    caption=item.caption,
                    caption_entities=item.caption_entities,
                )
            )
        return media, cached_keys

    async def _deliver(
        self, message: Message, media: Sequence[InputMediaPhoto | InputMediaVideo]
    ) -> Sequence[Message]:
        if len(media) > 1:
            return await message.reply_media_group(media=media, do_quote=True)
        item = media[0]
        if isinstance(item, InputMediaVideo):
            reply = await message.reply_video(
                video=item.media,
                caption=item.caption,
                caption_entities=item.caption_entities,
                do_quote=True,
            )
        else:
            reply = await message.reply_photo(
                photo=item.media,
                caption=item.caption,
                caption_entities=item.caption_entities,
                do_quote=True,
            )
        return [reply]

    async def _send_media(
        self,
        message: Message,
        items: Sequence[tuple[str, InputMediaPhoto | InputMediaVideo]],
        *,
        refresh: Callable[[str, str], Awaitable[str | None]] | None = None,
    ) -> Sequence[Message]:
        media, cached_keys = await self._prepare_media(items, refresh=refresh)
        try:
            replies = await self._deliver(message, media)
        except BadRequest as error:
            if not cached_keys or not _invalid_file_id(error):
                raise
            logger.warning("Telegram rejected cached file IDs; retrying upload")
            for key in cached_keys:
                await self._call(partial(self._store.delete_file_id, key))
            media, _ = await self._prepare_media(
                items, use_cache=False, refresh=refresh
            )
            replies = await self._deliver(message, media)
        for (asset, item), reply in zip(items, replies, strict=True):
            if isinstance(item, InputMediaVideo):
                video = getattr(reply, "video", None)
                file_id = video.file_id if video else None
            else:
                photos = getattr(reply, "photo", ())
                file_id = photos[-1].file_id if photos else None
            if isinstance(file_id, str) and file_id:
                key = (item.type, asset)
                await self._call(partial(self._store.save_file_id, key, file_id))
        return replies

    async def _inline_result(
        self,
        asset: str,
        item: InputMediaPhoto | InputMediaVideo,
        thumbnail: str | None,
        *,
        use_cache: bool = True,
    ) -> InlineQueryResult:
        file_id = await self._file_id((item.type, asset)) if use_cache else None
        if isinstance(item, InputMediaVideo):
            if file_id:
                return InlineQueryResultCachedVideo(
                    id=str(uuid4()),
                    title="Video",
                    video_file_id=file_id,
                    caption=item.caption,
                    caption_entities=item.caption_entities,
                )
            if not item.media or not thumbnail:
                return InlineQueryResultArticle(
                    id=str(uuid4()),
                    title="Video preview unavailable",
                    input_message_content=InputTextMessageContent(
                        item.caption or "Video preview unavailable.",
                        entities=item.caption_entities,
                    ),
                )
            return InlineQueryResultVideo(
                id=str(uuid4()),
                title="Video",
                video_url=str(item.media),
                thumbnail_url=thumbnail,
                mime_type="video/mp4",
                caption=item.caption,
                caption_entities=item.caption_entities,
            )
        if file_id:
            return InlineQueryResultCachedPhoto(
                id=str(uuid4()),
                title="Photo",
                photo_file_id=file_id,
                caption=item.caption,
                caption_entities=item.caption_entities,
            )
        if not item.media:
            return InlineQueryResultArticle(
                id=str(uuid4()),
                title="Photo unavailable",
                input_message_content=InputTextMessageContent(
                    item.caption or "Photo unavailable.", entities=item.caption_entities
                ),
            )
        return InlineQueryResultPhoto(
            id=str(uuid4()),
            title="Photo",
            photo_url=str(item.media),
            thumbnail_url=thumbnail or str(item.media),
            caption=item.caption,
            caption_entities=item.caption_entities,
        )

    async def inlinequery(self, update: Update, context: CallbackContext) -> None:
        """Produces results for Inline Queries"""
        logging.info(update.inline_query)

        if update.inline_query is None:
            raise ValueError("Expected update.inline_query to not be None.")
        # Check if there is anything typed in the inline query
        if update.inline_query.query in ("", None):
            return

        # Check if the Telegram user is authorized to use this function
        if (self.whitelist is not None) and (
            update.inline_query.from_user is None
            or update.inline_query.from_user.id not in self.whitelist
        ):
            await update.inline_query.answer(
                [
                    InlineQueryResultArticle(
                        id=str(uuid4()),
                        title="Unauthorized user",
                        input_message_content=InputTextMessageContent(
                            "Unauthorized user"
                        ),
                    )
                ],
                cache_time=300,
                is_personal=True,
            )
            return

        shortcode: str = update.inline_query.query
        media = await self._media_info(shortcode)
        logging.info(str(media.__dict__))
        results: list[InlineQueryResult] = []
        fallbacks: dict[int, InlineQueryResult] = {}
        cached_keys = []

        post_captions = MediaCaptions(media)
        nodes = media.resources if media.media_type == 8 else [media]
        for index, node in enumerate(nodes):
            short = post_captions.short_caption(
                index if media.media_type == 8 else None
            )
            if node.media_type == 2:
                item: InputMediaPhoto | InputMediaVideo = InputMediaVideo(
                    media=str(node.video_url) if node.video_url else "",
                    caption=short.text,
                    caption_entities=short.entities,
                )
            else:
                item = InputMediaPhoto(
                    media=str(node.thumbnail_url) if node.thumbnail_url else "",
                    caption=short.text,
                    caption_entities=short.entities,
                )
            asset = f"post:{node.pk}"
            thumbnail = str(node.thumbnail_url) if node.thumbnail_url else None
            result = await self._inline_result(asset, item, thumbnail)
            if isinstance(
                result, (InlineQueryResultCachedPhoto, InlineQueryResultCachedVideo)
            ):
                fallbacks[len(results)] = await self._inline_result(
                    asset, item, thumbnail, use_cache=False
                )
                cached_keys.append((item.type, asset))
            results.append(result)
            results.append(
                InlineQueryResultArticle(
                    id=str(uuid4()),
                    title="URL",
                    input_message_content=InputTextMessageContent(
                        short.text, entities=short.entities
                    ),
                    thumbnail_url=str(node.thumbnail_url)
                    if node.thumbnail_url
                    else None,
                )
            )
        try:
            await update.inline_query.answer(results, cache_time=0, is_personal=True)
        except BadRequest as error:
            if not fallbacks or not _invalid_file_id(error):
                raise
            logger.warning(
                "Telegram rejected cached inline file IDs; retrying with URLs"
            )
            for key in cached_keys:
                await self._call(partial(self._store.delete_file_id, key))
            for index, result in fallbacks.items():
                results[index] = result
            await update.inline_query.answer(results, cache_time=0, is_personal=True)

    async def posts(self, update: Update, context: CallbackContext) -> None:
        """Returns posts"""
        logging.info(str(update.message))

        if update.message is None:
            raise ValueError("Expected update.message to not be None.")

        if (self.whitelist is not None) and (
            update.message.from_user is None
            or update.message.from_user.id not in self.whitelist
            or getattr(update.message, "sender_chat", None) is not None
        ):
            await update.message.reply_text("Unauthorized user", do_quote=True)
            return

        if (context.args is None) or (len(context.args) < 1):
            await update.message.reply_text(
                "Please run the command with a shortcode.", do_quote=True
            )
            return

        shortcode: str = context.args[0]
        media = await self._media_info(shortcode)
        logging.info(str(media.__dict__))

        post_captions = MediaCaptions(media)
        long = post_captions.long_caption()
        refresh = self._url_refresher(("media", shortcode))

        if media.media_type == 8:  # Album
            if not media.resources:
                raise ValueError("Instagram carousel has no media items.")
            media_group: list[tuple[str, InputMediaPhoto | InputMediaVideo]] = []
            for counter, node in enumerate(media.resources):
                short = post_captions.short_caption(counter)
                if node.media_type == 2:
                    item: InputMediaPhoto | InputMediaVideo = InputMediaVideo(
                        media=str(node.video_url) if node.video_url else "",
                        caption=short.text,
                        caption_entities=short.entities,
                    )
                else:
                    item = InputMediaPhoto(
                        media=str(node.thumbnail_url) if node.thumbnail_url else "",
                        caption=short.text,
                        caption_entities=short.entities,
                    )
                media_group.append((f"post:{node.pk}", item))
            media_reply: Message | None = None
            for batch in batched(media_group, MediaGroupLimit.MAX_MEDIA_LENGTH):
                media_reply = (
                    await self._send_media(update.message, batch, refresh=refresh)
                )[-1]

        else:
            short = shorten_formatted_text(long)
            if media.media_type == 2:
                item = InputMediaVideo(
                    media=str(media.video_url) if media.video_url else "",
                    caption=short.text,
                    caption_entities=short.entities,
                )
            else:
                if media.media_type != 1:
                    logging.info("Post type irregular: %s", media.media_type)
                    await update.message.reply_text(
                        f"Invalid type: {media.media_type}, will try to send as image.",
                        do_quote=True,
                    )
                item = InputMediaPhoto(
                    media=str(media.thumbnail_url) if media.thumbnail_url else "",
                    caption=short.text,
                    caption_entities=short.entities,
                )
            media_reply = (
                await self._send_media(
                    update.message, [(f"post:{media.pk}", item)], refresh=refresh
                )
            )[-1]

        if (media_reply is not None) and (
            (len(long) > MAX_CAPTION_LENGTH)
            or (
                (media.media_type == 8)  # Album
                and (len(post_captions.long_caption(0)) > MAX_CAPTION_LENGTH)
            )
        ):
            await media_reply.reply_text(
                long.text, entities=long.entities, do_quote=True
            )

    async def story_item(self, update: Update, context: CallbackContext) -> None:
        """Returns story items"""
        logging.info(str(update.message))

        if update.message is None:
            raise ValueError("Expected update.message to not be None.")

        if (self.whitelist is not None) and (
            update.message.from_user is None
            or update.message.from_user.id not in self.whitelist
            or getattr(update.message, "sender_chat", None) is not None
        ):
            await update.message.reply_text("Unauthorized user", do_quote=True)
            return

        if (context.args is None) or (len(context.args) < 1):
            await update.message.reply_text(
                "Please run the command with a storyitem ID.", do_quote=True
            )
            return

        try:
            media_id: int = int(context.args[0])
        except ValueError:
            await update.message.reply_text("Invalid storyitem ID.", do_quote=True)
            return

        story_item = await self._story_info(str(media_id))
        logging.info(str(story_item.__dict__))

        story_item_captions = StoryCaptions(story_item)
        short = story_item_captions.short_caption()
        if story_item.media_type == 2:
            item: InputMediaPhoto | InputMediaVideo = InputMediaVideo(
                media=str(story_item.video_url) if story_item.video_url else "",
                caption=short.text,
                caption_entities=short.entities,
            )
        else:
            item = InputMediaPhoto(
                media=str(story_item.thumbnail_url) if story_item.thumbnail_url else "",
                caption=short.text,
                caption_entities=short.entities,
            )
        first_reply = (
            await self._send_media(
                update.message,
                [(f"story:{story_item.pk}", item)],
                refresh=self._url_refresher(("story", str(media_id))),
            )
        )[-1]
        long = story_item_captions.long_caption()
        if len(long.text) > MAX_CAPTION_LENGTH:
            await first_reply.reply_text(
                long.text, entities=long.entities, do_quote=True
            )

    async def _profile(
        self, update: Update, context: CallbackContext, is_id: bool
    ) -> None:
        """Returns Instagram profiles"""
        logging.info(str(update.message))

        if update.message is None:
            raise ValueError("Expected update.message to not be None.")

        if (self.whitelist is not None) and (
            update.message.from_user is None
            or update.message.from_user.id not in self.whitelist
            or getattr(update.message, "sender_chat", None) is not None
        ):
            await update.message.reply_text("Unauthorized user", do_quote=True)
            return
        if (context.args is None) or (len(context.args) < 1):
            await update.message.reply_text(
                "Please run the command with a profile username.", do_quote=True
            )
            return
        id_or_username = context.args[0]
        user = await self._user_info(id_or_username, is_id)
        logging.info(str(user.__dict__))

        profile_captions = UserCaptions(user)
        short = profile_captions.short_caption()
        item = InputMediaPhoto(
            media=str(user.profile_pic_url) if user.profile_pic_url else "",
            caption=short.text,
            caption_entities=short.entities,
        )
        first_reply = (
            await self._send_media(
                update.message,
                [(f"profile:{user.pk}:{user.profile_pic_url or ''}", item)],
                refresh=self._url_refresher(
                    ("user_id" if is_id else "username", id_or_username)
                ),
            )
        )[-1]
        long = profile_captions.long_caption()
        if len(long.text) > MAX_CAPTION_LENGTH:
            await first_reply.reply_text(
                long.text, entities=long.entities, do_quote=True
            )

    async def profile(self, update: Update, context: CallbackContext) -> None:
        """Returns Instagram profiles"""
        return await self._profile(update, context, is_id=False)

    async def profile_id(self, update: Update, context: CallbackContext) -> None:
        """Returns Instagram profiles"""
        return await self._profile(update, context, is_id=True)
