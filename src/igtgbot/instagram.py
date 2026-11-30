#!/usr/bin/env python3
import logging
from collections.abc import Awaitable, Callable, Sequence
from functools import partial
from itertools import batched
from pathlib import Path
from uuid import uuid4

import requests
from telegram import (
    InlineQueryResult,
    InlineQueryResultArticle,
    InlineQueryResultCachedPhoto,
    InlineQueryResultCachedVideo,
    InlineQueryResultPhoto,
    InlineQueryResultVideo,
    InputFile,
    InputMediaAudio,
    InputMediaPhoto,
    InputMediaVideo,
    InputTextMessageContent,
    Message,
    Update,
)
from telegram.constants import MediaGroupLimit, MessageLimit
from telegram.error import BadRequest, TelegramError
from telegram.ext import CallbackContext

from igtgbot.captions import MediaCaptions, StoryCaptions, UserCaptions
from igtgbot.exceptions import MediaUnavailable
from igtgbot.formatted_text import shorten_formatted_text
from igtgbot.instagram_client import INSTAGRAM_CACHE_TTL, InstagramClient

MAX_CAPTION_LENGTH = MessageLimit.CAPTION_LENGTH

logger = logging.getLogger(__name__)


def _invalid_file_id(error: BadRequest) -> bool:
    return any(
        text in str(error).lower()
        for text in ("file identifier", "file_id", "file reference", "file_reference")
    )


class InstagramHandler:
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
        instagram_cooldown: float = 300.0,
    ) -> None:
        self.whitelist = whitelist
        self.instagram = InstagramClient(
            ig_user,
            delay_range,
            cache_path=cache_path,
            metadata_ttl=metadata_ttl,
            media_retention=media_retention,
            media_dir=media_dir,
            bot_id=bot_id,
            instagram_request_interval=instagram_request_interval,
            instagram_cooldown=instagram_cooldown,
        )

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.instagram.__exit__(exc_type, exc_val, exc_tb)

    async def start_cleanup(self) -> None:
        await self.instagram.start_cleanup()

    async def stop_cleanup(self) -> None:
        await self.instagram.stop_cleanup()

    async def _file_id(self, key: tuple[str, str]) -> str | None:
        file_id = await self.instagram.call(lambda: self.instagram.store.file_id(key))
        if file_id is not None:
            logger.debug("Telegram file ID cache hit: kind=%s", key[0])
        return file_id

    async def _prepare_media(
        self,
        items: Sequence[
            tuple[str, InputMediaPhoto | InputMediaVideo | InputMediaAudio]
        ],
        *,
        use_cache: bool = True,
        refresh: Callable[[str, str], Awaitable[str | None]] | None = None,
    ) -> tuple[
        list[InputMediaPhoto | InputMediaVideo | InputMediaAudio], list[tuple[str, str]]
    ]:
        media: list[InputMediaPhoto | InputMediaVideo | InputMediaAudio] = []
        cached_keys = []
        for asset, item in items:
            key = (item.type, asset)
            file_id = await self._file_id(key) if use_cache else None
            source: str | InputFile = file_id or str(item.media)
            if file_id is None:
                url = str(item.media) if item.media else ""

                def prepare_file() -> InputFile:
                    try:
                        path = self.instagram.store.local_media(key, url)
                        return InputFile(
                            path.read_bytes(), filename=path.name, attach=True
                        )
                    finally:
                        if self.instagram.store.retention == 0:
                            try:
                                self.instagram.store.delete_media(key)
                            except OSError:
                                logging.warning("Could not remove temporary media file")

                try:
                    try:
                        source = await self.instagram.call(prepare_file)
                    except requests.RequestException, ValueError:
                        if refresh is None:
                            raise
                        url = await refresh(asset, item.type) or ""
                        if not url:
                            raise MediaUnavailable() from None
                        source = await self.instagram.call(prepare_file)
                except OSError, requests.RequestException, ValueError:
                    if not url:
                        raise MediaUnavailable() from None
                    source = url
                    logging.warning(
                        "Could not download Instagram media; using fallback"
                    )
            if file_id is not None:
                cached_keys.append(key)
            prepared: InputMediaPhoto | InputMediaVideo | InputMediaAudio
            if isinstance(item, InputMediaAudio):
                prepared = InputMediaAudio(
                    source, title=item.title, performer=item.performer
                )
            else:
                prepared = type(item)(
                    media=source,
                    caption=item.caption,
                    caption_entities=item.caption_entities,
                )
            media.append(prepared)
        return media, cached_keys

    async def _deliver(
        self,
        message: Message,
        media: Sequence[InputMediaPhoto | InputMediaVideo | InputMediaAudio],
    ) -> Sequence[Message]:
        if len(media) > 1:
            return await message.reply_media_group(media=media, do_quote=True)
        item = media[0]
        if isinstance(item, InputMediaAudio):
            reply = await message.reply_audio(
                audio=item.media,
                title=item.title,
                performer=item.performer,
                do_quote=True,
            )
        elif isinstance(item, InputMediaVideo):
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
        items: Sequence[
            tuple[str, InputMediaPhoto | InputMediaVideo | InputMediaAudio]
        ],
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
                await self.instagram.call(
                    partial(self.instagram.store.delete_file_id, key)
                )
            media, _ = await self._prepare_media(
                items, use_cache=False, refresh=refresh
            )
            replies = await self._deliver(message, media)
        for (asset, item), reply in zip(items, replies, strict=True):
            if isinstance(item, InputMediaAudio):
                audio = getattr(reply, "audio", None)
                file_id = audio.file_id if audio else None
            elif isinstance(item, InputMediaVideo):
                video = getattr(reply, "video", None)
                file_id = video.file_id if video else None
            else:
                photos = getattr(reply, "photo", ())
                file_id = photos[-1].file_id if photos else None
            if isinstance(file_id, str) and file_id:
                key = (item.type, asset)
                await self.instagram.call(
                    partial(self.instagram.store.save_file_id, key, file_id)
                )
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
        media = await self.instagram.media_info(shortcode)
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
                await self.instagram.call(
                    partial(self.instagram.store.delete_file_id, key)
                )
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
        media = await self.instagram.media_info(shortcode)
        logging.info(str(media.__dict__))

        post_captions = MediaCaptions(media)
        long = post_captions.long_caption()
        refresh = self.instagram.url_refresher(("media", shortcode))

        if media.media_type == 8:  # Album
            if not media.resources:
                raise ValueError("Instagram carousel has no media items.")
            media_group: list[
                tuple[str, InputMediaPhoto | InputMediaVideo | InputMediaAudio]
            ] = []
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

        if media_reply is not None and media.media_type in (1, 8):
            music = (media.music_metadata or {}).get("music_info") or {}
            track = music.get("music_asset_info") or {}
            url = track.get("progressive_download_url")
            if url:
                audio = InputMediaAudio(
                    url,
                    title=track.get("title"),
                    performer=track.get("display_artist"),
                )
                try:
                    await self._send_media(
                        media_reply,
                        [(f"music:{media.pk}:{track.get('id') or url}", audio)],
                        refresh=refresh,
                    )
                except TelegramError, MediaUnavailable:
                    logger.warning("Could not send attached music")
                    await media_reply.reply_text(
                        "Attached music is unavailable right now.", do_quote=True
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

        story_item = await self.instagram.story_info(str(media_id))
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
                refresh=self.instagram.url_refresher(("story", str(media_id))),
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
        user = await self.instagram.user_info(id_or_username, is_id)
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
                refresh=self.instagram.url_refresher(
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
