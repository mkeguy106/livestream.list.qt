"""API client HTTP sessions must be private to the event loop that created them.

Every AsyncWorker thread runs its own event loop against the same shared API
clients, and calls reset_all_sessions() / close_all_sessions() around it. A
worker that starts while a refresh is in flight must not take, close or drop
the session the refresh is using.
"""

import asyncio
import threading
from typing import Any

from livestream_list.api.kick import KickApiClient
from livestream_list.core.monitor import StreamMonitor
from livestream_list.core.settings import KickSettings, Settings


class _LoopThread:
    """A thread running its own event loop, like AsyncWorker does."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def run(self, coro: Any) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout=5)

    def call(self, fn: Any) -> Any:
        """Run a plain function on this thread, outside any coroutine."""

        async def wrapper() -> Any:
            return fn()

        return self.run(wrapper())

    def stop(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(timeout=5)
        self.loop.close()


async def _session_of(client: KickApiClient) -> Any:
    return client.session


def test_each_event_loop_gets_its_own_session():
    client = KickApiClient(KickSettings())
    a, b = _LoopThread(), _LoopThread()
    try:
        session_a = a.run(_session_of(client))
        session_b = b.run(_session_of(client))

        assert session_a is not session_b
        # Asking again on the same loop reuses that loop's session.
        assert a.run(_session_of(client)) is session_a
    finally:
        a.run(client.close())
        b.run(client.close())
        a.stop()
        b.stop()


def test_reset_from_another_thread_leaves_a_running_session_alone():
    client = KickApiClient(KickSettings())
    a, b = _LoopThread(), _LoopThread()
    try:
        session_a = a.run(_session_of(client))

        # What AsyncWorker.run() does on thread B before its loop starts.
        b.call(client.reset_session)

        assert not session_a.closed
        assert a.run(_session_of(client)) is session_a
    finally:
        a.run(client.close())
        a.stop()
        b.stop()


def test_close_from_another_loop_leaves_a_running_session_alone():
    client = KickApiClient(KickSettings())
    a, b = _LoopThread(), _LoopThread()
    try:
        session_a = a.run(_session_of(client))
        session_b = b.run(_session_of(client))

        b.run(client.close())

        assert session_b.closed
        assert not session_a.closed
        assert a.run(_session_of(client)) is session_a
    finally:
        a.run(client.close())
        a.stop()
        b.stop()


def test_reset_drops_the_calling_threads_own_session():
    client = KickApiClient(KickSettings())
    a = _LoopThread()
    try:
        first = a.run(_session_of(client))
        a.run(first.close())

        a.call(client.reset_session)

        second = a.run(_session_of(client))
        assert second is not first
        assert not second.closed
    finally:
        a.run(client.close())
        a.stop()


def test_sessions_of_finished_loops_are_not_kept():
    client = KickApiClient(KickSettings())
    for _ in range(3):
        worker = _LoopThread()
        session = worker.run(_session_of(client))
        # Closed behind the client's back, as when a worker dies mid-run.
        worker.run(session.close())
        worker.stop()

    client.reset_session()

    assert client._loop_sessions == {}


def test_monitor_reset_and_close_only_touch_the_calling_worker(tmp_path, monkeypatch):
    monkeypatch.setattr("livestream_list.core.monitor.get_data_dir", lambda: tmp_path)
    monitor = StreamMonitor(Settings())
    clients = list(monitor._clients.values())
    refresh, other = _LoopThread(), _LoopThread()

    async def sessions() -> list[Any]:
        return [c.session for c in clients]

    try:
        refresh_sessions = refresh.run(sessions())

        # A second worker (add channel, save) starts and finishes mid-refresh.
        other.call(monitor.reset_all_sessions)
        other.run(sessions())
        other.run(monitor.close_all_sessions())
        other.call(monitor.reset_all_sessions)

        assert all(not s.closed for s in refresh_sessions)
        assert refresh.run(sessions()) == refresh_sessions
    finally:
        refresh.run(monitor.close_all_sessions())
        refresh.stop()
        other.stop()
