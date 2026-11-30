"""Kick chat connection via Pusher WebSocket."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any

import aiohttp
from PySide6.QtCore import QObject

from ...core.models import StreamPlatform
from ...core.settings import KickSettings
from ..emotes.image import ImageSet, ImageSpec
from ..models import ChatBadge, ChatEmote, ChatMessage, ChatUser, ModerationEvent
from .base import WS_CLOSE_TIMEOUT, BaseChatConnection

logger = logging.getLogger(__name__)

# Held while one connection refreshes the Kick token (see _refresh_auth_token).
# A threading lock, taken without blocking: the connections run on different
# threads, each with its own event loop.
_REFRESH_GUARD = threading.Lock()
# The access token the last refresh produced and when (time.monotonic()), so
# a connection that was waiting for the guard can tell "someone has just
# refreshed it" from "the stored token is merely different from mine".
_last_refresh: tuple[str, float] = ("", 0.0)
_REFRESH_REUSE_SECONDS = 60.0

# Kick uses Pusher for WebSocket chat. Kick rotates the Pusher app key (it did
# in October 2026, and Pusher then rejects the old key with error 4001), so the
# current key and cluster are read at connect time from the realtime descriptor
# kick.com's own web client uses. These constants are only the fallback.
PUSHER_APP_KEY = "34bf7a0ff419a2a775b9"
PUSHER_CLUSTER = "us2"
PUSHER_PARAMS = "?protocol=7&client=js&version=8.3.0&flash=false"
KICK_REALTIME_URL = "https://web.kick.com/api/v1/realtime/connection"

# The cluster becomes part of the Pusher hostname, so only accept bare labels
PUSHER_KEY_RE = re.compile(r"[A-Za-z0-9]+")
PUSHER_CLUSTER_RE = re.compile(r"[a-z0-9-]+")

KICK_API_BASE = "https://kick.com/api/v2"
KICK_OAUTH_BASE = "https://id.kick.com"
KICK_EMOTE_URL = "https://files.kick.com/emotes/{id}/fullsize"
KICK_BADGE_BASE = "https://www.kickdatabase.com/kickBadges"

# Static badge URLs for system badges (not provided by Kick API)
KICK_SYSTEM_BADGES: dict[str, str] = {
    "broadcaster": f"{KICK_BADGE_BASE}/broadcaster.svg",
    "moderator": f"{KICK_BADGE_BASE}/moderator.svg",
    "vip": f"{KICK_BADGE_BASE}/vip.svg",
    "og": f"{KICK_BADGE_BASE}/og.svg",
    "founder": f"{KICK_BADGE_BASE}/founder.svg",
    "staff": f"{KICK_BADGE_BASE}/staff.svg",
    "verified": f"{KICK_BADGE_BASE}/verified.svg",
    "sub_gifter": f"{KICK_BADGE_BASE}/subGifter.svg",
}

# Matches [emote:ID:name] in Kick message content. The name is whatever the
# sender typed between the colon and the bracket, and it ends up in tooltips and
# the emote picker, so it is limited to characters that cannot form markup.
# Anything else is left in the message as plain text.
KICK_EMOTE_RE = re.compile(r"\[emote:(\d+):([\w\-:()!?+$]{1,100})\]")


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def pusher_ws_url(app_key: str, cluster: str) -> str:
    """Build the Pusher WebSocket URL for an app key and cluster."""
    return f"wss://ws-{cluster}.pusher.com/app/{app_key}{PUSHER_PARAMS}"


def parse_pusher_credentials(descriptor: Any) -> tuple[str, str] | None:
    """Extract (app_key, cluster) from a Kick realtime descriptor, or None if absent."""
    if not isinstance(descriptor, dict):
        return None
    data = descriptor.get("data")
    connections = data.get("connections") if isinstance(data, dict) else None
    if not isinstance(connections, list):
        return None
    for connection in connections:
        if not isinstance(connection, dict) or connection.get("provider") != "pusher":
            continue
        credentials = connection.get("credentials")
        if not isinstance(credentials, dict):
            continue
        app_key = credentials.get("app_key")
        cluster = credentials.get("cluster")
        if (
            isinstance(app_key, str)
            and isinstance(cluster, str)
            and PUSHER_KEY_RE.fullmatch(app_key)
            and PUSHER_CLUSTER_RE.fullmatch(cluster)
        ):
            return app_key, cluster
    return None


def pusher_handshake_error(data: Any) -> str | None:
    """Return why a Pusher handshake failed, or None if the connection was established."""
    if isinstance(data, dict):
        event = data.get("event")
        if event == "pusher:connection_established":
            return None
        error = data.get("data")
        if event == "pusher:error" and isinstance(error, dict):
            return f"Pusher error {error.get('code')}: {error.get('message')}"
    return f"unexpected Pusher handshake frame: {str(data)[:200]}"


class KickChatConnection(BaseChatConnection):
    """Kick chat connection via Pusher WebSocket.

    Connects to Kick's Pusher-based chat system, subscribes to the
    channel's chatroom, and receives/sends messages.
    """

    def __init__(
        self, kick_settings: KickSettings | None = None, parent: QObject | None = None
    ) -> None:
        super().__init__(parent)
        self._kick_settings = kick_settings
        self._auth_token = kick_settings.access_token if kick_settings else ""
        # Our username, for @mention detection. Seeded from the saved login so it
        # is known even when the lookup at connect time fails (expired token).
        self._nick = kick_settings.login_name if kick_settings else ""
        self._ws: aiohttp.ClientWebSocketResponse[bool] | None = None
        self._session: aiohttp.ClientSession | None = None
        self._chatroom_id: int | None = None
        self._broadcaster_user_id: int | None = None
        self._badge_url_map: dict[str, str] = {}  # badge_type -> image_url
        self._refresh_lock = asyncio.Lock()

    async def connect_to_channel(self, channel_id: str, **kwargs: object) -> None:
        """Connect to a Kick channel's chat.

        Args:
            channel_id: The channel slug (username).
            chatroom_id: Optional chatroom ID. If not provided, will be fetched.
        """
        self._should_stop = False
        chatroom_id_raw = kwargs.get("chatroom_id")
        self._chatroom_id = int(str(chatroom_id_raw)) if chatroom_id_raw is not None else None

        try:
            self._session = aiohttp.ClientSession()

            # The caller passes chatroom_id for live channels, but the channel
            # info is still needed once: it is the only source of the broadcaster's
            # user id (without which nothing can be sent) and the sub badge URLs.
            if not self._chatroom_id or not self._broadcaster_user_id:
                fetched_chatroom_id = await self._fetch_chatroom_id(channel_id)
                if not self._chatroom_id:
                    self._chatroom_id = fetched_chatroom_id
                if not self._chatroom_id:
                    self._emit_error(f"Could not find chatroom for {channel_id}")
                    return

            # Connect to Pusher WebSocket
            ws_url = await self._fetch_pusher_url()
            self._ws = await self._session.ws_connect(ws_url)

            # Pusher's first frame is connection_established. Anything else
            # (e.g. 4001 for a retired app key) means the socket is about to
            # close, so report it instead of claiming to be connected.
            msg = await self._ws.receive()
            if msg.type != aiohttp.WSMsgType.TEXT:
                self._emit_error(
                    f"Kick chat socket closed during handshake ({msg.type.name}: {msg.extra})"
                )
                return
            handshake_error = pusher_handshake_error(json.loads(msg.data))
            if handshake_error:
                self._emit_error(f"Kick chat handshake failed: {handshake_error}")
                return
            logger.debug(f"Kick Pusher connected for {channel_id}")

            # Subscribe to chatroom channel
            subscribe_data = {
                "event": "pusher:subscribe",
                "data": {
                    "auth": "",
                    "channel": f"chatrooms.{self._chatroom_id}.v2",
                },
            }
            await self._ws.send_str(json.dumps(subscribe_data))

            self._set_connected(channel_id)
            self._reset_backoff()  # Reset backoff on successful connection
            self._last_flush = time.monotonic()

            # Fetch our username for @mention detection
            await self._fetch_our_nick()

            # Message loop
            await self._read_loop()

        except Exception as e:
            if not self._should_stop:
                self._emit_error(f"Connection failed: {e}")
        finally:
            await self._cleanup()
            self._set_disconnected()

    async def disconnect(self) -> None:  # type: ignore[override]
        """Disconnect from the channel."""
        self._should_stop = True
        if self._ws and not self._ws.closed:
            await self._ws.close()

    async def send_message(self, text: str, reply_to_msg_id: str = "") -> bool:
        """Send a message to the connected Kick channel.

        Uses the official Kick public API with OAuth bearer token.
        Automatically refreshes the token on 401 and retries once.
        Handles 429 rate limiting and 5xx server errors with retry.
        Uses a lock to prevent concurrent token refresh races.
        """
        if not self._auth_token:
            self._emit_error(
                "Cannot send: not logged in to Kick. Log in under Preferences > Accounts."
            )
            return False

        if not self._broadcaster_user_id and self._session and self._channel_id:
            # The lookup at connect time failed; it may work now
            await self._fetch_chatroom_id(self._channel_id)
        if not self._broadcaster_user_id:
            self._emit_error("Cannot send: could not look up this channel on Kick. Try again.")
            return False

        result = await self._do_send(text, reply_to_msg_id)

        if result is True:
            return True

        if result is None:
            # 401 - try refreshing token under lock to prevent concurrent refreshes
            async with self._refresh_lock:
                if await self._refresh_auth_token():
                    retry = await self._do_send(text, reply_to_msg_id)
                    if retry is True:
                        return True
                    if retry is None:
                        self._emit_error("Send failed after token refresh (401)")
                    elif retry == "rate_limited":
                        self._emit_error("Rate limit reached. Wait a moment before sending again.")
                    elif retry == "server_error":
                        self._emit_error("Kick server error after token refresh")
                    return False
                else:
                    self._emit_error(
                        "Cannot send: your Kick login has expired. "
                        "Log in to Kick again under Preferences > Accounts."
                    )
                    return False

        if result == "rate_limited":
            self._emit_error("Rate limit reached. Wait a moment before sending again.")
            return False

        if result == "server_error":
            # Retry once after a short delay
            await asyncio.sleep(2)
            retry = await self._do_send(text, reply_to_msg_id)
            if retry is True:
                return True
            self._emit_error("Kick server error — please try again later.")
            return False

        # result is False (other error already emitted by _do_send)
        return False

    async def _do_send(self, text: str, reply_to_msg_id: str = "") -> bool | str | None:
        """Attempt to send a message.

        Returns:
            True/False for success/failure, None on 401 (needs refresh),
            "rate_limited" on 429, "server_error" on 5xx.
        """
        try:
            url = "https://api.kick.com/public/v1/chat"
            headers = {
                "Authorization": f"Bearer {self._auth_token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            }
            payload: dict[str, Any] = {
                "broadcaster_user_id": self._broadcaster_user_id,
                "content": text,
                "type": "user",
            }
            # Kick documents the field as reply_to_message_id, a UUID string
            # (docs.kick.com, POST /public/v1/chat). An id of any other shape
            # cannot be a Kick message, so send it as a normal message rather
            # than have the whole send rejected.
            if reply_to_msg_id:
                if _is_uuid(reply_to_msg_id):
                    payload["reply_to_message_id"] = reply_to_msg_id
                else:
                    logger.warning("Kick reply target is not a message UUID; sending without it")
            logger.debug(f"Kick send_message payload: {payload}")

            assert self._session is not None
            async with self._session.post(url, json=payload, headers=headers) as resp:
                if resp.status in (200, 201):
                    data = await resp.json()
                    is_sent = data.get("data", {}).get("is_sent", False)
                    if not is_sent:
                        logger.warning(f"Kick chat send returned is_sent=False: {data}")
                    return is_sent  # type: ignore[no-any-return]
                if resp.status == 401:
                    body = await resp.text()
                    logger.warning(f"Kick chat send got 401: {body}")
                    return None  # Signal to refresh and retry
                if resp.status == 429:
                    logger.warning("Kick chat send got 429 (rate limited)")
                    return "rate_limited"
                if resp.status >= 500:
                    body = await resp.text()
                    logger.warning(f"Kick chat send got {resp.status}: {body}")
                    return "server_error"
                body = await resp.text()
                logger.error(f"Kick chat send failed ({resp.status}): {body}")
                self._emit_error(f"Send failed ({resp.status})")
                return False
        except Exception as e:
            self._emit_error(f"Failed to send message: {e}")
            return False

    async def _refresh_auth_token(self) -> bool:
        """Refresh the OAuth access token using the refresh token.

        One refresh at a time across every Kick connection. Each has its own
        thread, and after a long sleep they all find the token expired
        together. Kick replaces the refresh token on use, so only the first
        of several posts of the same one can succeed; the others take the
        token that one stored.
        """
        if not self._kick_settings or not self._kick_settings.refresh_token:
            logger.warning("No refresh token available for Kick")
            return False

        while not _REFRESH_GUARD.acquire(blocking=False):
            await asyncio.sleep(0.05)
        try:
            token, at = _last_refresh
            current = self._kick_settings.access_token
            fresh = time.monotonic() - at < _REFRESH_REUSE_SECONDS
            if token and fresh and current == token and current != self._auth_token:
                # Another connection has just refreshed it: use that one
                self._auth_token = current
                return True
            return await self._post_token_refresh()
        finally:
            _REFRESH_GUARD.release()

    async def _post_token_refresh(self) -> bool:
        """Ask Kick for a new access token. Call with ``_REFRESH_GUARD`` held."""
        assert self._kick_settings is not None

        from ..auth.kick_auth import DEFAULT_KICK_CLIENT_ID, DEFAULT_KICK_CLIENT_SECRET

        client_id = self._kick_settings.client_id or DEFAULT_KICK_CLIENT_ID
        client_secret = self._kick_settings.client_secret or DEFAULT_KICK_CLIENT_SECRET

        data = {
            "grant_type": "refresh_token",
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": self._kick_settings.refresh_token,
        }

        try:
            assert self._session is not None
            async with self._session.post(
                f"{KICK_OAUTH_BASE}/oauth/token",
                data=data,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            ) as resp:
                if resp.status != 200:
                    body = await resp.text()
                    logger.error(f"Kick token refresh failed ({resp.status}): {body}")
                    return False

                token_data = await resp.json()
                new_token = token_data.get("access_token", "")
                if not new_token:
                    return False

                # Update local token and persist to settings
                global _last_refresh
                self._auth_token = new_token
                self._kick_settings.access_token = new_token
                _last_refresh = (new_token, time.monotonic())
                new_refresh = token_data.get("refresh_token")
                if new_refresh:
                    self._kick_settings.refresh_token = new_refresh
                logger.info("Kick token refreshed successfully")
                # Have the new tokens written to disk now. If Kick rotated the
                # refresh token, the saved one is already dead, and a crash before
                # the next unrelated save would lose the login.
                self.settings_changed.emit()
                return True
        except Exception as e:
            logger.error(f"Kick token refresh error: {e}")
            return False

    async def _fetch_pusher_url(self) -> str:
        """Ask Kick which Pusher app key and cluster to use, falling back to the known ones."""
        # Only offer pusher: if centrifugo is also offered, Kick picks it, and we can't speak it.
        body = {
            "client": {"id": str(uuid.uuid4()), "type": "web"},
            "capabilities": {"accepted_providers": [{"provider": "pusher"}]},
        }
        try:
            assert self._session is not None
            async with self._session.post(
                KICK_REALTIME_URL,
                json=body,
                headers={"Accept": "application/json"},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status == 200:
                    credentials = parse_pusher_credentials(await resp.json())
                    if credentials:
                        return pusher_ws_url(*credentials)
                logger.warning(
                    f"Kick realtime descriptor had no usable Pusher credentials "
                    f"(status={resp.status}); using built-in key"
                )
        except Exception as e:
            logger.warning(f"Kick realtime descriptor fetch failed: {e}; using built-in key")
        return pusher_ws_url(PUSHER_APP_KEY, PUSHER_CLUSTER)

    async def _fetch_chatroom_id(self, channel_id: str) -> int | None:
        """Fetch the chatroom ID and badge URLs for a channel from the Kick API."""
        try:
            url = f"{KICK_API_BASE}/channels/{channel_id}"
            headers = {
                "Accept": "application/json",
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
            }
            assert self._session is not None
            async with self._session.get(
                url, headers=headers, timeout=aiohttp.ClientTimeout(total=10)
            ) as resp:
                if resp.status != 200:
                    logger.debug(f"Kick channel info for {channel_id}: status={resp.status}")
                    return None
                data = await resp.json()

                # Store broadcaster user ID for sending messages
                self._broadcaster_user_id = data.get("user_id")
                logger.debug(
                    f"Kick channel {channel_id}: broadcaster_user_id={self._broadcaster_user_id}"
                )

                # Extract subscriber badge URLs
                for badge in data.get("subscriber_badges", []):
                    months = badge.get("months", 0)
                    badge_img = badge.get("badge_image", {})
                    src = badge_img.get("src", "")
                    if src:
                        self._badge_url_map[f"subscriber/{months}"] = src
                        # Also map generic "subscriber" to the first badge
                        if "subscriber" not in self._badge_url_map:
                            self._badge_url_map["subscriber"] = src

                chatroom = data.get("chatroom", {})
                return chatroom.get("id")  # type: ignore[no-any-return]
        except Exception as e:
            logger.debug(f"Failed to fetch chatroom_id for {channel_id}: {e}")
            return None

    async def _fetch_our_nick(self) -> None:
        """Fetch the authenticated user's username from Kick API for @mention detection."""
        if not self._auth_token or not self._session:
            return
        try:
            status = await self._request_our_nick()
            if status == 401:
                # Access token expired. Refresh it now rather than on the first
                # send, so the name is known for the whole session.
                async with self._refresh_lock:
                    refreshed = await self._refresh_auth_token()
                if refreshed:
                    status = await self._request_our_nick()
            if status != 200:
                logger.debug(f"Kick user info fetch failed (status={status})")
        except Exception as e:
            logger.debug(f"Failed to fetch Kick user info: {e}")

    async def _request_our_nick(self) -> int:
        """Ask Kick who the token belongs to; returns the HTTP status."""
        assert self._session is not None
        headers = {
            "Authorization": f"Bearer {self._auth_token}",
            "Accept": "application/json",
        }
        async with self._session.get(
            "https://api.kick.com/public/v1/users",
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            if resp.status == 200:
                data = await resp.json()
                # Public API returns {"data": [{"user_id": ..., "name": ..., ...}]}
                users = data.get("data", [])
                if users:
                    username = users[0].get("name", "")
                    if username:
                        self._nick = username
                        logger.info(f"Kick authenticated as: {username}")
            return int(resp.status)

    async def _read_loop(self) -> None:
        """Main read loop for incoming Pusher messages."""
        assert self._ws is not None
        frames = self._ws.__aiter__()
        while True:
            msg = await self._next_frame(frames, self._send_keepalive_ping)
            if msg is None or self._should_stop:
                break

            if msg.type == aiohttp.WSMsgType.TEXT:
                try:
                    data = json.loads(msg.data)
                    await self._handle_pusher_event(data)
                except json.JSONDecodeError:
                    pass

                # Flush batched messages
                if self._should_flush_batch():
                    self._flush_batch()

            elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                break

        self._flush_batch()

    async def _send_keepalive_ping(self) -> None:
        """Ask Pusher for a pong; any reply shows the socket is still alive.

        Pusher never pings on its own: its protocol leaves that to the client.
        """
        if self._ws and not self._ws.closed:
            await self._ws.send_str(json.dumps({"event": "pusher:ping", "data": {}}))

    async def _handle_pusher_event(self, data: dict[str, Any]) -> None:
        """Handle a Pusher WebSocket event."""
        event = data.get("event", "")
        event_data_str = data.get("data", "")

        # Parse event data (Pusher wraps JSON as string)
        if isinstance(event_data_str, str) and event_data_str:
            try:
                event_data = json.loads(event_data_str)
            except json.JSONDecodeError:
                event_data = {}
        else:
            event_data = event_data_str if isinstance(event_data_str, dict) else {}

        if event == "App\\Events\\ChatMessageEvent":
            self._handle_chat_message(event_data)
        elif event == "App\\Events\\MessageDeletedEvent":
            self._handle_message_deleted(event_data)
        elif event == "App\\Events\\UserBannedEvent":
            self._handle_user_banned(event_data)
        elif event == "pusher:ping":
            # Respond to Pusher ping
            if self._ws and not self._ws.closed:
                await self._ws.send_str(json.dumps({"event": "pusher:pong", "data": ""}))

    def _handle_chat_message(self, data: dict[str, Any]) -> None:
        """Handle a chat message event."""
        sender = data.get("sender", {})
        user_id = str(sender.get("id", ""))
        username = sender.get("slug", sender.get("username", ""))
        display_name = sender.get("username", username)

        # Parse badges
        badges_data = data.get("sender", {}).get("identity", {}).get("badges", [])
        badges = []
        for badge_data in badges_data:
            badge_type = badge_data.get("type", "")
            # Try image from event data, then fetched channel map, then static map
            image_url = (
                badge_data.get("image", {}).get("src", "")
                or self._badge_url_map.get(badge_type, "")
                or KICK_SYSTEM_BADGES.get(badge_type, "")
            )
            badge_name = badge_data.get("text", badge_type.replace("_", " ").title())
            badges.append(
                ChatBadge(
                    id=badge_type,
                    name=badge_name,
                    image_url=image_url,
                )
            )

        # Parse color
        color = sender.get("identity", {}).get("color", None)

        user = ChatUser(
            id=user_id,
            name=username,
            display_name=display_name,
            platform=StreamPlatform.KICK,
            color=color,
            badges=badges,
        )

        # Parse timestamp
        created_at = data.get("created_at")
        if created_at:
            try:
                timestamp = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
            except (ValueError, AttributeError):
                timestamp = datetime.now(timezone.utc)
        else:
            timestamp = datetime.now(timezone.utc)

        # Parse emotes from content: [emote:ID:name] → rendered emote
        raw_content = data.get("content", "")
        emote_positions: list[tuple[int, int, ChatEmote]] = []
        text_parts: list[str] = []
        last_end = 0

        for match in KICK_EMOTE_RE.finditer(raw_content):
            emote_id = match.group(1)
            emote_name = match.group(2)
            # Add text before this emote
            text_parts.append(raw_content[last_end : match.start()])
            start = len("".join(text_parts))
            text_parts.append(emote_name)
            end = start + len(emote_name)
            emote = ChatEmote(
                id=emote_id,
                name=emote_name,
                url_template=KICK_EMOTE_URL.format(id=emote_id),
                provider="kick",
                image_set=ImageSet(
                    {
                        scale: ImageSpec(
                            scale=scale,
                            key=f"emote:kick:{emote_id}@{scale}x",
                            url=KICK_EMOTE_URL.format(id=emote_id),
                        )
                        for scale in (1, 2, 3)
                    }
                ),
            )
            emote_positions.append((start, end, emote))
            last_end = match.end()

        text_parts.append(raw_content[last_end:])
        text = "".join(text_parts)

        # Parse reply context from metadata
        reply_parent_msg_id = ""
        reply_parent_display_name = ""
        reply_parent_text = ""
        metadata = data.get("metadata", {})
        if metadata:
            original_message = metadata.get("original_message", {})
            reply_parent_msg_id = str(original_message.get("id", "")) if original_message else ""
            original_sender = metadata.get("original_sender", {})
            if original_sender:
                reply_parent_display_name = original_sender.get("username", "")
            reply_parent_text = original_message.get("content", "")

        message = ChatMessage(
            id=str(data.get("id", uuid.uuid4())),
            user=user,
            text=text,
            timestamp=timestamp,
            platform=StreamPlatform.KICK,
            emote_positions=emote_positions,
            reply_parent_msg_id=reply_parent_msg_id,
            reply_parent_display_name=reply_parent_display_name,
            reply_parent_text=reply_parent_text,
        )

        self._message_batch.append(message)

    def _handle_message_deleted(self, data: dict[str, Any]) -> None:
        """Handle a message deletion event."""
        event = ModerationEvent(
            type="delete",
            target_message_id=str(data.get("message", {}).get("id", "")),
        )
        self._emit_moderation(event)

    def _handle_user_banned(self, data: dict[str, Any]) -> None:
        """Handle a user ban event."""
        user = data.get("user", {})
        banned_user = data.get("banned_user", user)
        duration = data.get("duration")

        event = ModerationEvent(
            type="timeout" if duration else "ban",
            target_user_id=str(banned_user.get("id", "")),
            duration=int(duration) if duration else None,
        )
        self._emit_moderation(event)

    async def _cleanup(self) -> None:
        """Clean up WebSocket and session."""
        if self._ws and not self._ws.closed:
            try:
                await asyncio.wait_for(self._ws.close(), timeout=WS_CLOSE_TIMEOUT)
            except asyncio.TimeoutError:
                pass  # aiohttp drops the transport when close() is cancelled
        self._ws = None
        if self._session and not self._session.closed:
            await self._session.close()
        self._session = None
