import asyncio
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import PropertyMock, patch

import requests
from instagrapi.exceptions import (
    ClientError,
    ClientThrottledError,
    LoginRequired,
    PleaseWaitFewMinutes,
    RateLimitError,
)
from media_fixtures import download_response
from telegram import InputMediaPhoto, User
from telegram.ext import TypeHandler
from test_caching import message, post

from igtgbot.bot import build_application
from igtgbot.config import BotConfig
from igtgbot.error_handler import ErrorHandler
from igtgbot.instagram import InstagramHandler


class InstagramRateLimitTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 0.0
        self.starts = []
        self.client = self.enterContext(
            patch("igtgbot.instagram_client.Client")
        ).return_value
        self.enterContext(
            patch("igtgbot.instagram_client.monotonic", side_effect=lambda: self.now)
        )
        self.sleep = self.enterContext(
            patch("igtgbot.instagram_client.sleep", side_effect=self.advance)
        )
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.handler = self.enterContext(
            InstagramHandler(
                None,
                {123},
                cache_path=":memory:",
                media_dir=directory,
                instagram_request_interval=2,
            )
        )

    def advance(self, seconds):
        self.now += seconds

    def lookup(self, *args, **kwargs):
        self.starts.append(self.now)
        return post()

    async def test_concurrent_cache_misses_share_one_interval(self):
        self.client.media_info.side_effect = self.lookup
        await asyncio.gather(
            *(self.handler.instagram.media_info(code) for code in ["a", "b", "c"])
        )
        self.assertEqual(self.starts, [0, 2, 4])
        self.assertEqual(self.sleep.call_count, 2)

    async def test_fresh_cache_hit_does_not_wait_or_consume_interval(self):
        self.client.media_info.side_effect = self.lookup
        await self.handler.instagram.media_info("a")
        self.now = 0.5
        await self.handler.instagram.media_info("a")
        self.sleep.assert_not_called()
        await self.handler.instagram.media_info("b")
        self.assertEqual(self.starts, [0, 2])
        self.sleep.assert_called_once_with(1.5)

    async def test_expired_metadata_is_rate_limited(self):
        self.handler.instagram._metadata_ttl = 0
        self.client.media_info.side_effect = self.lookup
        await self.handler.instagram.media_info("a")
        await self.handler.instagram.media_info("a")
        self.assertEqual(self.starts, [0, 2])

    async def test_elapsed_lookup_time_counts_towards_interval(self):
        def slow(*args, **kwargs):
            result = self.lookup()
            self.advance(3)
            return result

        self.client.media_info.side_effect = slow
        await self.handler.instagram.media_info("a")
        await self.handler.instagram.media_info("b")
        self.sleep.assert_not_called()
        self.assertEqual(self.starts, [0, 3])

    async def test_failed_lookups_share_interval_across_all_kinds(self):
        def fail(*args, **kwargs):
            self.starts.append(self.now)
            raise RuntimeError("failed lookup")

        for method in [
            self.client.media_info,
            self.client.story_info,
            self.client.user_info,
            self.client.user_info_by_username,
        ]:
            method.side_effect = fail
        for operation in [
            lambda: self.handler.instagram.media_info("a"),
            lambda: self.handler.instagram.story_info("123"),
            lambda: self.handler.instagram.user_info("123", True),
            lambda: self.handler.instagram.user_info("example", False),
        ]:
            with self.assertRaises(RuntimeError):
                await operation()
        self.assertEqual(self.starts, [0, 2, 4, 6])

    async def test_cdn_refreshes_share_interval_for_all_kinds(self):
        self.client.media_info.side_effect = self.lookup
        await self.handler.instagram.media_info("a")

        def fail(*args, **kwargs):
            self.starts.append(self.now)
            raise RuntimeError("failed refresh")

        for method in [
            self.client.media_info,
            self.client.story_info,
            self.client.user_info,
            self.client.user_info_by_username,
        ]:
            method.side_effect = fail
        for key in [
            ("media", "a"),
            ("story", "123"),
            ("user_id", "123"),
            ("username", "example"),
        ]:
            refresh = self.handler.instagram.url_refresher(key)
            with self.assertRaises(RuntimeError):
                await refresh("asset", "photo")
            # Reusing the same refresher never performs another lookup.
            self.assertIsNone(await refresh("asset", "photo"))
        self.assertEqual(self.starts, [0, 2, 4, 6, 8])

    async def test_download_failure_refresh_waits_but_cached_media_does_not(self):
        self.client.media_info.side_effect = self.lookup
        media = await self.handler.instagram.media_info("a")
        items = [("post:1", InputMediaPhoto(str(media.thumbnail_url)))]
        with patch(
            "igtgbot.cache.requests.get",
            side_effect=[
                requests.HTTPError("expired"),
                download_response(str(media.thumbnail_url)),
            ],
        ) as download:
            await self.handler._send_media(
                message(),
                items,
                refresh=self.handler.instagram.url_refresher(("media", "a")),
            )
            self.assertEqual(self.starts, [0, 2])
            self.sleep.reset_mock()
            # Telegram ID bypasses both downloads and lookup pacing.
            await self.handler._send_media(message(), items)
            await self.handler.instagram.call(
                lambda: self.handler.instagram.store.delete_file_id(("photo", "post:1"))
            )
            # Retained file also bypasses lookup pacing.
            await self.handler._send_media(message(), items)
            self.assertEqual(download.call_count, 2)
            self.sleep.assert_not_called()

    async def test_zero_disables_spacing(self):
        self.handler.instagram._request_interval = 0
        self.client.media_info.side_effect = self.lookup
        await self.handler.instagram.media_info("a")
        await self.handler.instagram.media_info("b")
        self.assertEqual(self.starts, [0, 0])
        self.sleep.assert_not_called()

    async def test_cached_metadata_and_media_bypass_waiting_lookups_and_refreshes(self):
        self.client.media_info.side_effect = self.lookup
        media = await self.handler.instagram.media_info("a")
        items = [("post:1", InputMediaPhoto(str(media.thumbnail_url)))]
        with patch("igtgbot.cache.requests.get", side_effect=download_response):
            await self.handler._send_media(message(), items)
            for refreshing in [False, True]:
                with self.subTest(refreshing=refreshing):
                    started = asyncio.Event()
                    release = asyncio.Event()

                    async def wait(seconds):
                        started.set()
                        await release.wait()
                        self.advance(seconds)

                    self.sleep.side_effect = wait
                    operation = (
                        self.handler.instagram.url_refresher(("media", "a"))(
                            "post:1", "photo"
                        )
                        if refreshing
                        else self.handler.instagram.media_info("b")
                    )
                    task = asyncio.create_task(operation)
                    try:
                        await asyncio.wait_for(started.wait(), 1)
                        calls = self.client.media_info.call_count
                        cached = await asyncio.wait_for(
                            self.handler.instagram.media_info("a"), 1
                        )
                        self.assertEqual(cached, media)
                        # Both Telegram IDs and retained files must remain accessible.
                        await asyncio.wait_for(
                            self.handler._send_media(message(), items), 1
                        )
                        await self.handler.instagram.call(
                            lambda: self.handler.instagram.store.delete_file_id(
                                ("photo", "post:1")
                            )
                        )
                        await asyncio.wait_for(
                            self.handler._send_media(message(), items), 1
                        )
                        self.assertFalse(task.done())
                        self.assertEqual(self.client.media_info.call_count, calls)
                    finally:
                        release.set()
                        await asyncio.wait_for(task, 3)
        self.assertEqual(self.starts, [0, 2, 4])

    async def test_cancelling_interval_wait_does_not_consume_a_slot(self):
        self.client.media_info.side_effect = self.lookup
        await self.handler.instagram.media_info("a")
        started = asyncio.Event()

        async def wait(seconds):
            started.set()
            await asyncio.Event().wait()

        self.sleep.side_effect = wait
        task = asyncio.create_task(self.handler.instagram.media_info("b"))
        try:
            await asyncio.wait_for(started.wait(), 1)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.sleep.side_effect = self.advance
        await self.handler.instagram.media_info("c")
        self.assertEqual(self.starts, [0, 2])
        self.assertEqual(self.client.media_info.call_count, 2)

    async def test_cancelled_running_lookup_keeps_following_lookup_serialized(self):
        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def blocked(*args, **kwargs):
            result = self.lookup()
            started.set()
            release.wait(3)
            return result

        self.client.media_info.side_effect = blocked
        task = asyncio.create_task(self.handler.instagram.media_info("a"))
        next_task = None
        try:
            self.assertTrue(
                await asyncio.wait_for(asyncio.to_thread(started.wait, 2), 3)
            )
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.client.media_info.side_effect = self.lookup
            next_task = asyncio.create_task(self.handler.instagram.media_info("b"))
            await asyncio.sleep(0)
            self.assertEqual(self.starts, [0])
        finally:
            release.set()
            if next_task is not None:
                await asyncio.wait_for(next_task, 3)
        self.assertEqual(self.starts, [0, 2])

    async def test_application_processes_cached_update_while_another_waits(self):
        self.client.media_info.side_effect = self.lookup
        await self.handler.instagram.media_info("cached")
        waiting = asyncio.Event()
        release = asyncio.Event()
        replied = asyncio.Event()

        async def wait(seconds):
            waiting.set()
            await release.wait()
            self.advance(seconds)

        async def handle(code, context):
            await self.handler.instagram.media_info(code)
            if code == "cached":
                replied.set()

        self.sleep.side_effect = wait
        application = build_application(
            BotConfig("123456:test-token", None, {123}),
            self.handler,
            ErrorHandler({123}),
        )
        application.add_handler(TypeHandler(str, handle))
        with (
            patch("telegram.ext.ExtBot.get_me", return_value=User(123456, "Bot", True)),
            patch(
                "telegram.ext.ExtBot.id", new_callable=PropertyMock, return_value=123456
            ),
        ):
            async with application:
                await application.start()
                try:
                    await application.update_queue.put("uncached")
                    await asyncio.wait_for(waiting.wait(), 1)
                    await application.update_queue.put("cached")
                    await asyncio.wait_for(replied.wait(), 1)
                    self.assertFalse(release.is_set())
                    self.assertEqual(self.starts, [0])
                finally:
                    release.set()
                    await application.stop()
        self.assertEqual(self.starts, [0, 2])

    async def test_lookup_logs_duration_cache_hits_and_failure_without_raw_details(
        self,
    ):
        self.client.media_info.side_effect = self.lookup
        with self.assertLogs("igtgbot.instagram_client", level="DEBUG") as logs:
            await self.handler.instagram.media_info("private-shortcode")
            await self.handler.instagram.media_info("private-shortcode")
            self.client.media_info.side_effect = requests.ConnectionError("secret-url")
            with self.assertRaises(requests.ConnectionError):
                await self.handler.instagram.url_refresher(
                    ("media", "private-shortcode")
                )("post:1", "photo")
        output = "\n".join(logs.output)
        self.assertIn("Instagram lookup completed: kind=media", output)
        self.assertIn("duration=", output)
        self.assertIn("Metadata cache hit: kind=media", output)
        self.assertIn("Instagram lookup waiting", output)
        self.assertIn("refresh=True", output)
        self.assertIn("error=ConnectionError", output)
        self.assertNotIn("private-shortcode", output)
        self.assertNotIn("secret-url", output)

    async def test_throttling_cooldown_is_shared_with_refreshes_and_bypassed_by_cache(
        self,
    ):
        self.handler.instagram._cooldown = 10
        self.client.media_info.side_effect = self.lookup
        await self.handler.instagram.media_info("cached")
        for error_type in [ClientThrottledError, PleaseWaitFewMinutes, RateLimitError]:
            with self.subTest(error_type=error_type):
                self.client.media_info.side_effect = error_type("limited")
                with self.assertRaises(error_type):
                    await self.handler.instagram.media_info("uncached")
                throttled_at = self.now
                self.sleep.reset_mock()
                await self.handler.instagram.media_info("cached")
                self.sleep.assert_not_called()
                self.client.media_info.side_effect = self.lookup
                await self.handler.instagram.url_refresher(("media", "cached"))(
                    "post:1", "photo"
                )
                self.assertEqual(self.now, throttled_at + 10)
                self.sleep.assert_awaited_once_with(10)

    async def test_cooldown_wait_leaves_cached_replies_accessible(self):
        self.handler.instagram._cooldown = 10
        self.client.media_info.side_effect = self.lookup
        await self.handler.instagram.media_info("cached")
        self.client.media_info.side_effect = ClientThrottledError("limited")
        with self.assertRaises(ClientThrottledError):
            await self.handler.instagram.media_info("uncached")
        waiting, release = asyncio.Event(), asyncio.Event()

        async def wait(seconds):
            waiting.set()
            await release.wait()
            self.advance(seconds)

        self.sleep.side_effect = wait
        self.client.media_info.side_effect = self.lookup
        task = asyncio.create_task(self.handler.instagram.media_info("next"))
        try:
            await asyncio.wait_for(waiting.wait(), 1)
            await asyncio.wait_for(self.handler.instagram.media_info("cached"), 1)
            self.assertFalse(task.done())
        finally:
            release.set()
            await asyncio.wait_for(task, 3)

    async def test_authentication_errors_do_not_start_cooldown(self):
        self.client.media_info.side_effect = LoginRequired("expired")
        with self.assertRaises(LoginRequired):
            await self.handler.instagram.media_info("a")
        self.client.media_info.side_effect = self.lookup
        await self.handler.instagram.media_info("b")
        self.assertEqual(self.starts, [2])

    async def test_http_429_starts_cooldown_and_zero_disables_it(self):
        for cooldown in [10, 0]:
            with self.subTest(cooldown=cooldown):
                self.handler.instagram._cooldown = cooldown
                failure = ClientError("limited")
                failure.code = 429
                self.client.media_info.side_effect = failure
                with self.assertRaises(ClientError):
                    await self.handler.instagram.url_refresher(("media", "a"))(
                        "post:1", "photo"
                    )
                throttled_at = self.now
                self.client.media_info.side_effect = self.lookup
                await self.handler.instagram.media_info(f"next-{cooldown}")
                self.assertEqual(self.now - throttled_at, max(cooldown, 2))
