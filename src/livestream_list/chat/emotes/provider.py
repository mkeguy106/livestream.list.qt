"""Emote providers for Twitch, Kick, 7TV, BTTV, and FFZ."""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from contextlib import asynccontextmanager
from typing import Any

import aiohttp

from ..models import ChatEmote
from .image import ImageSet, ImageSpec

logger = logging.getLogger(__name__)

# Default Twitch client ID for unauthenticated requests
_DEFAULT_TWITCH_CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"
_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=15)

# 7TV v3 flag bits: ActiveEmoteFlag.ZeroWidth and EmoteFlag.ZeroWidth
_SEVENTV_ACTIVE_ZERO_WIDTH = 1
_SEVENTV_EMOTE_ZERO_WIDTH = 256


def _flag_bits(value: Any) -> int:
    """A flags field as an int; anything else (null, missing) counts as no flags."""
    return value if isinstance(value, int) else 0


@asynccontextmanager
async def _optional_session(session: aiohttp.ClientSession | None = None, **kwargs: Any):  # type: ignore[no-untyped-def]
    """Use an existing session or create a temporary one."""
    if session is not None:
        yield session
    else:
        async with aiohttp.ClientSession(**kwargs) as s:
            yield s


class BaseEmoteProvider(ABC):
    """Base class for emote providers."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Provider name."""

    @abstractmethod
    async def get_global_emotes(
        self, session: aiohttp.ClientSession | None = None
    ) -> list[ChatEmote]:
        """Fetch global emotes for this provider."""

    @abstractmethod
    async def get_channel_emotes(
        self, platform: str, channel_id: str, session: aiohttp.ClientSession | None = None
    ) -> list[ChatEmote]:
        """Fetch channel-specific emotes.

        Args:
            platform: Platform name ("twitch", "kick", "youtube")
            channel_id: The channel/user ID on the platform.
        """


