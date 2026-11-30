"""Text and URLs written by strangers must never be treated as markup or opened blindly."""

from __future__ import annotations

import pytest

from livestream_list.core import urls
from livestream_list.gui.safe_text import escape, plain_tooltip, safe_link


@pytest.mark.parametrize(
    "url",
    [
        "https://twitch.tv/somebody",
        "http://example.com/a?b=c#d",
        "HTTPS://Example.com",
    ],
)
def test_web_urls_are_accepted(url: str) -> None:
    assert urls.is_web_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "",
        None,
        42,
        "file:///etc/passwd",
        "file://attacker.example/share/setup.exe",
        "javascript:alert(1)",
        "steam://run/1",
        "//attacker.example/x",
        "https://",
        "twitch.tv/somebody",
        "https://example.com/a b",
        "https://example.com/\nPRIVMSG #x :y",
        "https://example.com/\x00",
    ],
)
def test_everything_else_is_rejected(url: object) -> None:
    assert not urls.is_web_url(url)


def test_open_url_refuses_non_web_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[str] = []
    monkeypatch.setattr(urls, "_open", opened.append)
    assert urls.open_url("file:///etc/passwd") is False
    assert opened == []


def test_open_url_runs_off_the_calling_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    seen: list[tuple[str, str]] = []
    done = threading.Event()

    def fake_open(url: str) -> None:
        seen.append((url, threading.current_thread().name))
        done.set()

    monkeypatch.setattr(urls, "_open", fake_open)
    assert urls.open_url("https://example.com/") is True
    assert done.wait(2)
    assert seen == [("https://example.com/", "open-url")]


def test_escape_neutralises_tags_and_quotes() -> None:
    assert escape('<img src="file:///dev/zero">') == (
        "&lt;img src=&quot;file:///dev/zero&quot;&gt;"
    )
    assert escape(None) == ""


def test_plain_tooltip_forces_rich_mode_so_escapes_decode() -> None:
    tip = plain_tooltip('a <b>title</b> & "more"\nexample.com')
    assert tip.startswith("<qt>") and tip.endswith("</qt>")
    assert "<b>" not in tip
    assert "&lt;b&gt;title&lt;/b&gt;" in tip
    assert "<br>example.com" in tip


def test_plain_tooltip_keeps_empty_empty() -> None:
    assert plain_tooltip("") == ""
    assert plain_tooltip(None) == ""


def test_safe_link_builds_an_escaped_anchor() -> None:
    assert safe_link("https://x.example/?a=1&b=2", "My <site>") == (
        '<a href="https://x.example/?a=1&amp;b=2">My &lt;site&gt;</a>'
    )


@pytest.mark.parametrize(
    "url",
    [
        "file:///home/victim/payload.desktop",
        'x"></a><a href="file:///etc/passwd',
        "javascript:alert(1)",
    ],
)
def test_safe_link_drops_the_link_for_unsafe_urls(url: str) -> None:
    out = safe_link(url, "Twitter")
    assert out == "Twitter"
