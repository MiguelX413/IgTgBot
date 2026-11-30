import unittest
from types import SimpleNamespace
from unittest.mock import create_autospec

import requests
from instagrapi import exceptions as ig
from telegram import InlineQuery, Message, Update, User

from igtgbot.bot import help_command
from igtgbot.error_handler import ErrorHandler, error_message


class HelpAndErrorTests(unittest.IsolatedAsyncioTestCase):
    async def test_help_explains_commands_shortcodes_and_inline_mode(self):
        message = create_autospec(Message, instance=True)
        await help_command(SimpleNamespace(message=message), None)
        message.reply_text.assert_awaited_once()
        text = message.reply_text.await_args.args[0]
        for command in [
            "/p SHORTCODE",
            "/storyitem ID",
            "/profile USERNAME",
            "/profileid ID",
        ]:
            self.assertIn(command, text)
        self.assertIn("not the full URL", text)
        self.assertIn("Inline mode", text)
        self.assertTrue(message.reply_text.await_args.kwargs["do_quote"])

    async def test_common_errors_get_useful_replies_without_raw_details(self):
        cases = [
            (ig.MediaNotFound, "shortcode"),
            (ig.StoryNotFound, "expired"),
            (ig.UserNotFound, "username"),
            (ig.LoginRequired, "log in again"),
            (ig.ClientLoginRequired, "log in again"),
            (ig.ChallengeRequired, "verification"),
            (ig.FeedbackRequired, "restricted this action"),
            (ig.PleaseWaitFewMinutes, "wait"),
            (ig.RateLimitError, "wait"),
            (ig.ClientThrottledError, "wait"),
            (ig.PrivateAccount, "private"),
            (ig.ClientConnectionError, "try again later"),
            (ig.ClientRequestTimeout, "try again later"),
            (requests.ConnectionError, "try again later"),
            (ig.ClientError, "try again later"),
            (RuntimeError, "bot owner"),
        ]
        for error_type, hint in cases:
            with self.subTest(error=error_type.__name__):
                error = error_type("private-response-token")
                message = create_autospec(Message, instance=True)
                message.from_user = User(123, "Example", False)
                message.sender_chat = None
                with self.assertRaises(error_type) as raised:
                    await ErrorHandler({123}).error_handler(
                        Update(1, message=message), SimpleNamespace(error=error)
                    )
                self.assertIs(raised.exception, error)
                text = message.reply_text.await_args.args[0]
                self.assertIn(hint, text)
                self.assertNotIn("private-response-token", text)

    async def test_inline_errors_are_personal_uncached_and_actionable(self):
        query = create_autospec(InlineQuery, instance=True)
        query.from_user = User(123, "Example", False)
        error = ig.MediaNotFound("private-details")
        with self.assertRaises(ig.MediaNotFound):
            await ErrorHandler({123}).error_handler(
                Update(1, inline_query=query), SimpleNamespace(error=error)
            )
        query.answer.assert_awaited_once()
        call = query.answer.await_args
        self.assertEqual(call.kwargs, {"cache_time": 0, "is_personal": True})
        result = call.args[0][0]
        self.assertEqual(result.title, "Request failed")
        self.assertIn("shortcode", result.input_message_content.message_text)
        self.assertNotIn("private-details", result.to_json())

    async def test_unauthorized_inline_sender_gets_no_error_details(self):
        query = create_autospec(InlineQuery, instance=True)
        query.from_user = User(456, "Other", False)
        with self.assertRaises(ig.LoginRequired):
            await ErrorHandler({123}).error_handler(
                Update(1, inline_query=query), SimpleNamespace(error=ig.LoginRequired())
            )
        query.answer.assert_not_awaited()

    def test_unexpected_errors_have_generic_reply(self):
        self.assertNotIn("secret", error_message(ValueError("secret")))

    async def test_anonymous_login_errors_explain_login_requirement(self):
        for error_type in [
            ig.LoginRequired,
            ig.ClientLoginRequired,
            ig.ClientUnauthorizedError,
        ]:
            with self.subTest(error_type=error_type):
                query = create_autospec(InlineQuery, instance=True)
                query.from_user = User(123, "Example", False)
                error = error_type("private-details")
                with self.assertRaises(error_type):
                    await ErrorHandler({123}, anonymous=True).error_handler(
                        Update(1, inline_query=query), SimpleNamespace(error=error)
                    )
                result = query.answer.await_args.args[0][0]
                text = result.input_message_content.message_text
                self.assertIn("running anonymously", text)
                self.assertIn("may require login", text)
                self.assertNotIn("expired", text)
                self.assertNotIn("private-details", text)
