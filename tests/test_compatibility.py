import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, create_autospec, patch

from instagrapi.types import Resource, UserShort
from pydantic import HttpUrl
from telegram import Message
from telegram.constants import MessageEntityType
from telegram.error import TelegramError
from telegram.ext import Application, CommandHandler, InlineQueryHandler

from igtgbot.bot import bot, build_application, help_command, set_commands, start
from igtgbot.config import BotConfig
from igtgbot.error_handler import ErrorHandler
from igtgbot.formatted_text import FormattedText
from igtgbot.instagram import InstagramHandler
from igtgbot.instagram_models import Media


class CompatibilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_start_replies_with_current_telegram_api(self):
        message = create_autospec(Message, instance=True)
        await start(SimpleNamespace(message=message), None)
        message.reply_text.assert_awaited_once()
        self.assertIn("/help", message.reply_text.await_args.args[0])
        self.assertIn("/p SHORTCODE", message.reply_text.await_args.args[0])
        self.assertTrue(message.reply_text.await_args.kwargs["do_quote"])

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
                with patch("igtgbot.instagram_client.Client") as client:
                    client.return_value.media_info.return_value = media
                    handler = self.enterContext(
                        InstagramHandler(None, None, cache_path=":memory:")
                    )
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
            ["start", "help", "p", "storyitem", "profile", "profileid"],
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

    def test_build_application_registers_handlers_without_starting(self):
        config = BotConfig("123456:test-token", "example", {123})
        instagram = create_autospec(InstagramHandler, instance=True)
        errors = create_autospec(ErrorHandler, instance=True)
        with (
            patch("igtgbot.bot.InstagramHandler") as constructor,
            patch.object(Application, "run_polling", autospec=True) as polling,
        ):
            application = build_application(config, instagram, errors)
        constructor.assert_not_called()
        polling.assert_not_called()
        self.assertEqual(application.bot.token, config.token)
        self.assertIsNotNone(application.post_init)
        self.assertIsNotNone(application.post_shutdown)
        handlers = application.handlers[0]
        commands = {
            command: handler.callback
            for handler in handlers
            if isinstance(handler, CommandHandler)
            for command in handler.commands
        }
        self.assertEqual(
            commands,
            {
                "start": start,
                "help": help_command,
                "p": instagram.posts,
                "storyitem": instagram.story_item,
                "profile": instagram.profile,
                "profileid": instagram.profile_id,
            },
        )
        self.assertEqual(
            [
                handler.callback
                for handler in handlers
                if isinstance(handler, InlineQueryHandler)
            ],
            [instagram.inlinequery],
        )
        self.assertIn(errors.error_handler, application.error_handlers)

    def test_polling_runs_inside_handler_contexts(self):
        config = BotConfig(
            "123456:test-token", "example", {123}, instagram_request_interval=0.25
        )
        with (
            patch("igtgbot.bot.InstagramHandler") as instagram,
            patch("igtgbot.bot.ErrorHandler") as errors,
            patch("igtgbot.bot.build_application") as build,
        ):

            def check_contexts():
                instagram.return_value.__exit__.assert_not_called()

            build.return_value.run_polling.side_effect = check_contexts
            bot(config)
            instagram.assert_called_once_with(
                "example",
                {123},
                cache_path=config.cache_path,
                metadata_ttl=config.metadata_ttl,
                instagram_request_interval=config.instagram_request_interval,
                instagram_cooldown=config.instagram_cooldown,
                media_retention=config.media_retention,
                media_dir=config.media_dir,
                bot_id="123456",
            )
            errors.assert_called_once_with({123}, anonymous=False)
            build.assert_called_once_with(
                config,
                instagram.return_value.__enter__.return_value,
                errors.return_value,
            )
            build.return_value.run_polling.assert_called_once_with()
            instagram.return_value.__exit__.assert_called_once()

    async def test_application_hooks_manage_cleanup_and_command_menu(self):
        config = BotConfig("123456:test-token", "example", {123})
        instagram = create_autospec(InstagramHandler, instance=True)
        errors = create_autospec(ErrorHandler, instance=True)
        with patch("igtgbot.bot.set_commands", new_callable=AsyncMock) as commands:
            application = build_application(config, instagram, errors)
            await application.post_init(application)
            instagram.start_cleanup.assert_awaited_once_with()
            commands.assert_awaited_once_with(application)
            await application.post_shutdown(application)
            instagram.stop_cleanup.assert_awaited_once_with()
