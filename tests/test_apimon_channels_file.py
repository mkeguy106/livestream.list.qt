"""Tests for how the monitor reads and writes channels.json and trash.json.

The channel list is the one file the user cannot get back, so a crash while
saving, or one bad entry, must never cost them the rest of it.
"""

import asyncio
import json
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from livestream_list.core import monitor as monitor_module
from livestream_list.core.models import Channel, StreamPlatform
from livestream_list.core.monitor import StreamMonitor
from livestream_list.core.settings import Settings


@pytest.fixture
def data_dir(monkeypatch, tmp_path) -> Path:
    monkeypatch.setattr(monitor_module, "get_data_dir", lambda: tmp_path)
    return tmp_path


def _entry(i: int) -> dict[str, Any]:
    return {"channel_id": f"c{i}", "platform": "twitch", "display_name": f"C{i}"}


def _load(data_dir: Path) -> StreamMonitor:
    monitor = StreamMonitor(Settings())
    asyncio.run(monitor.load_channels())
    return monitor


def _on_disk(data_dir: Path) -> list[dict[str, Any]]:
    return json.loads((data_dir / "channels.json").read_text(encoding="utf-8"))  # type: ignore[no-any-return]


def _backups(data_dir: Path) -> list[Path]:
    return sorted(data_dir.glob("channels.json.corrupt-*"))


# --- Writing -----------------------------------------------------------------


def test_save_round_trips(data_dir):
    monitor = StreamMonitor(Settings())
    monitor.add_channel_direct(Channel("a", StreamPlatform.TWITCH, favorite=True))
    monitor.add_channel_direct(Channel("b", StreamPlatform.KICK, auto_launch=True))

    asyncio.run(monitor.save_channels())

    reloaded = _load(data_dir)
    assert [(c.channel_id, c.favorite, c.auto_launch) for c in reloaded.channels] == [
        ("a", True, False),
        ("b", False, True),
    ]
    assert [p.name for p in data_dir.iterdir()] == ["channels.json"]


@pytest.mark.parametrize("how", ["async", "sync"])
def test_a_save_that_dies_part_way_leaves_the_old_file_intact(data_dir, monkeypatch, how):
    (data_dir / "channels.json").write_text(json.dumps([_entry(0), _entry(1)]))
    monitor = _load(data_dir)
    monitor.add_channel_direct(Channel("new", StreamPlatform.KICK))

    def dies_part_way(obj: Any, fp: Any, **kwargs: Any) -> None:
        fp.write('[{"channel_id": "c0", "plat')
        raise OSError("No space left on device")

    monkeypatch.setattr(monitor_module.json, "dump", dies_part_way)

    if how == "async":
        with pytest.raises(OSError):
            asyncio.run(monitor.save_channels())
    else:
        monitor._save_channels_sync()

    assert [e["channel_id"] for e in _on_disk(data_dir)] == ["c0", "c1"]
    # No half-written temporary file is left lying around either.
    assert [p.name for p in data_dir.iterdir()] == ["channels.json"]


def test_concurrent_saves_never_leave_a_broken_file(data_dir):
    monitor = StreamMonitor(Settings())
    for i in range(200):
        monitor.add_channel_direct(Channel(f"c{i}", StreamPlatform.TWITCH))
    errors: list[BaseException] = []

    def save_repeatedly() -> None:
        try:
            for _ in range(25):
                monitor._save_channels_sync()
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    def read_repeatedly() -> None:
        try:
            for _ in range(200):
                path = data_dir / "channels.json"
                if path.exists():
                    assert len(json.loads(path.read_text(encoding="utf-8"))) == 200
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=save_repeatedly) for _ in range(4)]
    threads.append(threading.Thread(target=read_repeatedly))
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert len(_on_disk(data_dir)) == 200


# --- Loading -----------------------------------------------------------------


def test_one_bad_entry_does_not_cost_the_rest_of_the_list(data_dir):
    entries = [_entry(0), _entry(1), {"platform": "twitch"}, _entry(3), "junk", _entry(5)]
    original = json.dumps(entries)
    (data_dir / "channels.json").write_text(original)

    monitor = _load(data_dir)

    assert [c.channel_id for c in monitor.channels] == ["c0", "c1", "c3", "c5"]
    # The entries that could not be read are not lost for good by the next save.
    monitor.set_favorite(monitor.channels[0], True)
    monitor.flush_pending_save()
    assert [e["channel_id"] for e in _on_disk(data_dir)] == ["c0", "c1", "c3", "c5"]
    (backup,) = _backups(data_dir)
    assert backup.read_text() == original


def test_entry_with_bad_optional_fields_is_still_loaded(data_dir):
    entry = {**_entry(0), "added_at": 12345, "last_live_time": "not a date", "favorite": True}
    (data_dir / "channels.json").write_text(json.dumps([entry]))

    monitor = _load(data_dir)

    (channel,) = monitor.channels
    assert (channel.channel_id, channel.favorite) == ("c0", True)
    assert _backups(data_dir) == []


