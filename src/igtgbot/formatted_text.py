#!/usr/bin/env python3
from __future__ import annotations

from typing import overload

from telegram import MessageEntity, User
from telegram.constants import MessageLimit

from igtgbot.exceptions import InvalidMessageEntity
from igtgbot.structures import utf16len

MAX_CAPTION_LENGTH = MessageLimit.CAPTION_LENGTH


class FormattedText:
    text: str
    _entities: list[MessageEntity]

    def __init__(
        self, text: str = "", entities: list[MessageEntity] | None = None
    ) -> None:
        if entities is None:
            entities = []

        self.text = text
        for entity in entities:
            if (entity.offset + entity.length) > utf16len(self.text):
                raise InvalidMessageEntity
        self._entities = list(entities)

    @property
    def entities(self) -> list[MessageEntity]:
        return list(self._entities)

    def add_entity(
        self,
        type: str,  # pylint: disable=redefined-builtin
        offset: int,
        length: int,
        url: str | None = None,
        user: User | None = None,
        language: str | None = None,
        custom_emoji_id: str | None = None,
    ) -> None:
        if (offset + length) > utf16len(self.text):
            raise InvalidMessageEntity

        self._entities.append(
            MessageEntity(
                type=type,
                offset=offset,
                length=length,
                url=str(url) if url is not None else None,
                user=user,
                language=language,
                custom_emoji_id=custom_emoji_id,
            )
        )

    @overload
    def append(self, text: str) -> None: ...

    @overload
    def append(
        self,
        text: str,
        type: str,  # pylint: disable=redefined-builtin
        url: str | None = None,
        user: User | None = None,
        language: str | None = None,
        custom_emoji_id: str | None = None,
    ) -> None: ...

    def append(
        self,
        text: str,
        type: str | None = None,  # pylint: disable=redefined-builtin
        url: str | None = None,
        user: User | None = None,
        language: str | None = None,
        custom_emoji_id: str | None = None,
    ) -> None:
        if type is not None:
            self._entities.append(
                MessageEntity(
                    type=type,
                    offset=utf16len(self.text),
                    length=utf16len(text),
                    url=str(url) if url is not None else None,
                    user=user,
                    language=language,
                    custom_emoji_id=custom_emoji_id,
                )
            )
        self.text += text

    def append_text(self, text: FormattedText | str) -> FormattedText:
        """Append strings or instances of FormattedText"""
        if isinstance(text, str):
            self.text += text

        elif isinstance(text, FormattedText):
            shifted_entities = MessageEntity.shift_entities(self.text, text._entities)
            self.text += text.text
            self._entities.extend(shifted_entities)

        else:
            raise TypeError("Expected text to be type str or FormattedText")

        return self

    def get_entities_at_offset(self, offset: int) -> list[MessageEntity]:
        """Return entities covering a Python string index."""
        return [
            entity
            for entity in self._entities
            if (
                entity.offset
                <= utf16len(self.text[:offset])
                < (entity.offset + entity.length)
            )
        ]

    def __add__(self, other: FormattedText | str) -> FormattedText:
        return FormattedText(self.text, self._entities).append_text(other)

    def __len__(self) -> int:
        return len(self.text)

    def __repr__(self) -> str:
        return (
            f"{self.__class__.__name__}(text={self.text!r}, "
            f"entities={self._entities!r})"
        )

    def __str__(self) -> str:
        return self.text


def shorten_formatted_text(
    formatted_text: FormattedText, length: int = MAX_CAPTION_LENGTH
) -> FormattedText:
    """Limit characters, keeping entity offsets and lengths in UTF-16 units."""
    if length < 0:
        raise ValueError("length must not be negative")
    if len(formatted_text) <= length:
        return FormattedText(formatted_text.text, formatted_text.entities)

    prefix = formatted_text.text[: length - 1] if length else ""
    entities = []
    cutoff = utf16len(prefix)
    for entity in formatted_text.entities:
        if entity.offset >= cutoff:
            continue
        retained_length = min(entity.length, cutoff - entity.offset)
        if retained_length <= 0:
            continue
        data = entity.to_dict()
        data["length"] = retained_length
        entities.append(MessageEntity.de_json(data))
    return FormattedText(f"{prefix}…" if length else "", entities)
