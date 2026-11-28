"""Network text in the chat window's popups must never be parsed as markup.

A profile bio, a display name, a badge title and a Kick emote name are all
written by strangers. Qt labels and tooltips auto-detect rich text, so an
``<img src>`` in any of them made Qt open and decode a local file on the GUI
thread (``/dev/zero`` never returns). These tests feed markup through every
such sink in the user card, the user context menu, the emote picker, the
message delegate's emote tooltip and the tab bar.
"""

from __future__ import annotations

import os
import threading
import webbrowser
from datetime import datetime, timezone
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QPoint, QRect, Qt  # noqa: E402
from PySide6.QtGui import QColor, QHelpEvent, QImage, QTextDocument  # noqa: E402
from PySide6.QtGui import Qt as QtGuiNamespace  # noqa: E402  (home of mightBeRichText)
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QInputDialog,
    QLabel,
    QListView,
    QStyleOptionViewItem,
)

from livestream_list.chat.models import ChatBadge, ChatEmote, ChatMessage, ChatUser  # noqa: E402
from livestream_list.core import urls  # noqa: E402
from livestream_list.core.models import StreamPlatform  # noqa: E402
from livestream_list.core.settings import BuiltinChatSettings  # noqa: E402
from livestream_list.gui.safe_text import plain_tooltip  # noqa: E402

PLAIN = Qt.TextFormat.PlainText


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


@pytest.fixture
def image_markup(tmp_path: Path) -> str:
    """An ``<img>`` tag pointing at a real 260x180 local image."""
    path = tmp_path / "probe.png"
    image = QImage(260, 180, QImage.Format.Format_RGB32)
    image.fill(QColor("red"))
    assert image.save(str(path))
    return f'<img src="{path}">'


def _user(**overrides: object) -> ChatUser:
    fields: dict[str, object] = {
        "id": "1",
        "name": "someuser",
        "display_name": "SomeUser",
        "platform": StreamPlatform.TWITCH,
    }
    fields.update(overrides)
    return ChatUser(**fields)  # type: ignore[arg-type]


def _card(user: ChatUser | None = None, settings: BuiltinChatSettings | None = None):  # type: ignore[no-untyped-def]
    from livestream_list.gui.chat.user_card import UserCardPopup

    return UserCardPopup(user or _user(), 3, settings or BuiltinChatSettings())


# --- user card -------------------------------------------------------------


def test_bio_with_an_image_tag_does_not_load_the_image(qapp: QApplication, image_markup: str):
    card = _card()

    card.update_bio(image_markup)

    assert card._bio_label.textFormat() == PLAIN
    assert card._bio_label.text() == f'"{image_markup}"'
    # The image is 180 px tall; a label that decoded it would be at least that.
    assert card._bio_label.sizeHint().height() < 180


@pytest.mark.parametrize(
    ("method", "label_attr"),
    [
        ("update_pronouns", "_pronouns_label"),
        ("update_subscribers", "_followers_label"),
        ("update_country", "_country_label"),
        ("update_created_at", "_created_label"),
    ],
)
def test_async_card_fields_are_plain_text(qapp: QApplication, method: str, label_attr: str):
    card = _card()
    getattr(card, method)("<h1>Twitch Staff</h1>")
    label = getattr(card, label_attr)
    assert label.textFormat() == PLAIN
    assert "<h1>Twitch Staff</h1>" in label.text()


def test_youtube_joined_text_is_plain_text(qapp: QApplication):
    card = _card(_user(platform=StreamPlatform.YOUTUBE))
    card.update_created_at("Joined <b>never</b>")
    assert card._created_label.textFormat() == PLAIN
    assert card._created_label.text() == "Joined <b>never</b>"


def test_every_text_label_in_the_card_is_plain_text(qapp: QApplication):
    settings = BuiltinChatSettings()
    settings.user_nicknames["twitch:1"] = "<b>nick</b>"
    settings.user_notes["twitch:1"] = "<b>note</b>"
    card = _card(_user(name="<i>login</i>", display_name="<b>Display</b>"), settings)

    texts = {label.text(): label.textFormat() for label in card.findChildren(QLabel)}

    assert texts["<b>Display</b>"] == PLAIN
    assert texts["@<i>login</i>"] == PLAIN
    assert texts['("<b>nick</b>")'] == PLAIN
    assert texts['Note: "<b>note</b>"'] == PLAIN
    assert all(fmt == PLAIN for text, fmt in texts.items() if text)


def test_badge_tooltip_shows_the_title_literally(qapp: QApplication, image_markup: str):
    badge = ChatBadge(id="sub/1", name="subscriber", image_url="", title=image_markup)
    card = _card(_user(badges=[badge]))

    tooltips = [label.toolTip() for label in card.findChildren(QLabel) if label.toolTip()]

    assert tooltips == [plain_tooltip(image_markup)]


