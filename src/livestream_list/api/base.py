"""Base API client interface."""

import asyncio
import json
import logging
import threading
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

import aiohttp

from ..core.models import Channel, Livestream, StreamPlatform

logger = logging.getLogger(__name__)


async def safe_json(resp: aiohttp.ClientResponse) -> dict[str, Any] | list[Any] | None:
    """Safely parse JSON from response, returning None on error.

    This handles common error cases:
    - HTML error pages (ContentTypeError)
    - Malformed JSON (JSONDecodeError)
    - Empty responses

    Args:
        resp: aiohttp response object

    Returns:
        Parsed JSON data or None if parsing failed
    """
    try:
        result: dict[str, Any] | list[Any] = await resp.json()
        return result
    except (aiohttp.ContentTypeError, json.JSONDecodeError) as e:
        logger.warning(f"Failed to parse JSON response: {e}")
        return None


def describe_error(error: BaseException) -> str:
    """Text for Livestream.error_message; never empty.

    str() of a bare asyncio.TimeoutError is "", and an empty error_message
    reads as "no error", which would record the failed poll as a real offline.
    """
    return str(error) or type(error).__name__


# Retry configuration
DEFAULT_MAX_RETRIES = 3
DEFAULT_BASE_DELAY = 1.0  # seconds
DEFAULT_MAX_DELAY = 10.0  # seconds

# Retries are for one flaky request, not for a platform that is down. Once this
# many operations in a row have used up every retry, later ones get a single
# attempt until something succeeds. Without it each channel of a dead platform
# sleeps 1+2+4s holding its concurrency slot (about 70s per 100 Kick channels),
# and the refresh waits on every platform.
RETRY_EXHAUSTED_LIMIT = 3

T = TypeVar("T")


