"""Chaturbate API client.

Uses the bulk room-list API (with session cookies) for efficient monitoring
of many channels. Falls back to individual chatvideocontext requests when
session cookies are unavailable.
"""

import asyncio
import logging
import random
import time
from datetime import datetime, timezone
from typing import Any

import aiohttp

from ..core.models import Channel, Livestream, StreamPlatform
from ..core.settings import ChaturbateSettings
from .base import BaseApiClient, describe_error, safe_json

logger = logging.getLogger(__name__)

# Public API (no auth required)
BASE_URL = "https://chaturbate.com"

# Per-channel requests in flight at once when the bulk API is unavailable.
# Measured: 107 channels at 6 concurrent finish in ~2.4s with no 429s. The
# refresh waits on every platform, so a slow fallback stalls all of them.
INDIVIDUAL_CONCURRENCY = 6

# Rooms per page of the bulk room-list API.
BULK_PAGE_SIZE = 90

# The most pages the followed-rooms list is read to. Without a valid login the
# endpoint ignores follow=true and answers with every room on the site (about
# 8,000, or 90 sequential requests per refresh), so a total beyond this means
# it is not a followed list and the per-channel fallback is used instead.
BULK_MAX_PAGES = 10

# Channels with this imported_by came from the account's followed list.
FOLLOWS_IMPORT_TAG = "chaturbate_follows"

# While signed in, a room the account is not known to follow has to be asked
# about one request at a time. One that was offline is asked again no later
# than this many seconds on (each at a random point in the second half of the
# window, so they do not all come due in the same refresh). Without the delay
# a list of rooms added by URL cost one request per room on every refresh.
UNFOLLOWED_RECHECK_SECONDS = 300.0


