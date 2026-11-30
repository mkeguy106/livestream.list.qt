"""Chat history loading: read from the end of the log, and survive odd lines."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

import livestream_list.chat.chat_log_store as log_module
from livestream_list.chat.chat_log_store import ChatLogWriter, _channel_log_dir, _msg_to_dict
from livestream_list.chat.models import ChatMessage, ChatUser
from livestream_list.core.models import StreamPlatform
from livestream_list.core.settings import ChatLoggingSettings

CHANNEL = "twitch:somechannel"


@pytest.fixture
def writer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ChatLogWriter:
    monkeypatch.setattr(log_module, "get_data_dir", lambda: tmp_path)
    settings = ChatLoggingSettings()
    settings.enabled = True
    return ChatLogWriter(settings)


def _line(index: int, text: str | None = None) -> str:
    message = ChatMessage(
        id=f"id-{index}",
        user=ChatUser(
            id=str(index),
            name=f"user{index}",
            display_name=f"User{index}",
            platform=StreamPlatform.TWITCH,
            color="#ff0000",
        ),
        text=f"m{index}" if text is None else text,
        timestamp=datetime(2026, 11, 28, 12, 0, index % 60, tzinfo=timezone.utc),
        platform=StreamPlatform.TWITCH,
    )
    return json.dumps(_msg_to_dict(message), ensure_ascii=False) + "\n"


def _write(day: str, content: str | bytes) -> Path:
    path = _channel_log_dir(CHANNEL) / f"{day}.jsonl"
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    return path


def _texts(messages: list[ChatMessage]) -> list[str]:
    return [m.text for m in messages]


def test_history_is_the_last_lines_oldest_first(writer: ChatLogWriter) -> None:
    _write("2026-11-28", "".join(_line(i) for i in range(50)))

    assert _texts(writer.load_recent_history(CHANNEL, 5)) == ["m45", "m46", "m47", "m48", "m49"]


def test_history_continues_into_the_previous_day(writer: ChatLogWriter) -> None:
    _write("2026-11-27", "".join(_line(i) for i in range(0, 5)))
    _write("2026-11-28", "".join(_line(i) for i in range(5, 8)))

    assert _texts(writer.load_recent_history(CHANNEL, 5)) == ["m3", "m4", "m5", "m6", "m7"]


def test_file_without_a_trailing_newline_and_with_blank_lines(writer: ChatLogWriter) -> None:
    _write("2026-11-28", _line(0) + "\n\n" + _line(1) + _line(2).rstrip("\n"))

    assert _texts(writer.load_recent_history(CHANNEL, 10)) == ["m0", "m1", "m2"]


def test_empty_and_missing_logs_give_no_history(writer: ChatLogWriter) -> None:
    assert writer.load_recent_history(CHANNEL, 10) == []
    _write("2026-11-28", "")
    assert writer.load_recent_history(CHANNEL, 10) == []


def test_lines_are_whole_whatever_the_block_size(
    writer: ChatLogWriter, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Emoji are four bytes each, so tiny blocks split both lines and characters.
    emoji = "\U0001f600"
    texts = [f"{emoji * (i % 7)} message {i} é中" for i in range(40)]
    _write("2026-11-28", "".join(_line(i, text) for i, text in enumerate(texts)))

    for block_size in (1, 2, 3, 7, 64, 4096):
        monkeypatch.setattr(log_module, "_HISTORY_BLOCK_BYTES", block_size)
        assert _texts(writer.load_recent_history(CHANNEL, 40)) == texts
        assert _texts(writer.load_recent_history(CHANNEL, 3)) == texts[-3:]


def test_only_the_end_of_a_large_log_is_read(
    writer: ChatLogWriter, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A busy channel's day file runs to tens of megabytes, and opening the chat
    # used to read all of it on the GUI thread to show 100 lines.
    path = _write("2026-11-28", "".join(_line(i) for i in range(20_000)))
    assert path.stat().st_size > 2_000_000

    bytes_read = 0
    real_open = Path.open

    class CountingFile:
        def __init__(self, handle: Any) -> None:
            self._handle = handle

        def read(self, size: int = -1) -> bytes:
            nonlocal bytes_read
            data: bytes = self._handle.read(size)
            bytes_read += len(data)
            return data

        def __getattr__(self, name: str) -> Any:
            return getattr(self._handle, name)

        def __enter__(self) -> CountingFile:
            return self

        def __exit__(self, *exc: object) -> None:
            self._handle.close()

    def counting_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        handle = real_open(self, *args, **kwargs)
        return CountingFile(handle) if self == path else handle

    def no_whole_file_read(self: Path, *args: Any, **kwargs: Any) -> str:
        raise AssertionError("history must not read the whole log")

    monkeypatch.setattr(Path, "open", counting_open)
    monkeypatch.setattr(Path, "read_text", no_whole_file_read)

    history = writer.load_recent_history(CHANNEL, 100)

    assert _texts(history) == [f"m{i}" for i in range(19_900, 20_000)]
    assert 0 < bytes_read < 200_000


@pytest.mark.parametrize(
    "odd_line",
    [
        b"null",
        b"42",
        b'"just a string"',
        b"[1, 2, 3]",
        b'{"id":"x","ts":12345,"t":"numeric timestamp"}',
        b'{"id":"x","ts":"2026-11-28T12:00:00+00:00","t":12345}',
        b'{"id":"x","ts":"2026-11-28T12:00:00+00:00","t":"hi","dn":["not","a","name"]}',
        b'{"id":"x","ts":"2026-11-28T12:00:00+00:00","t":"truncated',
        b"not json at all",
        b'{"t":"bad utf-8 \xff\xfe"}',
    ],
)
def test_one_odd_line_costs_only_that_line(odd_line: bytes, writer: ChatLogWriter) -> None:
    # Any of these used to abandon the file, hiding everything older than it.
    before = "".join(_line(i) for i in range(5)).encode()
    after = "".join(_line(i) for i in range(5, 8)).encode()
    _write("2026-11-28", before + odd_line + b"\n" + after)

    assert _texts(writer.load_recent_history(CHANNEL, 100)) == [f"m{i}" for i in range(8)]