class BaseApiClient(ABC):
    """Abstract base class for streaming platform API clients."""

    def __init__(self) -> None:
        # One session per event loop. The clients are shared by every
        # AsyncWorker thread, each running its own loop, and an aiohttp session
        # only works on the loop that created it: handing a refresh the session
        # of a worker that started mid-flight failed every request in progress.
        # Each entry also records the thread that created it, so reset_session()
        # can tell which sessions belong to its caller.
        self._loop_sessions: dict[asyncio.AbstractEventLoop, tuple[int, aiohttp.ClientSession]] = {}
        self._sessions_lock = threading.Lock()
        # An explicitly injected session (tests). Takes precedence when set, and
        # is never closed or dropped by this class.
        self._session: aiohttp.ClientSession | None = None
        # Operations in a row that failed every retry (see RETRY_EXHAUSTED_LIMIT).
        self._retries_exhausted_in_a_row = 0

    @property
    @abstractmethod
    def platform(self) -> StreamPlatform:
        """Get the platform this client handles."""
        ...

    @property
    @abstractmethod
    def name(self) -> str:
        """Get the display name for this platform."""
        ...

    @property
    def session(self) -> aiohttp.ClientSession:
        """Get or create the HTTP session for the running event loop.

        Must be called from a coroutine: the session belongs to that loop.
        """
        if self._session is not None and not self._session.closed:
            return self._session

        loop = asyncio.get_running_loop()
        with self._sessions_lock:
            entry = self._loop_sessions.get(loop)
            if entry is not None and not entry[1].closed:
                return entry[1]
            # Use explicit timeout to avoid Python 3.11 compatibility issues
            timeout = aiohttp.ClientTimeout(total=30)
            connector = aiohttp.TCPConnector(limit=50)
            session = aiohttp.ClientSession(timeout=timeout, connector=connector)
            self._loop_sessions[loop] = (threading.get_ident(), session)
            return session

    async def close(self) -> None:
        """Close the running event loop's HTTP session.

        Sessions that belong to other loops are left alone: another worker
        thread may be in the middle of a request on one.
        """
        with self._sessions_lock:
            entry = self._loop_sessions.pop(asyncio.get_running_loop(), None)
        if entry is None or entry[1].closed:
            return
        await entry[1].close()
        # Allow time for underlying connections to fully close
        # This prevents "Unclosed connector" warnings from aiohttp
        await asyncio.sleep(0.1)

    def reset_session(self) -> None:
        """Forget the calling thread's HTTP session without closing it.

        Call before and after running an event loop on a worker thread; the
        session is lazily recreated on next access. Only sessions created on
        the calling thread are dropped, plus any whose loop has since been
        closed, so a worker that is mid-request on another thread keeps its
        session.

        Note: Call close() first if the session's event loop is still running.
        """
        thread_id = threading.get_ident()
        with self._sessions_lock:
            for loop, (owner, _session) in list(self._loop_sessions.items()):
                if owner == thread_id or loop.is_closed():
                    del self._loop_sessions[loop]

    async def _retry_with_backoff(
        self,
        operation: Callable[[], Awaitable[T]],
        max_retries: int = DEFAULT_MAX_RETRIES,
        base_delay: float = DEFAULT_BASE_DELAY,
        max_delay: float = DEFAULT_MAX_DELAY,
        retryable_exceptions: tuple[type[Exception], ...] = (
            aiohttp.ClientError,
            asyncio.TimeoutError,
        ),
    ) -> T:
        """Execute an operation with exponential backoff retry.

        Args:
            operation: Async callable to execute.
            max_retries: Maximum number of retry attempts.
            base_delay: Initial delay between retries in seconds.
            max_delay: Maximum delay between retries in seconds.
            retryable_exceptions: Tuple of exceptions to retry on.

        Returns:
            The result of the operation.

        Raises:
            The last exception if all retries fail.
        """
        last_exception = None

        if self._retries_exhausted_in_a_row >= RETRY_EXHAUSTED_LIMIT:
            max_retries = 0

        for attempt in range(max_retries + 1):
            try:
                result = await operation()
                self._retries_exhausted_in_a_row = 0
                return result
            except retryable_exceptions as e:
                last_exception = e

                if attempt < max_retries:
                    # Calculate delay with exponential backoff
                    delay = min(base_delay * (2**attempt), max_delay)
                    logger.warning(
                        f"{self.name}: Attempt {attempt + 1}/{max_retries + 1} failed: {e}. "
                        f"Retrying in {delay:.1f}s..."
                    )
                    await asyncio.sleep(delay)
                else:
                    self._retries_exhausted_in_a_row += 1
                    logger.error(
                        f"{self.name}: All {max_retries + 1} attempts failed. Last error: {e}"
                    )

        # All retries exhausted
        raise last_exception  # type: ignore

    def _is_retryable_status(self, status: int) -> bool:
        """Check if an HTTP status code is retryable.

        Args:
            status: HTTP status code.

        Returns:
            True if the status indicates a transient error worth retrying.
        """
        # Retry on server errors (5xx) and rate limiting (429)
        return status >= 500 or status == 429

    def _parse_retry_after(self, headers: dict[str, str], default: float = 1.0) -> float:
        """Parse Retry-After header value.

        Args:
            headers: Response headers.
            default: Default delay if header is missing or unparseable.

        Returns:
            Delay in seconds to wait before retrying.
        """
        retry_after = headers.get("Retry-After")
        if not retry_after:
            return default

        try:
            # Retry-After can be seconds or HTTP-date
            # Most APIs use seconds
            return float(retry_after)
        except ValueError:
            # Try parsing as HTTP-date (RFC 7231)
            from email.utils import parsedate_to_datetime

            try:
                retry_dt = parsedate_to_datetime(retry_after)
                from datetime import datetime, timezone

                now = datetime.now(timezone.utc)
                delta = (retry_dt - now).total_seconds()
                return max(delta, 0.0)
            except (TypeError, ValueError):
                return default

    @abstractmethod
    async def is_authorized(self) -> bool:
        """Check if the client is authorized."""
        ...

    @abstractmethod
    async def authorize(self) -> bool:
        """Authorize the client. Returns True on success."""
        ...

    async def ready_for_status(self) -> bool:
        """Whether get_livestreams() can be attempted.

        By default the client must be authorized, or able to authorize itself.
        Clients whose live-status lookups need no credentials override this.
        """
        return await self.is_authorized() or await self.authorize()

    @abstractmethod
    async def get_channel_info(self, channel_id: str) -> Channel | None:
        """
        Get information about a channel.
        Returns None if the channel doesn't exist.
        """
        ...

    @abstractmethod
    async def get_livestream(self, channel: Channel) -> Livestream:
        """
        Get the current livestream status for a channel.
        Always returns a Livestream object, with live=False if not streaming.
        """
        ...

    @abstractmethod
    async def get_livestreams(self, channels: list[Channel]) -> list[Livestream]:
        """
        Get livestream status for multiple channels.
        More efficient than calling get_livestream multiple times.
        """
        ...

    async def get_followed_channels(self, user_id: str) -> list[Channel]:
        """
        Get channels followed by a user.
        Not all platforms support this.
        """
        raise NotImplementedError(f"{self.name} does not support importing followed channels")

    async def get_top_streams(
        self,
        game_id: str | None = None,
        limit: int = 25,
    ) -> list[Livestream]:
        """
        Get top streams, optionally filtered by game.
        Not all platforms support this.
        """
        raise NotImplementedError(f"{self.name} does not support top streams discovery")

    async def search_channels(self, query: str, limit: int = 25) -> list[Channel]:
        """
        Search for channels by name.
        Not all platforms support this.
        """
        raise NotImplementedError(f"{self.name} does not support channel search")
