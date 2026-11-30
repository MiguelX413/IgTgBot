import asyncio
import tempfile
import threading
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from instagrapi import Client
from instagrapi.types import Resource, Story, User, UserShort
from media_fixtures import download_response, source
from telegram import (
    InlineQueryResultCachedPhoto,
    InlineQueryResultCachedVideo,
    InputMediaPhoto,
    InputMediaVideo,
    MessageEntity,
)
from telegram.error import BadRequest, TimedOut

from igtgbot.instagram import INSTAGRAM_CACHE_TTL, InstagramHandler
from igtgbot.instagram_models import Media


def post(count=1, video=False):
    return Media(
        pk="1",
        id="1_2",
        code="shortcode",
        taken_at=datetime(2026, 1, 1, tzinfo=UTC),
        media_type=8 if count > 1 else 2 if video else 1,
        user=UserShort(pk="2", username="example"),
        like_count=1,
        caption_text="Hello @example #test",
        usertags=[],
        sponsor_tags=[],
        thumbnail_url="https://example.com/photo.jpg",
        video_url="https://example.com/video.mp4" if video else None,
        resources=[
            Resource(
                pk=str(index + 10),
                media_type=2 if index % 2 else 1,
                thumbnail_url=f"https://example.com/{index}.jpg",
                video_url=f"https://example.com/{index}.mp4" if index % 2 else None,
            )
            for index in range(count)
        ]
        if count > 1
        else [],
    )


def sent_photo(file_id="photo-id"):
    return SimpleNamespace(
        photo=[
            SimpleNamespace(file_id="small-photo-id"),
            SimpleNamespace(file_id=file_id),
        ],
        video=None,
        reply_text=AsyncMock(),
    )


def sent_video(file_id="video-id"):
    return SimpleNamespace(
        photo=[], video=SimpleNamespace(file_id=file_id), reply_text=AsyncMock()
    )


def message():
    return SimpleNamespace(
        from_user=SimpleNamespace(id=123),
        reply_photo=AsyncMock(return_value=sent_photo()),
        reply_video=AsyncMock(return_value=sent_video()),
        reply_media_group=AsyncMock(),
        reply_text=AsyncMock(),
    )


class CacheTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.media_dir = directory / "media"
        self.enterContext(
            patch("igtgbot.cache.requests.get", side_effect=download_response)
        )
        client = self.enterContext(patch("igtgbot.instagram_client.Client"))
        self.client = client.return_value
        self.handler = self.enterContext(
            InstagramHandler(
                None,
                {123},
                instagram_request_interval=0,
                cache_path=":memory:",
                media_dir=self.media_dir,
            )
        )
        self.client.media_info.return_value = post()
        self.client.story_info.return_value = Story(
            pk="123",
            id="123_2",
            code="story",
            taken_at=datetime(2026, 1, 1, tzinfo=UTC),
            media_type=1,
            user=UserShort(pk="2", username="example"),
            thumbnail_url="https://example.com/story.jpg",
            sponsor_tags=[],
            mentions=[],
            links=[],
            hashtags=[],
            locations=[],
            stickers=[],
        )
        self.client.user_info.return_value = User(
            pk="2",
            username="example",
            full_name="Example",
            is_private=False,
            profile_pic_url="https://example.com/avatar.jpg",
            is_verified=False,
            media_count=1,
            follower_count=2,
            following_count=3,
            is_business=False,
        )
        self.client.user_info_by_username.return_value = (
            self.client.user_info.return_value
        )
        self.now = 1000
        self.enterContext(patch("igtgbot.cache.time", side_effect=lambda: self.now))
        self.enterContext(
            patch("igtgbot.instagram_client.time", side_effect=lambda: self.now)
        )

    async def test_repeated_lookups_use_cache(self):
        for lookup, method in [
            (lambda: self.handler.instagram.media_info("code"), self.client.media_info),
            (lambda: self.handler.instagram.story_info("123"), self.client.story_info),
            (
                lambda: self.handler.instagram.user_info("example", False),
                self.client.user_info_by_username,
            ),
            (
                lambda: self.handler.instagram.user_info("123", True),
                self.client.user_info,
            ),
        ]:
            with self.subTest(method=method):
                result = await lookup()
                self.assertEqual(await lookup(), result)
                method.assert_called_once()

    async def test_metadata_expires_at_ttl(self):
        first, second = post(), post().model_copy(update={"caption_text": "new"})
        self.client.media_info.side_effect = [first, second]
        self.assertEqual(await self.handler.instagram.media_info("code"), first)
        self.now += INSTAGRAM_CACHE_TTL - 1
        self.assertEqual(await self.handler.instagram.media_info("code"), first)
        self.now += 1
        self.assertEqual(await self.handler.instagram.media_info("code"), second)
        self.assertEqual(self.client.media_info.call_count, 2)

    async def test_concurrent_misses_fetch_only_once(self):
        results = await asyncio.gather(
            *[self.handler.instagram.media_info("code") for _ in range(5)]
        )
        self.client.media_info.assert_called_once()
        self.assertTrue(all(result == results[0] for result in results))

    async def test_errors_are_not_cached(self):
        failure = RuntimeError("Instagram unavailable")
        self.client.media_info.side_effect = [failure, post()]
        with self.assertRaises(RuntimeError) as raised:
            await self.handler.instagram.media_info("code")
        self.assertIs(raised.exception, failure)
        await self.handler.instagram.media_info("code")
        self.assertEqual(self.client.media_info.call_count, 2)

    async def test_metadata_keeps_earlier_entries(self):
        for code in ["a", "b", "a", "c", "b"]:
            await self.handler.instagram.media_info(code)
        self.assertEqual(
            [call.args[0] for call in self.client.media_pk_from_code.call_args_list],
            ["a", "b", "c"],
        )

    async def test_username_cache_is_case_insensitive_and_separate_from_ids(self):
        await self.handler.instagram.user_info("Example", False)
        await self.handler.instagram.user_info("example", False)
        await self.handler.instagram.user_info("Example", True)
        self.client.user_info_by_username.assert_called_once_with(
            "Example", use_cache=False
        )
        self.client.user_info.assert_called_once_with("Example", use_cache=False)

    async def test_caches_are_not_shared_between_handlers(self):
        other = self.enterContext(
            InstagramHandler(
                None,
                {123},
                instagram_request_interval=0,
                cache_path=":memory:",
                media_dir=self.media_dir,
            )
        )
        await self.handler.instagram.media_info("code")
        await other.instagram.media_info("code")
        self.assertEqual(self.client.media_info.call_count, 2)

    async def test_single_photo_and_video_reuse_ids_with_current_captions(self):
        for media_type, method, expected in [
            (InputMediaPhoto, "reply_photo", "photo-id"),
            (InputMediaVideo, "reply_video", "video-id"),
        ]:
            with self.subTest(type=media_type):
                target = message()
                original_item = media_type(
                    "https://example.com/original", caption="old"
                )
                await self.handler._send_media(target, [("post:1", original_item)])
                current = media_type(
                    "https://example.com/refreshed",
                    caption="Hi 😀",
                    caption_entities=[MessageEntity(MessageEntity.BOLD, 3, 2)],
                )
                await self.handler._send_media(target, [("post:1", current)])
                calls = getattr(target, method).await_args_list
                argument = "photo" if media_type is InputMediaPhoto else "video"
                self.assertEqual(
                    source(calls[0].kwargs[argument]), "https://example.com/original"
                )
                self.assertEqual(calls[1].kwargs[argument], expected)
                self.assertEqual(calls[1].kwargs["caption"], "Hi 😀")
                self.assertEqual(
                    calls[1].kwargs["caption_entities"], current.caption_entities
                )
                self.assertEqual(current.media, "https://example.com/refreshed")

    async def test_repeated_carousel_reuses_all_file_ids_in_order(self):
        media = post(11)
        self.client.media_info.return_value = media
        target = message()
        deliveries = []

        async def album(*, media, do_quote):
            deliveries.extend(media)
            return [
                sent_video(f"id:{source(item.media)}")
                if isinstance(item, InputMediaVideo)
                else sent_photo(f"id:{source(item.media)}")
                for item in media
            ]

        async def photo(*, photo, **kwargs):
            deliveries.append(
                InputMediaPhoto(
                    photo,
                    caption=kwargs["caption"],
                    caption_entities=kwargs["caption_entities"],
                )
            )
            return sent_photo(f"id:{source(photo)}")

        target.reply_media_group.side_effect = album
        target.reply_photo.side_effect = photo
        update, context = (
            SimpleNamespace(message=target),
            SimpleNamespace(args=["code"]),
        )
        await self.handler.posts(update, context)
        await self.handler.posts(update, context)
        self.client.media_info.assert_called_once()
        self.assertEqual(len(deliveries), 22)
        for original, repeated in zip(deliveries[:11], deliveries[11:], strict=True):
            self.assertEqual(repeated.media, f"id:{source(original.media)}")
            self.assertEqual(repeated.caption, original.caption)
            self.assertEqual(repeated.caption_entities, original.caption_entities)
        self.assertEqual(
            [len(c.kwargs["media"]) for c in target.reply_media_group.await_args_list],
            [10, 10],
        )
        self.assertEqual(target.reply_photo.await_count, 2)

    async def test_posts_and_inline_queries_share_metadata_and_file_ids(self):
        for video, result_type in [
            (False, InlineQueryResultCachedPhoto),
            (True, InlineQueryResultCachedVideo),
        ]:
            with self.subTest(video=video):
                self.client.media_info.return_value = post(video=video)
                # Keep the photo and video metadata fixtures distinct.
                code = "video" if video else "photo"
                await self.handler.posts(
                    SimpleNamespace(message=message()), SimpleNamespace(args=[code])
                )
                query = SimpleNamespace(
                    query=code, from_user=SimpleNamespace(id=123), answer=AsyncMock()
                )
                await self.handler.inlinequery(
                    SimpleNamespace(inline_query=query), None
                )
                results = query.answer.await_args.args[0]
                self.assertIsInstance(results[0], result_type)
                self.assertIn("_file_id", results[0].to_json())
        self.assertEqual(self.client.media_info.call_count, 2)

    async def test_stories_and_profiles_cache_metadata_and_sent_photos(self):
        story = Story(
            pk="123",
            id="123_2",
            code="story",
            taken_at=datetime(2026, 1, 1, tzinfo=UTC),
            media_type=1,
            user=UserShort(pk="2", username="example"),
            thumbnail_url="https://example.com/story.jpg",
            sponsor_tags=[],
            mentions=[],
            links=[],
            hashtags=[],
            locations=[],
            stickers=[],
        )
        user = User(
            pk="2",
            username="example",
            full_name="Example",
            is_private=False,
            profile_pic_url="https://example.com/avatar.jpg",
            is_verified=False,
            media_count=1,
            follower_count=2,
            following_count=3,
            is_business=False,
        )
        self.client.story_info.return_value = story
        self.client.user_info_by_username.return_value = user
        self.client.user_info.return_value = user
        for callback, method in [
            (self.handler.story_item, self.client.story_info),
            (self.handler.profile, self.client.user_info_by_username),
            (self.handler.profile_id, self.client.user_info),
        ]:
            with self.subTest(callback=callback.__name__):
                target = message()
                update, context = (
                    SimpleNamespace(message=target),
                    SimpleNamespace(args=["123"]),
                )
                await callback(update, context)
                await callback(update, context)
                method.assert_called_once()
                self.assertEqual(
                    target.reply_photo.await_args.kwargs["photo"], "photo-id"
                )

    async def test_rejected_file_id_retries_url_once_and_replaces_id(self):
        target = message()
        item = InputMediaPhoto("https://example.com/photo.jpg")
        await self.handler._send_media(target, [("post:1", item)])
        target.reply_photo.reset_mock()
        target.reply_photo.side_effect = [
            BadRequest("Wrong file identifier/http url specified"),
            sent_photo("replacement-id"),
        ]
        await self.handler._send_media(target, [("post:1", item)])
        self.assertEqual(
            [source(c.kwargs["photo"]) for c in target.reply_photo.await_args_list],
            ["photo-id", item.media],
        )
        self.assertEqual(
            await self.handler._file_id(("photo", "post:1")), "replacement-id"
        )

    async def test_other_send_errors_are_not_retried(self):
        for error in [BadRequest("Caption entities are invalid"), TimedOut()]:
            with self.subTest(error=type(error).__name__):
                target = message()
                item = InputMediaPhoto("https://example.com/photo.jpg")
                await self.handler._send_media(target, [("post:1", item)])
                target.reply_photo.reset_mock()
                target.reply_photo.side_effect = error
                with self.assertRaises(type(error)):
                    await self.handler._send_media(target, [("post:1", item)])
                target.reply_photo.assert_awaited_once()

    async def test_failed_initial_send_does_not_create_file_id(self):
        target = message()
        target.reply_photo.side_effect = BadRequest(
            "Wrong file identifier/http url specified"
        )
        item = InputMediaPhoto("https://example.com/photo.jpg")
        with self.assertRaises(BadRequest):
            await self.handler._send_media(target, [("post:1", item)])
        target.reply_photo.assert_awaited_once()
        self.assertIsNone(await self.handler._file_id(("photo", "post:1")))

    async def test_file_id_cache_keeps_entries_and_separates_types(self):
        target = message()
        for asset in ["a", "b", "a", "c", "b"]:
            await self.handler._send_media(
                target, [(asset, InputMediaPhoto(f"https://example.com/{asset}.jpg"))]
            )
        self.assertEqual(
            [source(c.kwargs["photo"]) for c in target.reply_photo.await_args_list],
            [
                "https://example.com/a.jpg",
                "https://example.com/b.jpg",
                "photo-id",
                "https://example.com/c.jpg",
                "photo-id",
            ],
        )
        await self.handler._send_media(
            target, [("b", InputMediaVideo("https://example.com/video.mp4"))]
        )
        self.assertEqual(
            source(target.reply_video.await_args.kwargs["video"]),
            "https://example.com/video.mp4",
        )

    async def test_cancelled_fetch_still_populates_cache_without_duplicate_request(
        self,
    ):
        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        result = post()

        def fetch(*args, **kwargs):
            started.set()
            release.wait(3)
            return result

        self.client.media_info.side_effect = fetch
        first = asyncio.create_task(self.handler.instagram.media_info("code"))
        try:
            self.assertTrue(
                await asyncio.wait_for(asyncio.to_thread(started.wait, 2), 3)
            )
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
            second = asyncio.create_task(self.handler.instagram.media_info("code"))
            await asyncio.sleep(0)
        finally:
            release.set()
        self.assertEqual(await asyncio.wait_for(second, 3), result)
        self.client.media_info.assert_called_once()

    async def test_rejected_album_file_ids_retry_original_urls(self):
        target = message()
        items = [
            (
                "post:1",
                InputMediaPhoto("https://example.com/photo.jpg", caption="photo"),
            ),
            (
                "post:2",
                InputMediaVideo("https://example.com/video.mp4", caption="video"),
            ),
        ]
        target.reply_media_group.return_value = [sent_photo(), sent_video()]
        await self.handler._send_media(target, items)
        target.reply_media_group.reset_mock()
        target.reply_media_group.side_effect = [
            BadRequest("FILE_REFERENCE_EXPIRED"),
            [sent_photo("new-photo-id"), sent_video("new-video-id")],
        ]
        await self.handler._send_media(target, items)
        attempts = target.reply_media_group.await_args_list
        self.assertEqual(
            [item.media for item in attempts[0].kwargs["media"]],
            ["photo-id", "video-id"],
        )
        self.assertEqual(
            [source(item.media) for item in attempts[1].kwargs["media"]],
            [item.media for _, item in items],
        )
        self.assertEqual(
            await self.handler._file_id(("photo", "post:1")), "new-photo-id"
        )
        self.assertEqual(
            await self.handler._file_id(("video", "post:2")), "new-video-id"
        )

    async def test_invalid_inline_file_id_retries_url_and_evicts_id(self):
        self.client.media_info.return_value = post()
        await self.handler.posts(
            SimpleNamespace(message=message()), SimpleNamespace(args=["code"])
        )
        attempts = []

        async def answer(results, **kwargs):
            attempts.append(list(results))
            if len(attempts) == 1:
                raise BadRequest("Wrong file identifier")

        query = SimpleNamespace(
            query="code", from_user=SimpleNamespace(id=123), answer=answer
        )
        await self.handler.inlinequery(SimpleNamespace(inline_query=query), None)
        self.assertEqual(len(attempts), 2)
        self.assertIsInstance(attempts[0][0], InlineQueryResultCachedPhoto)
        self.assertEqual(attempts[1][0].photo_url, "https://example.com/photo.jpg")
        self.assertIsNone(await self.handler._file_id(("photo", "post:1")))
        self.client.media_info.assert_called_once()

    async def test_expiry_bypasses_instagrapis_own_caches(self):
        real_client = Client()
        self.handler.instagram.client = real_client
        cases = [
            (
                lambda: self.handler.instagram.media_info("code"),
                "_medias_cache",
                "1",
                "_media_info_public",
                post(),
                "like_count",
            ),
            (
                lambda: self.handler.instagram.story_info("123"),
                "_stories_cache",
                "123",
                "story_info_v1",
                self.client.story_info.return_value,
                "media_type",
            ),
            (
                lambda: self.handler.instagram.user_info("2", True),
                "_users_cache",
                "2",
                "_user_info_public",
                self.client.user_info.return_value,
                "follower_count",
            ),
            (
                lambda: self.handler.instagram.user_info("example", False),
                "_usernames_cache",
                "example",
                "_user_info_by_username_public",
                self.client.user_info.return_value,
                "follower_count",
            ),
        ]
        with patch.object(real_client, "media_pk_from_code", return_value="1"):
            for lookup, cache_name, key, method_name, original, field in cases:
                with self.subTest(method=method_name):
                    refreshed = original.model_copy(update={field: 42})
                    with (
                        patch.object(real_client, "_users_cache", {"2": original}),
                        patch.object(real_client, "_usernames_cache", {"example": "2"}),
                        patch.object(
                            real_client,
                            cache_name,
                            {
                                key: "2"
                                if cache_name == "_usernames_cache"
                                else original
                            },
                        ),
                        patch.object(
                            real_client, method_name, side_effect=[original, refreshed]
                        ) as network,
                    ):
                        self.assertEqual(
                            getattr(await lookup(), field), getattr(original, field)
                        )
                        self.now += INSTAGRAM_CACHE_TTL
                        self.assertEqual(getattr(await lookup(), field), 42)
                        self.assertEqual(network.call_count, 2)
