import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, create_autospec, patch

from instagrapi.types import Media, Resource, UserShort
from pydantic import HttpUrl
from telegram import Message
from telegram.constants import MessageEntityType
from telegram.error import TelegramError
from telegram.ext import Application, CommandHandler

from igtgbot.bot import bot, set_commands, start
from igtgbot.formatted_text import FormattedText
from igtgbot.instagram import InstagramHandler


class CompatibilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_start_replies_with_current_telegram_api(self):
        message = create_autospec(Message, instance=True)
        await start(SimpleNamespace(message=message), None)
        message.reply_text.assert_awaited_once_with("Hi, lmao", do_quote=True)

    async def test_inline_results_serialize_instagram_urls(self):
        for media_type in (1, 2, 8):
            with self.subTest(media_type=media_type):
                photo = HttpUrl("https://example.com/photo.jpg")
                video = HttpUrl("https://example.com/video.mp4")
                media = Media(
                    pk="1",
                    id="1_2",
                    code="shortcode",
                    taken_at=datetime(2026, 1, 1, tzinfo=UTC),
                    media_type=media_type,
                    user=UserShort(pk="2", username="example"),
                    like_count=1,
                    caption_text="Hello @example #test",
                    usertags=[],
                    sponsor_tags=[],
                    thumbnail_url=photo,
                    video_url=video if media_type == 2 else None,
                    resources=[
                        Resource(
                            pk="3", media_type=2, thumbnail_url=photo, video_url=video
                        ),
                        Resource(pk="4", media_type=1, thumbnail_url=photo),
                    ]
                    if media_type == 8
                    else [],
                )
                with patch("igtgbot.instagram.Client") as client:
                    client.return_value.media_info.return_value = media
                    handler = InstagramHandler(None, None)
                query = SimpleNamespace(query="shortcode", answer=AsyncMock())
                await handler.inlinequery(SimpleNamespace(inline_query=query), None)
                results = query.answer.await_args.args[0]
                self.assertEqual(len(results), 4 if media_type == 8 else 2)
                for result in results:
                    self.assertIn("https://example.com/photo.jpg", result.to_json())

    def test_entity_urls_accept_pydantic_urls(self):
        text = FormattedText()
        text.append(
            "Media",
            type=MessageEntityType.TEXT_LINK,
            url=HttpUrl("https://example.com/photo.jpg"),
        )
        text.add_entity(
            type=MessageEntityType.TEXT_LINK,
            offset=0,
            length=5,
            url=HttpUrl("https://example.com/other.jpg"),
        )
        self.assertIn("https://example.com/photo.jpg", text.entities[0].to_json())
        self.assertIn("https://example.com/other.jpg", text.entities[1].to_json())

    async def test_command_menu_lists_supported_commands(self):
        application = SimpleNamespace(bot=SimpleNamespace(set_my_commands=AsyncMock()))
        await set_commands(application)
        application.bot.set_my_commands.assert_awaited_once()
        commands = application.bot.set_my_commands.await_args.args[0]
        self.assertEqual(
            [command.command for command in commands],
            ["start", "p", "storyitem", "profile", "profileid"],
        )
        self.assertTrue(all(command.description for command in commands))

    async def test_command_menu_failure_does_not_stop_startup(self):
        application = SimpleNamespace(
            bot=SimpleNamespace(
                set_my_commands=AsyncMock(side_effect=TelegramError("offline"))
            )
        )
        with self.assertLogs(level="WARNING") as logs:
            await set_commands(application)
        self.assertIn("Could not update the command menu", logs.output[0])

    def test_startup_registers_command_menu_hook(self):
        with (
            patch("igtgbot.instagram.Client"),
            patch.object(Application, "run_polling", autospec=True) as polling,
        ):
            bot("123456:test-token", None, {123})
        application = polling.call_args.args[0]
        self.assertIs(application.post_init, set_commands)
        commands = {
            command
            for handlers in application.handlers.values()
            for handler in handlers
            if isinstance(handler, CommandHandler)
            for command in handler.commands
        }
        self.assertEqual(commands, {"start", "p", "storyitem", "profile", "profileid"})
