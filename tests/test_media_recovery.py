import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import requests
from instagrapi.exceptions import LoginRequired
from instagrapi.types import Story, User
from media_fixtures import download_response, source
from pydantic import HttpUrl
from telegram import (
    InlineQueryResultArticle,
    InlineQueryResultCachedVideo,
    InputMediaPhoto,
)
from test_caching import message, post

from igtgbot.captions import MediaCaptions
from igtgbot.error_handler import error_message
from igtgbot.exceptions import MediaUnavailable
from igtgbot.instagram import InstagramHandler


class MediaRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.client = self.enterContext(
            patch("igtgbot.instagram_client.Client")
        ).return_value
        self.handler = self.enterContext(
            InstagramHandler(
                None,
                {123},
                instagram_request_interval=0,
                cache_path=":memory:",
                media_dir=directory,
            )
        )
        self.get = self.enterContext(
            patch("igtgbot.cache.requests.get", side_effect=download_response)
        )
        self.context = SimpleNamespace(args=["code"])
        self.target = message()
        self.update = SimpleNamespace(message=self.target)

    async def test_missing_post_photo_url_is_refreshed_before_sending(self):
        missing = post().model_copy(update={"thumbnail_url": None})
        fresh = post()
        self.client.media_info.side_effect = [missing, fresh]
        await self.handler.posts(self.update, self.context)
        self.assertEqual(self.client.media_info.call_count, 2)
        self.assertEqual(
            source(self.target.reply_photo.await_args.kwargs["photo"]),
            str(fresh.thumbnail_url),
        )
        self.assertNotIn("None", str(self.target.reply_photo.await_args))

    async def test_still_missing_url_reports_unavailable_without_sending(self):
        missing = post().model_copy(update={"thumbnail_url": None})
        self.client.media_info.return_value = missing
        with self.assertRaises(MediaUnavailable) as raised:
            await self.handler.posts(self.update, self.context)
        self.assertIn("unavailable", error_message(raised.exception))
        self.target.reply_photo.assert_not_awaited()
        self.get.assert_not_called()
        self.assertEqual(self.client.media_info.call_count, 2)

    async def test_video_without_url_does_not_silently_send_thumbnail(self):
        self.client.media_info.return_value = post(video=True).model_copy(
            update={"video_url": None}
        )
        with self.assertRaises(MediaUnavailable):
            await self.handler.posts(self.update, self.context)
        self.target.reply_photo.assert_not_awaited()
        self.target.reply_video.assert_not_awaited()

    async def test_missing_url_uses_retained_file_without_refresh(self):
        original = post()
        await self.handler._send_media(
            self.target, [("post:1", InputMediaPhoto(str(original.thumbnail_url)))]
        )
        await self.handler.instagram.call(
            lambda: self.handler.instagram.store.delete_file_id(("photo", "post:1"))
        )
        self.client.media_info.return_value = original.model_copy(
            update={"thumbnail_url": None}
        )
        await self.handler.posts(self.update, self.context)
        self.client.media_info.assert_called_once()
        self.get.assert_called_once()
        self.assertEqual(
            source(self.target.reply_photo.await_args.kwargs["photo"]),
            str(original.thumbnail_url),
        )

    async def test_missing_url_uses_telegram_id_without_refresh(self):
        await self.handler._send_media(
            self.target, [("post:1", InputMediaPhoto("https://example.com/photo.jpg"))]
        )
        self.client.media_info.return_value = post().model_copy(
            update={"thumbnail_url": None}
        )
        await self.handler.posts(self.update, self.context)
        self.assertEqual(self.target.reply_photo.await_args.kwargs["photo"], "photo-id")
        self.client.media_info.assert_called_once()
        self.get.assert_called_once()

    async def test_expired_cdn_url_refreshes_and_uploads_new_url_once(self):
        original = post()
        fresh = post().model_copy(
            update={"thumbnail_url": HttpUrl("https://example.com/fresh.jpg")}
        )
        self.client.media_info.side_effect = [original, fresh]

        def download(url, **kwargs):
            if url == str(original.thumbnail_url):
                raise requests.HTTPError("403 expired")
            return download_response(url, **kwargs)

        self.get.side_effect = download
        await self.handler.posts(self.update, self.context)
        self.assertEqual(self.get.call_count, 2)
        self.assertEqual(
            source(self.target.reply_photo.await_args.kwargs["photo"]),
            str(fresh.thumbnail_url),
        )
        self.assertEqual(self.client.media_info.call_count, 2)
        self.assertEqual(
            (await self.handler.instagram.media_info("code")).thumbnail_url,
            fresh.thumbnail_url,
        )
        self.assertEqual(self.client.media_info.call_count, 2)

    async def test_failed_retry_falls_back_to_fresh_url_without_looping(self):
        fresh = post().model_copy(
            update={"thumbnail_url": HttpUrl("https://example.com/fresh.jpg")}
        )
        self.client.media_info.side_effect = [post(), fresh]
        self.get.side_effect = requests.ConnectionError("offline")
        with self.assertLogs(level="WARNING"):
            await self.handler.posts(self.update, self.context)
        self.assertEqual(self.get.call_count, 2)
        self.assertEqual(self.client.media_info.call_count, 2)
        self.assertEqual(
            self.target.reply_photo.await_args.kwargs["photo"], str(fresh.thumbnail_url)
        )

    async def test_authentication_error_during_refresh_is_not_hidden(self):
        self.client.media_info.side_effect = [post(), LoginRequired("expired session")]
        self.get.side_effect = requests.HTTPError("403")
        with self.assertRaises(LoginRequired):
            await self.handler.posts(self.update, self.context)
        self.target.reply_photo.assert_not_awaited()

    async def test_carousel_refresh_matches_ids_not_positions_and_happens_once(self):
        original = post(3)
        fresh = original.model_copy(
            update={
                "resources": [
                    node.model_copy(
                        update={
                            "thumbnail_url": HttpUrl(
                                f"https://example.com/fresh-{node.pk}.jpg"
                            ),
                            "video_url": HttpUrl(
                                f"https://example.com/fresh-{node.pk}.mp4"
                            )
                            if node.media_type == 2
                            else None,
                        }
                    )
                    for node in reversed(original.resources)
                ]
            }
        )
        self.client.media_info.side_effect = [original, fresh]

        def download(url, **kwargs):
            if "fresh-" not in url:
                raise requests.HTTPError("expired")
            return download_response(url, **kwargs)

        self.get.side_effect = download
        self.target.reply_media_group.return_value = [
            SimpleNamespace(photo=[], video=None) for _ in range(3)
        ]
        await self.handler.posts(self.update, self.context)
        sent = self.target.reply_media_group.await_args.kwargs["media"]
        self.assertEqual(
            [source(item.media) for item in sent],
            [
                "https://example.com/fresh-10.jpg",
                "https://example.com/fresh-11.mp4",
                "https://example.com/fresh-12.jpg",
            ],
        )
        self.assertEqual(self.client.media_info.call_count, 2)

    async def test_inline_video_without_thumbnail_uses_article_or_cached_id(self):
        original = post(video=True).model_copy(update={"thumbnail_url": None})
        self.client.media_info.return_value = original
        query = SimpleNamespace(
            query="code", from_user=SimpleNamespace(id=123), answer=AsyncMock()
        )
        await self.handler.inlinequery(SimpleNamespace(inline_query=query), None)
        result = query.answer.await_args.args[0][0]
        self.assertIsInstance(result, InlineQueryResultArticle)
        self.assertNotIn('"thumbnail_url"', result.to_json())
        await self.handler.instagram.call(
            lambda: self.handler.instagram.store.save_file_id(
                ("video", "post:1"), "video-id"
            )
        )
        await self.handler.inlinequery(SimpleNamespace(inline_query=query), None)
        self.assertIsInstance(
            query.answer.await_args.args[0][0], InlineQueryResultCachedVideo
        )

    async def test_inline_photo_without_url_is_article_and_omits_broken_link(self):
        self.client.media_info.return_value = post().model_copy(
            update={"thumbnail_url": None}
        )
        query = SimpleNamespace(
            query="code", from_user=SimpleNamespace(id=123), answer=AsyncMock()
        )
        await self.handler.inlinequery(SimpleNamespace(inline_query=query), None)
        for result in query.answer.await_args.args[0]:
            self.assertIsInstance(result, InlineQueryResultArticle)
            self.assertNotIn('"url": null', result.to_json())
            self.assertNotIn('"photo_url"', result.to_json())

    def test_caption_without_media_url_has_no_invalid_link(self):
        captions = MediaCaptions(
            post().model_copy(update={"thumbnail_url": None})
        ).long_caption()
        self.assertFalse(captions.text.startswith("Media"))
        self.assertTrue(
            all(
                entity.url for entity in captions.entities if entity.type == "text_link"
            )
        )

    async def test_video_without_thumbnail_uploads_normally(self):
        self.client.media_info.return_value = post(video=True).model_copy(
            update={"thumbnail_url": None}
        )
        await self.handler.posts(self.update, self.context)
        self.target.reply_video.assert_awaited_once()
        self.target.reply_photo.assert_not_awaited()
        self.client.media_info.assert_called_once()

    async def test_story_expired_url_refreshes_by_story_id(self):
        data = post().model_dump()
        data.update(
            pk="123",
            sponsor_tags=[],
            mentions=[],
            links=[],
            hashtags=[],
            locations=[],
            stickers=[],
        )
        original = Story.model_validate(data)
        fresh = original.model_copy(
            update={"thumbnail_url": HttpUrl("https://example.com/fresh-story.jpg")}
        )
        self.client.story_info.side_effect = [original, fresh]

        def download(url, **kwargs):
            if "fresh-story" not in url:
                raise requests.HTTPError("expired")
            return download_response(url, **kwargs)

        self.get.side_effect = download
        await self.handler.story_item(self.update, SimpleNamespace(args=["123"]))
        self.assertEqual(
            source(self.target.reply_photo.await_args.kwargs["photo"]),
            str(fresh.thumbnail_url),
        )
        self.assertEqual(self.client.story_info.call_count, 2)
        self.client.story_info.assert_called_with("123", use_cache=False)

    async def test_profile_missing_photo_refreshes_by_username_or_id(self):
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
        for by_id in [False, True]:
            with self.subTest(by_id=by_id):
                callback = self.handler.profile_id if by_id else self.handler.profile
                method = (
                    self.client.user_info
                    if by_id
                    else self.client.user_info_by_username
                )
                method.return_value = user
                await self.handler.instagram.call(
                    lambda: self.handler.instagram.store.delete_file_id(
                        ("photo", "profile:2:")
                    )
                )
                await self.handler.instagram.call(
                    lambda: self.handler.instagram.store.delete_media(
                        ("photo", "profile:2:")
                    )
                )
                target = message()
                with patch.object(
                    self.handler.instagram,
                    "user_info",
                    return_value=user.model_copy(update={"profile_pic_url": None}),
                ):
                    await callback(
                        SimpleNamespace(message=target),
                        SimpleNamespace(args=["2" if by_id else "example"]),
                    )
                self.assertEqual(
                    source(target.reply_photo.await_args.kwargs["photo"]),
                    str(user.profile_pic_url),
                )
                method.assert_called_once_with(
                    "2" if by_id else "example", use_cache=False
                )

    async def test_removed_carousel_item_is_not_replaced_by_another_item(self):
        original = post(2)
        fresh = original.model_copy(update={"resources": original.resources[1:]})
        self.client.media_info.side_effect = [original, fresh]
        self.get.side_effect = requests.HTTPError("expired")
        with self.assertRaises(MediaUnavailable):
            await self.handler.posts(self.update, self.context)
        self.target.reply_media_group.assert_not_awaited()
        self.assertEqual(self.client.media_info.call_count, 2)

    async def test_failed_refresh_is_not_repeated_for_other_assets(self):
        refresh = self.handler.instagram.url_refresher(("media", "code"))
        self.client.media_info.side_effect = requests.ConnectionError("offline")
        with self.assertRaises(requests.ConnectionError):
            await refresh("post:10", "photo")
        self.assertIsNone(await refresh("post:11", "video"))
        self.client.media_info.assert_called_once()

    async def test_profile_refresh_does_not_use_reassigned_username(self):
        user = User(
            pk="999",
            username="example",
            full_name="Another account",
            is_private=False,
            profile_pic_url="https://example.com/other.jpg",
            is_verified=False,
            media_count=1,
            follower_count=2,
            following_count=3,
            is_business=False,
        )
        self.client.user_info_by_username.return_value = user
        refresh = self.handler.instagram.url_refresher(("username", "example"))
        self.assertIsNone(await refresh("profile:2:old", "photo"))
