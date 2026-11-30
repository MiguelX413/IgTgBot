import asyncio
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import requests
from media_fixtures import download_response
from test_caching import post

from igtgbot.instagram_client import InstagramClient


class MediaDownloadTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("igtgbot.instagram_client.Client"))
        self.client = self.enterContext(
            InstagramClient(
                None,
                cache_path=directory / "cache.db",
                media_dir=directory / "media",
                instagram_request_interval=0,
            )
        )
        self.started = threading.Event()
        self.release = threading.Event()
        self.addCleanup(self.release.set)
        self.get = self.enterContext(
            patch("igtgbot.cache.requests.get", side_effect=self.download)
        )

    def download(self, url, **kwargs):
        self.started.set()
        self.release.wait(3)
        return download_response(url, **kwargs)

    async def started_download(self):
        self.assertTrue(
            await asyncio.wait_for(asyncio.to_thread(self.started.wait, 2), 3)
        )

    async def test_cache_reads_and_metadata_lookup_proceed_during_download(self):
        self.client.client.media_info.return_value = post()
        await self.client.media_info("cached")
        await self.client.call(
            lambda: self.client.store.save_file_id(("photo", "saved"), "id")
        )
        task = asyncio.create_task(
            self.client.media_file(("video", "large"), "https://example.com/large.mp4")
        )
        try:
            await self.started_download()
            cached = await asyncio.wait_for(self.client.media_info("cached"), 1)
            self.assertEqual(cached.pk, "1")
            self.assertEqual(
                await asyncio.wait_for(
                    self.client.call(
                        lambda: self.client.store.file_id(("photo", "saved"))
                    ),
                    1,
                ),
                "id",
            )
            await asyncio.wait_for(self.client.media_info("uncached"), 1)
            self.assertFalse(task.done())
        finally:
            self.release.set()
            await task

    async def test_duplicate_download_is_shared_even_if_first_waiter_cancels(self):
        key = ("photo", "same")
        first = asyncio.create_task(
            self.client.media_file(key, "https://example.com/photo.jpg")
        )
        second = None
        try:
            await self.started_download()
            second = asyncio.create_task(
                self.client.media_file(key, "https://example.com/photo.jpg")
            )
            await asyncio.sleep(0)
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
        finally:
            self.release.set()
            if second is not None:
                result = await second
        self.assertEqual(result.input_file_content, b"https://example.com/photo.jpg")
        self.get.assert_called_once()
        self.assertEqual(
            await self.client.call(lambda: len(self.client.store.active_media)), 0
        )

    async def test_cleanup_cannot_delete_retained_file_during_read(self):
        self.release.set()
        key = ("photo", "retained")
        await self.client.media_file(key, "https://example.com/photo.jpg")
        path = await self.client.call(lambda: self.client.store.cached_media(key))
        self.started.clear()
        self.release.clear()
        original = Path.read_bytes

        def read(target):
            if target == path:
                self.started.set()
                self.release.wait(3)
            return original(target)

        with patch.object(Path, "read_bytes", read):
            task = asyncio.create_task(
                self.client.media_file(key, "https://example.com/photo.jpg")
            )
            try:
                await self.started_download()
                await self.client.call(
                    lambda: self.client.store.connection.execute(
                        "UPDATE media_files SET saved_at=0"
                    )
                )
                await self.client._prune_media()
                self.assertTrue(path.exists())
            finally:
                self.release.set()
                await task
        await self.client._prune_media()
        self.assertFalse(path.exists())

    async def test_zero_retention_removes_file_after_preparation(self):
        self.client.store.retention = 0
        task = asyncio.create_task(
            self.client.media_file(
                ("photo", "temporary"), "https://example.com/photo.jpg"
            )
        )
        try:
            await self.started_download()
            await self.client._prune_media()
        finally:
            self.release.set()
            result = await task
        self.assertTrue(result.input_file_content)
        self.assertEqual(list(self.client.store.media_dir.iterdir()), [])
        self.assertEqual(
            await self.client.call(
                lambda: self.client.store.connection.execute(
                    "SELECT count(*) FROM media_files"
                ).fetchone()[0]
            ),
            0,
        )

    async def test_at_most_two_downloads_run_at_once(self):
        two_started = threading.Event()
        lock = threading.Lock()
        active = 0
        peak = 0

        def download(url, **kwargs):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
                if active == 2:
                    two_started.set()
            self.release.wait(3)
            with lock:
                active -= 1
            return download_response(url, **kwargs)

        self.get.side_effect = download
        tasks = [
            asyncio.create_task(
                self.client.media_file(
                    ("photo", str(i)), f"https://example.com/{i}.jpg"
                )
            )
            for i in range(3)
        ]
        try:
            self.assertTrue(
                await asyncio.wait_for(asyncio.to_thread(two_started.wait, 2), 3)
            )
            self.assertEqual(self.get.call_count, 2)
            await asyncio.wait_for(
                self.client.call(
                    lambda: self.client.store.metadata(("media", "absent"))
                ),
                1,
            )
        finally:
            self.release.set()
            await asyncio.gather(*tasks)
        self.assertEqual(peak, 2)

    async def test_cancelled_failed_download_is_observed_and_can_retry(self):
        loop = asyncio.get_running_loop()
        errors = []
        previous = loop.get_exception_handler()
        loop.set_exception_handler(lambda loop, context: errors.append(context))

        def fail(url, **kwargs):
            self.started.set()
            self.release.wait(3)
            raise requests.ConnectionError("offline")

        self.get.side_effect = fail
        task = asyncio.create_task(
            self.client.media_file(("photo", "failed"), "https://example.com/photo.jpg")
        )
        try:
            await self.started_download()
            background = self.client._downloads[("photo", "failed")]
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.release.set()
            # Wait for the pool job and its completion callbacks to finish.
            with self.assertRaises(requests.ConnectionError):
                await asyncio.to_thread(background.result)
            await self.client.call(lambda: None)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.get.side_effect = download_response
            result = await self.client.media_file(
                ("photo", "failed"), "https://example.com/photo.jpg"
            )
            self.assertTrue(result.input_file_content)
            self.assertEqual(
                await self.client.call(lambda: len(self.client.store.active_media)), 0
            )
            self.assertEqual(errors, [])
        finally:
            self.release.set()
            loop.set_exception_handler(previous)
