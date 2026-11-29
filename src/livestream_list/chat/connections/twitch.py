"""Twitch IRC chat connection over WebSocket."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import re
import time
import uuid
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any

import aiohttp
from PySide6.QtCore import QObject

from ...core.models import StreamPlatform
from ..emotes.image import ImageSet, ImageSpec
from ..models import ChatBadge, ChatEmote, ChatMessage, ChatRoomState, ChatUser, ModerationEvent
from .base import WS_CLOSE_TIMEOUT, BaseChatConnection

logger = logging.getLogger(__name__)

TWITCH_IRC_WS_URL = "wss://irc-ws.chat.twitch.tv:443"

# IRC capabilities to request
IRC_CAPS = [
    "twitch.tv/membership",
    "twitch.tv/tags",
    "twitch.tv/commands",
]

# Longest to wait after JOIN for the server to finish describing the session
INITIAL_STATE_TIMEOUT = 5.0  # seconds
RECENT_MESSAGES_LIMIT = 50
# Ids of recently seen messages, so history fetched on a reconnect (or a message
# that arrives both in the history and live, just after JOIN) is not shown twice.
SEEN_MESSAGE_IDS_LIMIT = 1000

# IRCv3 tag-value escapes. Decoded in a single pass: chained str.replace() calls
# mis-read an escaped backslash followed by s, n, r or ":" (an escaped backslash
# then "s" is a backslash and an "s", not a space).
_TAG_ESCAPES = {":": ";", "s": " ", "\\": "\\", "r": "\r", "n": "\n"}
_TAG_ESCAPE_RE = re.compile(r"\\(.?)", re.DOTALL)

# An IRC frame is one line. Anything after a line break in an outgoing message
# would reach Twitch as a separate raw command sent under the user's login.
_LINE_BREAKS_RE = re.compile("[\r\n\u2028\u2029]+")
# The reply id is written into the tag section of the frame, where a space or
# ";" would end the tag, so only pass on ids shaped like Twitch's (UUIDs).
_REPLY_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")

# NOTICE msg-ids that mean "what you just sent did not go out". Mode changes
# (slow_on, subs_off, ...) are also NOTICEs, but ROOMSTATE already covers them.
_REJECTION_NOTICE_PREFIX = "msg_"
_REJECTION_NOTICE_IDS = frozenset({"unrecognized_cmd", "no_permission", "unavailable_command"})

NOT_CONNECTED_ERROR = "Cannot send: chat is not connected."
NOT_LOGGED_IN_ERROR = "Cannot send: not logged in to Twitch."
MISSING_SCOPE_ERROR = (
    "Cannot send: this Twitch login may not send chat messages. "
    "Log in to Twitch again under Preferences > Accounts."
)
LOGIN_EXPIRED_ERROR = (
    "Cannot send: your Twitch login is no longer valid. "
    "Log in to Twitch again under Preferences > Accounts."
)
LOGIN_UNVERIFIED_ERROR = "Cannot send: Twitch login could not be verified. Reconnecting to retry."


class TokenCheckUnavailableError(Exception):
    """The token could not be checked (network error or Twitch outage).

    This says nothing about whether the token is valid, so it must not be
    treated like a rejection.
    """


def unescape_irc_tag_value(value: str) -> str:
    """Decode the escapes of an IRCv3 tag value in one pass."""
    if "\\" not in value:
        return value
    return _TAG_ESCAPE_RE.sub(lambda m: _TAG_ESCAPES.get(m.group(1), m.group(1)), value)


def sanitize_irc_text(text: str) -> str:
    """Collapse line breaks in outgoing text so it stays a single IRC line."""
    return _LINE_BREAKS_RE.sub(" ", text).strip()


def _tag_int(tags: dict[str, str], key: str, default: int) -> int:
    try:
        return int(tags[key])
    except (KeyError, ValueError):
        return default


def parse_irc_tags(tag_string: str) -> dict[str, str]:
    """Parse IRC tags string into a dictionary.

    Tags format: @key1=value1;key2=value2;...
    """
    tags: dict[str, str] = {}
    if not tag_string:
        return tags

    # Remove leading '@' if present
    if tag_string.startswith("@"):
        tag_string = tag_string[1:]

    for pair in tag_string.split(";"):
        if "=" in pair:
            key, value = pair.split("=", 1)
            tags[key] = unescape_irc_tag_value(value)
        else:
            tags[pair] = ""

    return tags


def parse_irc_message(raw: str) -> dict[str, Any]:
    """Parse a raw IRC message into components.

    Returns dict with keys: tags, prefix, command, params, trailing
    """
    result: dict[str, Any] = {"tags": {}, "prefix": "", "command": "", "params": [], "trailing": ""}

    pos = 0

    # Parse tags
    if raw.startswith("@"):
        space_idx = raw.find(" ")
        if space_idx < 0:
            return result
        result["tags"] = parse_irc_tags(raw[:space_idx])
        pos = space_idx + 1

    if pos >= len(raw):
        return result

    # Parse prefix
    if raw[pos] == ":":
        space_idx = raw.find(" ", pos)
        if space_idx < 0:
            return result
        result["prefix"] = raw[pos + 1 : space_idx]
        pos = space_idx + 1

    # Parse command and params
    trailing_idx = raw.find(" :", pos)
    if trailing_idx >= 0:
        result["trailing"] = raw[trailing_idx + 2 :]
        remaining = raw[pos:trailing_idx]
    else:
        remaining = raw[pos:]

    parts = remaining.split(" ")
    result["command"] = parts[0]
    result["params"] = parts[1:] if len(parts) > 1 else []

    return result


def parse_emote_positions(emotes_tag: str) -> list[tuple[int, int, ChatEmote]]:
    """Parse Twitch emote positions from IRC tags.

    Format: emote_id:start-end,start-end/emote_id:start-end
    """
    positions: list[tuple[int, int, ChatEmote]] = []
    if not emotes_tag:
        return positions

    for emote_section in emotes_tag.split("/"):
        if ":" not in emote_section:
            continue
        emote_id, ranges = emote_section.split(":", 1)
        specs: dict[int, ImageSpec] = {}
        for scale in (1, 2, 3):
            animated_url = (
                f"https://static-cdn.jtvnw.net/emoticons/v2/{emote_id}/animated/dark/{scale}.0"
            )
            static_url = (
                f"https://static-cdn.jtvnw.net/emoticons/v2/{emote_id}/static/dark/{scale}.0"
            )
            key = f"emote:twitch:{emote_id}@{scale}x"
            specs[scale] = ImageSpec(
                scale=scale,
                key=key,
                url=animated_url,
                fallback_url=static_url,
                animated=True,
            )
        emote = ChatEmote(
            id=emote_id,
            name="",  # Will be filled from message text
            url_template=specs[2].url,
            provider="twitch",
            image_set=ImageSet(specs),
        )
        for range_str in ranges.split(","):
            if "-" in range_str:
                start_str, end_str = range_str.split("-", 1)
                try:
                    start = int(start_str)
                    end = int(end_str) + 1  # Twitch uses inclusive end
                    positions.append((start, end, emote))
                except ValueError:
                    pass

    return sorted(positions, key=lambda x: x[0])


def parse_badges(badges_tag: str) -> list[ChatBadge]:
    """Parse Twitch badges from IRC tags.

    Format: badge_name/version,badge_name/version
    The image_url is left empty here; the ChatManager resolves correct URLs
    from the Twitch badge API response.
    """
    badges: list[ChatBadge] = []
    if not badges_tag:
        return badges

    for badge_str in badges_tag.split(","):
        if "/" in badge_str:
            name, version = badge_str.split("/", 1)
            badges.append(
                ChatBadge(
                    id=f"{name}/{version}",
                    name=name,
                    image_url="",
                )
            )

    return badges


class TwitchChatConnection(BaseChatConnection):
    """Twitch IRC chat connection over WebSocket.

    Connects to Twitch's IRC WebSocket endpoint, authenticates with OAuth,
    and receives/sends chat messages.
    """

    def __init__(self, oauth_token: str = "", parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._oauth_token = oauth_token
        self._nick = ""  # Set during auth (lowercase for IRC)
        self._display_name = ""  # Display name with proper case (for local echo)
        self._ws: aiohttp.ClientWebSocketResponse[bool] | None = None
        self._session: aiohttp.ClientSession | None = None
        self._auth_failed = False
        self._can_send = False  # Set True only if token has chat:edit scope
        # Shown to the user when they try to send while _can_send is False
        self._cannot_send_reason = MISSING_SCOPE_ERROR if oauth_token else NOT_LOGGED_IN_ERROR
        self._validated_login = ""  # Login the token last validated as
        # True while reading anonymously only because the token could not be checked
        self._login_unverified = False
        self._room_state = ChatRoomState()
        self._seen_message_ids: OrderedDict[str, None] = OrderedDict()
        self._user_badges: list[ChatBadge] = []  # Our badges from USERSTATE
        self._user_color: str | None = None  # Our color from USERSTATE/GLOBALUSERSTATE

    async def connect_to_channel(self, channel_id: str, **kwargs: object) -> None:
        """Connect to a Twitch channel's chat via IRC WebSocket."""
        self._should_stop = False
        self._auth_failed = False
        channel = channel_id.lower()

        try:
            await self._connect_with_auth(channel, channel_id)

            # If auth failed, reconnect anonymously for read-only
            if self._auth_failed:
                logger.warning(f"Twitch auth failed for #{channel}, reconnecting anonymously")
                await self._cleanup()
                self._auth_failed = False
                self._should_stop = False
                self._drop_token()  # Disable sending
                await self._connect_with_auth(channel, channel_id)

                # If anonymous also failed, stop reconnecting entirely
                if self._auth_failed:
                    self._should_reconnect = False

        except Exception as e:
            if not self._should_stop:
                self._emit_error(f"Connection failed: {e}")
        finally:
            await self._cleanup()
            self._set_disconnected()

    def _drop_token(self) -> None:
        """Forget a token Twitch rejected: this connection is read-only from now on."""
        self._oauth_token = ""
        self._can_send = False
        self._cannot_send_reason = LOGIN_EXPIRED_ERROR
        self._login_unverified = False

    async def _validate_token(self) -> str | None:
        """Validate OAuth token and return the login name, or None if Twitch rejected it.

        Also sets self._can_send based on whether chat:edit scope is present.

        Raises:
            TokenCheckUnavailableError: the check itself failed, so the token may be fine.
        """
        if not self._oauth_token:
            return None
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    "https://id.twitch.tv/oauth2/validate",
                    headers={"Authorization": f"OAuth {self._oauth_token}"},
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp:
                    status = resp.status
                    data = await resp.json() if status == 200 else {}
        except Exception as e:
            raise TokenCheckUnavailableError(str(e) or type(e).__name__) from e

        if status == 401:
            logger.warning("Twitch token validation failed (status=401)")
            return None
        login: str = data.get("login", "") if isinstance(data, dict) else ""
        if status != 200 or not login:
            raise TokenCheckUnavailableError(f"status={status}")

        scopes: list[str] = data.get("scopes", [])
        self._can_send = "chat:edit" in scopes
        self._cannot_send_reason = MISSING_SCOPE_ERROR
        self._validated_login = login
        logger.info(
            f"Twitch token validated: {login} (scopes: {scopes}, can_send: {self._can_send})"
        )
        return login

    async def _resolve_login(self) -> str:
        """Return the login to authenticate as, or "" to connect anonymously."""
        self._login_unverified = False
        if not self._oauth_token:
            return ""
        try:
            login = await self._validate_token()
        except TokenCheckUnavailableError as e:
            if self._validated_login:
                # Checked on an earlier connect. Twitch's IRC login is the judge of
                # whether the token still works: a rejection there falls back to
                # anonymous in connect_to_channel().
                logger.warning(
                    f"Twitch token validation unavailable ({e}); "
                    f"continuing as {self._validated_login}"
                )
                return self._validated_login
            # Never validated, so the login name and scopes are unknown. Read
            # anonymously for now but keep the token: dropping it here would leave
            # the tab read-only for good because of one failed HTTP request.
            logger.warning(f"Twitch token validation unavailable ({e}); reading anonymously")
            self._can_send = False
            self._cannot_send_reason = LOGIN_UNVERIFIED_ERROR
            self._login_unverified = True
            return ""
        if not login:
            self._drop_token()
            return ""
        return login

    async def _connect_with_auth(self, channel: str, channel_id: str) -> None:
        """Establish IRC connection with current auth state."""
        self._session = aiohttp.ClientSession()
        self._ws = await self._session.ws_connect(TWITCH_IRC_WS_URL)

        # Request capabilities
        for cap in IRC_CAPS:
            await self._ws.send_str(f"CAP REQ :{cap}")

        # Authenticate: validate token to get username, fall back to anonymous
        login = await self._resolve_login()
        if login:
            await self._ws.send_str(f"PASS oauth:{self._oauth_token}")
            self._nick = login
        else:
            self._nick = f"justinfan{int(time.time()) % 100000}"

        logger.info(f"Twitch IRC: connecting as {self._nick} to #{channel}")
        await self._ws.send_str(f"NICK {self._nick}")

        # Join channel
        await self._ws.send_str(f"JOIN #{channel}")

        # Process initial server messages (GLOBALUSERSTATE, USERSTATE, ROOMSTATE,
        # NAMES, etc.) before marking connected so that _user_badges is populated
        # for the first local-echo message the user sends.
        await self._drain_initial_state(authenticated=bool(login))

        self._set_connected(channel_id)
        self._reset_backoff()  # Reset backoff on successful connection
        self._last_flush = time.monotonic()

        # Load recent chat history before starting the live message loop
        await self._load_recent_messages(channel)

        # Message loop
        await self._read_loop()

    async def _load_recent_messages(self, channel: str) -> None:
        """Fetch recent chat history from the recent-messages API."""
        url = f"https://recent-messages.robotty.de/api/v2/recent-messages/{channel}?limit=50&hideModeratedMessages=true"
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                    if resp.status != 200:
                        return
                    data = await resp.json()

            raw_messages = data.get("messages", []) if isinstance(data, dict) else []
            if not isinstance(raw_messages, list) or not raw_messages:
                return

            # These lines come from a third-party service, not from Twitch, so
            # they get less trust than the live socket: only chat messages for
            # this channel, and none of the tags that drive the paid Hype Chat
            # banner, which the service could otherwise raise for free.
            for raw in raw_messages[-RECENT_MESSAGES_LIMIT:]:
                if not isinstance(raw, str):
                    continue
                parsed = parse_irc_message(raw)
                if parsed["command"] != "PRIVMSG" or parsed["params"][:1] != [f"#{channel}"]:
                    continue
                parsed["tags"] = {
                    key: value
                    for key, value in parsed["tags"].items()
                    if not key.startswith("pinned-chat-")
                }
                self._handle_privmsg(parsed)

            if self._message_batch:
                logger.info(f"Loaded {len(self._message_batch)} recent messages for #{channel}")
                self._flush_batch()

        except Exception as e:
            logger.debug(f"Failed to load recent messages for #{channel}: {e}")

    async def disconnect(self) -> None:  # type: ignore[override]
        """Disconnect from the channel."""
        self._should_stop = True
        await self._cleanup()

    async def send_message(self, text: str, reply_to_msg_id: str = "") -> bool:
        """Send a message to the connected channel."""
        if not self._ws or self._ws.closed or not self._channel_id:
            self._emit_error(NOT_CONNECTED_ERROR)
            return False

        if not self._can_send:
            self._emit_error(self._cannot_send_reason)
            if self._login_unverified:
                # Drop the anonymous session so the worker reconnects and the
                # token gets checked again.
                await self._ws.close()
            return False

        text = sanitize_irc_text(text)
        if not text:
            self._emit_error("Cannot send an empty message.")
            return False

        try:
            if reply_to_msg_id and _REPLY_ID_RE.fullmatch(reply_to_msg_id):
                await self._ws.send_str(
                    f"@reply-parent-msg-id={reply_to_msg_id} PRIVMSG #{self._channel_id} :{text}"
                )
            else:
                await self._ws.send_str(f"PRIVMSG #{self._channel_id} :{text}")
            return True
        except Exception as e:
            self._emit_error(f"Failed to send message: {e}")
            return False

    async def _drain_initial_state(self, authenticated: bool = True) -> None:
        """Read WebSocket messages until the join has settled (or timeout).

        After JOIN, the server sends GLOBALUSERSTATE, NAMES, ROOMSTATE, and
        USERSTATE.  We need USERSTATE to populate ``_user_badges`` so that the
        first local-echo message the user sends includes all badges (VIP, sub,
        bits, etc.).

        An anonymous session is never sent USERSTATE, so waiting for it cost a
        fixed 5 seconds on every connect. There the join is settled once
        ROOMSTATE or the end of NAMES (366) has arrived.
        """
        assert self._ws is not None
        settled_by = ("USERSTATE",) if authenticated else ("ROOMSTATE", "366")
        deadline = time.monotonic() + INITIAL_STATE_TIMEOUT
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                msg = await asyncio.wait_for(self._ws.receive(), timeout=remaining)
            except asyncio.TimeoutError:
                break
            if msg.type == aiohttp.WSMsgType.TEXT:
                settled = False
                for line in msg.data.split("\r\n"):
                    if line:
                        await self._handle_message(line)
                        if parse_irc_message(line)["command"] in settled_by:
                            settled = True
                if settled:
                    # Flush any messages batched during the drain
                    self._flush_batch()
                    return
            elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                break
        # Flush any messages batched during the drain even on timeout
        self._flush_batch()

    async def _read_loop(self) -> None:
        """Main read loop for incoming IRC messages."""
        msg_count = 0
        assert self._ws is not None
        frames = self._ws.__aiter__()
        while True:
            msg = await self._next_frame(frames, self._send_keepalive_ping)
            if msg is None or self._should_stop:
                break

            if msg.type == aiohttp.WSMsgType.TEXT:
                msg_count += 1
                if msg_count <= 3:
                    logger.info(f"Twitch IRC raw [{msg_count}]: {msg.data[:200]}")
                for line in msg.data.split("\r\n"):
                    if line:
                        await self._handle_message(line)

                # Flush batched messages if threshold reached
                if self._should_flush_batch():
                    self._flush_batch()

            elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                break

        # Flush remaining messages
        self._flush_batch()

    async def _send_keepalive_ping(self) -> None:
        """Ask Twitch for a PONG; any reply shows the socket is still alive."""
        if self._ws and not self._ws.closed:
            await self._ws.send_str("PING :keepalive")

    async def _handle_message(self, raw: str) -> None:
        """Handle a single IRC message."""
        # Handle PING
        if raw.startswith("PING"):
            if self._ws and not self._ws.closed:
                await self._ws.send_str(f"PONG {raw[5:]}")
            return

        parsed = parse_irc_message(raw)
        command = parsed["command"]

        if command == "PRIVMSG":
            self._handle_privmsg(parsed)
        elif command == "CLEARCHAT":
            self._handle_clearchat(parsed)
        elif command == "CLEARMSG":
            self._handle_clearmsg(parsed)
        elif command == "USERSTATE":
            # Sent on channel join and after sending a message - capture our badges/color
            tags = parsed["tags"]
            badges_tag = tags.get("badges", "")
            if badges_tag:
                self._user_badges = parse_badges(badges_tag)
            color = tags.get("color", "")
            if color:
                self._user_color = color
            display_name = tags.get("display-name", "")
            if display_name:
                self._display_name = display_name
        elif command == "GLOBALUSERSTATE":
            # Update our nick and display name from server response
            tags = parsed["tags"]
            display_name = tags.get("display-name", "")
            if display_name:
                self._nick = display_name.lower()
                self._display_name = display_name  # Preserve case for local echo
            color = tags.get("color", "")
            if color:
                self._user_color = color
            badges_tag = tags.get("badges", "")
            if badges_tag:
                self._user_badges = parse_badges(badges_tag)
        elif command == "NOTICE":
            text = parsed.get("trailing", "")
            if "Login" in text and ("unsuccessful" in text or "failed" in text):
                logger.warning(f"Twitch IRC: auth failed: {text}")
                self._auth_failed = True
                self._should_stop = True  # Break out of _read_loop
            else:
                # Twitch answers a message it will not deliver (slow mode, duplicate,
                # followers-only, banned, ...) with a NOTICE and nothing else. The
                # local echo already shows the message as sent, so say otherwise.
                msg_id = parsed["tags"].get("msg-id", "")
                if msg_id.startswith(_REJECTION_NOTICE_PREFIX) or msg_id in _REJECTION_NOTICE_IDS:
                    self._emit_error(text or f"Message not sent ({msg_id})")
        elif command == "ROOMSTATE":
            self._handle_roomstate(parsed)
        elif command == "USERNOTICE":
            self._handle_usernotice(parsed)

    def _handle_privmsg(self, parsed: dict[str, Any]) -> None:
        """Handle a PRIVMSG (chat message)."""
        tags = parsed["tags"]
        text = parsed["trailing"]

        # Fallback: single-word messages may omit the ":" trailing prefix
        # e.g. "PRIVMSG #channel word" instead of "PRIVMSG #channel :word"
        if not text and len(parsed["params"]) > 1:
            text = parsed["params"][-1]

        # Check for /me action
        is_action = False
        if text.startswith("\x01ACTION ") and text.endswith("\x01"):
            is_action = True
            text = text[8:-1]

        # Parse user info
        user_id = tags.get("user-id", "")
        display_name = tags.get("display-name", "")
        username = parsed["prefix"].split("!")[0] if "!" in parsed["prefix"] else ""

        # Skip our own messages — we already create a local echo in ChatManager.send_message()
        if self._nick and username == self._nick:
            return

        if self._already_seen(tags.get("id", "")):
            return

        color = tags.get("color", None)
        badges = parse_badges(tags.get("badges", ""))

        # Enrich prediction badge tooltips with outcome color
        for badge in badges:
            if badge.name == "predictions":
                # Version format: "blue-1", "pink-2", etc.
                parts = badge.id.split("/")
                if len(parts) == 2:
                    color_name = parts[1].rsplit("-", 1)[0]
                    badge.title = f"Predicted: {color_name.title()}"

        user = ChatUser(
            id=user_id,
            name=username,
            display_name=display_name or username,
            platform=StreamPlatform.TWITCH,
            color=color if color else None,
            badges=badges,
        )

        # Parse emote positions
        emote_positions = parse_emote_positions(tags.get("emotes", ""))

        # Fill emote names from message text
        for i, (start, end, emote) in enumerate(emote_positions):
            if start < len(text) and end <= len(text):
                emote.name = text[start:end]

        # Parse timestamp
        tmi_sent = tags.get("tmi-sent-ts", "")
        if tmi_sent:
            try:
                timestamp = datetime.fromtimestamp(int(tmi_sent) / 1000, tz=timezone.utc)
            except (ValueError, OSError):
                timestamp = datetime.now(timezone.utc)
        else:
            timestamp = datetime.now(timezone.utc)

        # Hype Chat (paid pinned message) detection
        is_hype_chat = False
        hype_chat_amount = ""
        hype_chat_currency = ""
        hype_chat_level = ""
        if tags.get("pinned-chat-paid-amount"):
            is_hype_chat = True
            raw_amount = tags.get("pinned-chat-paid-amount", "0")
            exponent = int(tags.get("pinned-chat-paid-exponent", "0"))
            hype_chat_currency = tags.get("pinned-chat-paid-currency", "USD")
            hype_chat_level = tags.get("pinned-chat-paid-level", "ONE")
            # Convert raw amount using exponent (e.g., 500 with exp 2 = 5.00)
            if exponent > 0:
                hype_chat_amount = f"{int(raw_amount) / (10**exponent):.{exponent}f}"
            else:
                hype_chat_amount = raw_amount

        # Parse reply context
        reply_parent_msg_id = tags.get("reply-parent-msg-id", "")
        reply_parent_display_name = tags.get("reply-parent-display-name", "")
        reply_parent_text = tags.get("reply-parent-msg-body", "")

        message = ChatMessage(
            id=tags.get("id", str(uuid.uuid4())),
            user=user,
            text=text,
            timestamp=timestamp,
            platform=StreamPlatform.TWITCH,
            emote_positions=emote_positions,
            is_action=is_action,
            is_first_message=tags.get("first-msg", "0") == "1",
            is_hype_chat=is_hype_chat,
            hype_chat_amount=hype_chat_amount,
            hype_chat_currency=hype_chat_currency,
            hype_chat_level=hype_chat_level,
            reply_parent_msg_id=reply_parent_msg_id,
            reply_parent_display_name=reply_parent_display_name,
            reply_parent_text=reply_parent_text,
        )

        self._message_batch.append(message)

    def _already_seen(self, message_id: str) -> bool:
        """Record a message id, returning True if it was delivered before."""
        if not message_id:
            return False
        if message_id in self._seen_message_ids:
            return True
        self._seen_message_ids[message_id] = None
        if len(self._seen_message_ids) > SEEN_MESSAGE_IDS_LIMIT:
            self._seen_message_ids.popitem(last=False)
        return False

    def _handle_clearchat(self, parsed: dict[str, Any]) -> None:
        """Handle CLEARCHAT (ban/timeout or chat clear)."""
        tags = parsed["tags"]
        target_user = parsed["trailing"]  # Username being banned/timed out

        if target_user:
            duration = tags.get("ban-duration")
            event_type = "timeout" if duration else "ban"
            event = ModerationEvent(
                type=event_type,
                target_user_id=tags.get("target-user-id", ""),
                duration=int(duration) if duration else None,
            )
        else:
            # Full chat clear
            event = ModerationEvent(type="clear")

        self._emit_moderation(event)

    def _handle_clearmsg(self, parsed: dict[str, Any]) -> None:
        """Handle CLEARMSG (single message deletion)."""
        tags = parsed["tags"]
        event = ModerationEvent(
            type="delete",
            target_message_id=tags.get("target-msg-id", ""),
            target_user_id=tags.get("login", ""),
        )
        self._emit_moderation(event)

    def _handle_roomstate(self, parsed: dict[str, Any]) -> None:
        """Handle ROOMSTATE (chat mode changes)."""
        tags = parsed["tags"]
        # Emit broadcaster ID from room-id tag (present on initial join)
        room_id = tags.get("room-id", "")
        if room_id:
            self.broadcaster_id_resolved.emit(room_id)
        # Only the join carries every mode. A later ROOMSTATE has just the tag
        # that changed, so overlay it on what is already known: building a fresh
        # state from defaults switched every other mode off in the UI.
        changes: dict[str, Any] = {}
        if "slow" in tags:
            changes["slow"] = _tag_int(tags, "slow", 0)
        if "subs-only" in tags:
            changes["subs_only"] = tags["subs-only"] == "1"
        if "emote-only" in tags:
            changes["emote_only"] = tags["emote-only"] == "1"
        if "followers-only" in tags:
            changes["followers_only"] = _tag_int(tags, "followers-only", -1)
        if "r9k" in tags:
            changes["r9k"] = tags["r9k"] == "1"
        # replace() makes a new object each time: listeners keep the one they got
        self._room_state = dataclasses.replace(self._room_state, **changes)
        self._emit_room_state(self._room_state)

    def _handle_usernotice(self, parsed: dict[str, Any]) -> None:
        """Handle USERNOTICE (subs, resubs, gift subs, raids, announcements)."""
        tags = parsed["tags"]
        user_text = parsed.get("trailing", "")  # Optional custom message from user

        # System message (e.g., "UserX subscribed for 3 months!")
        # parse_irc_tags() has already decoded the escapes
        system_msg = tags.get("system-msg", "")

        # Parse user info (same as PRIVMSG)
        user_id = tags.get("user-id", "")
        display_name = tags.get("display-name", "")
        username = parsed["prefix"].split("!")[0] if "!" in parsed["prefix"] else ""
        color = tags.get("color", None)
        badges = parse_badges(tags.get("badges", ""))

        user = ChatUser(
            id=user_id,
            name=username,
            display_name=display_name or username,
            platform=StreamPlatform.TWITCH,
            color=color if color else None,
            badges=badges,
        )

        # Parse emotes from user's custom message (if any)
        emote_positions = parse_emote_positions(tags.get("emotes", "")) if user_text else []
        for start, end, emote in emote_positions:
            if start < len(user_text) and end <= len(user_text):
                emote.name = user_text[start:end]

        # Timestamp
        tmi_sent = tags.get("tmi-sent-ts", "")
        if tmi_sent:
            try:
                timestamp = datetime.fromtimestamp(int(tmi_sent) / 1000, tz=timezone.utc)
            except (ValueError, OSError):
                timestamp = datetime.now(timezone.utc)
        else:
            timestamp = datetime.now(timezone.utc)

        # Detect raid events
        msg_id = tags.get("msg-id", "")
        is_raid = msg_id == "raid"
        raid_viewer_count = 0
        if is_raid:
            try:
                raid_viewer_count = int(tags.get("msg-param-viewerCount", "0"))
            except (ValueError, TypeError):
                raid_viewer_count = 0

        message = ChatMessage(
            id=tags.get("id", str(uuid.uuid4())),
            user=user,
            text=user_text,
            timestamp=timestamp,
            platform=StreamPlatform.TWITCH,
            emote_positions=emote_positions,
            is_system=True,
            system_text=system_msg,
            is_raid=is_raid,
            raid_viewer_count=raid_viewer_count,
        )

        self._message_batch.append(message)

    async def send_whisper(self, to_user_id: str, message: str) -> bool:
        """Send a whisper via Twitch Helix API.

        Requires user:manage:whispers scope.
        Rate limit: 3/sec, 100 unique recipients/day.
        """
        if not self._oauth_token or not self._nick:
            self._emit_error("Cannot send whisper: not authenticated")
            return False

        # We need our own user ID — resolve it from the validated token
        from_user_id = await self._get_own_user_id()
        if not from_user_id:
            self._emit_error("Cannot send whisper: unable to resolve own user ID")
            return False

        if from_user_id == to_user_id:
            self._emit_error(
                f"Cannot whisper yourself (both IDs are {from_user_id}). "
                "Check which Twitch account you're logged in as."
            )
            return False

        logger.info(f"Sending whisper: from_user_id={from_user_id} to_user_id={to_user_id}")

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    "https://api.twitch.tv/helix/whispers",
                    params={
                        "from_user_id": from_user_id,
                        "to_user_id": to_user_id,
                    },
                    json={"message": message},
                    headers={
                        "Authorization": f"Bearer {self._oauth_token}",
                        "Client-Id": "gnvljs5w28wkpz60vfug0z5rp5d66h",
                        "Content-Type": "application/json",
                    },
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp:
                    if resp.status == 204:
                        return True
                    body = await resp.text()
                    self._emit_error(f"Whisper failed (HTTP {resp.status}): {body}")
                    return False
        except Exception as e:
            self._emit_error(f"Whisper send error: {e}")
            return False

    async def _get_own_user_id(self) -> str | None:
        """Get our own numeric user ID from the OAuth token."""
        if not self._oauth_token:
            return None
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    "https://id.twitch.tv/oauth2/validate",
                    headers={"Authorization": f"OAuth {self._oauth_token}"},
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        return data.get("user_id")  # type: ignore[no-any-return]
        except Exception as e:
            logger.warning(f"Failed to get own user ID: {e}")
        return None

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