class TwitchProvider(BaseEmoteProvider):
    """Native Twitch emote provider using Helix API."""

    BASE_URL = "https://api.twitch.tv/helix"

    def __init__(self, oauth_token: str = "", client_id: str = ""):
        self.oauth_token = oauth_token
        self.client_id = client_id or _DEFAULT_TWITCH_CLIENT_ID

    @property
    def name(self) -> str:
        return "twitch"

    def _get_headers(self) -> dict[str, str]:
        """Get headers for Twitch API requests."""
        headers = {"Client-Id": self.client_id}
        if self.oauth_token:
            headers["Authorization"] = f"Bearer {self.oauth_token}"
        return headers

    async def get_global_emotes(
        self, session: aiohttp.ClientSession | None = None
    ) -> list[ChatEmote]:
        """Fetch Twitch global emotes."""
        emotes: list[ChatEmote] = []
        try:
            async with _optional_session(session) as s:
                async with s.get(
                    f"{self.BASE_URL}/chat/emotes/global",
                    headers=self._get_headers(),
                    timeout=_REQUEST_TIMEOUT,
                ) as resp:
                    if resp.status != 200:
                        logger.debug(f"Twitch global emotes failed: {resp.status}")
                        return emotes
                    data = await resp.json()

                    for emote_data in data.get("data", []):
                        emote = self._parse_emote(emote_data)
                        if emote:
                            emotes.append(emote)
        except Exception as e:
            logger.debug(f"Twitch global emotes error: {e}")

        return emotes

    async def get_channel_emotes(
        self, platform: str, channel_id: str, session: aiohttp.ClientSession | None = None
    ) -> list[ChatEmote]:
        """Fetch Twitch channel emotes (subscriber emotes)."""
        emotes: list[ChatEmote] = []
        if platform != "twitch":
            return emotes

        try:
            async with _optional_session(session) as s:
                async with s.get(
                    f"{self.BASE_URL}/chat/emotes",
                    params={"broadcaster_id": channel_id},
                    headers=self._get_headers(),
                    timeout=_REQUEST_TIMEOUT,
                ) as resp:
                    if resp.status != 200:
                        logger.debug(f"Twitch channel emotes failed: {resp.status}")
                        return emotes
                    data = await resp.json()

                    for emote_data in data.get("data", []):
                        emote = self._parse_emote(emote_data)
                        if emote:
                            emotes.append(emote)
        except Exception as e:
            logger.debug(f"Twitch channel emotes error for {channel_id}: {e}")

        return emotes

    async def get_user_emotes(
        self, user_id: str, session: aiohttp.ClientSession | None = None
    ) -> list[ChatEmote]:
        """Fetch all emotes the authenticated user has access to.

        This includes subscriber emotes from channels they're subscribed to,
        follower emotes, and bits-tier emotes. Requires user:read:emotes scope.
        """
        emotes: list[ChatEmote] = []
        if not self.oauth_token:
            return emotes

        try:
            async with _optional_session(session) as s:
                cursor: str | None = ""
                while cursor is not None:
                    params: dict[str, str] = {"user_id": user_id}
                    if cursor:
                        params["after"] = cursor

                    async with s.get(
                        f"{self.BASE_URL}/chat/emotes/user",
                        params=params,
                        headers=self._get_headers(),
                        timeout=_REQUEST_TIMEOUT,
                    ) as resp:
                        if resp.status != 200:
                            logger.debug(f"Twitch user emotes failed: {resp.status}")
                            return emotes
                        data = await resp.json()

                        for emote_data in data.get("data", []):
                            emote = self._parse_emote(emote_data)
                            if emote:
                                emotes.append(emote)

                        # Handle pagination
                        cursor = data.get("pagination", {}).get("cursor")
        except Exception as e:
            logger.debug(f"Twitch user emotes error: {e}")

        return emotes

    def _parse_emote(self, data: dict[str, Any]) -> ChatEmote | None:
        """Parse a Twitch emote from Helix API data."""
        emote_id = data.get("id", "")
        name = data.get("name", "")

        if not emote_id or not name:
            return None

        # Twitch CDN: "default" auto-serves GIF for animated, PNG for static (no 404)
        formats = data.get("format", ["static"])
        is_animated = "animated" in formats
        specs: dict[int, ImageSpec] = {}
        for scale in (1, 2, 3):
            url = f"https://static-cdn.jtvnw.net/emoticons/v2/{emote_id}/default/dark/{scale}.0"
            static_url = (
                f"https://static-cdn.jtvnw.net/emoticons/v2/{emote_id}/static/dark/{scale}.0"
            )
            key = f"emote:twitch:{emote_id}@{scale}x"
            specs[scale] = ImageSpec(
                scale=scale,
                key=key,
                url=url,
                fallback_url=static_url,
                animated=is_animated,
            )
        image_set = ImageSet(specs)
        url = specs[2].url

        return ChatEmote(
            id=emote_id,
            name=name,
            url_template=url,
            provider="twitch",
            image_set=image_set,
        )


