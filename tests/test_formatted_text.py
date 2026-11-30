import unittest

from telegram import MessageEntity, User
from telegram.constants import MessageLimit

from igtgbot.formatted_text import FormattedText, shorten_formatted_text


class FormattedTextTests(unittest.TestCase):
    def test_appending_text_uses_utf16_offsets_and_lengths(self):
        text = FormattedText("😀 ")
        text.append("🚀go", type=MessageEntity.BOLD)
        self.assertEqual(text.text, "😀 🚀go")
        self.assertEqual(text.entities[0].offset, 3)
        self.assertEqual(text.entities[0].length, 4)

    def test_join_shifts_offsets_without_changing_entity_lengths(self):
        for in_place in [False, True]:
            with self.subTest(in_place=in_place):
                left = FormattedText("😀 ", [MessageEntity(MessageEntity.BOLD, 0, 2)])
                right = FormattedText(
                    "go 🚀",
                    [
                        MessageEntity(MessageEntity.ITALIC, 0, 2),
                        MessageEntity(
                            MessageEntity.CUSTOM_EMOJI, 3, 2, custom_emoji_id="123"
                        ),
                    ],
                )
                joined = left.append_text(right) if in_place else left + right
                self.assertEqual(joined.text, "😀 go 🚀")
                self.assertEqual(
                    [(entity.offset, entity.length) for entity in joined.entities],
                    [(0, 2), (3, 2), (6, 2)],
                )
                self.assertEqual(joined.entities[-1].custom_emoji_id, "123")
                self.assertEqual(right.entities[-1].offset, 3)
                if in_place:
                    self.assertIs(joined, left)
                else:
                    self.assertEqual(left.text, "😀 ")
                    self.assertEqual(len(left.entities), 1)

    def test_join_preserves_entity_metadata(self):
        user = User(id=123, first_name="Example", is_bot=False)
        for entity in [
            MessageEntity(MessageEntity.TEXT_LINK, 0, 2, url="https://example.com"),
            MessageEntity(MessageEntity.TEXT_MENTION, 0, 2, user=user),
            MessageEntity(MessageEntity.PRE, 0, 2, language="python"),
            MessageEntity(MessageEntity.CUSTOM_EMOJI, 0, 2, custom_emoji_id="123"),
        ]:
            with self.subTest(type=entity.type):
                right = FormattedText("🚀", [entity])
                joined = FormattedText("😀 ") + right
                expected = entity.to_dict() | {"offset": 3}
                self.assertEqual(joined.entities[0].to_dict(), expected)

    def test_adding_strings_does_not_share_entity_lists(self):
        left = FormattedText("ab", [MessageEntity(MessageEntity.BOLD, 0, 2)])
        joined = left + "cd"
        joined.add_entity(MessageEntity.ITALIC, 2, 2)
        left.add_entity(MessageEntity.UNDERLINE, 0, 1)
        self.assertEqual(len(joined.entities), 2)
        self.assertEqual(len(left.entities), 2)
        self.assertEqual(joined.entities[-1].type, MessageEntity.ITALIC)
        self.assertEqual(left.entities[-1].type, MessageEntity.UNDERLINE)

    def test_constructor_copies_entity_list(self):
        entities = [MessageEntity(MessageEntity.BOLD, 0, 2)]
        text = FormattedText("😀", entities)
        entities.clear()
        self.assertEqual(len(text.entities), 1)

    def test_self_append_uses_original_offsets_once(self):
        text = FormattedText("😀x", [MessageEntity(MessageEntity.BOLD, 0, 2)])
        text.append_text(text)
        self.assertEqual(text.text, "😀x😀x")
        self.assertEqual(
            [(e.offset, e.length) for e in text.entities], [(0, 2), (3, 2)]
        )

    def test_entity_lookup_converts_python_index_to_utf16(self):
        entity = MessageEntity(MessageEntity.BOLD, 2, 2)
        text = FormattedText("😀ab", [entity])
        self.assertEqual(text.get_entities_at_offset(0), [])
        self.assertEqual(text.get_entities_at_offset(1), [entity])
        self.assertEqual(text.get_entities_at_offset(2), [entity])
        self.assertEqual(text.get_entities_at_offset(3), [])


