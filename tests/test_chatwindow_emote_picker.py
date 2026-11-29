"""The emote picker must not keep the tab pages it replaces.

``QTabWidget.clear()`` only detaches pages, so every rebuild left the old
scroll area and its buttons alive as hidden children: about 56 MB per open in
a channel with 2,000 emotes. And the picker rebuilt on almost every open,
because the chat widget hands it a freshly built dict each time.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent  # noqa: E402
from PySide6.QtWidgets import QApplication, QPushButton, QScrollArea  # noqa: E402

from livestream_list.chat.models import ChatEmote  # noqa: E402
from livestream_list.gui.chat.emote_picker import EmotePickerWidget  # noqa: E402


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance() or QApplication([])
    if not isinstance(app, QApplication):
        pytest.skip("a non-widget Qt application already exists in this process")
    return app


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / ".local" / "share"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / ".cache"))


def _emotes(
    prefix: str = "emote", counts: tuple[int, int] = (30, 20)
) -> dict[str, list[ChatEmote]]:
    """A fresh dict of fresh emote objects, as ChatWidget.set_emote_map builds."""
    return {
        provider: [
            ChatEmote(id=f"{provider}{i}", name=f"{prefix}{i}", url_template="", provider=provider)
            for i in range(count)
        ]
        for provider, count in zip(("twitch", "7tv"), counts)
    }


def _settle(app: QApplication) -> None:
    """Run the deferred tab builds and the deferred deletions."""
    for _ in range(10):
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_rebuilding_deletes_the_pages_it_replaces(qapp: QApplication):
    picker = EmotePickerWidget()

    for generation in range(5):
        picker.set_emotes(_emotes(prefix=f"gen{generation}_"))
        _settle(qapp)

    assert len(picker._all_buttons) == 50
    assert len(picker.findChildren(QPushButton)) == 50
    assert len(picker.findChildren(QScrollArea)) == picker._tabs.count() == 2


def test_the_same_emotes_in_a_new_dict_do_not_rebuild(qapp: QApplication):
    picker = EmotePickerWidget()
    picker.set_emotes(_emotes(), {"emote1"}, {"emote2"})
    _settle(qapp)
    built = [button for button, _ in picker._all_buttons]

    picker.set_emotes(_emotes(), {"emote1"}, {"emote2"})
    _settle(qapp)

    assert [button for button, _ in picker._all_buttons] == built


@pytest.mark.parametrize(
    "change",
    [
        {"emotes": _emotes(counts=(31, 20))},
        {"emotes": _emotes(prefix="renamed")},
        {"channel": {"emote1", "emote3"}},
        {"locked": set()},
    ],
    ids=["emote added", "emote renamed", "channel emotes changed", "emote unlocked"],
)
def test_a_real_change_still_rebuilds(qapp: QApplication, change: dict[str, object]):
    picker = EmotePickerWidget()
    picker.set_emotes(_emotes(), {"emote1"}, {"emote2"})
    _settle(qapp)
    built = [button for button, _ in picker._all_buttons]

    emotes: dict[str, list[ChatEmote]] = change.get("emotes", _emotes())  # type: ignore[assignment]
    locked: set[str] = change.get("locked", {"emote2"})  # type: ignore[assignment]
    picker.set_emotes(emotes, change.get("channel", {"emote1"}), locked)  # type: ignore[arg-type]
    _settle(qapp)

    assert [button for button, _ in picker._all_buttons] != built
    disabled = [emote.name for button, emote in picker._all_buttons if not button.isEnabled()]
    assert disabled == [e.name for group in emotes.values() for e in group if e.name in locked]
