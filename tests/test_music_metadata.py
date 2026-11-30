import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from igtgbot.instagram_client import InstagramClient
from igtgbot.instagram_models import Client, extract_media_v1

MUSIC = {
    "music_info": {
        "music_asset_info": {
            "title": "Example song",
            "progressive_download_url": "https://example.com/music.m4a",
        },
        "music_consumption_info": {"start_time_in_ms": 1234},
    }
}


def raw_post(kind):
    return {
        "pk": "1",
        "id": "1_2",
        "code": "code",
        "taken_at": 1700000000,
        "media_type": kind,
        "user": {"pk": "2", "username": "example"},
        "music_metadata": MUSIC,
        "carousel_media": [{"pk": "3", "media_type": 1}] if kind == 8 else [],
    }


class MusicExtractionTests(unittest.TestCase):
    def test_mobile_and_public_extraction_preserve_photo_and_album_music(self):
        for kind in [1, 8]:
            for public in [False, True]:
                with self.subTest(kind=kind, public=public):
                    client = Client()
                    if public:
                        response = {
                            "xdt_api__v1__media__shortcode__web_info": {
                                "items": [raw_post(kind)]
                            }
                        }
                        with patch.object(
                            client,
                            "public_doc_id_graphql_request",
                            return_value=response,
                        ):
                            media = client.media_info_gql("1")
                    else:
                        with patch.object(
                            client,
                            "private_request",
                            return_value={"items": [raw_post(kind)]},
                        ):
                            media = client.media_info_v1("1")
                    self.assertEqual(media.music_metadata, MUSIC)
                    self.assertEqual(media.media_type, kind)
                    self.assertEqual(len(media.resources), 1 if kind == 8 else 0)

    def test_direct_graphql_preserves_photo_and_album_music(self):
        for kind in ["GraphImage", "GraphSidecar"]:
            with self.subTest(kind=kind):
                data = {
                    "__typename": kind,
                    "id": "1",
                    "shortcode": "code",
                    "taken_at_timestamp": 1700000000,
                    "owner": {"id": "2", "username": "example"},
                    "edge_media_preview_like": {"count": 0},
                    "music_metadata": MUSIC,
                }
                client = Client()
                with patch.object(
                    client,
                    "public_doc_id_graphql_request",
                    return_value={"xdt_shortcode_media": data},
                ):
                    self.assertEqual(client.media_info_gql("1").music_metadata, MUSIC)

    def test_missing_and_null_music_remain_optional(self):
        for value in [None, {}]:
            data = raw_post(1)
            data["music_metadata"] = value
            self.assertEqual(extract_media_v1(data).music_metadata, value)
        data.pop("music_metadata")
        self.assertIsNone(extract_media_v1(data).music_metadata)


class MusicCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_photo_and_album_music_survive_cache_restart_and_refresh(self):
        for kind in [1, 8]:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "cache.sqlite3"
                with InstagramClient(
                    None, cache_path=path, instagram_request_interval=0
                ) as client:
                    with patch.object(
                        client.client,
                        "media_info",
                        return_value=extract_media_v1(raw_post(kind)),
                    ) as lookup:
                        original = await client.media_info("code")
                        self.assertEqual(
                            (await client.media_info("code")).music_metadata, MUSIC
                        )
                        lookup.assert_called_once()
                with InstagramClient(
                    None, cache_path=path, instagram_request_interval=0
                ) as client:
                    with patch.object(client.client, "media_info") as lookup:
                        self.assertEqual(
                            (await client.media_info("code")).music_metadata,
                            original.music_metadata,
                        )
                        lookup.assert_not_called()
                    fresh = raw_post(kind)
                    fresh["music_metadata"] = {"music_info": None}
                    with patch.object(
                        client.client,
                        "media_info",
                        return_value=extract_media_v1(fresh),
                    ):
                        await client.url_refresher(("media", "code"))("post:1", "photo")
                        self.assertEqual(
                            (await client.media_info("code")).music_metadata,
                            {"music_info": None},
                        )
