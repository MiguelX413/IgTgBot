#!/usr/bin/env python3
import logging

from telegram import BotCommand, Update
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackContext,
    CommandHandler,
    InlineQueryHandler,
)

from igtgbot.config import BotConfig, load_config
from igtgbot.error_handler import ErrorHandler
from igtgbot.instagram import InstagramHandler


async def start(update: Update, context: CallbackContext) -> None:
    if update.message is None:
        raise ValueError("Expected update.message to not be None.")
    await update.message.reply_text(
        "Send Instagram posts, stories, and profiles to Telegram.\n"
        "Try /p SHORTCODE or /profile USERNAME. Use /help for all commands.",
        do_quote=True,
    )


async def help_command(update: Update, context: CallbackContext) -> None:
    if update.message is None:
        raise ValueError("Expected update.message to not be None.")
    await update.message.reply_text(
        "/p SHORTCODE — get a post or Reel\n"
        "/storyitem ID — get a story by its numeric ID\n"
        "/profile USERNAME — get a profile\n"
        "/profileid ID — get a profile by numeric user ID\n\n"
        "Example: /p ABC123\n"
        "The shortcode is the part after /p/ or /reel/ in an Instagram link. "
        "Send just the shortcode, not the full URL.\n\n"
        "Inline mode: type @ followed by this bot's username, a space, "
        "and a shortcode in any chat.\n"
        "Access may be restricted by the bot owner's whitelist.",
        do_quote=True,
    )


async def set_commands(application: Application) -> None:
    try:
        await application.bot.set_my_commands(
            [
                BotCommand("start", "Start the bot"),
                BotCommand("help", "Show commands and examples"),
                BotCommand("p", "Get an Instagram post by shortcode"),
                BotCommand("storyitem", "Get an Instagram story by ID"),
                BotCommand("profile", "Get an Instagram profile by username"),
                BotCommand("profileid", "Get an Instagram profile by user ID"),
            ]
        )
    except TelegramError as error:
        logging.warning("Could not update the command menu: %s", error)


def build_application(
    config: BotConfig,
    instagram_handler: InstagramHandler,
    error_handler: ErrorHandler,
) -> Application:
    async def initialize(application: Application) -> None:
        await instagram_handler.start_cleanup()
        await set_commands(application)

    async def shutdown(application: Application) -> None:
        await instagram_handler.stop_cleanup()

    application = (
        Application.builder()
        .token(config.token)
        .concurrent_updates(True)
        .post_init(initialize)
        .post_shutdown(shutdown)
        .build()
    )
    application.add_error_handler(error_handler.error_handler)
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("p", instagram_handler.posts))
    application.add_handler(CommandHandler("storyitem", instagram_handler.story_item))
    application.add_handler(CommandHandler("profile", instagram_handler.profile))
    application.add_handler(CommandHandler("profileid", instagram_handler.profile_id))
    application.add_handler(InlineQueryHandler(instagram_handler.inlinequery))
    return application


def bot(config: BotConfig) -> None:
    with InstagramHandler(
        config.ig_user,
        config.whitelist,
        cache_path=config.cache_path,
        metadata_ttl=config.metadata_ttl,
        instagram_request_interval=config.instagram_request_interval,
        instagram_cooldown=config.instagram_cooldown,
        media_retention=config.media_retention,
        media_dir=config.media_dir,
        bot_id=config.token.split(":", 1)[0],
    ) as instagram_handler:
        error_handler = ErrorHandler(config.whitelist, anonymous=config.ig_user is None)
        application = build_application(config, instagram_handler, error_handler)
        application.run_polling()


def main() -> None:
    import argparse

    parser: argparse.ArgumentParser = argparse.ArgumentParser(description="Runs TG bot")
    parser.add_argument(
        "token",
        nargs="?",
        help="Telegram token (defaults to environment variables or secrets.py)",
    )
    whitelist_group = parser.add_mutually_exclusive_group()
    whitelist_group.add_argument(
        "--uid",
        action="append",
        dest="whitelist",
        metavar="Telegram User ID",
        type=int,
        help="Telegram User IDs authorized to use this bot",
    )
    whitelist_group.add_argument(
        "--no-whitelist",
        action="store_true",
        help=(
            "Allow all Telegram Users to use this bot "
            "(This could cause rate limiting by Meta)"
        ),
    )
    login = parser.add_mutually_exclusive_group()
    login.add_argument(
        "--no-login",
        action="store_true",
        help="Runs without an Instagram account (Not recommended, quickly limited)",
    )
    login.add_argument(
        "--user",
        action="store",
        dest="ig_user",
        metavar="Instagram User",
        type=str,
        help="Instagram username (overrides IG_USER in secrets.py)",
    )
    parser.add_argument(
        "--no-rich",
        action="store_false",
        dest="rich",
        help="Disables rich output",
    )
    parser.add_argument(
        "--log-file",
        action="store_true",
        dest="logfile",
        help="Output to log file",
    )
    parser.add_argument(
        "-d",
        "--debug",
        action="store_true",
        help="Enabled Debugging mode",
    )
    args = parser.parse_args()
    try:
        config = load_config(
            args.token,
            ig_user=args.ig_user,
            whitelist=args.whitelist,
            no_login=args.no_login,
            no_whitelist=args.no_whitelist,
        )
    except ValueError as error:
        parser.error(str(error))

    logging_handlers: list[logging.Handler] = []
    do_rich = False
    if args.rich:
        try:
            from rich.logging import RichHandler
        except ImportError:
            logging_handlers.append(logging.StreamHandler())
        else:
            logging_handlers.append(RichHandler(rich_tracebacks=True))
            do_rich = True
    else:
        logging_handlers.append(logging.StreamHandler())

    if args.logfile:
        logging_handlers.append(logging.FileHandler("IgTgBot.log"))

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        handlers=logging_handlers,
    )

    logging.info("do_rich: %s", do_rich)

    if config.whitelist is None:
        logging.info("No authorized users specified")
    else:
        logging.info("Authorized users: %s", config.whitelist)

    bot(config)


if __name__ == "__main__":
    main()