class SevenTVProvider(BaseEmoteProvider):
    """7TV emote provider."""

    BASE_URL = "https://7tv.io/v3"

    @property
    def name(self) -> str:
        return "7tv"

    async def get_global_emotes(
        self, session: aiohttp.ClientSession | None = None
    ) -> list[ChatEmote]:
        """Fetch 7TV global emotes."""
        emotes: list[ChatEmote] = []
        try:
            async with _optional_session(session) as s:
                async with s.get(
                    f"{self.BASE_URL}/emote-sets/global",
                    timeout=_REQUEST_TIMEOUT,
                ) as resp:
                    if resp.status != 200:
                        return emotes
                    data = await resp.json()

                    for emote_data in data.get("emotes", []):
                        emote = self._parse_emote(emote_data)
                        if emote:
                            emotes.append(emote)
        except Exception as e:
            logger.debug(f"7TV global emotes error: {e}")

        return emotes

    async def get_channel_emotes(
        self, platform: str, channel_id: str, session: aiohttp.ClientSession | None = None
    ) -> list[ChatEmote]:
        """Fetch 7TV channel emotes."""
        emotes: list[ChatEmote] = []
        try:
            async with _optional_session(session) as s:
                async with s.get(
                    f"{self.BASE_URL}/users/{platform}/{channel_id}",
                    timeout=_REQUEST_TIMEOUT,
                ) as resp:
                    if resp.status != 200:
                        return emotes
                    data = await resp.json()

                    emote_set = data.get("emote_set", {})
                    for emote_data in emote_set.get("emotes", []):
                        emote = self._parse_emote(emote_data)
                        if emote:
                            emotes.append(emote)
        except Exception as e:
            logger.debug(f"7TV channel emotes error for {channel_id}: {e}")

        return emotes

    def _parse_emote(self, data: dict[str, Any]) -> ChatEmote | None:
        """Parse a 7TV emote from API data."""
        emote_data = data.get("data", data)
        emote_id = emote_data.get("id", data.get("id", ""))
        name = data.get("name", emote_data.get("name", ""))

        if not emote_id or not name:
            return None

        # 7TV CDN URL format
        host = emote_data.get("host", {})
        base_url = host.get("url", f"//cdn.7tv.app/emote/{emote_id}")
        if base_url.startswith("//"):
            base_url = "https:" + base_url

        specs: dict[int, ImageSpec] = {}
        for scale in (1, 2, 3):
            url = f"{base_url}/{scale}x.webp"
            key = f"emote:7tv:{emote_id}@{scale}x"
            specs[scale] = ImageSpec(scale=scale, key=key, url=url)
        image_set = ImageSet(specs)
        url_template = specs[2].url

        # A set entry wraps the emote itself in "data", and the two carry
        # different flag enums. Zero-width is bit 0 of the entry's flags and
        # bit 8 of the wrapped emote's; bit 0 of the wrapped emote's flags
        # means "private", so testing it there never found an overlay.
        zero_width = bool(_flag_bits(data.get("flags")) & _SEVENTV_ACTIVE_ZERO_WIDTH)
        if emote_data is not data:
            zero_width = zero_width or bool(
                _flag_bits(emote_data.get("flags")) & _SEVENTV_EMOTE_ZERO_WIDTH
            )

        return ChatEmote(
            id=emote_id,
            name=name,
            url_template=url_template,
            provider="7tv",
            zero_width=zero_width,
            image_set=image_set,
        )


class BTTVProvider(BaseEmoteProvider):
    """BetterTTV emote provider."""

    BASE_URL = "https://api.betterttv.net/3"

    @property
    def name(self) -> str:
        return "bttv"

    async def get_global_emotes(
        self, session: aiohttp.ClientSession | None = None
    ) -> list[ChatEmote]:
        """Fetch BTTV global emotes."""
        emotes: list[ChatEmote] = []
        try:
            async with _optional_session(session) as s:
                async with s.get(
                    f"{self.BASE_URL}/cached/emotes/global",
                    timeout=_REQUEST_TIMEOUT,
                ) as resp:
                    if resp.status != 200:
                        return emotes
                    data = await resp.json()

                    for emote_data in data:
                        emote = self._parse_emote(emote_data)
                        if emote:
                            emotes.append(emote)
        except Exception as e:
            logger.debug(f"BTTV global emotes error: {e}")

        return emotes

    async def get_channel_emotes(
        self, platform: str, channel_id: str, session: aiohttp.ClientSession | None = None
    ) -> list[ChatEmote]:
        """Fetch BTTV channel emotes."""
        emotes: list[ChatEmote] = []
        # BTTV uses Twitch user IDs for channel lookup
        if platform != "twitch":
            return emotes

        try:
            async with _optional_session(session) as s:
                async with s.get(
                    f"{self.BASE_URL}/cached/users/twitch/{channel_id}",
                    timeout=_REQUEST_TIMEOUT,
                ) as resp:
                    if resp.status != 200:
                        return emotes
                    data = await resp.json()

                    # Channel emotes
                    for emote_data in data.get("channelEmotes", []):
                        emote = self._parse_emote(emote_data)
                        if emote:
                            emotes.append(emote)

                    # Shared emotes
                    for emote_data in data.get("sharedEmotes", []):
                        emote = self._parse_emote(emote_data)
                        if emote:
                            emotes.append(emote)
        except Exception as e:
            logger.debug(f"BTTV channel emotes error for {channel_id}: {e}")

        return emotes

    def _parse_emote(self, data: dict[str, Any]) -> ChatEmote | None:
        """Parse a BTTV emote from API data."""
        emote_id = data.get("id", "")
        code = data.get("code", "")

        if not emote_id or not code:
            return None

        # BTTV CDN: https://cdn.betterttv.net/emote/{id}/{size}x
        specs: dict[int, ImageSpec] = {}
        for scale in (1, 2, 3):
            url = f"https://cdn.betterttv.net/emote/{emote_id}/{scale}x"
            key = f"emote:bttv:{emote_id}@{scale}x"
            specs[scale] = ImageSpec(scale=scale, key=key, url=url)
        image_set = ImageSet(specs)
        url_template = specs[2].url

        return ChatEmote(
            id=emote_id,
            name=code,
            url_template=url_template,
            provider="bttv",
            image_set=image_set,
        )