def _capture_opened_urls(monkeypatch: pytest.MonkeyPatch) -> tuple[list[str], threading.Event]:
    opened: list[str] = []
    done = threading.Event()

    def fake_open(url: str) -> None:
        opened.append(
            f"{url} on-gui-thread={threading.current_thread() is threading.main_thread()}"
        )
        done.set()

    def refuse(*_args: object, **_kwargs: object) -> bool:
        opened.append("webbrowser.open called directly")
        done.set()
        return False

    # Never let a regression start a real browser from the test run.
    monkeypatch.setattr(webbrowser, "open", refuse)
    monkeypatch.setattr(urls, "_open", fake_open)
    return opened, done


def test_open_channel_from_the_card_does_not_block_the_gui_thread(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
):
    opened, done = _capture_opened_urls(monkeypatch)
    card = _card()

    card._on_open_channel()

    assert done.wait(5)
    assert opened == ["https://twitch.tv/someuser on-gui-thread=False"]


# --- user context menu -----------------------------------------------------


def test_open_channel_from_the_menu_does_not_block_the_gui_thread(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
):
    from livestream_list.gui.chat.user_popup import UserContextMenu

    opened, done = _capture_opened_urls(monkeypatch)
    menu = UserContextMenu(_user(platform=StreamPlatform.KICK), BuiltinChatSettings())

    menu._open_channel()

    assert done.wait(5)
    assert opened == ["https://kick.com/someuser on-gui-thread=False"]


@pytest.mark.parametrize("action", ["_set_nickname", "_set_note"])
def test_input_dialog_prompt_shows_the_display_name_literally(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, action: str
):
    from livestream_list.gui.chat.user_popup import UserContextMenu

    prompts: list[str] = []

    def fake_get_text(parent, title, label, *args, **kwargs):  # type: ignore[no-untyped-def]
        prompts.append(label)
        return "", False

    monkeypatch.setattr(QInputDialog, "getText", fake_get_text)
    menu = UserContextMenu(_user(display_name="<img src=x>"), BuiltinChatSettings())

    getattr(menu, action)("twitch:1")

    # The prompt is an AutoText label owned by QInputDialog: render it the way
    # Qt will and check the name comes out as the characters that were typed.
    rendered = QTextDocument()
    rendered.setHtml(prompts[0])
    assert QtGuiNamespace.mightBeRichText(prompts[0])
    assert "<img src=x>" in rendered.toPlainText()


# --- emote picker ----------------------------------------------------------


def test_emote_picker_tooltips_show_the_name_literally(qapp: QApplication, image_markup: str):
    from livestream_list.gui.chat.emote_picker import EmotePickerWidget

    free = ChatEmote(id="1", name=image_markup, url_template="", provider="kick")
    locked = ChatEmote(id="2", name="<b>sub</b>", url_template="", provider="kick")
    picker = EmotePickerWidget()

    picker.set_emotes({"kick": [free, locked]}, locked_emote_names={"<b>sub</b>"})

    tooltips = {emote.id: button.toolTip() for button, emote in picker._all_buttons}
    assert tooltips == {
        "1": plain_tooltip(image_markup),
        "2": plain_tooltip("<b>sub</b>\nSubscribe to use"),
    }


# --- message delegate ------------------------------------------------------


def test_emote_tooltip_in_chat_shows_the_name_literally(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, image_markup: str
):
    from livestream_list.gui.chat import message_delegate
    from livestream_list.gui.chat.message_delegate import ChatMessageDelegate

    shown: list[str] = []
    monkeypatch.setattr(
        message_delegate.QToolTip, "showText", lambda _pos, text, *args: shown.append(text)
    )

    view = QListView()
    view.resize(380, 600)
    delegate = ChatMessageDelegate(BuiltinChatSettings(), view)
    token = f"[emote:37226:{image_markup}]"
    emote = ChatEmote(id="37226", name=image_markup, url_template="", provider="kick")
    message = ChatMessage(
        id="m1",
        user=_user(platform=StreamPlatform.KICK),
        text=token,
        timestamp=datetime.now(timezone.utc),
        platform=StreamPlatform.KICK,
        emote_positions=[(0, len(token), emote)],
    )

    class Index:
        def data(self, _role: int) -> ChatMessage:
            return message

        def row(self) -> int:
            return 0

    option = QStyleOptionViewItem()
    # Wide enough that the long emote token stays on the first line.
    option.rect = QRect(0, 0, 4000, 60)
    option.font = view.font()
    option.widget = view
    layout = delegate._compute_prefix_layout(option, message)
    over_emote = QPoint(layout.text_start_x + 3, layout.content_y + layout.line_height // 2)
    event = QHelpEvent(QEvent.Type.ToolTip, over_emote, over_emote)

    delegate.helpEvent(event, view, option, Index())  # type: ignore[arg-type]

    assert shown == [plain_tooltip(f"{image_markup}\n(Kick)")]


# --- tab bar ---------------------------------------------------------------


def test_tab_title_is_plain_text(qapp: QApplication):
    from livestream_list.gui.chat.chat_window import _TabButton

    tab = _TabButton(None, "<h1>Channel</h1>")

    assert tab._label.textFormat() == PLAIN
    assert tab._label.text() == "<h1>Channel</h1>"
