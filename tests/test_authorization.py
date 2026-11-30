import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, create_autospec, patch

from telegram import Message, Update

from igtgbot.error_handler import ErrorHandler
from igtgbot.instagram import InstagramHandler


class AuthorizationTests(unittest.IsolatedAsyncioTestCase):
    async def test_whitelist_rejects_missing_disallowed_and_chat_senders(self):
        with patch("igtgbot.instagram_client.Client"):
            handler = self.enterContext(
                InstagramHandler(None, {123}, cache_path=":memory:")
            )
        for whitelist in [{123}, set()]:
            handler.whitelist = whitelist
            for sender, chat in [(None, None), (456, None), (123, object())]:
                for name in ["posts", "story_item", "profile", "profile_id"]:
                    with self.subTest(
                        whitelist=whitelist, sender=sender, chat=chat, handler=name
                    ):
                        message = SimpleNamespace(
                            from_user=SimpleNamespace(id=sender) if sender else None,
                            sender_chat=chat,
                            reply_text=AsyncMock(),
                        )
                        with patch.object(
                            handler.instagram, "call", new_callable=AsyncMock
                        ) as call:
                            await getattr(handler, name)(
                                SimpleNamespace(message=message),
                                SimpleNamespace(args=["123"]),
                            )
                            call.assert_not_awaited()
                        message.reply_text.assert_awaited_once_with(
                            "Unauthorized user", do_quote=True
                        )

    async def test_authorized_and_unrestricted_senders_reach_lookup(self):
        with patch("igtgbot.instagram_client.Client"):
            handler = self.enterContext(
                InstagramHandler(None, {123}, cache_path=":memory:")
            )
        for whitelist, sender in [({123}, 123), (None, None), (None, 456)]:
            handler.whitelist = whitelist
            for name, lookup in [
                ("posts", "media_info"),
                ("story_item", "story_info"),
                ("profile", "user_info"),
                ("profile_id", "user_info"),
            ]:
                with self.subTest(whitelist=whitelist, sender=sender, handler=name):
                    message = SimpleNamespace(
                        from_user=SimpleNamespace(id=sender) if sender else None,
                        sender_chat=None,
                        reply_text=AsyncMock(),
                    )
                    with patch.object(
                        handler.instagram,
                        lookup,
                        side_effect=RuntimeError("lookup reached"),
                    ) as fetch:
                        with self.assertRaisesRegex(RuntimeError, "lookup reached"):
                            await getattr(handler, name)(
                                SimpleNamespace(message=message),
                                SimpleNamespace(args=["123"]),
                            )
                        fetch.assert_awaited_once()
                    message.reply_text.assert_not_awaited()

    async def test_inline_query_with_unidentified_sender_is_rejected(self):
        with patch("igtgbot.instagram_client.Client"):
            handler = self.enterContext(
                InstagramHandler(None, {123}, cache_path=":memory:")
            )
        query = SimpleNamespace(query="code", from_user=None, answer=AsyncMock())
        with patch.object(
            handler.instagram, "media_info", new_callable=AsyncMock
        ) as fetch:
            await handler.inlinequery(SimpleNamespace(inline_query=query), None)
            fetch.assert_not_awaited()
        self.assertEqual(query.answer.await_args.args[0][0].title, "Unauthorized user")

    async def test_error_details_are_not_sent_to_unidentified_or_disallowed_users(self):
        for sender, chat in [(None, None), (456, None), (123, object()), (123, None)]:
            with self.subTest(sender=sender, chat=chat):
                message = create_autospec(Message, instance=True)
                message.from_user = SimpleNamespace(id=sender) if sender else None
                message.sender_chat = chat
                update = Update(1, message=message)
                error = RuntimeError("private error")
                with self.assertRaises(RuntimeError) as raised:
                    await ErrorHandler({123}).error_handler(
                        update, SimpleNamespace(error=error)
                    )
                self.assertIs(raised.exception, error)
                if sender == 123 and chat is None:
                    message.reply_text.assert_awaited_once()
                else:
                    message.reply_text.assert_not_awaited()