class CaptionTruncationTests(unittest.TestCase):
    def test_clips_entities_at_prefix_not_ellipsis(self):
        text = FormattedText(
            "ABCDE",
            [
                MessageEntity(MessageEntity.BOLD, 0, 5),
                MessageEntity(MessageEntity.ITALIC, 2, 2),
                MessageEntity(MessageEntity.UNDERLINE, 3, 1),
                MessageEntity(MessageEntity.CODE, 4, 1),
            ],
        )
        short = shorten_formatted_text(text, 4)
        self.assertEqual(short.text, "ABC…")
        self.assertEqual(
            [(e.offset, e.length) for e in short.entities], [(0, 3), (2, 1)]
        )
        self.assertEqual(text.entities[0].length, 5)
        self.assertEqual(len(text.entities), 4)

    def test_truncation_handles_emoji_before_and_at_boundary(self):
        cases = [
            ("😀ABCD", 4, "😀AB…", 4),
            ("a😀bc", 3, "a😀…", 3),
            ("ab😀cd", 3, "ab…", 2),
            ("😀🚀xy", 3, "😀🚀…", 4),
            ("e\u0301😀ab", 4, "e\u0301😀…", 4),
            ("👩\u200d💻xy", 4, "👩\u200d💻…", 5),
        ]
        for source, limit, expected, units in cases:
            with self.subTest(source=source):
                entity = MessageEntity(
                    MessageEntity.BOLD, 0, len(source.encode("utf-16-le")) // 2
                )
                text = FormattedText(source, [entity])
                short = shorten_formatted_text(text, limit)
                self.assertEqual(short.text, expected)
                self.assertEqual(short.entities[0].offset, 0)
                self.assertEqual(short.entities[0].length, units)
                # Independent check that Telegram can extract the retained text.
                encoded = short.text.encode("utf-16-le")
                self.assertEqual(
                    encoded[: units * 2].decode("utf-16-le"), expected[:-1]
                )

    def test_preserves_complete_emoji_entity_and_drops_removed_entity(self):
        emoji = MessageEntity(MessageEntity.CUSTOM_EMOJI, 1, 2, custom_emoji_id="123")
        text = FormattedText("a😀bc", [emoji, MessageEntity(MessageEntity.BOLD, 3, 1)])
        short = shorten_formatted_text(text, 3)
        self.assertEqual(short.text, "a😀…")
        self.assertEqual([e.to_dict() for e in short.entities], [emoji.to_dict()])

    def test_clipped_entities_keep_metadata(self):
        user = User(id=123, first_name="Example", is_bot=False)
        for entity in [
            MessageEntity(MessageEntity.TEXT_LINK, 0, 4, url="https://example.com"),
            MessageEntity(MessageEntity.TEXT_MENTION, 0, 4, user=user),
            MessageEntity(MessageEntity.PRE, 0, 4, language="python"),
        ]:
            with self.subTest(type=entity.type):
                short = shorten_formatted_text(FormattedText("😀ab", [entity]), 2)
                self.assertEqual(short.text, "😀…")
                self.assertEqual(
                    short.entities[0].to_dict(), entity.to_dict() | {"length": 2}
                )

    def test_exact_caption_limit_is_unchanged_including_emoji(self):
        limit = MessageLimit.CAPTION_LENGTH
        for source in ["a" * limit, "😀" * limit]:
            with self.subTest(first_character=source[0]):
                text = FormattedText(source)
                short = shorten_formatted_text(text)
                self.assertEqual(short.text, source)
                longer = shorten_formatted_text(FormattedText(source + "x"))
                self.assertEqual(longer.text, source[:-1] + "…")
                self.assertEqual(len(longer), limit)

    def test_untruncated_result_has_independent_entities(self):
        text = FormattedText("😀ab", [MessageEntity(MessageEntity.BOLD, 2, 2)])
        short = shorten_formatted_text(text, 3)
        short.add_entity(MessageEntity.ITALIC, 0, 2)
        self.assertEqual(short.text, text.text)
        self.assertEqual(len(short.entities), 2)
        self.assertEqual(len(text.entities), 1)

    def test_zero_one_and_negative_limits(self):
        text = FormattedText("😀ab", [MessageEntity(MessageEntity.BOLD, 0, 4)])
        for limit, expected in [(0, ""), (1, "…")]:
            with self.subTest(limit=limit):
                short = shorten_formatted_text(text, limit)
                self.assertEqual(short.text, expected)
                self.assertEqual(short.entities, [])
        with self.assertRaises(ValueError):
            shorten_formatted_text(text, -1)
        self.assertEqual(shorten_formatted_text(FormattedText(), 0).text, "")
