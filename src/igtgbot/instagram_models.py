"""Preserve post music metadata that instagrapi's Media model omits."""

from typing import Any

from instagrapi import Client as BaseClient
from instagrapi.exceptions import ClientError, ClientNotFoundError, MediaNotFound
from instagrapi.extractors import extract_media_gql as base_extract_gql
from instagrapi.extractors import extract_media_v1 as base_extract_v1
from instagrapi.mixins.media import MEDIA_INFO_DOC_ID
from instagrapi.types import Media as BaseMedia
from instagrapi.utils import json_value


class Media(BaseMedia):
    music_metadata: dict[str, Any] | None = None


def extract_media_v1(data) -> Media:
    media = base_extract_v1(data)
    return Media.model_validate(
        {**media.model_dump(), "music_metadata": data.get("music_metadata")}
    )


def extract_media_gql(data) -> Media:
    media = base_extract_gql(data)
    return Media.model_validate(
        {**media.model_dump(), "music_metadata": data.get("music_metadata")}
    )


class Client(BaseClient):
    # Keep upstream request/fallback behavior, using the extended extractors.
    def media_info_gql(self, media_pk: str) -> Media:
        media_pk = self.media_pk(media_pk)
        shortcode = self.media_code_from_pk(media_pk)
        data = self.public_doc_id_graphql_request(
            MEDIA_INFO_DOC_ID,
            {
                "shortcode": shortcode,
                "__relay_internal__pv__PolarisShortDramaEnabledrelayprovider": False,
                (
                    "__relay_internal__pv__PolarisMultiCaption"
                    "CarouselEnabledrelayprovider"
                ): True,
            },
            referer=f"https://www.instagram.com/p/{shortcode}/",
            url=self.GRAPHQL_PUBLIC_WEB_API_URL,
            include_lsd=True,
            include_fb_dtsg=True,
            headers={"X-FB-Friendly-Name": "PolarisPostRootQuery"},
        )
        media = data.get("xdt_shortcode_media") or data.get("shortcode_media")
        if media:
            return extract_media_gql(media)
        media_items = json_value(
            data, "xdt_api__v1__media__shortcode__web_info", "items", default=[]
        )
        if not media_items:
            raise MediaNotFound(media_pk=media_pk, **data)
        return extract_media_v1(self._normalize_xdt_media_info(media_items[0]))

    def media_info_v1(self, media_pk: str) -> Media:
        try:
            result = self.private_request(f"media/{media_pk}/info/")
        except ClientNotFoundError as e:
            raise MediaNotFound(e, media_pk=media_pk, **self.last_json)
        except ClientError as e:
            if "Media not found" in str(e):
                raise MediaNotFound(e, media_pk=media_pk, **self.last_json)
            raise e
        return extract_media_v1(result["items"].pop())
