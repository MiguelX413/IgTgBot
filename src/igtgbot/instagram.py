#!/usr/bin/env python3
import asyncio
import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from itertools import batched
from types import TracebackType
from uuid import uuid4

from instagrapi import Client
from instagrapi.types import Media
from telegram import (
    InlineQueryResult,
    InlineQueryResultArticle,
    InlineQueryResultPhoto,
    InlineQueryResultVideo,
    InputMediaPhoto,
    InputMediaVideo,
    InputTextMessageContent,
    Message,
    Update,
)
from telegram.constants import MediaGroupLimit, MessageLimit
from telegram.ext import CallbackContext

from igtgbot.captions import MediaCaptions, StoryCaptions, UserCaptions
from igtgbot.formatted_text import shorten_formatted_text
from igtgbot.login import login_user

MAX_CAPTION_LENGTH = MessageLimit.CAPTION_LENGTH


class InstagramHandler:
    client: Client
    whitelist: set[int] | None

    def __init__(
        self,
        ig_user: str | None,
        whitelist: set[int] | None,
        delay_range: list[int] | None = None,
    ) -> None:
        self.whitelist = whitelist

        self.client = Client()

        if ig_user is not None:
            login_user(self.client, ig_user)

        self.client.delay_range = [1, 3] if delay_range is None else delay_range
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
        self._executor.shutdown(wait=True, cancel_futures=True)

    async def _call[T](self, operation: Callable[[], T]) -> T:
        # A cancelled await cannot stop a running request. One worker keeps the
        # client serialized until that request actually finishes.
        return await asyncio.get_running_loop().run_in_executor(
            self._executor, operation
        )

    async def _media_info(self, shortcode: str) -> Media:
        return await self._call(
            lambda: self.client.media_info(self.client.media_pk_from_code(shortcode))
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
            update.inline_query.from_user.id not in self.whitelist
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

        post_captions = MediaCaptions(media)
        long = post_captions.long_caption()

        if media.media_type == 8:  # Album
            for counter, node in enumerate(media.resources):
                short = post_captions.short_caption(counter)
                if node.video_url is not None:
                    results.append(
                        InlineQueryResultVideo(
                            id=str(uuid4()),
                            video_url=str(node.video_url),
                            mime_type="video/mp4",
                            thumbnail_url=str(node.thumbnail_url),
                            title="Video",
                            caption=short.text,
                            caption_entities=short.entities,
                        )
                    )

                else:
                    results.append(
                        InlineQueryResultPhoto(
                            id=str(uuid4()),
                            photo_url=str(node.thumbnail_url),
                            thumbnail_url=str(node.thumbnail_url),
                            title="Photo",
                            caption=short.text,
                            caption_entities=short.entities,
                        )
                    )
                results.append(
                    InlineQueryResultArticle(
                        id=str(uuid4()),
                        title="URL",
                        input_message_content=InputTextMessageContent(
                            short.text,
                            entities=short.entities,
                        ),
                        thumbnail_url=str(node.thumbnail_url),
                    )
                )

        else:
            short = shorten_formatted_text(long)
            if (media.media_type == 2) and (media.video_url is not None):
                results.append(
                    InlineQueryResultVideo(
                        id=str(uuid4()),
                        title="Video",
                        video_url=str(media.video_url),
                        thumbnail_url=str(media.thumbnail_url),
                        mime_type="video/mp4",
                        caption=short.text,
                        caption_entities=short.entities,
                    )
                )

            else:
                results.append(
                    InlineQueryResultPhoto(
                        id=str(uuid4()),
                        title="Photo",
                        photo_url=str(media.thumbnail_url),
                        thumbnail_url=str(media.thumbnail_url),
                        caption=short.text,
                        caption_entities=short.entities,
                    )
                )
            results.append(
                InlineQueryResultArticle(
                    id=str(uuid4()),
                    title="URL",
                    input_message_content=InputTextMessageContent(
                        short.text,
                        entities=short.entities,
                    ),
                    thumbnail_url=str(media.thumbnail_url),
                )
            )
        await update.inline_query.answer(results, cache_time=21600, is_personal=False)

    async def posts(self, update: Update, context: CallbackContext) -> None:
        """Returns posts"""
        logging.info(str(update.message))

        if update.message is None:
            raise ValueError("Expected update.message to not be None.")

        if (self.whitelist is not None) and (
            (update.message.from_user is not None)
            and (update.message.from_user.id not in self.whitelist)
        ):
            await update.message.reply_text("Unauthorized user", do_quote=True)
            return

        if (context.args is None) or (len(context.args) < 1):
            await update.message.reply_text(
                "Please run the command with a shortcode.", do_quote=True
            )
            return

        shortcode: str = context.args[0]
        is_ig_post: bool = True

        if not is_ig_post:
            await update.message.reply_text("Not an Instagram post", do_quote=True)
            return
        media = await self._media_info(shortcode)
        logging.info(str(media.__dict__))

        post_captions = MediaCaptions(media)
        long = post_captions.long_caption()

        if media.media_type == 8:  # Album
            if not media.resources:
                raise ValueError("Instagram carousel has no media items.")
            media_group: list[InputMediaPhoto | InputMediaVideo] = []
            for counter, node in enumerate(media.resources):
                short = post_captions.short_caption(counter)
                if node.video_url is not None:
                    media_group.append(
                        InputMediaVideo(
                            media=str(node.video_url),
                            caption=short.text,
                            caption_entities=short.entities,
                        )
                    )
                else:
                    media_group.append(
                        InputMediaPhoto(
                            media=str(node.thumbnail_url),
                            caption=short.text,
                            caption_entities=short.entities,
                        )
                    )
            for input_medium in media_group:
                logging.info(input_medium)
            media_reply: Message | None = None
            for batch in batched(media_group, MediaGroupLimit.MAX_MEDIA_LENGTH):
                if len(batch) == 1:
                    item = batch[0]
                    if isinstance(item, InputMediaVideo):
                        media_reply = await update.message.reply_video(
                            video=item.media,
                            caption=item.caption,
                            caption_entities=item.caption_entities,
                            do_quote=True,
                        )
                    else:
                        media_reply = await update.message.reply_photo(
                            photo=item.media,
                            caption=item.caption,
                            caption_entities=item.caption_entities,
                            do_quote=True,
                        )
                else:
                    media_reply = (
                        await update.message.reply_media_group(
                            media=batch, do_quote=True
                        )
                    )[-1]

        else:
            short = shorten_formatted_text(long)
            if (media.media_type == 2) and (media.video_url is not None):
                media_reply = await update.message.reply_video(
                    video=str(media.video_url),
                    do_quote=True,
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
                media_reply = await update.message.reply_photo(
                    photo=str(media.thumbnail_url),
                    do_quote=True,
                    caption=short.text,
                    caption_entities=short.entities,
                )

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

        if (
            (self.whitelist is not None)
            and (update.message.from_user is not None)
            and (update.message.from_user.id not in self.whitelist)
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

        is_ig_story_item: bool = True
        if not is_ig_story_item:
            await update.message.reply_text(
                "Not an Instagram story item", do_quote=True
            )
            return
        story_item = await self._call(lambda: self.client.story_info(str(media_id)))
        logging.info(str(story_item.__dict__))

        story_item_captions = StoryCaptions(story_item)
        short = story_item_captions.short_caption()
        if (story_item.media_type == 2) and (story_item.video_url is not None):
            first_reply = await update.message.reply_video(
                video=str(story_item.video_url),
                do_quote=True,
                caption=short.text,
                caption_entities=short.entities,
            )

        else:
            first_reply = await update.message.reply_photo(
                photo=str(story_item.thumbnail_url),
                do_quote=True,
                caption=short.text,
                caption_entities=short.entities,
            )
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

        if (
            (self.whitelist is not None)
            and (update.message.from_user is not None)
            and (update.message.from_user.id not in self.whitelist)
        ):
            await update.message.reply_text("Unauthorized user", do_quote=True)
            return
        if (context.args is None) or (len(context.args) < 1):
            await update.message.reply_text(
                "Please run the command with a profile username.", do_quote=True
            )
            return
        id_or_username = context.args[0]
        is_ig_profile: bool = True
        if not is_ig_profile:
            await update.message.reply_text("Not an Instagram profile", do_quote=True)
            return
        user = await self._call(
            lambda: (
                self.client.user_info(id_or_username)
                if is_id
                else self.client.user_info_by_username(id_or_username)
            )
        )
        logging.info(str(user.__dict__))

        profile_captions = UserCaptions(user)
        short = profile_captions.short_caption()
        first_reply = await update.message.reply_photo(
            photo=str(user.profile_pic_url),
            do_quote=True,
            caption=short.text,
            caption_entities=short.entities,
        )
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
