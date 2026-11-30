"""Twitch Helix API client."""

import asyncio
import logging
import webbrowser
from datetime import datetime
from typing import Any
from urllib.parse import urlencode

import aiohttp

from ..core.models import Channel, Livestream, StreamPlatform
from ..core.settings import TwitchSettings
from .base import BaseApiClient, describe_error, safe_json
from .oauth_server import OAuthServer

logger = logging.getLogger(__name__)

# Twitch application client ID for OAuth (Qt version)
# Registered separately from GTK version to use different OAuth port
DEFAULT_CLIENT_ID = "gnvljs5w28wkpz60vfug0z5rp5d66h"

# For GraphQL queries (no auth required)
GQL_CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"

# OAuth settings
OAUTH_SCOPES = (
    "user:read:follows chat:read chat:edit user:read:emotes"
    " user:manage:whispers channel:read:hype_train"
)


class _StatusBatchError(Exception):
    """A status batch that got no usable answer, so its channels' state is unknown."""


class TwitchApiClient(BaseApiClient):
    """Client for Twitch Helix API."""

    BASE_URL = "https://api.twitch.tv/helix"
    AUTH_URL = "https://id.twitch.tv/oauth2"
    GQL_URL = "https://gql.twitch.tv/gql"

    def __init__(self, settings: TwitchSettings) -> None:
        super().__init__()
        self.settings = settings
        self._user_cache: dict[str, dict[str, Any]] = {}
        self._current_user_id: str | None = None
        self._display_name_resolved: bool = False

    @property
    def platform(self) -> StreamPlatform:
        return StreamPlatform.TWITCH

    @property
    def name(self) -> str:
        return "Twitch"

    @property
    def client_id(self) -> str:
        """Get the client ID to use."""
        return self.settings.client_id or DEFAULT_CLIENT_ID

    def _get_headers(self) -> dict[str, str]:
        """Get headers for API requests."""
        return {
            "Client-ID": self.client_id,
            "Authorization": f"Bearer {self.settings.access_token}",
        }

    def _get_gql_headers(self) -> dict[str, str]:
        """Get headers for GraphQL requests (no auth required for public data)."""
        return {
            "Client-ID": GQL_CLIENT_ID,
            "Content-Type": "application/json",
        }

    async def is_authorized(self) -> bool:
        """Check if we have a valid access token.

        Note: Returns True even without token since GraphQL works unauthenticated.
        The token is only needed for importing follows.
        """
        # GraphQL API works without authentication, so always return True
        # for basic stream status checking
        if not self.settings.access_token:
            return True  # GraphQL doesn't need auth

        try:
            async with self.session.get(
                f"{self.AUTH_URL}/validate",
                headers={"Authorization": f"OAuth {self.settings.access_token}"},
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    self._current_user_id = data.get("user_id")
                    login = data.get("login", "")
                    if login:
                        current = self.settings.login_name
                        if (
                            not self._display_name_resolved
                            or not current
                            or current.lower() != login.lower()
                        ):
                            display = await self._fetch_display_name(self._current_user_id)
                            self.settings.login_name = display or login
                            self._display_name_resolved = True
                    return True
                return False
        except aiohttp.ClientError:
            return False

    async def ready_for_status(self) -> bool:
        """Live status comes from unauthenticated GraphQL, so it is always available.

        A stored token that has expired or been revoked, or id.twitch.tv being
        unreachable, must not take every Twitch channel offline. The token is
        still validated here, as it always was, because that keeps login_name
        current; the outcome just no longer gates the status lookup.
        """
        if self.settings.access_token:
            try:
                await self.is_authorized()
            except Exception as e:
                logger.debug(f"Twitch token validation failed: {describe_error(e)}")
        return True

    async def _fetch_display_name(self, user_id: str) -> str | None:
        """Fetch the properly-cased display_name for a user from /helix/users."""
        try:
            async with self.session.get(
                f"{self.BASE_URL}/users",
                headers=self._get_headers(),
                params={"id": user_id},
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    users = data.get("data", [])
                    if users:
                        name: str | None = users[0].get("display_name")
                        return name
        except aiohttp.ClientError:
            pass
        return None

    async def authorize(self) -> bool:
        """
        Authorize using client credentials flow.
        Requires client_id and client_secret to be set.
        """
        if not self.settings.client_id or not self.settings.client_secret:
            return False

        try:
            async with self.session.post(
                f"{self.AUTH_URL}/token",
                data={
                    "client_id": self.settings.client_id,
                    "client_secret": self.settings.client_secret,
                    "grant_type": "client_credentials",
                },
            ) as resp:
                if resp.status != 200:
                    return False

                data = await resp.json()
                self.settings.access_token = data["access_token"]
                return True
        except (aiohttp.ClientError, KeyError):
            return False

    def get_oauth_url(self, redirect_uri: str, state: str | None = None) -> str:
        """
        Get the OAuth authorization URL for browser-based login.
        Uses Implicit Grant Flow - token is returned in URL fragment.

        Args:
            redirect_uri: The OAuth redirect URI.
            state: CSRF protection state parameter (should be validated on callback).
        """
        params = {
            "client_id": self.client_id,
            "redirect_uri": redirect_uri,
            "response_type": "token",
            "scope": OAUTH_SCOPES,
        }
        if state:
            params["state"] = state
        return f"{self.AUTH_URL}/authorize?{urlencode(params)}"

    async def oauth_login(self, timeout: float = 300) -> bool:
        """
        Perform OAuth login flow with local callback server.

        Opens browser to Twitch authorization page and waits for the
        callback with the access token.

        Args:
            timeout: Maximum seconds to wait for authorization.

        Returns:
            True if authorization was successful.
        """
        # Start local OAuth server on port 65433 (must match registered redirect URI)
        # Using different port than GTK version (65432) to allow running both apps
        server = OAuthServer(port=65433)

        # Generate state for CSRF protection (validated in JavaScript callback)
        state = server.generate_state()
        server.start()

        try:
            # Build OAuth URL with our redirect URI and state
            oauth_url = self.get_oauth_url(server.redirect_uri, state)
            logger.debug(f"Opening OAuth URL (state={state[:8]}...)")

            # Open browser
            webbrowser.open(oauth_url)

            # Wait for token
            token = await server.wait_for_token(timeout=timeout)

            if token:
                self.settings.access_token = token
                # Validate the token
                if await self.is_authorized():
                    logger.info("OAuth login successful")
                    return True
                else:
                    logger.error("Token validation failed")
                    self.settings.access_token = ""
                    return False
            elif server.error:
                # Denied or rejected: the wait ended early, it did not time out
                logger.error("OAuth login failed: %.200s", server.error)
                return False
            else:
                logger.error("OAuth login timed out")
                return False

        finally:
            server.stop()

    def set_access_token(self, token: str) -> None:
        """Set the access token manually."""
        self.settings.access_token = token

    async def get_current_user(self) -> dict[str, Any] | None:
        """Get the currently authenticated user."""
        if not await self.is_authorized():
            return None

        try:
            async with self.session.get(
                f"{self.BASE_URL}/users",
                headers=self._get_headers(),
            ) as resp:
                if resp.status != 200:
                    return None

                data = await resp.json()
                users = data.get("data", [])
                if users:
                    user: dict[str, Any] = users[0]
                    self._current_user_id = user["id"]
                    return user
        except aiohttp.ClientError:
            pass
        return None

    async def _get_user(self, login: str) -> dict[str, Any] | None:
        """Get user info by login name."""
        if login.lower() in self._user_cache:
            return self._user_cache[login.lower()]

        # Try GraphQL first (no auth required)
        user = await self._get_user_gql(login)
        if user:
            return user

        # Fall back to Helix API if authorized
        if not await self.is_authorized():
            return None

        try:
            async with self.session.get(
                f"{self.BASE_URL}/users",
                headers=self._get_headers(),
                params={"login": login},
            ) as resp:
                if resp.status != 200:
                    return None

                data = await resp.json()
                users = data.get("data", [])
                if not users:
                    return None

                helix_user: dict[str, Any] = users[0]
                self._user_cache[login.lower()] = helix_user
                return helix_user
        except aiohttp.ClientError:
            return None

    async def _get_user_gql(self, login: str) -> dict[str, Any] | None:
        """Get user info via GraphQL (no auth required)."""
        query = """
        query GetUser($login: String!) {
            user(login: $login) {
                id
                login
                displayName
            }
        }
        """

        try:
            async with self.session.post(
                self.GQL_URL,
                headers=self._get_gql_headers(),
                json={
                    "query": query,
                    "variables": {"login": login},
                },
            ) as resp:
                if resp.status != 200:
                    return None

                data = await resp.json()
                user_data = data.get("data", {}).get("user")
                if not user_data:
                    return None

                # Convert to Helix format
                user = {
                    "id": user_data["id"],
                    "login": user_data["login"],
                    "display_name": user_data["displayName"],
                }
                self._user_cache[login.lower()] = user
                return user
        except aiohttp.ClientError:
            return None

    async def _get_stream_gql(self, login: str) -> dict[str, Any] | None:
        """Get stream info via GraphQL (no auth required)."""
        query = """
        query GetStream($login: String!) {
            user(login: $login) {
                id
                login
                displayName
                stream {
                    id
                    title
                    viewersCount
                    createdAt
                    game {
                        name
                        slug
                    }
                }
                lastBroadcast {
                    startedAt
                }
            }
        }
        """

        try:
            async with self.session.post(
                self.GQL_URL,
                headers=self._get_gql_headers(),
                json={
                    "query": query,
                    "variables": {"login": login},
                },
            ) as resp:
                if resp.status != 200:
                    return None

                data = await resp.json()
                user_data: dict[str, Any] | None = data.get("data", {}).get("user")
                return user_data
        except aiohttp.ClientError:
            return None

    async def _get_streams_gql_batch(self, logins: list[str]) -> dict[str, dict[str, Any] | None]:
        """Get stream info for multiple channels via GraphQL in a single request.

        Maps each lowercased login Twitch answered for to its user data, or to
        None when Twitch says there is no such user. Raises _StatusBatchError
        when the request produced no usable answer.
        """
        if not logins:
            return {}

        # One plural root field rather than one aliased user(login:) per channel:
        # Twitch rejects queries with more than 15 root field aliases (HTTP 400).
        query = """
        query GetStreamsBatch($logins: [String!]) {
            users(logins: $logins) {
                id
                login
                displayName
                stream {
                    id
                    title
                    viewersCount
                    createdAt
                    game {
                        name
                        slug
                    }
                }
                lastBroadcast {
                    startedAt
                }
            }
        }
        """

        async def do_request() -> dict[str, dict[str, Any] | None]:
            async with self.session.post(
                self.GQL_URL,
                headers=self._get_gql_headers(),
                json={"query": query, "variables": {"logins": logins}},
            ) as resp:
                if self._is_retryable_status(resp.status):
                    raise aiohttp.ClientResponseError(
                        resp.request_info, resp.history, status=resp.status
                    )
                if resp.status != 200:
                    body = (await resp.text())[:500]
                    logger.warning(f"GraphQL batch query failed with status {resp.status}: {body}")
                    raise _StatusBatchError(f"HTTP {resp.status}")

                data = await safe_json(resp)
                if not data or not isinstance(data, dict):
                    raise _StatusBatchError("Invalid JSON response")
                errors = data.get("errors")
                users = (data.get("data") or {}).get("users")
                if not isinstance(users, list):
                    # HTTP 200 with an "errors" body and no data.
                    logger.warning(f"GraphQL batch query returned no users: {str(errors)[:500]}")
                    raise _StatusBatchError("GraphQL error")

                # Twitch answers with one entry per requested login, null for
                # logins that don't exist (banned, renamed, deleted). Match on
                # the login each entry carries rather than its position, so an
                # omitted or deduplicated entry cannot shift every status after
                # it onto the wrong channel.
                by_login = {
                    str(user["login"]).lower(): user
                    for user in users
                    if isinstance(user, dict) and user.get("login")
                }
                result: dict[str, dict[str, Any] | None] = {}
                for login in logins:
                    user = by_login.get(login.lower())
                    # With errors in the body a missing entry may be a failed
                    # lookup rather than an unknown login: leave it unanswered.
                    if user is not None or not errors:
                        result[login.lower()] = user

                return result

        try:
            return await self._retry_with_backoff(do_request)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            logger.warning(f"GraphQL batch query error after retries: {describe_error(e)}")
            raise _StatusBatchError(describe_error(e)) from e

    async def _get_users_by_ids(self, user_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Get multiple users by their IDs."""
        result: dict[str, dict[str, Any]] = {}

        if not await self.is_authorized():
            return result

        # Twitch allows up to 100 users per request
        for i in range(0, len(user_ids), 100):
            batch = user_ids[i : i + 100]

            try:
                params = "&".join(f"id={uid}" for uid in batch)
                async with self.session.get(
                    f"{self.BASE_URL}/users?{params}",
                    headers=self._get_headers(),
                ) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        for user in data.get("data", []):
                            result[user["id"]] = user
                            self._user_cache[user["login"].lower()] = user
            except aiohttp.ClientError:
                continue

        return result

    async def get_channel_info(self, channel_id: str) -> Channel | None:
        """Get channel info by username."""
        user = await self._get_user(channel_id)
        if not user:
            return None

        return Channel(
            channel_id=user["login"],
            platform=StreamPlatform.TWITCH,
            display_name=user["display_name"],
        )

    async def get_livestream(self, channel: Channel) -> Livestream:
        """Get livestream status for a single channel."""
        # Try GraphQL first (no auth required)
        user_data = await self._get_stream_gql(channel.channel_id)

        if user_data:
            stream = user_data.get("stream")
            if stream:
                start_time = None
                if stream.get("createdAt"):
                    try:
                        start_time = datetime.fromisoformat(
                            stream["createdAt"].replace("Z", "+00:00")
                        )
                    except ValueError:
                        pass

                game_data = stream.get("game") or {}
                return Livestream(
                    channel=channel,
                    live=True,
                    title=stream.get("title"),
                    game=game_data.get("name") if game_data else None,
                    game_slug=game_data.get("slug") if game_data else None,
                    viewers=stream.get("viewersCount", 0),
                    start_time=start_time,
                )

            # Get last broadcast time for offline channels
            last_live_time = None
            last_broadcast = user_data.get("lastBroadcast")
            if last_broadcast and last_broadcast.get("startedAt"):
                try:
                    last_live_time = datetime.fromisoformat(
                        last_broadcast["startedAt"].replace("Z", "+00:00")
                    )
                except ValueError:
                    pass
            return Livestream(channel=channel, live=False, last_live_time=last_live_time)

        # Fall back to Helix API
        streams = await self.get_livestreams([channel])
        if streams:
            return streams[0]

        return Livestream(channel=channel, live=False)

    async def get_livestreams(self, channels: list[Channel]) -> list[Livestream]:
        """Get livestream status for multiple channels using batched GraphQL queries."""
        if not channels:
            return []

        channel_map = {c.channel_id.lower(): c for c in channels}

        # Batch channels into groups for parallel requests. users(logins:) has
        # accepted 276 logins in one request; 100 stays well clear of any
        # undocumented size limit while keeping the request count low.
        batch_size = 100
        all_logins = [c.channel_id for c in channels]

        # Create all batch requests
        batches = [all_logins[i : i + batch_size] for i in range(0, len(all_logins), batch_size)]

        # Execute all batches in parallel
        batch_results_list = await asyncio.gather(
            *[self._get_streams_gql_batch(batch) for batch in batches],
            return_exceptions=True,
        )

        # Process results
        result: list[Livestream] = []
        for batch_idx, batch_logins in enumerate(batches):
            batch_results = batch_results_list[batch_idx]

            # Handle exceptions from gather
            if isinstance(batch_results, BaseException):
                logger.error(f"Twitch batch {batch_idx} failed: {describe_error(batch_results)}")
                # State unknown for every channel in this batch: say so with an
                # error rather than reporting them offline.
                for login in batch_logins:
                    channel = channel_map[login.lower()]
                    result.append(
                        Livestream(
                            channel=channel,
                            live=False,
                            error_message=describe_error(batch_results),
                        )
                    )
                continue

            for login in batch_logins:
                channel = channel_map[login.lower()]
                if login.lower() not in batch_results:
                    result.append(
                        Livestream(channel=channel, live=False, error_message="GraphQL error")
                    )
                    continue
                user_data = batch_results[login.lower()]

                if user_data:
                    stream = user_data.get("stream")
                    if stream:
                        start_time = None
                        if stream.get("createdAt"):
                            try:
                                start_time = datetime.fromisoformat(
                                    stream["createdAt"].replace("Z", "+00:00")
                                )
                            except ValueError:
                                pass

                        game_data = stream.get("game") or {}
                        result.append(
                            Livestream(
                                channel=channel,
                                live=True,
                                title=stream.get("title"),
                                game=game_data.get("name") if game_data else None,
                                game_slug=game_data.get("slug") if game_data else None,
                                viewers=stream.get("viewersCount", 0),
                                start_time=start_time,
                            )
                        )
                    else:
                        # Get last broadcast time for offline channels
                        last_live_time = None
                        last_broadcast = user_data.get("lastBroadcast")
                        if last_broadcast and last_broadcast.get("startedAt"):
                            try:
                                last_live_time = datetime.fromisoformat(
                                    last_broadcast["startedAt"].replace("Z", "+00:00")
                                )
                            except ValueError:
                                pass
                        result.append(
                            Livestream(
                                channel=channel,
                                live=False,
                                last_live_time=last_live_time,
                            )
                        )
                else:
                    result.append(Livestream(channel=channel, live=False))

        return result

    async def get_followed_channels(self, user_id: str | None = None) -> list[Channel]:
        """Get channels followed by a user. Uses current user if user_id is None."""
        if not await self.is_authorized():
            raise PermissionError("Twitch authorization required to get followed channels")

        # Get user ID
        if user_id:
            user = await self._get_user(user_id)
            if not user:
                return []
            twitch_user_id = user["id"]
        elif self._current_user_id:
            twitch_user_id = self._current_user_id
        else:
            current_user = await self.get_current_user()
            if not current_user:
                return []
            twitch_user_id = current_user["id"]

        channels: list[Channel] = []
        cursor: str | None = None

        while True:
            try:
                params: dict[str, Any] = {
                    "user_id": twitch_user_id,
                    "first": 100,
                }
                if cursor:
                    params["after"] = cursor

                async with self.session.get(
                    f"{self.BASE_URL}/channels/followed",
                    headers=self._get_headers(),
                    params=params,
                ) as resp:
                    if resp.status == 401:
                        raise PermissionError("Twitch authorization required")
                    if resp.status != 200:
                        break

                    data = await resp.json()
                    follows = data.get("data", [])

                    for follow in follows:
                        channels.append(
                            Channel(
                                channel_id=follow["broadcaster_login"],
                                platform=StreamPlatform.TWITCH,
                                display_name=follow["broadcaster_name"],
                                imported_by=user_id or "self",
                            )
                        )

                    # Check for pagination
                    pagination = data.get("pagination", {})
                    cursor = pagination.get("cursor")
                    if not cursor or not follows:
                        break

            except aiohttp.ClientError:
                break

        return channels

    async def get_top_streams(
        self,
        game_id: str | None = None,
        limit: int = 25,
    ) -> list[Livestream]:
        """Get top live streams."""
        streams: list[Livestream] = []

        if not await self.is_authorized():
            return streams

        try:
            params: dict[str, Any] = {"first": min(limit, 100)}
            if game_id:
                params["game_id"] = game_id

            async with self.session.get(
                f"{self.BASE_URL}/streams",
                headers=self._get_headers(),
                params=params,
            ) as resp:
                if resp.status != 200:
                    return []

                data = await resp.json()

                for stream_data in data.get("data", []):
                    start_time = None
                    if stream_data.get("started_at"):
                        try:
                            start_time = datetime.fromisoformat(
                                stream_data["started_at"].replace("Z", "+00:00")
                            )
                        except ValueError:
                            pass

                    thumbnail_url = None
                    if stream_data.get("thumbnail_url"):
                        thumbnail_url = (
                            stream_data["thumbnail_url"]
                            .replace("{width}", "320")
                            .replace("{height}", "180")
                        )

                    channel = Channel(
                        channel_id=stream_data["user_login"],
                        platform=StreamPlatform.TWITCH,
                        display_name=stream_data["user_name"],
                    )

                    streams.append(
                        Livestream(
                            channel=channel,
                            live=True,
                            title=stream_data.get("title"),
                            game=stream_data.get("game_name"),
                            viewers=stream_data.get("viewer_count", 0),
                            start_time=start_time,
                            thumbnail_url=thumbnail_url,
                            language=stream_data.get("language"),
                            is_mature=stream_data.get("is_mature", False),
                        )
                    )

        except aiohttp.ClientError:
            pass

        return streams

    async def search_channels(self, query: str, limit: int = 25) -> list[Channel]:
        """Search for channels."""
        channels: list[Channel] = []

        if not await self.is_authorized():
            return channels

        try:
            async with self.session.get(
                f"{self.BASE_URL}/search/channels",
                headers=self._get_headers(),
                params={"query": query, "first": min(limit, 100)},
            ) as resp:
                if resp.status != 200:
                    return []

                data = await resp.json()

                for ch in data.get("data", []):
                    channels.append(
                        Channel(
                            channel_id=ch["broadcaster_login"],
                            platform=StreamPlatform.TWITCH,
                            display_name=ch["display_name"],
                        )
                    )

        except aiohttp.ClientError:
            pass

        return channels

    async def get_games(self, query: str, limit: int = 25) -> list[dict[str, str]]:
        """Search for games/categories."""
        games: list[dict[str, str]] = []

        if not await self.is_authorized():
            return games

        try:
            async with self.session.get(
                f"{self.BASE_URL}/search/categories",
                headers=self._get_headers(),
                params={"query": query, "first": min(limit, 100)},
            ) as resp:
                if resp.status != 200:
                    return []

                data = await resp.json()

                for game in data.get("data", []):
                    games.append(
                        {
                            "id": game["id"],
                            "name": game["name"],
                            "box_art_url": game.get("box_art_url", ""),
                        }
                    )

        except aiohttp.ClientError:
            pass

        return games

    def logout(self) -> None:
        """Clear stored credentials."""
        self.settings.access_token = ""
        self.settings.refresh_token = ""
        self._current_user_id = None
