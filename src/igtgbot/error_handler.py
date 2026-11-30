#!/usr/bin/env python3
from uuid import uuid4

from telegram import InlineQueryResultArticle, InputTextMessageContent, Update
from telegram.ext import CallbackContext


class ErrorHandler:
    whitelist: set[int] | None

    def __init__(self, whitelist: set[int] | None) -> None:
        self.whitelist = whitelist

    async def error_handler(self, update: object, context: CallbackContext) -> None:
        """Handles errors for the bot"""
        if context.error is None:
            raise ValueError("Expected context.error to have value.")

        if isinstance(update, Update):
            exception_sting: str = (
                f"{type(context.error).__qualname__}: {context.error!s}"
            )

            if (update.message is not None) and (
                (self.whitelist is None)
                or (
                    (update.message.from_user is not None)
                    and (update.message.from_user.id in self.whitelist)
                    and update.message.sender_chat is None
                )
            ):
                await update.message.reply_text(exception_sting, do_quote=True)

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
                            title="Exception",
                            description=exception_sting,
                            input_message_content=InputTextMessageContent(
                                exception_sting
                            ),
                        )
                    ],
                    cache_time=300,
                    is_personal=True,
                )

        raise context.error