def test_unknown_platform_is_skipped_without_a_backup(data_dir):
    entries = [_entry(0), {"channel_id": "x", "platform": "experimental"}]
    (data_dir / "channels.json").write_text(json.dumps(entries))

    monitor = _load(data_dir)

    assert [c.channel_id for c in monitor.channels] == ["c0"]
    assert _backups(data_dir) == []


@pytest.mark.parametrize(
    "content",
    [
        b'[{"channel_id": "a", "platform": "twitch"}, {"chan',  # truncated write
        b"\xff\xfe bad",  # not UTF-8
        b'{"channel_id": "a", "platform": "twitch"}',  # not a list
    ],
)
def test_unreadable_file_is_kept_before_anything_is_saved_over_it(data_dir, content):
    (data_dir / "channels.json").write_bytes(content)

    monitor = _load(data_dir)
    assert monitor.channels == []

    monitor.add_channel_direct(Channel("new", StreamPlatform.KICK))
    asyncio.run(monitor.save_channels())

    assert [e["channel_id"] for e in _on_disk(data_dir)] == ["new"]
    (backup,) = _backups(data_dir)
    assert backup.read_bytes() == content


def test_the_same_unreadable_file_is_backed_up_once(data_dir):
    (data_dir / "channels.json").write_bytes(b"[{broken")

    for _ in range(3):
        _load(data_dir)

    assert len(_backups(data_dir)) == 1


def test_nothing_is_saved_over_an_unreadable_file_that_could_not_be_copied(data_dir, monkeypatch):
    broken = b'[{"channel_id": "a", "platform": "twitch"}, {"chan'
    (data_dir / "channels.json").write_bytes(broken)
    monkeypatch.setattr(monitor_module, "_keep_unreadable_copy", lambda path: None)

    monitor = _load(data_dir)
    monitor.add_channel_direct(Channel("new", StreamPlatform.KICK))

    with pytest.raises(OSError):
        asyncio.run(monitor.save_channels())
    monitor._save_channels_sync()
    monitor.trash_channels(["kick:new"])

    assert (data_dir / "channels.json").read_bytes() == broken


def test_empty_file_is_an_empty_list_with_nothing_to_keep(data_dir):
    (data_dir / "channels.json").write_bytes(b"")

    monitor = _load(data_dir)
    monitor.add_channel_direct(Channel("new", StreamPlatform.KICK))
    asyncio.run(monitor.save_channels())

    assert [e["channel_id"] for e in _on_disk(data_dir)] == ["new"]
    assert _backups(data_dir) == []


def test_missing_file_is_an_empty_list(data_dir):
    monitor = _load(data_dir)

    assert monitor.channels == []
    assert list(data_dir.iterdir()) == []


# --- Trash -------------------------------------------------------------------


def test_restoring_from_trash_keeps_every_channel_setting(data_dir):
    added = datetime(2025, 3, 4, 5, 6, 7)
    monitor = StreamMonitor(Settings())
    monitor.add_channel_direct(
        Channel(
            "streamer",
            StreamPlatform.CHATURBATE,
            display_name="Streamer",
            favorite=True,
            dont_notify=True,
            auto_launch=True,
            imported_by="chaturbate_follows",
            added_at=added,
        )
    )

    monitor.trash_channels(["chaturbate:streamer"])
    assert monitor.channels == []

    # Through the file, as after a restart.
    monitor = _load(data_dir)
    monitor.restore_from_trash([0])

    (restored,) = monitor.channels
    assert restored.display_name == "Streamer"
    assert (restored.favorite, restored.dont_notify, restored.auto_launch) == (True, True, True)
    assert restored.imported_by == "chaturbate_follows"
    assert restored.added_at == added


def test_restoring_an_old_trash_entry_without_the_new_fields(data_dir):
    monitor = StreamMonitor(Settings())
    monitor._trash.append(
        {"channel_id": "old", "platform": "twitch", "display_name": "Old", "favorite": True}
    )

    monitor.restore_from_trash([0])

    (restored,) = monitor.channels
    assert (restored.channel_id, restored.favorite, restored.auto_launch) == ("old", True, False)
    assert restored.imported_by is None


@pytest.mark.parametrize("content", [b"\xff\xfe bad", b"[{broken", b'{"not": "a list"}'])
def test_unreadable_trash_does_not_stop_the_channels_loading(data_dir, content):
    (data_dir / "channels.json").write_text(json.dumps([_entry(0)]))
    (data_dir / "trash.json").write_bytes(content)

    monitor = _load(data_dir)

    assert [c.channel_id for c in monitor.channels] == ["c0"]
    assert monitor.get_trash() == []
