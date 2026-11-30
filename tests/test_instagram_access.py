import asyncio
import threading
import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from instagrapi.types import UserShort

from igtgbot.instagram import InstagramHandler
from igtgbot.instagram_models import Media


class InstagramAccessTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        client = self.enterContext(patch("igtgbot.instagram_client.Client"))
        self.client = client.return_value
        self.handler = self.enterContext(
            InstagramHandler(
                None, {123}, cache_path=":memory:", instagram_request_interval=0
            )
        )
        self.release = threading.Event()
        # Release blocked requests before the handler's executor is shut down.
        self.addCleanup(self.release.set)

    async def wait_started(self, event):
        self.assertTrue(await asyncio.wait_for(asyncio.to_thread(event.wait, 2), 3))

    async def test_instagram_request_does_not_block_event_loop(self):
        started = threading.Event()
        worker_threads = []
        result = Media(
            pk="1",
            id="1_2",
            code="code",
            taken_at=datetime(2026, 1, 1, tzinfo=UTC),
            media_type=1,
            user=UserShort(pk="2", username="example"),
            like_count=1,
            caption_text="",
            usertags=[],
            sponsor_tags=[],
        )

        def request(media_id, **kwargs):
            worker_threads.append(threading.get_ident())
            started.set()
            self.release.wait(3)
            return result

        self.client.media_info.side_effect = request
        task = asyncio.create_task(self.handler.instagram.media_info("shortcode"))
        try:
            await self.wait_started(started)
            self.assertNotEqual(worker_threads, [threading.get_ident()])
            # The loop is running while the client request is still blocked.
            self.assertFalse(task.done())
            await asyncio.wait_for(asyncio.sleep(0), 1)
        finally:
            self.release.set()
            value = await asyncio.wait_for(task, 3)
        self.assertIs(value, result)

    async def test_requests_stay_serialized_after_cancellation(self):
        started = threading.Event()
        finished = threading.Event()
        second_started = threading.Event()
        order = []

        def first():
            order.append("first started")
            started.set()
            self.release.wait(3)
            order.append("first finished")
            finished.set()

        def second():
            second_started.set()
            self.assertTrue(finished.is_set())
            order.append("second")

        first_task = asyncio.create_task(self.handler.instagram.call(first))
        try:
            await self.wait_started(started)
            first_task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first_task
            second_task = asyncio.create_task(self.handler.instagram.call(second))
            await asyncio.sleep(0)
            self.assertFalse(second_started.is_set())
        finally:
            self.release.set()
        await asyncio.wait_for(second_task, 3)
        self.assertEqual(order, ["first started", "first finished", "second"])

    async def test_cancelled_queued_request_does_not_reach_client(self):
        started = threading.Event()

        def first():
            started.set()
            self.release.wait(3)

        self.client.user_info.return_value = "profile"
        task = asyncio.create_task(self.handler.instagram.call(first))
        try:
            await self.wait_started(started)
            queued = asyncio.create_task(
                self.handler.instagram.call(lambda: self.client.user_info("123"))
            )
            await asyncio.sleep(0)
            queued.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await queued
        finally:
            self.release.set()
            await asyncio.wait_for(task, 3)
        # A later request ensures the worker has moved past the cancelled one.
        self.assertEqual(await self.handler.instagram.call(lambda: "ready"), "ready")
        self.client.user_info.assert_not_called()

    async def test_all_handlers_use_worker_and_propagate_errors(self):
        failure = RuntimeError("Instagram unavailable")
        worker_threads = []

        def fail(*args, **kwargs):
            worker_threads.append(threading.get_ident())
            raise failure

        self.client.media_pk_from_code.return_value = "media-id"
        self.client.media_info.side_effect = fail
        self.client.story_info.side_effect = fail
        self.client.user_info.side_effect = fail
        self.client.user_info_by_username.side_effect = fail
        message = SimpleNamespace(from_user=SimpleNamespace(id=123))
        query = SimpleNamespace(query="shortcode", from_user=SimpleNamespace(id=123))
        update = SimpleNamespace(message=message, inline_query=query)
        context = SimpleNamespace(args=["123"])
        for callback in [
            self.handler.inlinequery,
            self.handler.posts,
            self.handler.story_item,
            self.handler.profile,
            self.handler.profile_id,
        ]:
            with self.subTest(callback=callback.__name__):
                with self.assertRaises(RuntimeError) as raised:
                    await asyncio.wait_for(callback(update, context), 3)
                self.assertIs(raised.exception, failure)
        self.assertEqual(len(worker_threads), 5)
        self.assertEqual(len(set(worker_threads)), 1)
        self.assertNotIn(threading.get_ident(), worker_threads)
        self.client.media_info.assert_called_with("media-id", use_cache=False)
        self.client.story_info.assert_called_once_with("123", use_cache=False)
        self.client.user_info.assert_called_once_with("123", use_cache=False)
        self.client.user_info_by_username.assert_called_once_with(
            "123", use_cache=False
        )
        # An exception must not prevent subsequent work on the same client.
        self.client.user_info.side_effect = None
        self.client.user_info.return_value = "recovered"
        self.assertEqual(
            await self.handler.instagram.call(lambda: self.client.user_info("123")),
            "recovered",
        )

    async def test_unauthorized_requests_do_not_reach_client(self):
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=456), reply_text=AsyncMock()
        )
        query = SimpleNamespace(
            query="shortcode", from_user=SimpleNamespace(id=456), answer=AsyncMock()
        )
        update = SimpleNamespace(message=message, inline_query=query)
        context = SimpleNamespace(args=["123"])
        for callback in [
            self.handler.inlinequery,
            self.handler.posts,
            self.handler.story_item,
            self.handler.profile,
            self.handler.profile_id,
        ]:
            await asyncio.wait_for(callback(update, context), 3)
        self.assertEqual(self.client.method_calls, [])

    async def test_context_exit_stops_worker(self):
        with self.handler:
            worker = await self.handler.instagram.call(threading.current_thread)
            self.assertTrue(worker.is_alive())
        self.assertFalse(worker.is_alive())
        with self.assertRaises(RuntimeError):
            await self.handler.instagram.call(lambda: None)
