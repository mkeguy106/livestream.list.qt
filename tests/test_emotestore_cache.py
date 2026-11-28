"""Emote cache: failed downloads, damaged cache files, disk writes and shutdown.

Every test runs the real `EmoteCache` against a temporary cache directory.
Downloads never reach the network: `_start_downloads` is replaced with a
recorder, and the loader thread is exercised with a download that never
finishes.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

import livestream_list.chat.emotes.cache as cache_module  # noqa: E402
from livestream_list.chat.emotes.cache import (  # noqa: E402
    EmoteCache,
    EmoteLoaderWorker,
    _atomic_write_bytes,
    _cache_key_to_filename,
    _cache_key_to_raw_filename,
)
from livestream_list.chat.emotes.image import ImageRef  # noqa: E402


def _gif_frame(index: int) -> bytes:
    pixel = b"\x02\x02\x4c\x01\x00" if index else b"\x02\x02\x44\x01\x00"
    return b"\x21\xf9\x04\x00\x0a\x00\x00\x00\x2c\x00\x00\x00\x00\x01\x00\x01\x00\x00" + pixel


_GIF_HEAD = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff"
# 1x1 images, small enough to keep inline: one frame, and two looping frames.
STATIC_GIF = _GIF_HEAD + _gif_frame(1) + b"\x3b"
ANIMATED_GIF = (
    _GIF_HEAD
    + b"\x21\xff\x0bNETSCAPE2.0\x03\x01\x00\x00\x00"
    + _gif_frame(0)
    + _gif_frame(1)
    + b"\x3b"
)

KEY = "emote:test:1@2x"
URL = "https://example.invalid/emote"


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance() or QApplication([])
    assert isinstance(app, QApplication)
    return app


def _wait_until(qapp: QApplication, condition: Callable[[], bool], timeout: float = 5.0) -> bool:
    """Run the event loop until `condition` holds; False if it never does."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if condition():
            return True
        time.sleep(0.002)
    return False


def _pump(qapp: QApplication, seconds: float) -> None:
    _wait_until(qapp, lambda: False, timeout=seconds)


