import asyncio
import os
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import requests
from instagrapi.exceptions import (
    ClientConnectionError,
    ClientError,
    LoginRequired,
    MediaNotFound,
    PleaseWaitFewMinutes,
)
from instagrapi.types import UserShort
from media_fixtures import download_response
from pydantic import HttpUrl
from telegram import InputFile, InputMediaPhoto
from telegram.error import BadRequest, TimedOut

from igtgbot.cache import Cache
from igtgbot.instagram import InstagramHandler
from igtgbot.instagram_models import Media


def media():
    return Media(
        pk="1",
        id="1_2",
        code="code",
        taken_at=datetime(2026, 1, 1, tzinfo=UTC),
        media_type=1,
        user=UserShort(pk="2", username="example"),
        like_count=1,
        caption_text="Original caption",
        usertags=[],
        sponsor_tags=[],
        thumbnail_url="https://example.com/photo.jpg",
    )


def message():
    reply = SimpleNamespace(photo=[SimpleNamespace(file_id="saved-id")], video=None)
    return SimpleNamespace(reply_photo=AsyncMock(return_value=reply))


class PersistentCacheTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "cache.sqlite3"
        self.media_dir = Path(directory) / "media"
        self.enterContext(
            patch("igtgbot.cache.requests.get", side_effect=download_response)
        )
        self.client = self.enterContext(
            patch("igtgbot.instagram_client.Client")
        ).return_value
        self.client.media_info.return_value = media()
        self.now = 1000
        self.enterContext(
            patch("igtgbot.instagram_client.time", side_effect=lambda: self.now)
        )
        self.enterContext(patch("igtgbot.cache.time", side_effect=lambda: self.now))

    def handler(self, **kwargs):
        return self.enterContext(
            InstagramHandler(
                None,
                {123},
                instagram_request_interval=0,
                instagram_cooldown=0,
                cache_path=self.path,
                media_dir=self.media_dir,
                bot_id="bot-1",
                **kwargs,
            )
        )

    async def test_metadata_and_file_ids_survive_restart(self):
        handler = self.handler()
        original = await handler.instagram.media_info("code")
        items = [
            ("post:1", InputMediaPhoto(str(original.thumbnail_url), caption="old"))
        ]
        await handler._send_media(message(), items)
        handler.__exit__(None, None, None)
        restarted = self.handler()
        cached = await restarted.instagram.media_info("code")
        self.assertEqual(cached, original)
        self.client.media_info.assert_called_once()
        target = message()
        await restarted._send_media(target, items)
        self.assertEqual(target.reply_photo.await_args.kwargs["photo"], "saved-id")

    async def test_metadata_refresh_keeps_media_reuse_and_updates_caption(self):
        handler = self.handler(metadata_ttl=600)
        await handler.instagram.media_info("code")
        await handler._send_media(
            message(), [("post:1", InputMediaPhoto("https://example.com/old.jpg"))]
        )
        self.now += 600
        self.client.media_info.return_value = media().model_copy(
            update={
                "caption_text": "Updated caption",
                "like_count": 42,
                "thumbnail_url": HttpUrl("https://example.com/refreshed.jpg"),
            }
        )
        refreshed = await handler.instagram.media_info("code")
        target = message()
        await handler._send_media(
            target,
            [
                (
                    "post:1",
                    InputMediaPhoto(
                        str(refreshed.thumbnail_url), caption=refreshed.caption_text
                    ),
                )
            ],
        )
        self.assertEqual(refreshed.like_count, 42)
        self.assertEqual(target.reply_photo.await_args.kwargs["photo"], "saved-id")
        self.assertEqual(
            target.reply_photo.await_args.kwargs["caption"], "Updated caption"
        )
        self.assertEqual(self.client.media_info.call_count, 2)

    async def test_expired_metadata_is_used_only_on_temporary_failures(self):
        handler = self.handler()
        original = await handler.instagram.media_info("code")
        handler.__exit__(None, None, None)
        self.now += 601
        handler = self.handler()
        for failure in [
            ClientConnectionError("offline"),
            PleaseWaitFewMinutes("slow down"),
            ClientError("server error", code=503),
        ]:
            self.client.media_info.side_effect = failure
            with self.assertLogs(level="WARNING"):
                self.assertEqual(await handler.instagram.media_info("code"), original)
        for failure in [LoginRequired("login"), MediaNotFound("deleted")]:
            with self.subTest(failure=type(failure).__name__):
                self.client.media_info.side_effect = failure
                with self.assertRaises(type(failure)):
                    await handler.instagram.media_info("code")
        self.client.media_info.side_effect = None
        self.client.media_info.return_value = original.model_copy(
            update={"like_count": 99}
        )
        self.assertEqual((await handler.instagram.media_info("code")).like_count, 99)

    async def test_first_temporary_failure_has_no_fallback(self):
        handler = self.handler()
        self.client.media_info.side_effect = ClientConnectionError("offline")
        with self.assertRaises(ClientConnectionError):
            await handler.instagram.media_info("unknown")

    async def test_zero_ttl_always_refreshes(self):
        handler = self.handler(metadata_ttl=0)
        await handler.instagram.media_info("code")
        await handler.instagram.media_info("code")
        self.assertEqual(self.client.media_info.call_count, 2)

    async def test_account_and_bot_namespaces_are_separate(self):
        first = self.handler()
        await first.instagram.media_info("code")
        await first._send_media(
            message(), [("post:1", InputMediaPhoto("https://example.com/photo.jpg"))]
        )
        other = self.enterContext(
            InstagramHandler(
                None,
                {123},
                instagram_request_interval=0,
                instagram_cooldown=0,
                cache_path=self.path,
                bot_id="bot-2",
            )
        )
        self.assertIsNone(await other._file_id(("photo", "post:1")))
        # A different Instagram account must fetch its own metadata.
        self.client.login.return_value = True
        with patch("igtgbot.instagram_client.login_user"):
            different_account = self.enterContext(
                InstagramHandler(
                    "another-account",
                    {123},
                    instagram_request_interval=0,
                    instagram_cooldown=0,
                    cache_path=self.path,
                    bot_id="bot-1",
                )
            )
        await different_account.instagram.media_info("code")
        self.assertEqual(self.client.media_info.call_count, 2)

    async def test_unreadable_cached_model_is_refetched(self):
        handler = self.handler()
        await handler.instagram.call(
            lambda: handler.instagram.store.save_metadata(
                ("media", "code"), '{"old_schema": true}'
            )
        )
        self.assertEqual(await handler.instagram.media_info("code"), media())
        self.client.media_info.assert_called_once()

    async def test_optional_local_files_are_reused_after_restart(self):
        handler = self.handler(media_retention=None)
        target = message()
        items = [("post:1", InputMediaPhoto("https://example.com/photo.jpg"))]
        with patch("igtgbot.cache.requests.get") as get:
            response = get.return_value.__enter__.return_value
            response.headers = {"Content-Type": "image/jpeg"}
            response.iter_content.return_value = [b"local-media-bytes"]
            worker_threads = []
            response.raise_for_status.side_effect = lambda: worker_threads.append(
                threading.get_ident()
            )
            await handler._send_media(target, items)
            self.assertIsInstance(
                target.reply_photo.await_args.kwargs["photo"], InputFile
            )
            self.assertNotIn(threading.get_ident(), worker_threads)
            handler.__exit__(None, None, None)
            restarted = self.handler(media_retention=None)
            target = message()
            # Rejected Telegram ID falls back to the archived file, not the CDN.
            target.reply_photo.side_effect = [
                BadRequest("Wrong file identifier"),
                message().reply_photo.return_value,
            ]
            await restarted._send_media(
                target,
                [("post:1", InputMediaPhoto("https://expired.example/photo.jpg"))],
            )
            payload = target.reply_photo.await_args.kwargs["photo"]
            self.assertIsInstance(payload, InputFile)
            self.assertEqual(payload.input_file_content, b"local-media-bytes")
            get.assert_called_once()
        self.assertEqual(len(list(self.media_dir.iterdir())), 1)

    async def test_zero_retention_uploads_without_keeping_files(self):
        handler = self.handler(media_retention=0)
        target = message()
        await handler._send_media(
            target, [("post:1", InputMediaPhoto("https://example.com/photo.jpg"))]
        )
        self.assertIsInstance(target.reply_photo.await_args.kwargs["photo"], InputFile)
        self.assertEqual(list(self.media_dir.iterdir()), [])
        self.assertIsNone(
            await handler.instagram.call(
                lambda: handler.instagram.store.connection.execute(
                    "SELECT path FROM media_files"
                ).fetchone()
            )
        )

    async def test_cached_send_skips_missing_and_expired_local_media(self):
        handler = self.handler(media_retention=60)
        items = [("post:1", InputMediaPhoto("https://example.com/photo.jpg"))]
        await handler._send_media(message(), items)
        for missing in [False, True]:
            with self.subTest(missing=missing):
                self.now += 60
                if missing:
                    for path in self.media_dir.iterdir():
                        path.unlink()
                target = message()
                with patch.object(handler.instagram.store, "cached_media") as local:
                    await handler._send_media(target, items)
                    local.assert_not_called()
                self.assertEqual(
                    target.reply_photo.await_args.kwargs["photo"], "saved-id"
                )

    async def test_rejected_id_downloads_only_when_upload_is_needed(self):
        handler = self.handler(media_retention=0)
        items = [("post:1", InputMediaPhoto("https://example.com/photo.jpg"))]
        await handler._send_media(message(), items)
        target = message()
        reply = target.reply_photo.return_value
        attempts = []

        async def send(**kwargs):
            attempts.append(kwargs["photo"])
            if len(attempts) == 1:
                raise BadRequest("Wrong file identifier")
            return reply

        target.reply_photo.side_effect = send
        with patch.object(
            handler.instagram.store,
            "cached_media",
            wraps=handler.instagram.store.cached_media,
        ) as local:
            await handler._send_media(target, items)
            local.assert_called_once()
        self.assertEqual(attempts[0], "saved-id")
        self.assertIsInstance(attempts[1], InputFile)

    async def test_local_storage_or_read_failure_falls_back_to_url(self):
        handler = self.handler(media_retention=None)
        for fail_read in [False, True]:
            with self.subTest(fail_read=fail_read):
                asset = f"post:{fail_read}"
                target = message()
                with (
                    patch.object(
                        handler.instagram.store,
                        "cached_media",
                        return_value=self.media_dir / "missing.jpg",
                        side_effect=None if fail_read else OSError("disk full"),
                    ),
                    self.assertLogs(level="WARNING"),
                ):
                    await handler._send_media(
                        target,
                        [(asset, InputMediaPhoto("https://example.com/photo.jpg"))],
                    )
                target.reply_photo.assert_awaited_once()
                self.assertEqual(
                    target.reply_photo.await_args.kwargs["photo"],
                    "https://example.com/photo.jpg",
                )
                self.assertEqual(await handler._file_id(("photo", asset)), "saved-id")

    async def test_zero_retention_discards_files_even_if_upload_fails(self):
        handler = self.handler(media_retention=0)
        target = message()
        target.reply_photo.side_effect = TimedOut()
        with self.assertRaises(TimedOut):
            await handler._send_media(
                target, [("post:1", InputMediaPhoto("https://example.com/photo.jpg"))]
            )
        self.assertEqual(list(self.media_dir.iterdir()), [])
        self.assertIsNone(await handler._file_id(("photo", "post:1")))

    async def test_retention_expiry_preserves_metadata_and_file_ids(self):
        handler = self.handler(media_retention=60)
        await handler.instagram.media_info("code")
        await handler._send_media(
            message(), [("post:1", InputMediaPhoto("https://example.com/photo.jpg"))]
        )
        self.assertEqual(len(list(self.media_dir.iterdir())), 1)
        self.now += 60
        await handler.instagram._prune_media()
        self.assertEqual(list(self.media_dir.iterdir()), [])
        self.assertIsNotNone(await handler._file_id(("photo", "post:1")))
        await handler.instagram.media_info("code")
        self.client.media_info.assert_called_once()

    async def test_startup_prunes_expired_files_from_previous_run(self):
        first = self.handler(media_retention=60)
        await first._send_media(
            message(), [("post:1", InputMediaPhoto("https://example.com/photo.jpg"))]
        )
        first.__exit__(None, None, None)
        self.now += 60
        restarted = self.handler(media_retention=60)
        try:
            await restarted.start_cleanup()
            self.assertEqual(list(self.media_dir.iterdir()), [])
        finally:
            await restarted.stop_cleanup()

    async def test_periodic_cleanup_runs_without_media_requests_and_stops(self):
        handler = self.handler(media_retention=1)
        await handler._send_media(
            message(), [("post:1", InputMediaPhoto("https://example.com/photo.jpg"))]
        )
        pruned = asyncio.Event()
        loop = asyncio.get_running_loop()
        original = handler.instagram.store.prune_media
        expires_at = self.now + 1

        def prune():
            original()
            if self.now >= expires_at:
                loop.call_soon_threadsafe(pruned.set)

        with patch.object(handler.instagram.store, "prune_media", side_effect=prune):
            try:
                await handler.start_cleanup()
                pruned.clear()
                self.now += 1
                await asyncio.wait_for(pruned.wait(), 3)
                self.assertEqual(list(self.media_dir.iterdir()), [])
                task = handler.instagram._cleanup_task
            finally:
                await handler.stop_cleanup()
        self.assertTrue(task.done())
        self.assertIsNone(handler.instagram._cleanup_task)


class LocalMediaTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.directory = directory / "media"
        self.cache = Cache(
            directory / "cache.sqlite3", "account", "bot", self.directory
        )
        self.addCleanup(self.cache.close)
        self.get = self.enterContext(patch("igtgbot.cache.requests.get"))
        self.response = self.get.return_value.__enter__.return_value
        self.response.headers = {"Content-Type": "video/mp4"}
        self.response.iter_content.return_value = [b"video-part-1", b"video-part-2"]

    def test_download_is_atomic_and_missing_local_file_is_refetched(self):
        key = ("video", "post:1")
        path = self.cache.local_media(key, "https://example.com/video.mp4")
        self.assertEqual(path.read_bytes(), b"video-part-1video-part-2")
        self.assertEqual(
            self.cache.local_media(key, "https://expired.example/video.mp4"), path
        )
        self.get.assert_called_once()
        path.unlink()
        self.cache.local_media(key, "https://example.com/new.mp4")
        self.assertEqual(self.get.call_count, 2)

    def test_failed_download_does_not_keep_partial_file(self):
        def chunks():
            yield b"partial"
            raise requests.ConnectionError("connection lost")

        self.response.iter_content.side_effect = lambda **kwargs: chunks()
        with self.assertRaises(requests.ConnectionError):
            self.cache.local_media(("video", "post:1"), "https://example.com/video.mp4")
        self.assertEqual(list(self.directory.iterdir()), [])
        self.assertIsNone(
            self.cache.connection.execute("SELECT path FROM media_files").fetchone()
        )

    def test_error_response_is_not_archived_as_video(self):
        self.response.headers = {"Content-Type": "text/html"}
        with self.assertRaises(ValueError):
            self.cache.local_media(("video", "post:1"), "https://example.com/video.mp4")
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_empty_download_is_not_archived(self):
        self.response.iter_content.return_value = []
        with self.assertRaisesRegex(ValueError, "empty media file"):
            self.cache.local_media(("video", "post:1"), "https://example.com/video.mp4")
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_positive_retention_expires_before_local_reuse(self):
        self.cache.retention = 60
        key = ("video", "post:1")
        with patch("igtgbot.cache.time", return_value=100):
            self.cache.local_media(key, "https://example.com/first.mp4")
        with patch("igtgbot.cache.time", return_value=160):
            self.cache.local_media(key, "https://example.com/second.mp4")
        self.assertEqual(self.get.call_count, 2)
        self.assertEqual(self.get.call_args.args[0], "https://example.com/second.mp4")

    def test_forever_retention_keeps_old_media(self):
        self.cache.retention = None
        key = ("video", "post:1")
        with patch("igtgbot.cache.time", return_value=100):
            path = self.cache.local_media(key, "https://example.com/video.mp4")
        with patch("igtgbot.cache.time", return_value=10**10):
            self.cache.prune_media()
            self.assertEqual(
                self.cache.local_media(key, "https://expired.example/video.mp4"), path
            )
        self.get.assert_called_once()

    def test_existing_archive_schema_is_migrated_without_losing_files(self):
        path = self.directory.parent / "original.mp4"
        path.write_bytes(b"original-video")
        os.utime(path, (100, 100))
        with closing(sqlite3.connect(self.cache.path)) as connection:
            connection.execute(
                "CREATE TABLE media_files "
                "(account TEXT, kind TEXT, asset TEXT, path TEXT, "
                "PRIMARY KEY (account, kind, asset))"
            )
            connection.execute(
                "INSERT INTO media_files VALUES (?, ?, ?, ?)",
                ("account", "video", "post:1", str(path)),
            )
            connection.commit()
        self.cache.retention = None
        self.assertEqual(
            self.cache.local_media(
                ("video", "post:1"), "https://example.com/video.mp4"
            ),
            path,
        )
        self.get.assert_not_called()
        self.assertEqual(
            self.cache.connection.execute(
                "SELECT saved_at FROM media_files"
            ).fetchone()[0],
            100,
        )

    def test_pruning_continues_after_one_file_cannot_be_deleted(self):
        self.cache.retention = 60
        blocked_key, removable_key = ("video", "blocked"), ("video", "removable")
        with patch("igtgbot.cache.time", return_value=100):
            blocked = self.cache.local_media(
                blocked_key, "https://example.com/blocked.mp4"
            )
            removable = self.cache.local_media(
                removable_key, "https://example.com/removable.mp4"
            )
        original = self.cache.delete_media

        def remove(key):
            if key == blocked_key:
                raise PermissionError("file is read only")
            original(key)

        with (
            patch("igtgbot.cache.time", return_value=160),
            patch.object(self.cache, "delete_media", side_effect=remove),
            self.assertLogs(level="WARNING"),
        ):
            self.cache.prune_media()
        self.assertTrue(blocked.exists())
        self.assertFalse(removable.exists())
        self.assertEqual(
            self.cache.connection.execute("SELECT asset FROM media_files").fetchall(),
            [("blocked",)],
        )
        with patch("igtgbot.cache.time", return_value=160):
            self.cache.prune_media()
        self.assertFalse(blocked.exists())
