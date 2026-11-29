"""Base chat connection abstract class."""

import asyncio
import logging
import random
import time
from abc import abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import TypeVar

from PySide6.QtCore import QObject, Signal

from ..models import ChatMessage, ChatRoomState, ModerationEvent

logger = logging.getLogger(__name__)

_Frame = TypeVar("_Frame")

# Exponential backoff constants for reconnection
INITIAL_RECONNECT_DELAY = 1.0  # seconds
MAX_RECONNECT_DELAY = 60.0  # seconds
RECONNECT_BACKOFF_FACTOR = 2.0
RECONNECT_JITTER = 0.1  # 10% jitter to prevent thundering herd

# Keepalive. A socket whose peer vanished (suspend/resume, Wi-Fi or VPN switch,
# NAT idle expiry) delivers no close frame, so a read blocks until kernel TCP
# keepalive gives up, which takes about two hours on Linux defaults. After
# KEEPALIVE_IDLE seconds of silence the connection pings the server, and if
# nothing at all arrives within KEEPALIVE_PONG_TIMEOUT it is treated as dead.
KEEPALIVE_IDLE = 60.0  # seconds
KEEPALIVE_PONG_TIMEOUT = 15.0  # seconds

# Longest to wait for the server's half of the WebSocket close handshake. A dead
# socket never answers, and aiohttp's own default (10s) holds up quit that long.
WS_CLOSE_TIMEOUT = 2.0  # seconds

# Message batching thresholds
BATCH_SIZE_THRESHOLD = 10  # Flush after this many messages
BATCH_FLUSH_INTERVAL = 0.1  # seconds — flush if older than this


class BaseChatConnection(QObject):
    """Abstract base class for platform chat connections.

    Subclasses run their event loops in a QThread and emit signals
    for the main thread to consume.
    """

    # Emitted with batched messages (list of ChatMessage)
    messages_received = Signal(list)
    # Emitted on moderation events
    moderation_event = Signal(object)  # ModerationEvent
    # Room state changes (sub-only, slow mode, etc.)
    room_state_changed = Signal(object)  # ChatRoomState
    # Connection state signals
    connected = Signal()
    disconnected = Signal()
    error = Signal(str)
    # Emitted when broadcaster user ID is resolved (e.g., from ROOMSTATE room-id)
    broadcaster_id_resolved = Signal(str)
    # Emitted when the connection changed persisted settings (e.g. a refreshed token)
    settings_changed = Signal()

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._channel_id: str = ""
        self._is_connected: bool = False
        self._reconnect_delay: float = INITIAL_RECONNECT_DELAY
        self._should_reconnect: bool = True  # Set to False for intentional disconnect
        # Consecutive failed attempts before giving up; 0 = keep trying at the capped
        # backoff. A chat tab has no retry button, so giving up strands it for good.
        self._max_reconnect_attempts: int = 0
        # Set whenever the connection reaches the connected state; the worker
        # clears it before each attempt to tell a failed attempt from a dropped one.
        self._was_connected: bool = False
        self._should_stop: bool = False
        self._message_batch: list[ChatMessage] = []
        self._last_flush: float = 0.0

    @property
    def channel_id(self) -> str:
        """The channel currently connected to."""
        return self._channel_id

    @property
    def is_connected(self) -> bool:
        """Whether the connection is active."""
        return self._is_connected

    @abstractmethod
    async def connect_to_channel(self, channel_id: str, **kwargs: object) -> None:
        """Connect to a channel's chat.

        Args:
            channel_id: The channel identifier.
            **kwargs: Platform-specific connection parameters.
        """

    @abstractmethod
    async def disconnect(self) -> None:  # type: ignore[override]
        """Disconnect from the current channel."""

    @abstractmethod
    async def send_message(self, text: str, reply_to_msg_id: str = "") -> bool:
        """Send a message to the connected channel.

        Args:
            text: The message text to send.
            reply_to_msg_id: Optional message ID to reply to.

        Returns:
            True if the message was sent successfully.
        """

    def _set_connected(self, channel_id: str) -> None:
        """Mark as connected and emit signal."""
        self._channel_id = channel_id
        self._is_connected = True
        self._was_connected = True
        self.connected.emit()

    def _set_disconnected(self) -> None:
        """Mark as disconnected and emit signal."""
        self._is_connected = False
        self._channel_id = ""
        self.disconnected.emit()

    def _emit_messages(self, messages: list[ChatMessage]) -> None:
        """Emit a batch of messages."""
        if messages:
            self.messages_received.emit(messages)

    def _emit_moderation(self, event: ModerationEvent) -> None:
        """Emit a moderation event."""
        self.moderation_event.emit(event)

    def _emit_room_state(self, state: ChatRoomState) -> None:
        """Emit a room state change."""
        self.room_state_changed.emit(state)

    def _emit_error(self, message: str) -> None:
        """Emit an error."""
        logger.error(f"Chat connection error ({self.__class__.__name__}): {message}")
        self.error.emit(message)

    def _flush_batch(self) -> None:
        """Emit batched messages and reset."""
        if self._message_batch:
            self._emit_messages(self._message_batch[:])
            self._message_batch.clear()
        self._last_flush = time.monotonic()

    def _should_flush_batch(self) -> bool:
        """Check if the message batch should be flushed."""
        if not self._message_batch:
            return False
        return len(self._message_batch) >= BATCH_SIZE_THRESHOLD or (
            time.monotonic() - self._last_flush >= BATCH_FLUSH_INTERVAL
        )

    async def _next_frame(
        self,
        frames: AsyncIterator[_Frame],
        send_ping: Callable[[], Awaitable[None]],
    ) -> _Frame | None:
        """Return the next WebSocket frame, or None once the socket is closed or dead.

        Any frame counts as proof of life, so a busy chat is never pinged.
        """
        pinged = False
        while True:
            timeout = KEEPALIVE_PONG_TIMEOUT if pinged else KEEPALIVE_IDLE
            try:
                return await asyncio.wait_for(frames.__anext__(), timeout=timeout)
            except StopAsyncIteration:
                return None
            except asyncio.TimeoutError:
                if pinged:
                    logger.warning(
                        f"{self.__class__.__name__}: no reply to keepalive ping, "
                        "treating the connection as dead"
                    )
                    return None
            try:
                await send_ping()
            except Exception as e:
                logger.warning(f"{self.__class__.__name__}: keepalive ping failed: {e}")
                return None
            pinged = True

    def _reset_backoff(self) -> None:
        """Reset reconnection backoff delay after successful connection."""
        self._reconnect_delay = INITIAL_RECONNECT_DELAY

    def _get_next_backoff(self) -> float:
        """Get the next backoff delay with jitter and update for next call."""
        delay = self._reconnect_delay
        # Add jitter (±10%)
        jitter = delay * RECONNECT_JITTER * (2 * random.random() - 1)
        delay_with_jitter = delay + jitter

        # Increase delay for next time with exponential backoff
        self._reconnect_delay = min(
            self._reconnect_delay * RECONNECT_BACKOFF_FACTOR,
            MAX_RECONNECT_DELAY,
        )

        return delay_with_jitter

    async def _sleep_with_backoff(self) -> None:
        """Sleep for the current backoff delay before reconnecting."""
        delay = self._get_next_backoff()
        logger.info(
            f"{self.__class__.__name__}: reconnecting in {delay:.1f}s "
            f"(next delay: {self._reconnect_delay:.1f}s)"
        )
        await asyncio.sleep(delay)
