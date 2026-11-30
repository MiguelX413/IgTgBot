import unittest

from instagrapi.types import UserShort
from test_caching import post

from igtgbot.captions import MediaCaptions
from igtgbot.instagram_models import Media


class CoauthorTests(unittest.TestCase):
    def test_coauthors_are_linked_in_post_and_carousel_captions(self):
        for count in [1, 2]:
            with self.subTest(count=count):
                media = post(count)
                media.coauthor_producers = [
                    UserShort(pk="3", username="collaborator"),
                    UserShort(pk="4", username="another"),
                ]
                # The same model representation is used by the persistent cache.
                media = Media.model_validate_json(media.model_dump_json())
                captions = MediaCaptions(media)
                for caption in [
                    captions.long_caption(),
                    captions.short_caption(0 if count > 1 else None),
                ]:
                    self.assertIn(
                        "Coauthors: @collaborator (3) @another (4)\n", caption.text
                    )
                    for username in ["collaborator", "another"]:
                        entity = next(
                            e
                            for e in caption.entities
                            if e.url == f"https://instagram.com/{username}"
                        )
                        text = caption.text.encode("utf-16-le")[
                            entity.offset * 2 : (entity.offset + entity.length) * 2
                        ].decode("utf-16-le")
                        self.assertEqual(text, f"@{username}")

    def test_posts_without_coauthors_have_no_extra_line(self):
        self.assertNotIn("Coauthors:", MediaCaptions(post()).long_caption().text)