class ChaturbateApiClient(BaseApiClient):
    """Client for Chaturbate API.

    Primary: bulk room-list endpoint with session cookies (1-2 requests
    for any number of followed channels).
    Fallback: per-channel chatvideocontext endpoint (public, no auth).
    """

    def __init__(self, settings: ChaturbateSettings) -> None:
        super().__init__()
        self.settings = settings
        # When each room was first seen live. Only the bulk API reports a real
        # start time, so without it this is the best "live since" available.
        self._first_seen_live: dict[str, datetime] = {}
        # Rooms that have appeared in the account's followed list this session.
        self._seen_followed: set[str] = set()
        # When each offline room the account is not known to follow is next
        # due a direct check (time.monotonic()).
        self._unfollowed_due: dict[str, float] = {}

    @property
    def platform(self) -> StreamPlatform:
        return StreamPlatform.CHATURBATE

    @property
    def name(self) -> str:
        return "Chaturbate"

    def _get_headers(self) -> dict[str, str]:
        return {
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
            "X-Requested-With": "XMLHttpRequest",
        }

    async def is_authorized(self) -> bool:
        """Public API — always authorized for reading."""
        return True

    async def authorize(self) -> bool:
        """No auth needed for public data."""
        return True

    async def get_channel_info(self, channel_id: str) -> Channel | None:
        """Get channel info by username."""
        try:
            url = f"{BASE_URL}/api/chatvideocontext/{channel_id}/"
            async with self.session.get(url, headers=self._get_headers()) as resp:
                if resp.status != 200:
                    return None
                data = await safe_json(resp)
                if not data or not isinstance(data, dict):
                    return None
                return Channel(
                    channel_id=channel_id.lower(),
                    platform=StreamPlatform.CHATURBATE,
                    display_name=data.get("broadcaster_username", channel_id),
                )
        except aiohttp.ClientError as e:
            logger.error(f"Chaturbate: Network error getting channel {channel_id}: {e}")
            return None

    async def get_livestream(self, channel: Channel) -> Livestream:
        """Get livestream status for a single channel (per-channel endpoint)."""

        async def do_request() -> Livestream:
            url = f"{BASE_URL}/api/chatvideocontext/{channel.channel_id}/"
            async with self.session.get(url, headers=self._get_headers()) as resp:
                if self._is_retryable_status(resp.status):
                    raise aiohttp.ClientResponseError(
                        resp.request_info, resp.history, status=resp.status
                    )
                if resp.status != 200:
                    return Livestream(
                        channel=channel,
                        live=False,
                        error_message=f"HTTP {resp.status}",
                    )

                data = await safe_json(resp)
                if not data or not isinstance(data, dict):
                    return Livestream(
                        channel=channel,
                        live=False,
                        error_message="Invalid JSON response",
                    )

                room_status = data.get("room_status", "offline")
                is_live = room_status == "public"

                if not is_live:
                    self._first_seen_live.pop(channel.channel_id.lower(), None)
                    return Livestream(channel=channel, live=False, room_status=room_status)

                viewers = data.get("num_viewers", 0)
                if isinstance(viewers, str):
                    try:
                        viewers = int(viewers)
                    except ValueError:
                        viewers = 0

                title = data.get("room_title", "")

                return Livestream(
                    channel=channel,
                    live=True,
                    title=title,
                    viewers=viewers,
                    start_time=self._live_since(channel),
                    is_mature=True,
                    room_status="public",
                )

        try:
            return await self._retry_with_backoff(do_request)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            return Livestream(
                channel=channel,
                live=False,
                error_message=describe_error(e),
            )

    def _live_since(self, channel: Channel) -> datetime:
        """When this room was first seen live, for sources with no start time.

        Using the time of each poll instead reset the uptime on every refresh.
        """
        return self._first_seen_live.setdefault(
            channel.channel_id.lower(), datetime.now(timezone.utc)
        )

    async def get_livestreams(self, channels: list[Channel]) -> list[Livestream]:
        """Get livestream status for multiple channels.

        Uses the bulk room-list API when signed in (1-2 requests for all
        followed channels, plus one each for channels the account may not
        follow). Falls back to individual requests, a few at a time, otherwise.
        """
        if not channels:
            return []

        # Try bulk API first
        try:
            bulk_result = await self._get_livestreams_bulk(channels)
            if bulk_result is not None:
                return bulk_result
        except Exception as e:
            logger.warning(f"Chaturbate: bulk API failed, using individual: {e}")

        # Fallback: individual requests with throttling
        return await self._get_livestreams_individual(channels)

    async def _get_livestreams_bulk(self, channels: list[Channel]) -> list[Livestream] | None:
        """Use room-list/?follow=true bulk API to check all channels.

        Returns None when there is no usable login session (triggers fallback).
        """
        cookie_str = self._get_cookie_string()
        cookie_names = {part.split("=", 1)[0].strip() for part in cookie_str.split(";")}
        # Any visit to the site leaves long-lived anonymous cookies behind, and
        # with those alone the endpoint lists the whole site. Only a login
        # session makes follow=true mean anything.
        if "sessionid" not in cookie_names:
            logger.debug("Chaturbate bulk: not signed in, skipping")
            return None

        # Fetch all online followed rooms (paginated, typically 1-2 requests)
        online_rooms: dict[str, dict[str, Any]] = {}
        offset = 0
        headers = {**self._get_headers(), "Cookie": cookie_str}

        # Log cookie names (not values) for debugging
        logger.debug(f"Chaturbate bulk: using cookies: {sorted(cookie_names)}")

        try:
            while True:
                url = (
                    f"{BASE_URL}/api/ts/roomlist/room-list/"
                    f"?follow=true&limit={BULK_PAGE_SIZE}&offset={offset}"
                )
                async with self.session.get(
                    url,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as resp:
                    if resp.status != 200:
                        logger.warning(f"Chaturbate bulk API: HTTP {resp.status}")
                        return None
                    data = await safe_json(resp)
                    if not data or not isinstance(data, dict):
                        logger.warning("Chaturbate bulk API: invalid response")
                        return None

                    rooms = data.get("rooms", [])
                    total = data.get("total_count", 0)
                    logger.debug(
                        f"Chaturbate bulk page: {len(rooms)} rooms, "
                        f"total_count={total}, offset={offset}"
                    )
                    if not rooms:
                        break

                    if offset == 0:
                        logger.debug(f"Chaturbate room-list sample keys: {list(rooms[0].keys())}")

                    # A session that has expired on the server still sends its
                    # cookie, and is answered with the site-wide list.
                    if self._is_site_wide_list(rooms, total):
                        logger.warning(
                            "Chaturbate bulk API: not a followed-rooms list "
                            f"(total_count={total}); the login has probably expired"
                        )
                        return None

                    for room in rooms:
                        username = self._extract_username(room)
                        if username:
                            online_rooms[username] = room

                    offset += BULK_PAGE_SIZE
                    if offset >= total:
                        break
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            logger.warning(f"Chaturbate bulk API error: {e!r}")
            return None

        self._seen_followed.update(online_rooms)

        # Build results
        results: list[Livestream] = []
        live_indices: list[int] = []
        unfollowed_indices: list[int] = []
        now = time.monotonic()
        for channel in channels:
            cid = channel.channel_id.lower()
            room = online_rooms.get(cid)
            if room:
                live_indices.append(len(results))
                results.append(self._room_to_livestream(channel, room))
            else:
                if self._is_known_followed(channel):
                    self._first_seen_live.pop(cid, None)
                elif self._unfollowed_due.get(cid, 0.0) <= now:
                    unfollowed_indices.append(len(results))
                results.append(Livestream(channel=channel, live=False))

        # The list only covers rooms the account follows. A room added by URL
        # that it does not follow is never in it, so absence says nothing about
        # those: ask for each one directly. One that answers "offline" is left
        # alone for a few minutes; anything else (live, a private show, a
        # failed request) is asked about again on the next refresh.
        if unfollowed_indices:
            checked = await self._get_livestreams_individual(
                [results[i].channel for i in unfollowed_indices]
            )
            now = time.monotonic()
            for idx, livestream in zip(unfollowed_indices, checked):
                results[idx] = livestream
                cid = livestream.channel.channel_id.lower()
                if self._is_plainly_offline(livestream):
                    self._unfollowed_due[cid] = now + UNFOLLOWED_RECHECK_SECONDS * random.uniform(
                        0.5, 1.0
                    )
                else:
                    self._unfollowed_due.pop(cid, None)
        listed = {channel.channel_id.lower() for channel in channels}
        for cid in [cid for cid in self._unfollowed_due if cid not in listed]:
            del self._unfollowed_due[cid]

        # Check room_status for live channels (small set, fast)
        # to detect private/hidden shows reported as online by bulk API
        if live_indices:
            live_channels = [results[i].channel for i in live_indices]
            statuses = await asyncio.gather(*[self._get_room_status(ch) for ch in live_channels])
            for idx, status in zip(live_indices, statuses):
                results[idx].room_status = status

        live_count = sum(1 for r in results if r.live)
        private_count = sum(
            1 for r in results if r.room_status and r.room_status not in ("public", "offline")
        )
        logger.info(
            f"Chaturbate bulk: {live_count} online"
            f" ({private_count} private/hidden), "
            f"{len(channels) - live_count} offline "
            f"({len(channels)} total)"
        )
        return results

    async def _get_room_status(self, channel: Channel) -> str:
        """Get room_status for a single channel via individual API."""
        try:
            url = f"{BASE_URL}/api/chatvideocontext/{channel.channel_id}/"
            async with self.session.get(
                url, headers=self._get_headers(), timeout=aiohttp.ClientTimeout(total=10)
            ) as resp:
                if resp.status != 200:
                    return "offline"
                data = await safe_json(resp)
                if not data or not isinstance(data, dict):
                    return "offline"
                return str(data.get("room_status", "offline"))
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return "offline"

    async def _get_livestreams_individual(self, channels: list[Channel]) -> list[Livestream]:
        """Fallback: check channels individually, a few at a time.

        A 429 is retried with backoff inside get_livestream, which keeps its
        slot while it waits, so rate limiting still slows the whole pass down.
        """
        semaphore = asyncio.Semaphore(INDIVIDUAL_CONCURRENCY)

        async def check(channel: Channel) -> Livestream:
            async with semaphore:
                try:
                    return await self.get_livestream(channel)
                except Exception as e:
                    return Livestream(channel=channel, live=False, error_message=describe_error(e))

        return list(await asyncio.gather(*(check(ch) for ch in channels)))

    def _get_cookie_string(self) -> str:
        """Get Chaturbate session cookies from QWebEngine profile."""
        try:
            from ..gui.chat.chaturbate_web_chat import get_chaturbate_cookie_string

            return get_chaturbate_cookie_string()
        except ImportError:
            return ""

    def _is_known_followed(self, channel: Channel) -> bool:
        """Whether the signed-in account is known to follow this room."""
        return (
            channel.imported_by == FOLLOWS_IMPORT_TAG
            or channel.channel_id.lower() in self._seen_followed
        )

    @staticmethod
    def _is_plainly_offline(livestream: Livestream) -> bool:
        """Whether a direct check answered, and said the room is simply offline."""
        return (
            not livestream.live
            and not livestream.error_message
            and livestream.room_status in (None, "offline")
        )

    @staticmethod
    def _is_site_wide_list(rooms: list[dict[str, Any]], total: int) -> bool:
        """Whether a room-list page is the whole site rather than followed rooms."""
        if total > BULK_PAGE_SIZE * BULK_MAX_PAGES:
            return True
        return any(room.get("is_following") is False for room in rooms)

    @staticmethod
    def _extract_username(room: dict[str, Any]) -> str:
        """Extract username from a room-list API response item."""
        val = room.get("username", "")
        return str(val).lower() if val else ""

    def _room_to_livestream(self, channel: Channel, room: dict[str, Any]) -> Livestream:
        """Convert a room-list API item to a Livestream object."""
        viewers = room.get("num_users", 0)
        if isinstance(viewers, str):
            try:
                viewers = int(viewers)
            except ValueError:
                viewers = 0

        title = room.get("room_subject", room.get("subject", ""))

        # Parse start time from the API response
        start_time: datetime | None = None
        start_dt = room.get("start_dt_utc")
        if start_dt:
            try:
                start_time = datetime.fromisoformat(start_dt.replace("Z", "+00:00"))
                if start_time.tzinfo is None:
                    start_time = start_time.replace(tzinfo=timezone.utc)
            except (ValueError, AttributeError):
                start_time = None
        if start_time is None:
            start_time = self._live_since(channel)

        return Livestream(
            channel=channel,
            live=True,
            title=title,
            viewers=viewers,
            start_time=start_time,
            thumbnail_url=room.get("img", ""),
            is_mature=True,
        )
