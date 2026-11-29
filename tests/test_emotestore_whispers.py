"""Whisper store: never lose a conversation to a bad read, and keep DMs private."""

from __future__ import annotations

import json
import os
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

import livestream_list.chat.whisper_store as whisper_module
from livestream_list.chat.models import ChatMessage, ChatUser
from livestream_list.chat.whisper_store import (
    MAX_MESSAGES_PER_CONVERSATION,
    _conversation_path,
    load_whispers,
    save_whisper,
)
from livestream_list.core.models import StreamPlatform

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")


@pytest.fixture(autouse=True)
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(whisper_module, "get_data_dir", lambda: tmp_path)
    return tmp_path


def _msg(text: str) -> ChatMessage:
    return ChatMessage(
        id=f"id-{text}",
        user=ChatUser(id="1", name="friend", display_name="Friend", platform=StreamPlatform.TWITCH),
        text=text,
        timestamp=datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc),
        platform=StreamPlatform.TWITCH,
        is_whisper=True,
    )


def _texts(partner: str = "Friend") -> list[str]:
    return [m.text for m in load_whispers(partner)]


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_messages_round_trip_in_order() -> None:
    save_whisper("Friend", _msg("first"))
    save_whisper("Friend", _msg("second"))

    assert _texts() == ["first", "second"]
    assert _texts("someone else") == []


def test_conversation_keeps_only_the_latest_messages() -> None:
    path = _conversation_path("Friend")
    existing = [{"id": str(i), "text": f"m{i}"} for i in range(MAX_MESSAGES_PER_CONVERSATION)]
    path.write_text(json.dumps(existing), encoding="utf-8")

    save_whisper("Friend", _msg("newest"))

    texts = _texts()
    assert len(texts) == MAX_MESSAGES_PER_CONVERSATION
    assert texts[0] == "m1" and texts[-1] == "newest"


# --- a file that cannot be read ------------------------------------------------
# Any read or parse failure used to count as "no messages yet", so the next
# whisper was written over the whole conversation.


def test_damaged_file_is_kept_aside_not_overwritten() -> None:
    save_whisper("Friend", _msg("first"))
    save_whisper("Friend", _msg("second"))
    path = _conversation_path("Friend")
    damaged = path.read_text(encoding="utf-8")[:-20]  # a write cut short
    path.write_text(damaged, encoding="utf-8")

    save_whisper("Friend", _msg("third"))

    kept = [p for p in path.parent.iterdir() if p != path]
    assert len(kept) == 1, "the damaged conversation must still be on disk"
    assert kept[0].read_text(encoding="utf-8") == damaged
    assert kept[0].name.startswith("friend.json.corrupt-")
    assert _texts() == ["third"]


def test_two_damaged_files_are_both_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    path = _conversation_path("Friend")
    # Both within the same second: the second must not replace the first.
    monkeypatch.setattr(whisper_module, "_timestamp", lambda: 1_000)

    for damaged in ("{broken one", "{broken two"):
        path.write_text(damaged, encoding="utf-8")
        save_whisper("Friend", _msg("new"))

    kept = sorted(p.read_text(encoding="utf-8") for p in path.parent.iterdir() if p != path)
    assert kept == ["{broken one", "{broken two"]


def test_valid_json_of_the_wrong_shape_is_kept_aside_too() -> None:
    path = _conversation_path("Friend")
    path.write_text('{"not": "a list"}', encoding="utf-8")

    save_whisper("Friend", _msg("new"))

    kept = [p for p in path.parent.iterdir() if p != path]
    assert [p.read_text(encoding="utf-8") for p in kept] == ['{"not": "a list"}']
    assert _texts() == ["new"]


def test_unreadable_file_is_left_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    save_whisper("Friend", _msg("first"))
    path = _conversation_path("Friend")
    saved = path.read_bytes()
    real_read_text = Path.read_text

    def failing_read_text(self: Path, *args: object, **kwargs: object) -> str:
        if self == path:
            raise OSError("Input/output error")
        return real_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

    # A read that fails says nothing about the contents: the file may be fine.
    with monkeypatch.context() as patched:
        patched.setattr(Path, "read_text", failing_read_text)
        save_whisper("Friend", _msg("second"))
        assert load_whispers("Friend") == []

    assert path.read_bytes() == saved
    assert [p.name for p in path.parent.iterdir()] == [path.name]


def test_failed_write_keeps_the_conversation(monkeypatch: pytest.MonkeyPatch) -> None:
    save_whisper("Friend", _msg("first"))
    path = _conversation_path("Friend")

    def refuse(_src: object, _dst: object) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as patched:
        patched.setattr(whisper_module.os, "replace", refuse)
        save_whisper("Friend", _msg("second"))

    assert _texts() == ["first"]
    assert [p.name for p in path.parent.iterdir()] == [path.name]


def test_damaged_entries_inside_a_readable_file_are_skipped() -> None:
    path = _conversation_path("Friend")
    path.write_text(json.dumps([{"id": "1", "text": "ok"}, "junk", None]), encoding="utf-8")

    assert _texts() == ["ok"]


# --- permissions ----------------------------------------------------------------


@posix_only
def test_whispers_are_private_to_the_user() -> None:
    old_umask = os.umask(0o022)
    try:
        save_whisper("Friend", _msg("first"))
    finally:
        os.umask(old_umask)
    path = _conversation_path("Friend")

    assert _mode(path) == 0o600
    assert _mode(path.parent) == 0o700


@posix_only
def test_existing_world_readable_store_is_tightened(data_dir: Path) -> None:
    directory = data_dir / "whispers"
    directory.mkdir(mode=0o755)
    directory.chmod(0o755)
    path = directory / "friend.json"
    path.write_text(json.dumps([{"id": "1", "text": "old"}]), encoding="utf-8")
    path.chmod(0o644)

    save_whisper("Friend", _msg("new"))

    assert _mode(directory) == 0o700
    assert _mode(path) == 0o600
    assert _texts() == ["old", "new"]
