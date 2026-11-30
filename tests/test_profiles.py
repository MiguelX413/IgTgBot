import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from instagrapi.types import BioLink, Broadcast, User
from media_fixtures import download_response, source
from pydantic import HttpUrl
from test_caching import message

from igtgbot.captions import UserCaptions
from igtgbot.instagram import InstagramHandler


def profile(**updates):
    return User(
        pk="2",
        username="example",
        full_name="Example 😀",
        is_private=False,
        profile_pic_url="https://example.com/avatar.jpg",
        is_verified=False,
        media_count=0,
        follower_count=0,
        following_count=1,
        is_business=False,
        **updates,
    )


class ProfileCaptionTests(unittest.TestCase):
    def test_links_status_category_channels_and_threads(self):
        user = profile(
            biography="Hello 😀 @friend #hello",
            category_name="Artist",
            bio_links=[
                BioLink(url="https://example.com/a", title="Portfolio"),
                BioLink(url="https://example.com/b"),
                BioLink(url="https://example.com/a", title="Duplicate"),
            ],
            external_url="https://example.com/a",
            show_text_post_app_badge=True,
            text_post_app_badge_label="12345",
            broadcast_channel=[
                Broadcast(
                    title="News",
                    thread_igid="1",
                    subtitle="",
                    invite_link="https://instagram.com/channel/example",
                    is_member=False,
                    group_image_uri="",
                    group_image_background_uri="",
                    thread_subtype=1,
                    number_of_members=10,
                    creator_username="example",
                )
            ],
        )
        user.is_verified = user.is_private = True
        caption = UserCaptions(user).long_caption()
        self.assertIn("Verified · Private", caption.text)
        self.assertIn("0 posts, 0 followers, 1 following", caption.text)
        self.assertIn("Artist", caption.text)
        self.assertIn("Channel: News", caption.text)
        self.assertIn("Threads: 12345", caption.text)
        self.assertNotIn("None", caption.text)
        urls = [entity.url for entity in caption.entities]
        self.assertEqual(urls.count("https://example.com/a"), 1)
        self.assertIn("https://example.com/b", urls)
        self.assertIn("https://instagram.com/channel/example", urls)
        encoded = caption.text.encode("utf-16-le")
        for entity in caption.entities:
            text = encoded[
                entity.offset * 2 : (entity.offset + entity.length) * 2
            ].decode("utf-16-le")
            self.assertTrue(text)
        friend = next(
            e for e in caption.entities if e.url == "https://instagram.com/friend"
        )
        self.assertEqual(
            encoded[friend.offset * 2 : (friend.offset + friend.length) * 2].decode(
                "utf-16-le"
            ),
            "@friend",
        )

    def test_optional_fields_and_category_fallback(self):
        user = profile()
        self.assertNotIn("None", UserCaptions(user).long_caption().text)
        self.assertNotIn("Threads", UserCaptions(user).long_caption().text)
        user.business_category_name = "Writer"
        self.assertIn("Writer", UserCaptions(user).long_caption().text)
        user.business_category_name = None
        user.category = "Creator"
        self.assertIn("Creator", UserCaptions(user).long_caption().text)


class ProfilePictureTests(unittest.IsolatedAsyncioTestCase):
    async def test_both_commands_prefer_hd_and_fall_back_to_standard_picture(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("igtgbot.instagram_client.Client"),
            patch("igtgbot.cache.requests.get", side_effect=download_response),
        ):
            with InstagramHandler(
                None,
                {123},
                cache_path=":memory:",
                media_dir=Path(directory),
                instagram_request_interval=0,
            ) as handler:
                for hd in [True, False]:
                    user = profile()
                    if hd:
                        user.profile_pic_url_hd = HttpUrl("https://example.com/hd.jpg")
                    for index, callback in enumerate(
                        [handler.profile, handler.profile_id]
                    ):
                        user.pk = f"{hd}-{index}"
                        target = message()
                        with patch.object(
                            handler.instagram, "user_info", return_value=user
                        ):
                            await callback(
                                SimpleNamespace(message=target),
                                SimpleNamespace(args=["example"]),
                            )
                        expected = str(user.profile_pic_url_hd or user.profile_pic_url)
                        value = target.reply_photo.await_args.kwargs["photo"]
                        self.assertEqual(source(value), expected)
                        self.assertEqual(
                            UserCaptions(user).long_caption().entities[0].url, expected
                        )