@pytest.fixture
def cache(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[EmoteCache]:
    monkeypatch.setattr(cache_module, "get_data_dir", lambda: tmp_path)
    emote_cache = EmoteCache()
    assert emote_cache._cache_dir.is_relative_to(tmp_path)
    yield emote_cache
    emote_cache.stop()


@pytest.fixture
def queued(cache: EmoteCache, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Record downloads instead of starting the loader thread."""
    seen: list[tuple[str, str]] = []

    def record() -> None:
        seen.extend((key, url) for key, url, _priority in cache._download_queue)
        cache._download_queue.clear()

    monkeypatch.setattr(cache, "_start_downloads", record)
    return seen


def _raw_path(cache: EmoteCache, key: str) -> Path:
    return cache._cache_dir / _cache_key_to_raw_filename(key)


def _fail(cache: EmoteCache, key: str = KEY, url: str = URL) -> None:
    cache._on_emote_failed(key, url, 0, "exception")


# --- failed downloads --------------------------------------------------------
# Two failures in a row (a one-second network blip is enough) used to leave the
# key marked pending for ever, so the emote stayed text and the badge blank
# until the app was restarted.


def test_emote_is_downloaded_again_once_the_backoff_expires(
    qapp: QApplication, cache: EmoteCache, queued: list[tuple[str, str]]
) -> None:
    cache.request(KEY, URL)
    assert queued == [(KEY, URL)]

    _fail(cache)
    assert _wait_until(qapp, lambda: len(queued) == 2), "the first failure is retried"
    _fail(cache)
    _pump(qapp, 0.05)

    # Out of retries: repaints during the back-off queue nothing and leave
    # nothing stuck pending.
    for _ in range(5):
        cache.request(KEY, URL)
    assert len(queued) == 2
    assert not cache.is_pending(KEY)
    assert cache.pending_count() == 0

    # The back-off ends: the next repaint starts a fresh set of attempts.
    for attempt_key in cache._download_blocked_until:
        cache._download_blocked_until[attempt_key] = time.monotonic() - 1
    cache.request(KEY, URL)
    assert len(queued) == 3
    assert cache.is_pending(KEY)

    _fail(cache)
    assert _wait_until(qapp, lambda: len(queued) == 4), "and those attempts are retried too"


def test_repaint_does_not_jump_the_retry_delay(
    qapp: QApplication, cache: EmoteCache, queued: list[tuple[str, str]]
) -> None:
    cache.request(KEY, URL)
    _fail(cache)

    # A repaint lands before the delayed retry fires. It must not start a
    # second download of its own on top of the scheduled one.
    cache.request(KEY, URL)
    assert len(queued) == 1
    assert cache.is_pending(KEY)

    assert _wait_until(qapp, lambda: len(queued) == 2)
    _pump(qapp, 0.05)
    assert len(queued) == 2


def test_missing_animated_url_falls_back_to_the_static_one(
    qapp: QApplication, cache: EmoteCache, queued: list[tuple[str, str]]
) -> None:
    fallback = URL + ".png"
    cache.request(KEY, URL, fallback_url=fallback, animated=True)
    cache._on_emote_failed(KEY, URL, 404, "http")
    assert _wait_until(qapp, lambda: len(queued) == 2)
    assert queued[1] == (KEY, fallback)

    cache._on_download_bytes_ready(KEY, STATIC_GIF)
    assert _wait_until(qapp, lambda: cache.has_in_memory(KEY))
    assert not cache.is_pending(KEY)


# --- damaged cache files -----------------------------------------------------


def test_truncated_cache_file_is_deleted_and_downloaded_again(
    qapp: QApplication, cache: EmoteCache, queued: list[tuple[str, str]]
) -> None:
    raw = _raw_path(cache, KEY)
    raw.write_bytes(STATIC_GIF[: len(STATIC_GIF) // 3])  # disk filled up mid-write

    cache.request(KEY, URL)

    assert _wait_until(qapp, lambda: queued == [(KEY, URL)])
    assert not raw.exists()

    cache._on_download_bytes_ready(KEY, STATIC_GIF)
    assert _wait_until(qapp, lambda: cache.has_in_memory(KEY))
    assert _wait_until(qapp, raw.exists)
    assert raw.read_bytes() == STATIC_GIF


def test_truncated_cache_file_found_through_a_paint_is_replaced(
    qapp: QApplication, cache: EmoteCache, queued: list[tuple[str, str]]
) -> None:
    # The delegate reaches the cache through ImageRef, which tries get() first.
    raw = _raw_path(cache, KEY)
    raw.write_bytes(b"not an image")
    ref = ImageRef(scale=2, key=KEY, url=URL, store=cache)

    assert ref.pixmap_or_load() is None

    assert _wait_until(qapp, lambda: queued == [(KEY, URL)])
    assert not raw.exists()


def test_empty_legacy_png_is_not_a_cache_hit(
    cache: EmoteCache, queued: list[tuple[str, str]]
) -> None:
    (cache._cache_dir / _cache_key_to_filename(KEY)).write_bytes(b"")

    assert not cache.has(KEY)
    cache.request(KEY, URL)
    assert queued == [(KEY, URL)]


def test_failed_write_leaves_the_old_file_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "emote.raw"
    target.write_bytes(b"old")

    def refuse(_src: object, _dst: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(cache_module.os, "replace", refuse)
    with pytest.raises(OSError):
        _atomic_write_bytes(target, b"new contents")

    assert target.read_bytes() == b"old"
    assert [p.name for p in tmp_path.iterdir()] == ["emote.raw"]


# --- disk loads --------------------------------------------------------------


def _disk_idle(cache: EmoteCache) -> bool:
    return cache._disk_worker._queue.empty()


def test_loading_from_disk_does_not_rewrite_the_file(
    qapp: QApplication, cache: EmoteCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _raw_path(cache, KEY)
    raw.write_bytes(STATIC_GIF)
    os.utime(raw, (1_000_000_000, 1_000_000_000))
    cache._disk_worker.enqueue_enforce()  # first calibration
    assert _wait_until(qapp, lambda: cache.get_disk_usage_bytes() == len(STATIC_GIF))

    writes: list[Path] = []
    real_write = cache._disk_worker.enqueue_write

    def counting_write(path: Path, data: bytes) -> None:
        writes.append(path)
        real_write(path, data)

    monkeypatch.setattr(cache._disk_worker, "enqueue_write", counting_write)

    for _ in range(3):
        cache.get(KEY)
        assert _wait_until(qapp, lambda: cache.has_in_memory(KEY))
        cache.expire_older_than(-1)  # what the expiration pool does after 10 idle minutes
        assert not cache.has_in_memory(KEY)

    assert _wait_until(qapp, lambda: _disk_idle(cache))
    assert writes == []
    assert cache.get_disk_usage_bytes() == len(STATIC_GIF)
    # Eviction is oldest-first by mtime, so a file that was just used must look new.
    assert _wait_until(qapp, lambda: raw.stat().st_mtime > 1_700_000_000)


def test_overwriting_a_cache_file_counts_its_size_once(
    qapp: QApplication, cache: EmoteCache
) -> None:
    cache._put_disk_raw(KEY, ANIMATED_GIF)
    cache._put_disk_raw(KEY, ANIMATED_GIF)
    cache._put_disk_raw(KEY, STATIC_GIF)

    raw = _raw_path(cache, KEY)
    assert _wait_until(qapp, lambda: raw.exists() and raw.read_bytes() == STATIC_GIF)
    assert _wait_until(qapp, lambda: cache.get_disk_usage_bytes() == len(STATIC_GIF))


def test_eviction_removes_the_least_recently_used_file_first(tmp_path: Path) -> None:
    for index, name in enumerate(["a.raw", "b.raw", "c.raw"]):
        path = tmp_path / name
        path.write_bytes(b"x" * 100)
        os.utime(path, (1_000_000_000 + index, 1_000_000_000 + index))
    # "a" is the oldest on disk but was used most recently.
    os.utime(tmp_path / "a.raw")

    cache_module._enforce_disk_limit(tmp_path, 250, cache_module.logger)

    assert sorted(p.name for p in tmp_path.iterdir()) == ["a.raw", "c.raw"]


# --- static emotes on the paint path ----------------------------------------
# The delegate asks for animation frames for every emote on every paint. A
# static emote has none, and that answer used to be forgotten each time, so the
# file was read and its header parsed again on every repaint.


def _count_raw_reads(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    reads: list[Path] = []
    real_read = Path.read_bytes

    def counting_read(self: Path) -> bytes:
        if self.suffix == ".raw":
            reads.append(self)
        return real_read(self)

    monkeypatch.setattr(Path, "read_bytes", counting_read)
    return reads


def test_static_emote_is_not_reread_on_every_paint(
    qapp: QApplication, cache: EmoteCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    _raw_path(cache, KEY).write_bytes(STATIC_GIF)
    ref = ImageRef(scale=2, key=KEY, url=URL, store=cache)
    ref.pixmap_or_load()
    assert _wait_until(qapp, ref.is_loaded)

    reads = _count_raw_reads(monkeypatch)
    for _ in range(20):
        assert ref.frames_or_load() is None
        _pump(qapp, 0.01)

    assert reads == []
    assert cache.is_emote_animated(KEY) is False
    assert not cache.has_animation_data(KEY)
    assert reads == []


def test_frame_request_for_a_static_file_is_remembered(
    qapp: QApplication, cache: EmoteCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Frames requested before the image itself was ever decoded.
    _raw_path(cache, KEY).write_bytes(STATIC_GIF)
    reads = _count_raw_reads(monkeypatch)

    cache.request_animation_frames(KEY)
    assert _wait_until(qapp, lambda: not cache.has_animation_data(KEY))
    for _ in range(10):
        cache.request_animation_frames(KEY)
        _pump(qapp, 0.01)

    assert len(reads) == 1


def test_animated_emote_still_gets_its_frames(qapp: QApplication, cache: EmoteCache) -> None:
    _raw_path(cache, KEY).write_bytes(ANIMATED_GIF)
    ref = ImageRef(scale=2, key=KEY, url=URL, store=cache)
    ref.pixmap_or_load()
    assert _wait_until(qapp, ref.is_loaded)
    assert cache.has_animation_data(KEY)

    assert _wait_until(qapp, lambda: bool(ref.frames_or_load()))
    frames = cache.get_frames(KEY)
    assert frames is not None and len(frames) == 2
    assert cache.is_emote_animated(KEY) is True


def test_static_file_does_not_trigger_a_download_of_the_animated_url(
    qapp: QApplication, cache: EmoteCache, queued: list[tuple[str, str]]
) -> None:
    # The static fallback is what is on disk (the animated URL 404'd in an
    # earlier session). Knowing it is static must not make every memory expiry
    # download the animated URL again.
    _raw_path(cache, KEY).write_bytes(STATIC_GIF)
    for _ in range(2):
        cache.request(KEY, URL, fallback_url=URL + ".png", animated=True)
        assert _wait_until(qapp, lambda: cache.has_in_memory(KEY))
        cache.expire_older_than(-1)

    assert queued == []


# --- shutdown ----------------------------------------------------------------


class _StalledLoader(EmoteLoaderWorker):
    """A loader whose downloads never finish, like a server that never answers."""

    def __init__(self) -> None:
        super().__init__()
        self.started = 0

    async def _download_one(self, session, sem, timeout, key, url) -> None:  # type: ignore[no-untyped-def]
        self.started += 1
        await asyncio.sleep(3600)


def test_loader_thread_exits_promptly_with_stalled_downloads(qapp: QApplication) -> None:
    loader = _StalledLoader()
    for index in range(30):
        loader.enqueue(f"emote:test:{index}", f"https://example.invalid/{index}")
    loader.start()
    try:
        assert _wait_until(qapp, lambda: loader.started == 30)

        began = time.monotonic()
        loader.stop()
        finished = loader.wait(2000)
        elapsed = time.monotonic() - began
    finally:
        loader.stop()
        loader.wait(5000)

    assert finished, "the loader thread was still running 2 s after stop()"
    assert elapsed < 1.0


def test_nothing_starts_a_worker_thread_after_stop(qapp: QApplication, cache: EmoteCache) -> None:
    _raw_path(cache, "emote:test:disk").write_bytes(ANIMATED_GIF)
    cache.stop()

    # Widgets still repaint while the window is being torn down.
    cache.request(KEY, URL)
    cache.get("emote:test:disk")
    cache.request_animation_frames("emote:test:disk")
    _pump(qapp, 0.05)

    assert cache._loader is None
    assert cache._disk_loader is None
    assert cache._frame_worker is None
    assert cache.pending_count() == 0
