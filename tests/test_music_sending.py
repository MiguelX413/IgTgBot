import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import requests
from media_fixtures import download_response, source
from telegram.error import BadRequest
from test_caching import message, post

from igtgbot.instagram import InstagramHandler


class MusicSendingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.client = self.enterContext(
            patch("igtgbot.instagram_client.Client")
        ).return_value
        self.handler = self.enterContext(
            InstagramHandler(
                None,
                {123},
                cache_path=directory / "cache.db",
                media_dir=directory / "media",
                instagram_request_interval=0,
            )
        )
        self.get = self.enterContext(
            patch("igtgbot.cache.requests.get", side_effect=download_response)
        )
        self.audio_reply = SimpleNamespace(audio=SimpleNamespace(file_id="audio-id"))
        self.reply = SimpleNamespace(
            photo=[SimpleNamespace(file_id="photo-id")],
            video=None,
            reply_audio=AsyncMock(return_value=self.audio_reply),
            reply_text=AsyncMock(),
        )
        self.target = message()
        self.target.reply_photo.return_value = self.reply
        self.target.reply_media_group.return_value = [self.reply, self.reply]

    async def send(self, count=1, music=True):
        media = post(count)
        media.music_metadata = (
            {
                "music_info": {
                    "music_asset_info": {
                        "id": "track",
                        "title": "Song",
                        "display_artist": "Artist",
                        "progressive_download_url": "https://example.com/audio.m4a",
                    }
                }
            }
            if music
            else None
        )
        self.client.media_info.return_value = media
        await self.handler.posts(
            SimpleNamespace(message=self.target), SimpleNamespace(args=[str(count)])
        )

    async def test_photo_and_album_send_one_audio_reply_with_track_details(self):
        for count in [1, 2]:
            with self.subTest(count=count):
                self.reply.reply_audio.reset_mock()
                await self.send(count)
                self.reply.reply_audio.assert_awaited_once()
                kwargs = self.reply.reply_audio.await_args.kwargs
                self.assertEqual(kwargs["title"], "Song")
                self.assertEqual(kwargs["performer"], "Artist")
                self.assertIn(
                    source(kwargs["audio"]),
                    ["https://example.com/audio.m4a", "audio-id"],
                )

    async def test_repeat_send_reuses_file_id_and_rejected_id_uses_local_file(self):
        await self.send()
        downloads = self.get.call_count
        await self.send()
        self.assertEqual(self.reply.reply_audio.await_args.kwargs["audio"], "audio-id")
        self.assertEqual(self.get.call_count, downloads)
        self.reply.reply_audio.side_effect = [
            BadRequest("wrong file identifier"),
            self.audio_reply,
        ]
        await self.send()
        self.assertEqual(
            source(self.reply.reply_audio.await_args.kwargs["audio"]),
            "https://example.com/audio.m4a",
        )
        self.assertEqual(self.get.call_count, downloads)

    async def test_missing_music_does_not_send_audio(self):
        await self.send(music=False)
        self.target.reply_photo.assert_awaited_once()
        self.reply.reply_audio.assert_not_awaited()

    async def test_audio_failure_keeps_photo_and_explains_unavailable_music(self):
        self.reply.reply_audio.side_effect = BadRequest("unavailable")
        await self.send()
        self.target.reply_photo.assert_awaited_once()
        self.reply.reply_text.assert_awaited_once_with(
            "Attached music is unavailable right now.", do_quote=True
        )

    async def test_photo_refresh_also_recovers_expired_music_url(self):
        media = post()
        media.music_metadata = {
            "music_info": {
                "music_asset_info": {
                    "id": "track",
                    "title": "Song",
                    "display_artist": "Artist",
                    "progressive_download_url": "https://example.com/expired.m4a",
                }
            }
        }
        fresh = deepcopy(media)
        fresh.music_metadata["music_info"]["music_asset_info"][
            "progressive_download_url"
        ] = "https://example.com/fresh.m4a"
        self.client.media_info.side_effect = [media, fresh]
        photo_attempts = 0

        def download(url, **kwargs):
            nonlocal photo_attempts
            if url == str(media.thumbnail_url):
                photo_attempts += 1
                if photo_attempts == 1:
                    raise requests.HTTPError("expired photo")
            if "expired.m4a" in url:
                raise requests.HTTPError("expired music")
            return download_response(url, **kwargs)

        self.get.side_effect = download
        await self.handler.posts(
            SimpleNamespace(message=self.target), SimpleNamespace(args=["code"])
        )
        self.assertEqual(
            source(self.reply.reply_audio.await_args.kwargs["audio"]),
            "https://example.com/fresh.m4a",
        )
        self.assertEqual(self.client.media_info.call_count, 2)
        self.reply.reply_text.assert_not_awaited()