class FFZProvider(BaseEmoteProvider):
    """FrankerFaceZ emote provider."""

    BASE_URL = "https://api.frankerfacez.com/v1"

    @property
    def name(self) -> str:
        return "ffz"

    async def get_global_emotes(
        self, session: aiohttp.ClientSession | None = None
    ) -> list[ChatEmote]:
        """Fetch FFZ global emotes."""
        emotes: list[ChatEmote] = []
        try:
            async with _optional_session(session) as s:
                async with s.get(
                    f"{self.BASE_URL}/set/global",
                    timeout=_REQUEST_TIMEOUT,
                ) as resp:
                    if resp.status != 200:
                        return emotes
                    data = await resp.json()

                    for set_id in data.get("default_sets", []):
                        emote_set = data.get("sets", {}).get(str(set_id), {})
                        for emote_data in emote_set.get("emoticons", []):
                            emote = self._parse_emote(emote_data)
                            if emote:
                                emotes.append(emote)
        except Exception as e:
            logger.debug(f"FFZ global emotes error: {e}")

        return emotes

    async def get_channel_emotes(
        self, platform: str, channel_id: str, session: aiohttp.ClientSession | None = None
    ) -> list[ChatEmote]:
        """Fetch FFZ channel emotes."""
        emotes: list[ChatEmote] = []
        # FFZ uses Twitch user IDs
        if platform != "twitch":
            return emotes

        try:
            async with _optional_session(session) as s:
                async with s.get(
                    f"{self.BASE_URL}/room/id/{channel_id}",
                    timeout=_REQUEST_TIMEOUT,
                ) as resp:
                    if resp.status != 200:
                        return emotes
                    data = await resp.json()

                    for set_data in data.get("sets", {}).values():
                        for emote_data in set_data.get("emoticons", []):
                            emote = self._parse_emote(emote_data)
                            if emote:
                                emotes.append(emote)
        except Exception as e:
            logger.debug(f"FFZ channel emotes error for {channel_id}: {e}")

        return emotes

    def _parse_emote(self, data: dict[str, Any]) -> ChatEmote | None:
        """Parse an FFZ emote from API data."""
        emote_id = str(data.get("id", ""))
        name = data.get("name", "")

        if not emote_id or not name:
            return None

        # FFZ URLs: pick best available size
        urls = data.get("urls", {})
        animated_urls = data.get("animated", {})

        url = urls.get("2") or urls.get("1") or ""
        if url and url.startswith("//"):
            url = "https:" + url

        if not url:
            return None

        specs: dict[int, ImageSpec] = {}
        for size_str, raw_url in urls.items():
            if not raw_url:
                continue
            full_url = raw_url
            if full_url.startswith("//"):
                full_url = "https:" + full_url
            try:
                scale = int(size_str)
            except ValueError:
                continue
            key = f"emote:ffz:{emote_id}@{scale}x"

            # Use animated URL as primary if available
            anim_url = animated_urls.get(size_str)
            if anim_url:
                if anim_url.startswith("//"):
                    anim_url = "https:" + anim_url
                specs[scale] = ImageSpec(
                    scale=scale,
                    key=key,
                    url=anim_url,
                    fallback_url=full_url,
                    animated=True,
                )
            else:
                specs[scale] = ImageSpec(scale=scale, key=key, url=full_url)
        image_set = ImageSet(specs) if specs else None

        return ChatEmote(
            id=emote_id,
            name=name,
            url_template=url,
            provider="ffz",
            image_set=image_set,
        )
