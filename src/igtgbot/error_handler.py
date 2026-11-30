#!/usr/bin/env python3
from uuid import uuid4

import requests
from instagrapi import exceptions as ig
from telegram import InlineQueryResultArticle, InputTextMessageContent, Update
from telegram.ext import CallbackContext

from igtgbot.exceptions import MediaUnavailable


def error_message(error: BaseException, *, anonymous: bool = False) -> str:
    if isinstance(error, MediaUnavailable):
        return "Instagram media is unavailable right now. Please try again later."
    if isinstance(error, ig.StoryNotFound):
        return (
            "Story not found. It may have expired or been deleted. Check the story ID."
        )
    if isinstance(error, ig.MediaNotFound):
        return (
            "Post not found or unavailable to this Instagram account. Check the "
            "shortcode."
        )
    if isinstance(error, ig.UserNotFound):
        return "Profile not found. Check the username or user ID."
    if isinstance(
        error, (ig.LoginRequired, ig.ClientLoginRequired, ig.ClientUnauthorizedError)
    ):
        if anonymous:
            return (
                "The bot is running anonymously. Instagram may require login for "
                "this request. Ask the bot owner to configure an Instagram account."
            )
        return (
            "The Instagram session has expired. Ask the bot owner to restart and "
            "log in again."
        )
    if isinstance(error, (ig.ChallengeError, ig.ChallengeRedirection)):
        return (
            "Instagram requires account verification. Ask the bot owner to check "
            "Instagram before retrying."
        )
    if isinstance(
        error,
        (
            ig.PleaseWaitFewMinutes,
            ig.RateLimitError,
            ig.ClientThrottledError,
        ),
    ):
        return (
            "Instagram is limiting requests. Please wait a few minutes before "
            "trying again."
        )
    if isinstance(error, ig.FeedbackRequired):
        return (
            "Instagram has restricted this action. Ask the bot owner to check "
            "Instagram before retrying."
        )
    if isinstance(error, ig.PrivateAccount):
        return (
            "This Instagram account is private. The bot's Instagram account needs "
            "access."
        )
    if isinstance(
        error,
        (
            ig.ClientConnectionError,
            ig.ClientRequestTimeout,
            ig.ClientIncompleteReadError,
            requests.ConnectionError,
            requests.Timeout,
            TimeoutError,
            ConnectionError,
        ),
    ):
        return "Could not reach Instagram. Please try again later."
    if isinstance(error, ig.ClientError):
        return "Instagram could not complete the request. Please try again later."
    return "Could not complete the request. Try again later or contact the bot owner."


class ErrorHandler:
    whitelist: set[int] | None

    def __init__(self, whitelist: set[int] | None, *, anonymous: bool = False) -> None:
        self.whitelist = whitelist
        self.anonymous = anonymous

    async def error_handler(self, update: object, context: CallbackContext) -> None:
        """Handles errors for the bot"""
        if context.error is None:
            raise ValueError("Expected context.error to have value.")

        if isinstance(update, Update):
            message = error_message(context.error, anonymous=self.anonymous)

            if (update.message is not None) and (
                (self.whitelist is None)
                or (
                    (update.message.from_user is not None)
                    and (update.message.from_user.id in self.whitelist)
                    and update.message.sender_chat is None
                )
            ):
                await update.message.reply_text(message, do_quote=True)

            if (update.inline_query is not None) and (
                (self.whitelist is None)
                or (
                    update.inline_query.from_user is not None
                    and update.inline_query.from_user.id in self.whitelist
                )
            ):
                await update.inline_query.answer(
                    [
                        InlineQueryResultArticle(
                            id=str(uuid4()),
                            title="Request failed",
                            description=message,
                            input_message_content=InputTextMessageContent(message),
                        )
                    ],
                    cache_time=0,
                    is_personal=True,
                )

        raise context.error
