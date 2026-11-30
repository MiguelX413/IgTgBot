import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, create_autospec, patch

from instagrapi.types import Resource, UserShort
from media_fixtures import download_response, source
from telegram import InputMediaPhoto, InputMediaVideo, Message
from telegram.constants import MediaGroupLimit

from igtgbot.captions import MediaCaptions
from igtgbot.instagram import InstagramHandler
from igtgbot.instagram_models import Media


class CarouselTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.media_dir = directory / "media"
        self.enterContext(
            patch("igtgbot.cache.requests.get", side_effect=download_response)
        )
        self.enterContext(patch("igtgbot.instagram_client.Client"))
        self.handler = self.enterContext(
            InstagramHandler(
                None,
                {123},
                instagram_request_interval=0,
                cache_path=":memory:",
                media_dir=self.media_dir,
            )
        )

    async def send_carousel(self, count, *, photo_last=False, long_caption=False):
        resources = [
            Resource(
                pk=str(index + 1),
                media_type=2 if (index % 2 == 0) != photo_last else 1,
                thumbnail_url=f"https://example.com/{index}.jpg",
                video_url=f"https://example.com/{index}.mp4"
                if (index % 2 == 0) != photo_last
                else None,
            )
            for index in range(count)
        ]
        media = Media(
            pk="1",
            id="1_2",
            code="shortcode",
            taken_at=datetime(2026, 1, 1, tzinfo=UTC),
            media_type=8,
            user=UserShort(pk="2", username="example"),
            like_count=1,
            caption_text="Hello @example #test" * (100 if long_caption else 1),
            usertags=[],
            sponsor_tags=[],
            resources=resources,
            thumbnail_url="https://example.com/cover.jpg",
        )
        message = create_autospec(Message, instance=True)
        message.from_user = SimpleNamespace(id=123)
        message.sender_chat = None
        sent = []
        replies = []
        batches = []

        def reply():
            result = SimpleNamespace(reply_text=AsyncMock())
            replies.append(result)
            return result

        async def album(*, media, do_quote):
            self.assertTrue(do_quote)
            batches.append(len(media))
            sent.extend(media)
            return tuple(reply() for item in media)

        async def photo(*, photo, caption, caption_entities, do_quote):
            self.assertTrue(do_quote)
            batches.append(1)
            sent.append(
                InputMediaPhoto(
                    photo, caption=caption, caption_entities=caption_entities
                )
            )
            return reply()

        async def video(*, video, caption, caption_entities, do_quote):
            self.assertTrue(do_quote)
            batches.append(1)
            sent.append(
                InputMediaVideo(
                    video, caption=caption, caption_entities=caption_entities
                )
            )
            return reply()

        message.reply_media_group.side_effect = album
        message.reply_photo.side_effect = photo
        message.reply_video.side_effect = video
        with patch.object(self.handler.instagram, "media_info", return_value=media):
            await self.handler.posts(
                SimpleNamespace(message=message), SimpleNamespace(args=["shortcode"])
            )
        captions = MediaCaptions(media)
        self.assertEqual(len(sent), count)
        for index, (item, resource) in enumerate(zip(sent, resources, strict=True)):
            expected = captions.short_caption(index)
            self.assertEqual(
                source(item.media), str(resource.video_url or resource.thumbnail_url)
            )
            self.assertEqual(item.caption, expected.text)
            self.assertEqual(item.caption_entities, tuple(expected.entities))
            self.assertEqual(
                isinstance(item, InputMediaVideo), resource.video_url is not None
            )
        return message, batches, replies, captions

    async def test_album_boundaries_preserve_order_and_captions(self):
        limit = MediaGroupLimit.MAX_MEDIA_LENGTH
        for count in [1, 2, limit, limit + 1, limit + 2, 2 * limit, 2 * limit + 1]:
            with self.subTest(count=count):
                message, batches, replies, _ = await self.send_carousel(count)
                expected = [limit] * (count // limit)
                if count % limit:
                    expected.append(count % limit)
                self.assertEqual(batches, expected)
                for result in replies:
                    result.reply_text.assert_not_awaited()
                message.reply_text.assert_not_awaited()

    async def test_final_single_photo_is_sent_separately(self):
        message, batches, _, _ = await self.send_carousel(
            MediaGroupLimit.MAX_MEDIA_LENGTH + 1, photo_last=True
        )
        self.assertEqual(batches, [MediaGroupLimit.MAX_MEDIA_LENGTH, 1])
        message.reply_photo.assert_awaited_once()
        message.reply_video.assert_not_awaited()

    async def test_final_single_video_is_sent_separately(self):
        message, _, _, _ = await self.send_carousel(
            MediaGroupLimit.MAX_MEDIA_LENGTH + 1
        )
        message.reply_video.assert_awaited_once()
        message.reply_photo.assert_not_awaited()

    async def test_full_caption_follows_last_message(self):
        for count in [
            MediaGroupLimit.MAX_MEDIA_LENGTH + 1,
            2 * MediaGroupLimit.MAX_MEDIA_LENGTH,
        ]:
            with self.subTest(count=count):
                _, _, replies, captions = await self.send_carousel(
                    count, long_caption=True
                )
                for result in replies[:-1]:
                    result.reply_text.assert_not_awaited()
                full = captions.long_caption()
                replies[-1].reply_text.assert_awaited_once_with(
                    full.text, entities=full.entities, do_quote=True
                )

    async def test_batching_uses_ptb_limit(self):
        with patch("igtgbot.instagram.MediaGroupLimit", MAX_MEDIA_LENGTH=3):
            _, batches, _, _ = await self.send_carousel(7)
        self.assertEqual(batches, [3, 3, 1])

    async def test_empty_carousel_reports_error(self):
        with self.assertRaisesRegex(ValueError, "carousel has no media items"):
            await self.send_carousel(0)
