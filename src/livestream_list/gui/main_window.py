"""Main window and UI components for the Qt application."""

import fnmatch
import json
import logging
import subprocess
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, cast

from PySide6.QtCore import QEvent, QModelIndex, QObject, QPoint, Qt, QTimer, Signal
from PySide6.QtGui import (
    QCloseEvent,
    QGuiApplication,
    QKeySequence,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QResizeEvent,
    QShortcut,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QStatusBar,
    QToolBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..core.chat import ChatLauncher
from ..core.models import Channel, Livestream, SortMode, StreamPlatform
from ..core.settings import ThemeMode
from .dialogs import (
    AboutDialog,
    AddChannelDialog,
    ExportDialog,
    PreferencesDialog,
)
from .kwin_placement import PLACEMENT_ROLE_MAIN, Rect
from .safe_text import set_plain_text
from .stream_list import StreamListModel, StreamRole, StreamRowDelegate
from .theme import ThemeManager, contrasting_text_color, get_app_stylesheet, get_theme
from .window_utils import apply_always_on_top

if TYPE_CHECKING:
    from ..core.monitor import StreamMonitor
    from .app import Application

logger = logging.getLogger(__name__)

WIKI_URL = "https://github.com/mkeguy106/livestream.list.qt/wiki"


def _count(n: int, singular: str, plural: str | None = None) -> str:
    """ "1 channel", "3 channels"."""
    return f"{n} {singular if n == 1 else plural or singular + 's'}"


def ask(
    parent: QWidget | None,
    title: str,
    text: str,
    buttons: list[str],
    *,
    default: str | None = None,
    cancel: str = "Cancel",
    icon: QMessageBox.Icon = QMessageBox.Icon.Question,
) -> str:
    """Ask a question whose answers are buttons that name what they do.

    Returns the label of the button that was clicked. Closing the box, or
    pressing Escape, counts as ``cancel`` whether or not there is a button
    with that label.

    The text is shown literally. Message texts here carry channel names, file
    contents and error strings, and a QMessageBox would otherwise render
    anything that looks like HTML.
    """
    box = QMessageBox(parent)
    box.setIcon(icon)
    box.setWindowTitle(title)
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(text)
    made: dict[str, QAbstractButton] = {}
    for label in buttons:
        role = (
            QMessageBox.ButtonRole.RejectRole
            if label == cancel
            else (QMessageBox.ButtonRole.AcceptRole)
        )
        made[label] = box.addButton(label, role)
    if cancel in made:
        box.setEscapeButton(made[cancel])
    default_button = made.get(default or buttons[0])
    if isinstance(default_button, QPushButton):
        box.setDefaultButton(default_button)
    box.exec()
    clicked = box.clickedButton()
    for label, button in made.items():
        if clicked == button:
            return label
    return cancel


def tell(
    parent: QWidget | None,
    title: str,
    text: str,
    icon: QMessageBox.Icon = QMessageBox.Icon.Information,
) -> None:
    """Show a message with a single OK button. The text is shown literally."""
    ask(parent, title, text, ["OK"], cancel="OK", icon=icon)


# --- Reading an export file -------------------------------------------------------


class ImportFileError(Exception):
    """The chosen file cannot be imported. The message is a sentence for the user."""


@dataclass
class ImportFile:
    """What an export file holds, checked in full before anything is applied."""

    # Each channel with whether the file marked it for auto-play. The channels
    # themselves never carry that mark: see MainWindow._import_from_file.
    channels: list[tuple[Channel, bool]] = field(default_factory=list)
    settings: dict[str, Any] | None = None
    # Entries left out: platforms this version does not know, by the name the
    # file used, and entries that are not channel entries at all.
    unknown_platforms: list[str] = field(default_factory=list)
    unreadable_entries: int = 0


def _not_an_export(reason: str) -> ImportFileError:
    return ImportFileError(
        f"This file is not a Livestream List export ({reason}). "
        "Choose a file that was saved with File > Export."
    )


def read_import_file(file_path: str) -> ImportFile:
    """Read and check an export file without changing anything.

    Raises ImportFileError when the file is not an export at all. Single
    entries that cannot be used (an unknown platform, as in a file written by
    a newer version, or something that is not a channel entry) are left out
    and counted, the same way the channel list on disk is loaded.
    """
    try:
        # utf-8-sig: a file that went through a Windows editor may start with a BOM
        with open(file_path, encoding="utf-8-sig") as f:
            data = json.load(f)
    except OSError as e:
        raise ImportFileError(f"The file could not be opened ({e.strerror or e}).") from e
    except ValueError as e:  # not JSON, or not text at all
        raise _not_an_export("it is not valid JSON") from e

    if not isinstance(data, dict):
        raise _not_an_export("it does not have the layout of an export")
    raw_channels = data.get("channels", [])
    if not isinstance(raw_channels, list):
        raise _not_an_export("its channel list is not a list")
    raw_settings = data.get("settings")
    if raw_settings is not None and not isinstance(raw_settings, dict):
        raise _not_an_export("its settings are not in the expected form")

    contents = ImportFile(settings=raw_settings)
    seen: set[str] = set()
    for entry in raw_channels:
        if not isinstance(entry, dict):
            contents.unreadable_entries += 1
            continue
        channel_id = entry.get("channel_id")
        platform_value = entry.get("platform")
        if not isinstance(channel_id, str) or not channel_id.strip():
            contents.unreadable_entries += 1
            continue
        if not isinstance(platform_value, str):
            contents.unreadable_entries += 1
            continue
        try:
            platform = StreamPlatform(platform_value)
        except ValueError:
            contents.unknown_platforms.append(platform_value)
            continue
        display_name = entry.get("display_name")
        channel = Channel(
            channel_id=channel_id.strip(),
            platform=platform,
            display_name=display_name if isinstance(display_name, str) else None,
            favorite=entry.get("favorite") is True,
            dont_notify=entry.get("dont_notify") is True,
        )
        if channel.unique_key in seen:
            continue
        seen.add(channel.unique_key)
        contents.channels.append((channel, entry.get("auto_launch") is True))

    if not contents.channels and contents.settings is None:
        if raw_channels:
            raise _not_an_export("none of its channel entries could be read")
        raise _not_an_export("it contains no channels and no settings")
    return contents


# Kinds of setting a file may contain that are never imported, by the prefix
# or name apply_imported_settings() reports. Window geometry is refused too,
# but it is not something the user would expect to travel, so it has no entry
# and is never mentioned.
_NEVER_IMPORTED_KINDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "program paths or arguments",
        (
            "streamlink.path",
            "streamlink.player",
            "streamlink.player_args",
            "streamlink.additional_args",
        ),
    ),
    ("folders", ("streamlink.record_directory", "logging.log_directory")),
    (
        "sound file locations",
        ("notifications.custom_sound_path", "notifications.mention_custom_sound_path"),
    ),
    ("logins", ("twitch.", "youtube.", "kick.", "chaturbate.")),
)


def never_imported_sentence(refused: list[str]) -> str:
    """One sentence about the settings an import leaves alone.

    ``refused`` is what apply_imported_settings() returned: the dotted names of
    the fields the file tried to set. They are turned into everyday words; a
    settings-file field name means nothing to the person reading the message.
    """
    kinds = [
        kind
        for kind, names in _NEVER_IMPORTED_KINDS
        if any(name.startswith(names) for name in refused)
    ]
    if not kinds:
        return "Program paths and arguments, folders and logins are never imported."
    listed = kinds[0] if len(kinds) == 1 else ", ".join(kinds[:-1]) + " and " + kinds[-1]
    return f"The file also set {listed}. Those are never imported, so yours were left as they are."


class _WhisperBanner(QWidget):
    """Banner shown when a whisper is received — click to open chat.

    Flashes between two colors for 60 seconds, then stays solid.
    """

    open_clicked = Signal(str, str)  # sender_name, sender_id

    _COLOR_A = "#5b21b6"  # Muted purple
    _COLOR_B = "#7c3aed"  # Lighter purple

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._sender_name = ""
        self._sender_id = ""
        self._flash_on = False

        self._flash_timer = QTimer(self)
        self._flash_timer.setInterval(500)  # Toggle every 500ms = 1 flash/sec
        self._flash_timer.timeout.connect(self._toggle_flash)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 6, 32, 6)  # Right padding for close btn
        layout.setSpacing(8)

        self._label = QLabel()
        self._label.setStyleSheet("color: #ffffff; background: transparent; font-weight: bold;")
        layout.addWidget(self._label, 1)

        self._open_btn = QPushButton("Open Chat")
        self._open_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._open_btn.clicked.connect(self._on_open)
        self._open_btn.setStyleSheet("""
            QPushButton {
                background-color: rgba(255, 255, 255, 0.2);
                color: #ffffff;
                border: 1px solid rgba(255, 255, 255, 0.3);
                border-radius: 4px;
                padding: 4px 12px;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: rgba(255, 255, 255, 0.4);
            }
        """)
        layout.addWidget(self._open_btn)

        # Close button as overlay (not in layout)
        self._close_btn = QPushButton("\u00d7", self)
        self._close_btn.setFixedSize(20, 20)
        self._close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._close_btn.clicked.connect(self._dismiss)
        self._close_btn.setStyleSheet("""
            QPushButton {
                background-color: rgba(0, 0, 0, 0.2);
                color: #ffffff;
                border: none;
                border-radius: 10px;
                font-size: 14px;
                font-weight: bold;
                padding: 0;
            }
            QPushButton:hover {
                background-color: rgba(0, 0, 0, 0.4);
            }
        """)
        self._close_btn.raise_()

        self._set_bg(self._COLOR_A)

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802
        """Enable stylesheet backgrounds on custom QWidget subclass."""
        from PySide6.QtWidgets import QStyle, QStyleOption

        opt = QStyleOption()
        opt.initFrom(self)
        painter = QPainter(self)
        self.style().drawPrimitive(QStyle.PrimitiveElement.PE_Widget, opt, painter, self)

    def _set_bg(self, bg_color: str) -> None:
        """Update only the banner background color."""
        self.setStyleSheet(f"_WhisperBanner {{ background-color: {bg_color}; }}")

    def set_whisper(self, sender_name: str, sender_id: str) -> None:
        """Update the banner with the latest whisper sender and start flashing."""
        self._sender_name = sender_name
        self._sender_id = sender_id
        # The sender's display name is whatever the other side chose
        set_plain_text(self._label, f"Whisper from {sender_name}")
        self._flash_on = False
        self._set_bg(self._COLOR_A)
        self._flash_timer.start()
        QTimer.singleShot(60000, self._stop_flash)
        self.show()

    def _toggle_flash(self) -> None:
        self._flash_on = not self._flash_on
        self._set_bg(self._COLOR_B if self._flash_on else self._COLOR_A)

    def _stop_flash(self) -> None:
        self._flash_timer.stop()
        self._set_bg(self._COLOR_A)

    def _on_open(self) -> None:
        self._flash_timer.stop()
        self.open_clicked.emit(self._sender_name, self._sender_id)
        self.hide()

    def _dismiss(self) -> None:
        self._flash_timer.stop()
        self.hide()

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802
        super().resizeEvent(event)
        cs = self._close_btn.width()
        self._close_btn.move(self.width() - cs - 6, (self.height() - cs) // 2)


class MainWindow(QMainWindow):
    """Main application window."""

    _console_requested = Signal(str, str, object)  # stream_key, channel_name, output reader
    _play_blocked = Signal(str)  # status message when play is blocked
    _stream_launched = Signal(str)  # channel display name — emitted after process starts
    _room_status_checked = Signal()  # Chaturbate room status updated, repaint needed

    def __init__(self, app: "Application"):
        super().__init__()
        self.app = app
        self._stream_model: StreamListModel | None = None
        self._stream_delegate: StreamRowDelegate | None = None
        self._stream_keys_order: list[str] = []  # Track order for fast path check
        self._initial_check_complete = False
        self._name_filter = ""
        self._platform_filter: StreamPlatform | None = None
        self._chat_launcher = ChatLauncher(app.settings.chat)
        self._force_quit = False  # When True, closeEvent quits instead of minimizing
        # Anchor row for shift+click, remembered by stream_key: a row number
        # goes stale as soon as the list is re-sorted or filtered.
        self._selection_anchor_key: str | None = None
        self._last_double_click_pos: QPoint | None = None  # viewport coordinates
        self._applied_theme: dict[str, str] | None = None  # colors last applied here
        self._console_windows: dict[str, Any] = {}  # stream_key -> StreamlinkConsoleWindow
        self._console_requested.connect(self._open_console_window)
        self._play_blocked.connect(self.set_status)
        self._stream_launched.connect(self._on_stream_launched)
        self._room_status_checked.connect(self._on_room_status_checked)

        # Debounce mechanism for refresh_stream_list to prevent rapid successive calls
        self._refresh_pending = False
        self._refresh_in_progress = False
        self._refresh_debounce_timer = QTimer(self)
        self._refresh_debounce_timer.setSingleShot(True)
        self._refresh_debounce_timer.setInterval(100)  # 100ms debounce
        self._refresh_debounce_timer.timeout.connect(self._do_refresh_stream_list)

        self._setup_ui()
        self._setup_shortcuts()
        self._connect_signals()
        self._apply_settings()

    def _setup_ui(self) -> None:
        """Set up the main window UI."""
        self.setWindowTitle("Livestream List (Qt)")
        self.setMinimumWidth(460)
        self.resize(self.app.settings.window.width, self.app.settings.window.height)
        # Restore window position. On Wayland move() is ignored by the
        # compositor, so this is handed to KWin (see gui/kwin_placement.py),
        # which also reports the true position back for saving. If the saved
        # spot is no longer on any screen, no placement is emitted and the
        # compositor places the window as it normally would.
        ws = self.app.settings.window
        saved = (
            Rect(x=ws.x, y=ws.y, width=ws.width, height=ws.height)
            if ws.x is not None and ws.y is not None
            else None
        )
        self.app.placement.register_window(PLACEMENT_ROLE_MAIN, self.windowTitle(), saved)
        if saved is not None and not self.app.placement.available:
            self._restore_position_with_qt(saved.x, saved.y)

        # Central widget
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # Menu bar
        self._create_menu_bar()

        # Toolbar (includes all buttons, filters, and sort)
        self._create_toolbar()

        # Whisper notification banner (hidden by default)
        self._whisper_banner = _WhisperBanner(parent=central)
        self._whisper_banner.open_clicked.connect(self._on_whisper_banner_clicked)
        self._whisper_banner.hide()
        layout.addWidget(self._whisper_banner)

        # Stacked widget for different views
        self.stack = QStackedWidget()
        layout.addWidget(self.stack, 1)

        # Loading page
        loading_page = QWidget()
        loading_layout = QVBoxLayout(loading_page)
        loading_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.loading_label = QLabel("Loading channels...")
        self.loading_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        loading_layout.addWidget(self.loading_label)

        self.loading_progress = QProgressBar()
        self.loading_progress.setMaximumWidth(300)
        self.loading_progress.setRange(0, 0)  # Indeterminate
        loading_layout.addWidget(self.loading_progress, 0, Qt.AlignmentFlag.AlignCenter)

        self.loading_detail = QLabel("")
        self.loading_detail.setAlignment(Qt.AlignmentFlag.AlignCenter)
        loading_layout.addWidget(self.loading_detail)

        self.stack.addWidget(loading_page)  # Index 0

        # Empty page
        empty_page = QWidget()
        empty_layout = QVBoxLayout(empty_page)
        empty_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_label = QLabel("No channels added yet.\nClick the + button to add a channel.")
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_layout.addWidget(self.empty_label)
        self.stack.addWidget(empty_page)  # Index 1

        # All offline page
        all_offline_page = QWidget()
        all_offline_layout = QVBoxLayout(all_offline_page)
        all_offline_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.all_offline_label = QLabel("All channels are offline")
        self.all_offline_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        all_offline_layout.addWidget(self.all_offline_label)
        self.stack.addWidget(all_offline_page)  # Index 2

        # Stream list page (virtualized QListView)
        list_page = QWidget()
        list_layout = QVBoxLayout(list_page)
        list_layout.setContentsMargins(0, 0, 0, 0)

        # Create model and delegate
        self._stream_model = StreamListModel(parent=self)
        self._stream_delegate = StreamRowDelegate(self.app.settings, parent=self)

        # Connect delegate signals
        self._stream_delegate.play_clicked.connect(self._on_play_stream)
        self._stream_delegate.stop_clicked.connect(self._on_stop_stream)
        self._stream_delegate.favorite_clicked.connect(self._on_toggle_favorite)
        self._stream_delegate.auto_launch_clicked.connect(self._on_toggle_auto_launch)
        self._stream_delegate.chat_clicked.connect(self._on_open_chat)
        self._stream_delegate.browser_clicked.connect(self._on_open_browser)
        self._stream_delegate.room_status_requested.connect(self._check_room_status_async)
        self._stream_model.selection_changed.connect(self._update_selection_count)

        # Create virtualized list view
        self.stream_list = QListView()
        self.stream_list.setModel(self._stream_model)
        self.stream_list.setItemDelegate(self._stream_delegate)
        self.stream_list.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.stream_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.stream_list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.stream_list.setUniformItemSizes(False)
        self.stream_list.setSpacing(0)

        # Enable mouse tracking for tooltip events on hover
        self.stream_list.setMouseTracking(True)
        self.stream_list.viewport().setMouseTracking(True)

        # Connect signals
        self.stream_list.doubleClicked.connect(self._on_item_double_clicked)
        self.stream_list.viewport().installEventFilter(self)

        # Clear button rects on scroll to prevent stale click detection
        self.stream_list.verticalScrollBar().valueChanged.connect(
            lambda: self._stream_delegate.clear_button_rects()
        )

        # Video preview on hover (lazy init — QtMultimedia may not be available in CI)
        self._preview_controller: Any = None
        self._preview_controller_checked = False

        list_layout.addWidget(self.stream_list)

        self.stack.addWidget(list_page)  # Index 3

        # Selection action bar
        self.selection_bar = QWidget()
        selection_layout = QHBoxLayout(self.selection_bar)
        selection_layout.setContentsMargins(8, 4, 8, 4)

        select_all_btn = QPushButton("Select All")
        select_all_btn.clicked.connect(self._select_all)
        selection_layout.addWidget(select_all_btn)

        deselect_all_btn = QPushButton("Deselect All")
        deselect_all_btn.clicked.connect(self._deselect_all)
        selection_layout.addWidget(deselect_all_btn)

        selection_layout.addStretch()

        self.selection_count_label = QLabel("0 selected")
        selection_layout.addWidget(self.selection_count_label)

        selection_layout.addStretch()

        self.delete_selected_btn = QPushButton("Delete Selected")
        self.delete_selected_btn.clicked.connect(self._delete_selected)
        selection_layout.addWidget(self.delete_selected_btn)

        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self._exit_selection_mode)
        selection_layout.addWidget(cancel_btn)

        self.selection_bar.setVisible(False)
        layout.addWidget(self.selection_bar)

        # Status bar
        self.status_bar = QStatusBar()
        self.status_bar.setSizeGripEnabled(False)
        self.setStatusBar(self.status_bar)

        self.status_label = QLabel("Ready")
        # Status messages carry channel names and server error strings
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.status_bar.addWidget(self.status_label, 1)

        self.live_count_label = QLabel("")
        self.live_count_label.setContentsMargins(0, 0, 6, 0)
        self.status_bar.addPermanentWidget(self.live_count_label)

    def _create_menu_bar(self) -> None:
        """Create the menu bar."""
        menubar = self.menuBar()
        menubar.setContextMenuPolicy(Qt.ContextMenuPolicy.PreventContextMenu)

        # File menu
        file_menu = menubar.addMenu("&File")

        add_action = file_menu.addAction("&Add Channel")
        add_action.setShortcut("Ctrl+N")
        add_action.triggered.connect(self.show_add_channel_dialog)

        file_menu.addSeparator()

        export_action = file_menu.addAction("&Export...")
        export_action.triggered.connect(self.show_export_dialog)

        import_action = file_menu.addAction("&Import...")
        import_action.triggered.connect(self.show_import_dialog)

        file_menu.addSeparator()

        quit_action = file_menu.addAction("&Quit")
        quit_action.setShortcut("Ctrl+Q")
        quit_action.triggered.connect(self._quit_app)

        # Chat menu
        chat_menu = menubar.addMenu("&Chat")

        whisper_action = chat_menu.addAction("New &Whisper...")
        whisper_action.setShortcut("Ctrl+W")
        whisper_action.triggered.connect(self._on_new_whisper)

        chat_menu.addSeparator()

        chat_settings_action = chat_menu.addAction("&Settings...")
        chat_settings_action.triggered.connect(self._show_chat_preferences)

        # Edit menu
        edit_menu = menubar.addMenu("&Edit")

        refresh_action = edit_menu.addAction("&Refresh")
        refresh_action.setShortcut("Ctrl+R")
        refresh_action.triggered.connect(self._on_refresh)

        edit_menu.addSeparator()

        select_action = edit_menu.addAction("&Select Mode")
        select_action.triggered.connect(self._toggle_selection_mode)

        edit_menu.addSeparator()

        prefs_action = edit_menu.addAction("&Preferences")
        prefs_action.setShortcut("Ctrl+,")
        prefs_action.triggered.connect(self.show_preferences_dialog)

        edit_menu.addSeparator()

        # Theme submenu
        self._theme_menu = edit_menu.addMenu("&Theme")
        self._populate_theme_menu()

        # View menu
        view_menu = menubar.addMenu("&View")

        self._always_on_top_action = view_menu.addAction("Always on &Top")
        self._always_on_top_action.setCheckable(True)
        self._always_on_top_action.setChecked(self.app.settings.window.always_on_top)
        self._always_on_top_action.toggled.connect(self._toggle_always_on_top)

        view_menu.addSeparator()

        zoom_in_action = view_menu.addAction("Zoom &In")
        zoom_in_action.setShortcut("Ctrl+=")
        zoom_in_action.triggered.connect(self._zoom_in)

        zoom_out_action = view_menu.addAction("Zoom &Out")
        zoom_out_action.setShortcut("Ctrl+-")
        zoom_out_action.triggered.connect(self._zoom_out)

        view_menu.addSeparator()

        self._hide_offline_action = view_menu.addAction("&Hide Offline")
        self._hide_offline_action.setCheckable(True)
        self._hide_offline_action.setChecked(self.app.settings.hide_offline)
        self._hide_offline_action.triggered.connect(self._on_filter_changed)

        self._favorites_action = view_menu.addAction("&Favorites Only")
        self._favorites_action.setCheckable(True)
        self._favorites_action.setChecked(self.app.settings.favorites_only)
        self._favorites_action.triggered.connect(self._on_filter_changed)

        self._auto_launch_action = view_menu.addAction("Auto &Play Only")
        self._auto_launch_action.setCheckable(True)
        self._auto_launch_action.setChecked(self.app.settings.auto_launch_only)
        self._auto_launch_action.triggered.connect(self._on_filter_changed)

        view_menu.addSeparator()

        trash_action = view_menu.addAction("&Trash Bin...")
        trash_action.triggered.connect(self._show_trash_dialog)

        # Help menu
        help_menu = menubar.addMenu("&Help")

        about_action = help_menu.addAction("&About")
        about_action.triggered.connect(self._show_about)

        # Style cycle button in top-right corner of menu bar
        self.style_btn = QToolButton()
        self.style_btn.setStyleSheet("QToolButton { border: none; padding: 2px 6px; }")
        self.style_btn.clicked.connect(self._cycle_ui_style)
        self._update_style_btn()
        menubar.setCornerWidget(self.style_btn, Qt.Corner.TopRightCorner)

    def _create_toolbar(self) -> None:
        """Create the toolbar."""
        toolbar = QToolBar()
        toolbar.setMovable(False)
        toolbar.setContextMenuPolicy(Qt.ContextMenuPolicy.PreventContextMenu)
        self.addToolBar(toolbar)

        # Add channel button
        add_btn = QToolButton()
        add_btn.setText("+")
        add_btn.setToolTip("Add channel (Ctrl+N)")
        add_btn.clicked.connect(self.show_add_channel_dialog)
        toolbar.addWidget(add_btn)

        # Refresh button
        refresh_btn = QToolButton()
        refresh_btn.setText("↻")
        refresh_btn.setToolTip("Refresh (Ctrl+R)")
        refresh_btn.clicked.connect(self._on_refresh)
        toolbar.addWidget(refresh_btn)

        toolbar.addSeparator()

        # Selection mode button
        self.select_btn = QToolButton()
        self.select_btn.setText("☑")
        self.select_btn.setToolTip("Selection mode (Escape to exit, Shift+click for range)")
        self.select_btn.setCheckable(True)
        self.select_btn.clicked.connect(self._toggle_selection_mode)
        toolbar.addWidget(self.select_btn)

        self.preview_btn = QToolButton()
        self.preview_btn.setText("👁")
        self.preview_btn.setToolTip("Toggle live preview on hover")
        self.preview_btn.setCheckable(True)
        self.preview_btn.setChecked(self.app.settings.streamlink.preview_on_hover)
        self.preview_btn.clicked.connect(self._toggle_preview)
        toolbar.addWidget(self.preview_btn)

        self.auto_play_btn = QToolButton()
        self.auto_play_btn.setText("A")
        self.auto_play_btn.setObjectName("autoPlayButton")
        self.auto_play_btn.setCheckable(True)
        self.auto_play_btn.setChecked(self.app.settings.streamlink.auto_play_enabled)
        self.auto_play_btn.clicked.connect(self._toggle_auto_play)
        self._update_auto_play_button_style()
        toolbar.addWidget(self.auto_play_btn)

        # Spacer to push filters to the right
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        toolbar.addWidget(spacer)

        # Name filter
        self.name_filter_edit = QLineEdit()
        self.name_filter_edit.setPlaceholderText("Filter by name...")
        self.name_filter_edit.setAccessibleName("Filter channels by name")
        self.name_filter_edit.setMaximumWidth(200)
        self.name_filter_edit.textChanged.connect(self._on_name_filter_changed)
        toolbar.addWidget(self.name_filter_edit)

        # Platform filter
        self.platform_combo = QComboBox()
        self.platform_combo.setAccessibleName("Filter by platform")
        self.platform_combo.addItem("All", None)
        self.platform_combo.addItem("Twitch", StreamPlatform.TWITCH)
        self.platform_combo.addItem("YouTube", StreamPlatform.YOUTUBE)
        self.platform_combo.addItem("Kick", StreamPlatform.KICK)
        self.platform_combo.addItem("Chaturbate", StreamPlatform.CHATURBATE)
        self.platform_combo.currentIndexChanged.connect(self._on_filter_changed)
        toolbar.addWidget(self.platform_combo)

        # Sort dropdown
        self.sort_combo = QComboBox()
        self.sort_combo.setAccessibleName("Sort channels by")
        self.sort_combo.addItem("Name", SortMode.NAME)
        self.sort_combo.addItem("Viewers", SortMode.VIEWERS)
        self.sort_combo.addItem("Playing", SortMode.PLAYING)
        self.sort_combo.addItem("Last Seen", SortMode.LAST_SEEN)
        self.sort_combo.addItem("Time Live", SortMode.TIME_LIVE)
        self.sort_combo.setCurrentIndex(self.app.settings.sort_mode.value)
        self.sort_combo.currentIndexChanged.connect(self._on_sort_changed)
        toolbar.addWidget(self.sort_combo)

    def _setup_shortcuts(self) -> None:
        """Set up keyboard shortcuts."""
        QShortcut(QKeySequence("F5"), self, self._on_refresh)
        QShortcut(QKeySequence("Escape"), self, self._on_escape)
        QShortcut(QKeySequence("Delete"), self, self._on_delete_key)
        QShortcut(QKeySequence("Ctrl+A"), self, self._on_ctrl_a)

    def _connect_signals(self) -> None:
        """Connect application signals."""
        self.app.stream_online.connect(self._on_stream_online)
        self.app.refresh_complete.connect(self._on_refresh_complete)
        self.app.refresh_error.connect(self._on_refresh_error)

    def _apply_settings(self) -> None:
        """Apply current settings to the UI."""
        self._hide_offline_action.setChecked(self.app.settings.hide_offline)
        self._favorites_action.setChecked(self.app.settings.favorites_only)
        self._auto_launch_action.setChecked(self.app.settings.auto_launch_only)
        self.sort_combo.setCurrentIndex(self.app.settings.sort_mode.value)
        # Toolbar buttons that mirror a setting. Preferences ("Reset to
        # Defaults") and an import both change these behind the buttons' backs.
        self.preview_btn.setChecked(self.app.settings.streamlink.preview_on_hover)
        self.auto_play_btn.setChecked(self.app.settings.streamlink.auto_play_enabled)
        self._update_auto_play_button_style()
        self._update_style_btn()
        # Invalidate delegate cache in case layout settings changed
        if self._stream_delegate:
            self._stream_delegate.invalidate_size_cache()
        # Apply theme
        self._apply_theme()
        # The tray menu mirrors the notifications setting
        tray_icon = getattr(self.app, "tray_icon", None)
        if tray_icon:
            tray_icon.update_notifications_state()
        # Apply always-on-top (deferred so the window is fully mapped first)
        if self.app.settings.window.always_on_top:
            QTimer.singleShot(100, lambda: apply_always_on_top([self], True))

    def set_loading_complete(self) -> None:
        """Switch from loading view to appropriate content view."""
        self._update_view()

    def set_status(self, message: str) -> None:
        """Set the status bar message."""
        self.status_label.setText(message)

    def set_loading_status(self, message: str, detail: str = "") -> None:
        """Set loading status message."""
        self.loading_label.setText(message)
        self.loading_detail.setText(detail)

    def refresh_stream_list(self) -> None:
        """Refresh the stream list display (rate-limited to prevent rapid successive calls)."""
        if self._refresh_in_progress:
            # A refresh is already running, queue another one for when it's done
            self._refresh_pending = True
            return
        if self._refresh_debounce_timer.isActive():
            # Recently refreshed, schedule another after cooldown
            self._refresh_pending = True
            return
        # Do immediate update
        self._refresh_in_progress = True
        try:
            self._update_view()
        finally:
            self._refresh_in_progress = False
            # Start cooldown timer to prevent rapid successive refreshes
            self._refresh_debounce_timer.start()

    def _do_refresh_stream_list(self) -> None:
        """Actually perform the refresh (called after debounce delay)."""
        if not self._refresh_pending:
            return
        self._refresh_pending = False
        self._refresh_in_progress = True
        try:
            self._update_view()
        finally:
            self._refresh_in_progress = False
            # If another refresh was requested while we were running, schedule it
            if self._refresh_pending:
                self._refresh_debounce_timer.start()

    def _update_view(self) -> None:
        """Update the view based on current state."""
        import time

        t0 = time.perf_counter()
        monitor = self.app.monitor
        if not monitor:
            self.stack.setCurrentIndex(0)  # Loading
            return

        channels = monitor.channels
        if self._stream_model:
            self._stream_model.prune_selection(ch.unique_key for ch in channels)
        if not channels:
            self.stack.setCurrentIndex(1)  # Empty
            self._update_live_count()
            return

        # Get filtered and sorted livestreams
        t1 = time.perf_counter()
        livestreams = self._get_filtered_sorted_livestreams()
        t2 = time.perf_counter()
        if t2 - t1 > 0.05:
            logger.warning(f"_get_filtered_sorted_livestreams took {(t2 - t1) * 1000:.1f}ms")

        if not livestreams:
            # Check why empty
            if self._hide_offline_action.isChecked():
                if not self._initial_check_complete:
                    self.all_offline_label.setText("Checking stream status...")
                else:
                    self.all_offline_label.setText("All channels are offline")
            elif self._favorites_action.isChecked():
                self.all_offline_label.setText("No favorite channels")
            elif self._auto_launch_action.isChecked():
                self.all_offline_label.setText("No auto-play channels")
            elif self._name_filter:
                self.all_offline_label.setText(f"No channels match '{self._name_filter}'")
            elif self._platform_filter:
                platform_name = (
                    self._platform_filter.value
                    if hasattr(self._platform_filter, "value")
                    else str(self._platform_filter)
                )
                self.all_offline_label.setText(f"No {platform_name} channels")
            else:
                self.all_offline_label.setText("No channels to show")
            self.stack.setCurrentIndex(2)  # All offline
            self._update_live_count()
            return

        # Show list
        self.stack.setCurrentIndex(3)
        t3 = time.perf_counter()
        self._populate_list(livestreams)
        t4 = time.perf_counter()
        self._update_live_count()
        t5 = time.perf_counter()
        total = t5 - t0
        if total > 0.1:
            logger.warning(
                f"_update_view took {total * 1000:.1f}ms "
                f"(filter/sort: {(t2 - t1) * 1000:.1f}ms, populate: {(t4 - t3) * 1000:.1f}ms)"
            )

    def _get_filtered_sorted_livestreams(self) -> list[Livestream]:
        """Get filtered and sorted list of livestreams."""
        monitor = self.app.monitor
        if not monitor:
            return []

        livestreams = monitor.livestreams

        # Apply filters
        hide_offline = self._hide_offline_action.isChecked()
        favorites_only = self._favorites_action.isChecked()
        auto_launch_only = self._auto_launch_action.isChecked()

        filtered = []
        for ls in livestreams:
            # Hide offline filter
            if hide_offline and not ls.live:
                continue

            # Favorites filter
            if favorites_only and not ls.channel.favorite:
                continue

            # Auto-launch filter
            if auto_launch_only and not ls.channel.auto_launch:
                continue

            # Name filter
            if self._name_filter:
                name = (ls.channel.display_name or ls.channel.channel_id).lower()
                pattern = self._name_filter.lower()
                if "*" in pattern:
                    if not fnmatch.fnmatch(name, pattern):
                        continue
                elif pattern not in name:
                    continue

            # Platform filter
            if self._platform_filter and ls.channel.platform != self._platform_filter:
                continue

            filtered.append(ls)

        # Sort
        sort_mode = self.sort_combo.currentData()
        streamlink = self.app.streamlink

        # Pre-compute playing keys once (avoid calling is_playing 343*log(343) times during sort)
        playing_keys = set(streamlink.get_playing_streams()) if streamlink else set()

        def sort_key(ls: Livestream) -> tuple[Any, ...]:
            live = 0 if ls.live else 1
            is_playing = 0 if ls.stream_key in playing_keys else 1

            if sort_mode == SortMode.NAME:
                name = (ls.channel.display_name or ls.channel.channel_id).lower()
                return (live, name)
            elif sort_mode == SortMode.VIEWERS:
                viewers = -(ls.viewers or 0)
                return (live, viewers)
            elif sort_mode == SortMode.PLAYING:
                name = (ls.channel.display_name or ls.channel.channel_id).lower()
                return (is_playing, live, name)
            elif sort_mode == SortMode.LAST_SEEN:
                if ls.live and ls.start_time:
                    # Live streams: sort by time live (longest first = earliest start_time)
                    start = (
                        ls.start_time
                        if ls.start_time.tzinfo
                        else ls.start_time.replace(tzinfo=timezone.utc)
                    )
                    return (live, start.timestamp())
                else:
                    # Offline streams: sort by last seen (most recent first)
                    last_live = ls.last_live_time or datetime.min.replace(tzinfo=timezone.utc)
                    return (live, -last_live.timestamp())
            elif sort_mode == SortMode.TIME_LIVE:
                if ls.live and ls.start_time:
                    now = datetime.now(timezone.utc) if ls.start_time.tzinfo else datetime.now()
                    uptime = (now - ls.start_time).total_seconds()
                else:
                    uptime = 0
                return (live, -uptime)
            else:
                return (live, 0)

        filtered.sort(key=sort_key)
        return filtered

    def _populate_list(self, livestreams: list[Livestream]) -> None:
        """Populate the virtualized list view with stream data.

        Uses in-place updates when possible (same streams in same order).
        Otherwise does a full model reset which is still fast since no widgets
        are created - only visible rows are painted by the delegate.
        """
        streamlink = self.app.streamlink
        new_keys = [ls.stream_key for ls in livestreams]

        # Update playing keys (get all playing keys in one call rather than checking each)
        if streamlink:
            all_playing = set(streamlink.get_playing_streams())
            playing_keys = all_playing & set(new_keys)
        else:
            playing_keys = set()
        assert self._stream_model is not None
        assert self._stream_delegate is not None
        self._stream_model.update_playing_keys(playing_keys)

        # Check if we can do incremental update (same streams in same order)
        if new_keys == self._stream_keys_order:
            # Fast path: just update stream data in-place (order unchanged)
            live_count = sum(1 for ls in livestreams if ls.live)
            logger.info(f"Fast path update: {len(livestreams)} streams, {live_count} live")
            result = self._stream_model.update_streams_in_place(livestreams)
            if result:
                # Force repaint of visible items
                self.stream_list.viewport().update()
                return

        # Slow path: full model reset (different streams, different order, or first time)
        live_count = sum(1 for ls in livestreams if ls.live)
        logger.info(f"Slow path rebuild: {len(livestreams)} streams, {live_count} live")

        # Disable updates during model reset to prevent intermediate repaints
        self.stream_list.setUpdatesEnabled(False)
        try:
            self._stream_model.set_streams(livestreams)
            self._stream_keys_order = new_keys

            # Clear cached button rects since rows have changed
            self._stream_delegate.clear_button_rects()
        finally:
            self.stream_list.setUpdatesEnabled(True)

    def _update_live_count(self) -> None:
        """Update the live count label."""
        monitor = self.app.monitor
        if not monitor:
            self.live_count_label.setText("")
            return

        total = len(monitor.channels)
        if not total:
            self.live_count_label.setText("")
            return
        live = len([ls for ls in monitor.livestreams if ls.live])
        self.live_count_label.setText(f"{live} live / {total} total")

    def _on_filter_changed(self) -> None:
        """Handle filter checkbox changes."""
        self.app.settings.hide_offline = self._hide_offline_action.isChecked()
        self.app.settings.favorites_only = self._favorites_action.isChecked()
        self.app.settings.auto_launch_only = self._auto_launch_action.isChecked()
        self._platform_filter = self.platform_combo.currentData()
        self.app.save_settings()
        self.refresh_stream_list()

    def _on_name_filter_changed(self, text: str) -> None:
        """Handle name filter text change (debounced)."""
        self._name_filter = text
        if not hasattr(self, "_name_filter_timer"):
            self._name_filter_timer = QTimer(self)
            self._name_filter_timer.setSingleShot(True)
            self._name_filter_timer.setInterval(150)
            self._name_filter_timer.timeout.connect(self.refresh_stream_list)
        self._name_filter_timer.start()

    def _on_sort_changed(self, index: int) -> None:
        """Handle sort mode change."""
        self.app.settings.sort_mode = self.sort_combo.currentData()
        self.app.save_settings()
        self.refresh_stream_list()

    def _on_stream_online(self, livestream: Livestream) -> None:
        """Handle stream going online."""
        self.set_status(f"{livestream.display_name} is live!")
        self.refresh_stream_list()

    def _on_refresh_complete(self) -> None:
        """Handle refresh completion."""
        self.refresh_stream_list()

    def _on_refresh_error(self, error_msg: str) -> None:
        """Handle refresh error - show message in status bar."""
        self.set_status(f"⚠ {error_msg}")

    def _on_refresh(self) -> None:
        """Handle refresh action."""
        self.set_status("Refreshing...")
        self._refresh_with_status()

    def _refresh_with_status(self) -> None:
        """Check every channel now, and say "Ready" when that is done.

        If the refresh had problems the application reports them right after
        this callback (see Application._start_refresh), so they are what the
        status bar ends up showing.
        """
        self.app.refresh(on_complete=lambda: self.set_status("Ready"))

    def _zoom_in(self) -> None:
        """Increase the stream list font size."""
        current = self.app.settings.font_size
        if current == 0:
            current = QApplication.font().pointSize()
        new_size = min(30, current + 1)
        self.app.settings.font_size = new_size
        self.app.save_settings()
        if self._stream_delegate:
            self._stream_delegate.invalidate_size_cache()
        if self._stream_model:
            self._stream_model.layoutChanged.emit()

    def _zoom_out(self) -> None:
        """Decrease the stream list font size."""
        current = self.app.settings.font_size
        if current == 0:
            current = QApplication.font().pointSize()
        new_size = max(6, current - 1)
        self.app.settings.font_size = new_size
        self.app.save_settings()
        if self._stream_delegate:
            self._stream_delegate.invalidate_size_cache()
        if self._stream_model:
            self._stream_model.layoutChanged.emit()

    def _populate_theme_menu(self) -> None:
        """Build the Theme submenu with all available themes."""
        from ..core.theme_data import list_all_themes

        self._theme_menu.clear()
        current_slug = self.app.settings.custom_theme_slug

        for td in list_all_themes():
            action = self._theme_menu.addAction(td.name)
            action.setCheckable(True)
            action.setChecked(
                self.app.settings.theme_mode == ThemeMode.CUSTOM and td.slug == current_slug
            )
            action.triggered.connect(lambda checked, slug=td.slug: self._apply_theme_by_slug(slug))

    def _apply_theme_by_slug(self, slug: str) -> None:
        """Apply a specific theme by its slug."""
        from ..core.theme_data import BUILTIN_THEMES, list_all_themes, theme_data_to_theme_colors

        # Find the ThemeData for this slug
        td = BUILTIN_THEMES.get(slug)
        if not td:
            for t in list_all_themes():
                if t.slug == slug:
                    td = t
                    break
        if not td:
            return

        tc = theme_data_to_theme_colors(td)
        ThemeManager.set_custom_theme(tc)
        self.app.settings.theme_mode = ThemeMode.CUSTOM
        self.app.settings.custom_theme_slug = slug
        self.app.settings.custom_theme_base = td.base
        self.app.save_settings()
        ThemeManager.set_settings(self.app.settings)
        ThemeManager.invalidate_cache()
        self._populate_theme_menu()
        self._apply_theme()

    def _apply_theme(self) -> None:
        """Apply the current theme to all windows."""
        from ..core.theme_data import theme_colors_to_dict

        app_stylesheet = get_app_stylesheet()
        theme = get_theme()
        colors = theme_colors_to_dict(theme)

        # Skip if nothing changed — setStyleSheet() is expensive (~1-2s).
        # "Nothing changed" has to be judged by what this window last applied,
        # not by the app stylesheet alone: Application.initialize() and the
        # theme editor both set the app stylesheet themselves before calling
        # here, and returning on that match left the window, the stream list
        # and the icons on the previous theme.
        app_stylesheet_current = self.app.styleSheet() == app_stylesheet
        if app_stylesheet_current and colors == self._applied_theme:
            return

        # Disable updates during theme change to prevent cascading repaints
        self.setUpdatesEnabled(False)
        try:
            # Apply global app stylesheet (affects all dialogs)
            if not app_stylesheet_current:
                self.app.setStyleSheet(app_stylesheet)
            # Apply comprehensive stylesheet to main window
            self.setStyleSheet(f"""
                QMainWindow {{
                    background-color: {theme.window_bg};
                    color: {theme.text_primary};
                }}
                QWidget {{
                    background-color: {theme.window_bg};
                    color: {theme.text_primary};
                }}
                QToolBar {{
                    background-color: {theme.toolbar_bg};
                    border: none;
                }}
                QToolButton {{
                    color: {theme.text_primary};
                }}
                QToolButton:checked {{
                    background-color: {theme.accent};
                    color: {theme.selection_text};
                }}
                QListWidget {{
                    background-color: {theme.widget_bg};
                    border: none;
                }}
                QListWidget::item {{
                    background-color: {theme.widget_bg};
                }}
                QListWidget::item:selected {{
                    background-color: {theme.selection_bg};
                }}
                QLabel {{
                    background-color: transparent;
                }}
                QCheckBox {{
                    color: {theme.text_primary};
                }}
                QComboBox {{
                    background-color: {theme.input_bg};
                    color: {theme.text_primary};
                    border: 1px solid {theme.border};
                    padding: 4px;
                }}
                QComboBox QAbstractItemView {{
                    background-color: {theme.popup_bg};
                    color: {theme.text_primary};
                    selection-background-color: {theme.selection_bg};
                }}
                QLineEdit {{
                    background-color: {theme.input_bg};
                    color: {theme.text_primary};
                    border: 1px solid {theme.border};
                    padding: 4px;
                }}
                QPushButton {{
                    background-color: {theme.input_bg};
                    color: {theme.text_primary};
                    border: 1px solid {theme.border};
                }}
                QPushButton:hover {{
                    background-color: {theme.accent_hover};
                    color: {theme.selection_text};
                }}
                QStatusBar {{
                    background-color: {theme.toolbar_bg};
                    color: {theme.text_secondary};
                }}
                QProgressBar {{
                    background-color: {theme.input_bg};
                    border: 1px solid {theme.border};
                }}
                QProgressBar::chunk {{
                    background-color: {theme.accent};
                }}
            """)
            # Update muted text label colors from theme
            muted_style = f"color: {theme.text_muted};"
            if hasattr(self, "loading_detail"):
                self.loading_detail.setStyleSheet(muted_style)
            if hasattr(self, "all_offline_label"):
                self.all_offline_label.setStyleSheet(muted_style)
            if hasattr(self, "empty_label"):
                self.empty_label.setStyleSheet(muted_style)
            if hasattr(self, "delete_selected_btn"):
                self.delete_selected_btn.setStyleSheet(f"color: {theme.status_error};")
            # Update auto-play button accent color
            if hasattr(self, "auto_play_btn"):
                self._update_auto_play_button_style()
            # Update delegate theme and repaint
            if self._stream_delegate:
                self._stream_delegate.apply_theme()
            self.stream_list.viewport().update()
            # Notify chat window if open
            if hasattr(self.app, "_chat_window") and self.app._chat_window:
                self.app._chat_window.apply_theme()
            # Tray and window icons are drawn from theme colors
            from .tray import create_app_icon

            self.app.setWindowIcon(create_app_icon(64))
            if getattr(self.app, "tray_icon", None):
                self.app.tray_icon.refresh_icon()
            self._applied_theme = colors
        finally:
            self.setUpdatesEnabled(True)

    def _on_item_double_clicked(self, index: QModelIndex) -> None:
        """Handle double-click on list item."""
        # The view reports a double-click anywhere on the row. One that lands
        # on a row button (the favourite star clicked twice, say) or happens
        # while ticking rows in selection mode is not a request to play.
        if self._stream_model and self._stream_model.is_selection_mode():
            return
        pos = self._last_double_click_pos
        if pos is not None and self._is_over_button(index.row(), pos):
            return
        livestream = index.data(StreamRole)
        if livestream:
            self._on_play_stream(livestream)

    def _on_play_stream(self, livestream: Livestream) -> None:
        """Handle playing a stream."""
        self.play_stream(livestream)

    def play_stream(self, livestream: Livestream) -> None:
        """Launch a stream for playback."""
        streamlink = self.app.streamlink
        if not streamlink:
            return

        self.set_status(f"Launching {livestream.channel.display_name}...")

        # The hover preview only goes away when the mouse moves; without this
        # it keeps playing (with sound, if enabled) next to the real player.
        if self._preview_controller:
            self._preview_controller.dismiss()

        # Launch in background
        def launch() -> None:
            try:
                # Pre-check Chaturbate room status before launching
                if livestream.channel.platform == StreamPlatform.CHATURBATE:
                    status = self._check_chaturbate_room_status(livestream.channel.channel_id)
                    if status and status != "public":
                        label = status.replace("_", " ").title()
                        name = livestream.channel.display_name or livestream.channel.channel_id
                        self._play_blocked.emit(f"{name} is in a {label} show")
                        return

                process = streamlink.launch(livestream)
                if process:
                    self._stream_launched.emit(livestream.channel.display_name)
                    self.attach_console(livestream, process)
                # Open browser chat if auto-open enabled and in browser mode
                if (
                    self.app.settings.chat.auto_open
                    and self.app.settings.chat.enabled
                    and self.app.settings.chat.mode == "browser"
                ):
                    ch = livestream.channel
                    video_id = getattr(livestream, "video_id", None) or ""
                    self._chat_launcher.open_chat(ch.channel_id, ch.platform, video_id)
            except Exception as e:
                logger.error(f"Launch error: {e}")

        thread = threading.Thread(target=launch, daemon=True)
        thread.start()

        # Auto-open built-in chat on main thread (if enabled)
        if (
            self.app.settings.chat.auto_open
            and self.app.settings.chat.enabled
            and self.app.settings.chat.mode == "builtin"
            and self.app.chat_manager
        ):
            self.app.open_builtin_chat(livestream)

    def _on_stream_launched(self, display_name: str) -> None:
        """Handle stream process started (called via signal from background thread)."""
        self.refresh_stream_list()
        self.set_status(f"Playing {display_name}")

    def attach_console(self, livestream: Livestream, process: subprocess.Popen[Any]) -> None:
        """Take over the output of a just-launched stream. Safe from any thread.

        With the console enabled the launcher pipes the process's output to
        us, and somebody has to keep reading that pipe: once it fills up,
        streamlink blocks on write and playback stalls. Reading therefore
        starts here, at once and on its own thread, whatever happens to the
        console window that shows it.

        With the console disabled the pipe may still exist: the launcher then
        reads streamlink's output itself to explain a failed launch. A second
        reader would steal lines from it, so the setting decides, not the pipe.
        """
        if process.stdout is None or not self.app.settings.streamlink.show_console:
            return
        from .streamlink_console import ProcessOutputReader

        reader = ProcessOutputReader(process)
        reader.start()
        self._console_requested.emit(livestream.stream_key, livestream.channel.display_name, reader)

    def _open_console_window(self, stream_key: str, channel_name: str, reader: Any) -> None:
        """Open a console window for streamlink output (called via signal on main thread)."""
        from .streamlink_console import StreamlinkConsoleWindow

        previous = self._console_windows.pop(stream_key, None)
        if previous is not None:
            previous.close()
        auto_close = self.app.settings.streamlink.auto_close_console
        console = StreamlinkConsoleWindow(channel_name, reader, auto_close=auto_close)
        self._console_windows[stream_key] = console
        console.closed.connect(self._on_console_closed)
        console.show()

    def _on_console_closed(self, console: Any) -> None:
        """Forget and free a console window once it has been closed."""
        for key, window in list(self._console_windows.items()):
            if window is console:
                del self._console_windows[key]
        console.deleteLater()

    def _on_stop_stream(self, stream_key: str) -> None:
        """Handle stopping a stream."""
        if self.app.streamlink:
            self.app.streamlink.stop_stream(stream_key)
            console = self._console_windows.pop(stream_key, None)
            if console is not None:
                console.close()
            self.refresh_stream_list()
            self.set_status("Playback stopped")

    def _check_room_status_async(self, livestream: Livestream) -> None:
        """Check Chaturbate room status in background, update model on completion."""
        channel_id = livestream.channel.channel_id
        # Mark as checking to prevent repeated requests
        livestream.room_status = "checking"

        def check() -> None:
            status = self._check_chaturbate_room_status(channel_id)
            livestream.room_status = status or "offline"
            self._room_status_checked.emit()

        threading.Thread(target=check, daemon=True).start()

    def _on_room_status_checked(self) -> None:
        """Repaint stream list after room status check completes."""
        self.stream_list.viewport().update()

    @staticmethod
    def _check_chaturbate_room_status(channel_id: str) -> str:
        """Check Chaturbate room status via public API. Returns room_status string."""
        import json
        import urllib.request

        url = f"https://chaturbate.com/api/chatvideocontext/{channel_id}/"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read())
                result: str = data.get("room_status", "offline")
                return result
        except Exception as e:
            logger.debug(f"Chaturbate room status check failed: {e}")
            return ""  # Empty = couldn't check, allow launch

    def _on_toggle_favorite(self, channel_key: str) -> None:
        """Handle toggling favorite status."""
        monitor = self.app.monitor
        if not monitor:
            return

        # Find channel by key
        channel = None
        for ch in monitor.channels:
            if ch.unique_key == channel_key:
                channel = ch
                break

        if channel:
            # set_favorite schedules its own (debounced) save
            monitor.set_favorite(channel, not channel.favorite)
            self.refresh_stream_list()

    def _on_toggle_auto_launch(self, channel_key: str) -> None:
        """Handle toggling auto-launch status."""
        monitor = self.app.monitor
        if not monitor:
            return

        for ch in monitor.channels:
            if ch.unique_key == channel_key:
                # set_auto_launch schedules its own (debounced) save
                monitor.set_auto_launch(ch, not ch.auto_launch)
                self.refresh_stream_list()
                break

    def _on_open_chat(self, channel_id: str, platform: str, video_id: str) -> None:
        """Handle opening chat."""
        if self.app.settings.chat.mode == "builtin" and self.app.chat_manager:
            # Find the livestream for this channel
            livestream = self._find_livestream(channel_id, platform)
            if livestream:
                self.app.open_builtin_chat(livestream)
            return
        self._chat_launcher.open_chat(channel_id, StreamPlatform(platform), video_id)

    def _find_livestream(self, channel_id: str, platform: str) -> Livestream | None:
        """Find a livestream by channel_id and platform."""
        if not self.app.monitor:
            return None
        key = f"{platform}:{channel_id}"
        for ls in self.app.monitor.livestreams:
            if ls.channel.unique_key == key:
                return ls
        return None

    def _on_open_browser(self, channel_id: str, platform: str, video_id: str = "") -> None:
        """Handle opening in browser."""
        self._chat_launcher.open_channel(
            channel_id, StreamPlatform(platform), video_id=video_id or None
        )

    def _show_stream_context_menu(self, pos: Any, livestream: Livestream) -> None:
        """Show right-click context menu for a stream."""
        menu = QMenu(self)
        channel = livestream.channel

        stream_key = livestream.stream_key
        is_playing = self._stream_model and stream_key in self._stream_model._playing_keys
        if is_playing:
            stop_action = menu.addAction("\u25a0 Close Channel")
            stop_action.triggered.connect(lambda: self._on_stop_stream(stream_key))
        else:
            play_action = menu.addAction("\u25b6 Play Channel")
            play_action.triggered.connect(lambda: self._on_play_stream(livestream))

        chat_action = menu.addAction("\U0001f4ac Open Chat")
        chat_action.triggered.connect(
            lambda: self._on_open_chat(
                channel.channel_id,
                channel.platform.value,
                livestream.video_id or "",
            )
        )

        browser_action = menu.addAction("\U0001f310 Open in Browser")
        browser_action.triggered.connect(
            lambda: self._on_open_browser(
                channel.channel_id, channel.platform.value, livestream.video_id or ""
            )
        )

        menu.addSeparator()

        fav_label = "\u2605 Unfavorite" if channel.favorite else "\u2606 Favorite"
        fav_action = menu.addAction(fav_label)
        fav_action.triggered.connect(lambda: self._on_toggle_favorite(channel.unique_key))

        al_label = "A Disable Auto Play" if channel.auto_launch else "A Auto Play"
        al_action = menu.addAction(al_label)
        al_action.triggered.connect(lambda: self._on_toggle_auto_launch(channel.unique_key))

        menu.exec(pos)

    def _toggle_selection_mode(self) -> None:
        """Toggle selection mode."""
        if self._stream_model:
            is_selection = self._stream_model.is_selection_mode()
            self._selection_anchor_key = None
            self._stream_model.set_selection_mode(not is_selection)
            self.select_btn.setChecked(not is_selection)
            self.selection_bar.setVisible(not is_selection)
            self._update_selection_count()

    def _exit_selection_mode(self) -> None:
        """Exit selection mode."""
        self._selection_anchor_key = None
        if self._stream_model:
            self._stream_model.set_selection_mode(False)
        self.select_btn.setChecked(False)
        self.selection_bar.setVisible(False)

    def _on_escape(self) -> None:
        """Handle Escape key - exit selection mode or clear name filter."""
        if self._stream_model and self._stream_model.is_selection_mode():
            self._exit_selection_mode()
        elif self._name_filter:
            self.name_filter_edit.clear()

    def _on_delete_key(self) -> None:
        """Handle Delete key - delete selected in selection mode."""
        if self._stream_model and self._stream_model.is_selection_mode():
            self._delete_selected()

    def _on_ctrl_a(self) -> None:
        """Handle Ctrl+A - select all in selection mode, or enter selection mode."""
        if self.name_filter_edit.hasFocus():
            self.name_filter_edit.selectAll()
            return
        if self._stream_model:
            if not self._stream_model.is_selection_mode():
                self._toggle_selection_mode()
            self._select_all()

    def _select_all(self) -> None:
        """Select all visible rows."""
        if self._stream_model:
            self._stream_model.select_all()

    def _deselect_all(self) -> None:
        """Deselect all rows."""
        if self._stream_model:
            self._stream_model.deselect_all()

    def _update_selection_count(self) -> None:
        """Update the selection count label (follows the model's selection)."""
        count = self._stream_model.get_selection_count() if self._stream_model else 0
        self.selection_count_label.setText(f"{count} selected")

    def _delete_selected(self) -> None:
        """Move selected channels to trash."""
        # Channel keys, which is what the trash works on. A row's stream_key
        # is a different thing for a live YouTube stream.
        selected_keys = self._stream_model.get_selected_keys() if self._stream_model else []
        if not selected_keys:
            return

        reply = QMessageBox.question(
            self,
            "Move to Trash",
            f"Move {len(selected_keys)} channel(s) to trash?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )

        if reply == QMessageBox.StandardButton.Yes:
            if self.app.monitor:
                self.app.monitor.trash_channels(selected_keys)
            self._exit_selection_mode()
            self.refresh_stream_list()

    def show_whisper_banner(self, sender_name: str, sender_id: str) -> None:
        """Show the whisper notification banner."""
        self._whisper_banner.set_whisper(sender_name, sender_id)

    def _on_whisper_banner_clicked(self, sender_name: str, sender_id: str) -> None:
        """Open the DM tab for the whisper sender."""
        chat_window = self.app._ensure_chat_window()
        if chat_window:
            chat_window.open_dm_tab(sender_name, sender_id)
            chat_window.show()
            chat_window.raise_()
            chat_window.activateWindow()

    def _on_new_whisper(self) -> None:
        """Open the New Whisper dialog via the app."""
        self.app.open_new_whisper_dialog()

    def _show_about(self) -> None:
        """Show about dialog."""
        dialog = AboutDialog(self, self.app)
        dialog.exec()

    def show_add_channel_dialog(self) -> None:
        """Show the add channel dialog."""
        dialog = AddChannelDialog(self, self.app)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.refresh_stream_list()

    def show_preferences_dialog(self, initial_tab: int = 0) -> None:
        """Show the preferences dialog."""
        dialog = PreferencesDialog(self, self.app, initial_tab=initial_tab)
        dialog.exec()
        self._apply_settings()
        self.refresh_stream_list()

    def _show_chat_preferences(self) -> None:
        """Open preferences dialog directly on the Chat tab."""
        self.show_preferences_dialog(initial_tab=2)

    def show_export_dialog(self) -> None:
        """Show the export dialog."""
        dialog = ExportDialog(self, self.app)
        dialog.exec()

    def show_import_dialog(self) -> None:
        """Pick an export file and import it."""
        file_path, _ = QFileDialog.getOpenFileName(
            self, "Import Channels and Settings", "", "JSON Files (*.json);;All Files (*)"
        )
        if file_path:
            self._import_from_file(file_path)

    def _import_from_file(self, file_path: str) -> None:
        """Import the channels, and if the user says so the settings, from an export file.

        An export is something people hand to each other as "my channel
        list", so the file is treated as untrusted:

        - It is read and checked in full before anything changes.
        - Settings are only imported when the user asks for them, and only
          through apply_imported_settings(), which never takes program paths
          or arguments, folders or logins from a file.
        - Imported channels are never marked for auto-play, so a file cannot
          make anything start by itself.
        """
        try:
            contents = read_import_file(file_path)
        except ImportFileError as e:
            tell(self, "Import Failed", f"Nothing was imported. {e}", QMessageBox.Icon.Warning)
            return

        import_settings = False
        if contents.settings is not None:
            answer = self._ask_what_to_import(len(contents.channels))
            if answer is None:
                return
            import_settings = answer

        monitor = self.app.monitor
        added = 0
        auto_play_dropped = 0
        if monitor:
            for channel, marked_for_auto_play in contents.channels:
                if monitor.add_channel_direct(channel):
                    added += 1
                    auto_play_dropped += marked_for_auto_play
        if added:
            self.app.save_channels()

        settings_notes: list[str] = []
        if import_settings and contents.settings is not None:
            settings_notes = self._apply_imported_settings(contents.settings)

        self.refresh_stream_list()
        if added:
            self.set_status(f"Imported {_count(added, 'channel')}. Checking stream status...")
            self._refresh_with_status()

        tell(
            self,
            "Import Complete",
            self._import_summary(contents, added, auto_play_dropped, settings_notes),
        )

    def _ask_what_to_import(self, channel_count: int) -> bool | None:
        """Ask whether to take the settings in a file. None means cancel."""
        about_settings = (
            "Importing the settings replaces your current preferences (appearance, playback "
            "options, notifications and chat) with the ones in the file, and cannot be undone. "
            "Program paths and arguments, folders and logins are never imported."
        )
        if channel_count == 0:
            answer = ask(
                self,
                "Import Settings",
                f"This file contains saved settings and no channels.\n\n{about_settings}",
                ["Import Settings", "Cancel"],
                default="Cancel",
            )
            return True if answer == "Import Settings" else None
        answer = ask(
            self,
            "Import Channels and Settings",
            f"This file contains {_count(channel_count, 'channel')} and saved settings. "
            f"What do you want to import?\n\n{about_settings}",
            ["Import Channels Only", "Import Channels and Settings", "Cancel"],
            default="Import Channels Only",
        )
        if answer == "Import Channels Only":
            return False
        if answer == "Import Channels and Settings":
            return True
        return None

    def _apply_imported_settings(self, data: dict[str, Any]) -> list[str]:
        """Take the preferences from an export file and bring the app in line with them.

        Returns sentences for the result message about what was left alone.
        """
        from ..core.settings import apply_imported_settings

        settings = self.app.settings
        theme_before = (
            settings.theme_mode,
            settings.custom_theme_slug,
            settings.custom_theme_base,
        )
        logging_before = (settings.logging.enabled, settings.logging.log_level)
        autostart_before = settings.autostart

        refused = apply_imported_settings(settings, data)

        # "Launch on login" lives in the desktop (an autostart entry or a
        # registry key); this field only mirrors it. Nothing here changes the
        # desktop, so the mirror stays as it was.
        settings.autostart = autostart_before

        notes: list[str] = []
        wanted_theme = settings.custom_theme_slug
        if not self._load_theme_from_settings(fallback=theme_before):
            notes.append(
                f'The theme "{wanted_theme}" is not installed here, so your theme was kept.'
            )
        notes.append(never_imported_sentence(refused))

        self.app.save_settings()
        if (settings.logging.enabled, settings.logging.log_level) != logging_before:
            from ..main import configure_file_logging

            configure_file_logging(
                enabled=settings.logging.enabled,
                log_directory=settings.logging.log_directory,
                log_level=settings.logging.log_level,
            )

        # Everything that shows or acts on a setting: menus, toolbar, theme,
        # row layout, the tray tick, the refresh timer, and the chat side.
        self._apply_settings()
        self._always_on_top_action.setChecked(settings.window.always_on_top)
        self.app.start_refresh_timer()
        chat_manager = self.app.chat_manager
        if chat_manager:
            chat_manager.set_emote_cache_limit(settings.emote_cache_mb)
            chat_manager.update_chat_logging_settings(settings.chat.logging)
        chat_window = getattr(self.app, "_chat_window", None)
        if chat_window:
            chat_window.update_tab_style()
            chat_window.update_animation_state()
            chat_window.update_banner_settings()
            chat_window.update_metrics_bar()
            chat_window.update_spellcheck()
        return notes

    def _load_theme_from_settings(self, fallback: tuple[ThemeMode, str, str]) -> bool:
        """Make the theme named in settings the active one.

        Returns False, with the three theme settings put back to ``fallback``,
        when settings name a custom theme that does not exist on this machine
        (themes are files of their own and do not travel in an export).
        """
        from ..core.theme_data import list_all_themes, theme_data_to_theme_colors

        settings = self.app.settings
        found = True
        if settings.theme_mode == ThemeMode.CUSTOM:
            theme_data = next(
                (td for td in list_all_themes() if td.slug == settings.custom_theme_slug),
                None,
            )
            if theme_data is None:
                found = False
                (
                    settings.theme_mode,
                    settings.custom_theme_slug,
                    settings.custom_theme_base,
                ) = fallback
            else:
                ThemeManager.set_custom_theme(theme_data_to_theme_colors(theme_data))
                settings.custom_theme_base = theme_data.base
        ThemeManager.set_settings(settings)
        ThemeManager.invalidate_cache()
        self._populate_theme_menu()
        return found

    @staticmethod
    def _import_summary(
        contents: ImportFile, added: int, auto_play_dropped: int, settings_notes: list[str]
    ) -> str:
        """What an import did and what it left out, in sentences."""
        in_file = len(contents.channels)
        already = in_file - added
        parts: list[str] = []
        if added and already:
            were = "was" if already == 1 else "were"
            parts.append(
                f"Added {_count(added, 'new channel')}. {already} {were} already in your list."
            )
        elif added:
            parts.append(f"Added {_count(added, 'channel')}.")
        elif in_file == 1:
            parts.append("No channels were added: the one in the file is already in your list.")
        elif in_file:
            parts.append(f"No channels were added: all {in_file} are already in your list.")

        if contents.unknown_platforms:
            n = len(contents.unknown_platforms)
            names = ", ".join(sorted({name[:40] for name in contents.unknown_platforms}))
            parts.append(
                f"{_count(n, 'channel')} {'was' if n == 1 else 'were'} skipped because this "
                f"version does not support {'its' if n == 1 else 'their'} platform ({names})."
            )
        if contents.unreadable_entries:
            n = contents.unreadable_entries
            parts.append(
                f"{_count(n, 'entry', 'entries')} {'was' if n == 1 else 'were'} skipped because "
                f"{'it' if n == 1 else 'they'} could not be read."
            )
        if auto_play_dropped:
            parts.append(
                f"Auto-play was left off for the {_count(auto_play_dropped, 'channel')} that "
                "had it on in the file, so that nothing starts playing by itself. Turn it on "
                "for a channel with its A button."
            )

        if settings_notes:
            parts.append(" ".join(["Settings were imported.", *settings_notes]))
        elif contents.settings is not None:
            parts.append("The settings in the file were not imported.")
        return "\n\n".join(parts)

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        """Handle window close event."""
        # First-time close prompt
        if not self.app.settings.close_to_tray_asked and self.app.tray_icon:
            msg = QMessageBox(self)
            msg.setWindowTitle("Close Application")
            msg.setText("What would you like to do when closing the window?")
            msg.setInformativeText("You can change this later in Preferences.")

            # Add "Don't ask again" checkbox (checked by default)
            dont_ask_cb = QCheckBox("Don't ask me again")
            dont_ask_cb.setChecked(True)
            msg.setCheckBox(dont_ask_cb)

            run_bg_btn = msg.addButton("Run in Background", QMessageBox.ButtonRole.AcceptRole)
            msg.addButton("Quit", QMessageBox.ButtonRole.RejectRole)
            msg.setDefaultButton(run_bg_btn)

            msg.exec()

            if msg.clickedButton() == run_bg_btn:
                self.app.settings.close_to_tray = True
            else:
                self.app.settings.close_to_tray = False

            # Only remember choice if checkbox is checked
            if dont_ask_cb.isChecked():
                self.app.settings.close_to_tray_asked = True

            self.app.save_settings()

        # Check if should run in background (unless force quit was requested)
        if self.app.settings.close_to_tray and self.app.tray_icon and not self._force_quit:
            # Save window geometry before minimizing
            self._save_window_geometry()
            event.ignore()
            # Minimize instead of hide to preserve window position on Wayland.
            # On Wayland, hidden windows lose their position state, but minimized
            # windows stay mapped and retain their geometry when restored.
            self.showMinimized()
        else:
            # Stop all chat workers before closing the window — disconnect_all()
            # stops HypeTrainEventSub, WhisperEventSub, emote cache threads, etc.
            # Must happen before chat_window.close() which destroys widgets and
            # would abort on QThread children still running.
            if self.app.chat_manager:
                self.app.chat_manager.disconnect_all()
            # Close the chat window if it's open
            if hasattr(self.app, "_chat_window") and self.app._chat_window:
                self.app._chat_window.close()
            # Clean up video preview
            if self._preview_controller:
                self._preview_controller.cleanup()
            # Close all streamlink console windows
            for console in list(self._console_windows.values()):
                console.close()
            self._console_windows.clear()
            # Save window geometry before quitting
            self._save_window_geometry()
            event.accept()
            # Quit for real. Qt only quits by itself once the last window is
            # gone, and chat pop-outs are independent top-level windows: with
            # one still open the process, the tray icon and the refresh timer
            # all carried on behind a main window that had already torn the
            # chat connections down.
            self._close_other_windows()
            self.app.exit(0)

    def _close_other_windows(self) -> None:
        """Close every other window of ours that is still on screen."""
        for widget in QApplication.topLevelWidgets():
            if widget is not self and widget.isVisible():
                widget.close()

    def _restore_position_with_qt(self, x: int, y: int) -> None:
        """Move to a saved position, if it is still on a connected screen.

        Only for sessions without KWin placement (Windows, X11, other
        desktops), where move() works and pos() is real. Both are frame
        positions, so what is saved from pos() round-trips through move();
        nothing here touches KWin's frame rect or the window size.
        """
        for screen in QGuiApplication.screens():
            if screen.availableGeometry().contains(x + 50, y + 50):
                self.move(x, y)
                return

    def _save_window_geometry(self) -> None:
        """Save current window position and size to settings.

        Size comes from Qt, which is accurate everywhere. Position comes from
        KWin where available, because Wayland reports (0, 0) to self.pos().
        """
        window = self.app.settings.window
        # A maximized or full-screen window reports the screen's size and
        # corner, and a minimized one can report a parking position far off
        # screen (Windows). Keep the last normal geometry in those states.
        normal_size = not (self.isMaximized() or self.isFullScreen())
        if normal_size:
            window.width = self.width()
            window.height = self.height()
        position = self.app.placement.position(PLACEMENT_ROLE_MAIN)
        if position is None and normal_size and not self.isMinimized():
            pos = self.pos()
            position = (pos.x(), pos.y())
        if position is not None:
            window.x, window.y = position
        self.app.save_settings()

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802
        """Handle mouse/wheel events on stream list viewport."""
        if obj != self.stream_list.viewport():
            return super().eventFilter(obj, event)

        # Ctrl+Wheel for font scaling
        if event.type() == QEvent.Type.Wheel:
            wheel = cast(QWheelEvent, event)
            if wheel.modifiers() & Qt.KeyboardModifier.ControlModifier:
                default_size = QApplication.font().pointSize()
                current = self.app.settings.font_size
                if current == 0:
                    current = default_size
                delta = 1 if wheel.angleDelta().y() > 0 else -1
                new_size = max(6, min(30, current + delta))
                self.app.settings.font_size = new_size
                self.app.save_settings()
                if self._stream_delegate:
                    self._stream_delegate.invalidate_size_cache()
                if self._stream_model:
                    self._stream_model.layoutChanged.emit()
                return True

        # Right-click context menu
        if event.type() == QEvent.Type.MouseButtonPress:
            me = cast(QMouseEvent, event)
            if me.button() == Qt.MouseButton.RightButton:
                index = self.stream_list.indexAt(me.pos())
                if index.isValid():
                    livestream = index.data(StreamRole)
                    if livestream:
                        self._show_stream_context_menu(me.globalPosition().toPoint(), livestream)
                        return True

        # Remember where a double-click landed: the view's doubleClicked
        # signal only says which row, not whether a row button was hit.
        if event.type() == QEvent.Type.MouseButtonDblClick:
            self._last_double_click_pos = cast(QMouseEvent, event).position().toPoint()

        # Selection mode: shift+click for range, track anchor on normal click
        if (
            event.type() == QEvent.Type.MouseButtonRelease
            and self._stream_model
            and self._stream_model.is_selection_mode()
        ):
            me = cast(QMouseEvent, event)
            if me.button() == Qt.MouseButton.LeftButton:
                index = self.stream_list.indexAt(me.pos())
                if index.isValid():
                    has_shift = bool(me.modifiers() & Qt.KeyboardModifier.ShiftModifier)
                    # Where the anchor row is now; None if it is no longer listed
                    anchor_row = (
                        self._stream_model.row_for_stream_key(self._selection_anchor_key)
                        if self._selection_anchor_key is not None
                        else None
                    )
                    if has_shift and anchor_row is not None:
                        self._stream_model.select_range(anchor_row, index.row())
                        return True
                    else:
                        # Track anchor for next shift+click
                        clicked = self._stream_model.get_stream_at(index)
                        self._selection_anchor_key = clicked.stream_key if clicked else None

        # Video preview on hover over live channels (suppress when over buttons)
        if event.type() == QEvent.Type.MouseMove:
            me = cast(QMouseEvent, event)
            ctrl = self._ensure_preview_controller()
            if ctrl:
                index = self.stream_list.indexAt(me.pos())
                if index.isValid():
                    livestream = index.data(StreamRole)
                    over_button = self._is_over_button(index.row(), me.pos())
                    is_playing = (
                        livestream
                        and self.app.streamlink
                        and self.app.streamlink.is_playing(livestream.stream_key)
                    )
                    if livestream and livestream.live and not over_button and not is_playing:
                        ctrl.on_hover_enter(livestream)
                    else:
                        ctrl.on_hover_leave()
                else:
                    ctrl.on_hover_leave()

        if event.type() == QEvent.Type.Leave:
            if self._preview_controller:
                self._preview_controller.on_hover_leave()

        return super().eventFilter(obj, event)

    def _cycle_ui_style(self) -> None:
        """Cycle through UI styles: Default → Compact 1 → Compact 2 → Compact 3 → Default."""
        from ..core.models import UIStyle

        current = self.app.settings.ui_style
        next_val = (current + 1) % len(self._STYLE_NAMES)
        self.app.settings.ui_style = UIStyle(next_val)
        self.app.save_settings()
        self._update_style_btn()
        if self._stream_delegate:
            self._stream_delegate.invalidate_size_cache()
        self.refresh_stream_list()

    _STYLE_NAMES = {0: "Default", 1: "Compact 1", 2: "Compact 2", 3: "Compact 3"}
    _STYLE_ICONS = {0: "\u2630", 1: "\u2261", 2: "\u2015", 3: "\u00b7"}  # ☰ ≡ ― ·

    def _update_style_btn(self) -> None:
        """Update the style button icon and tooltip to reflect current/next style."""
        current = self.app.settings.ui_style
        next_idx = (current + 1) % len(self._STYLE_NAMES)
        current_name = self._STYLE_NAMES.get(current, "Default")
        next_name = self._STYLE_NAMES.get(next_idx, "Default")
        self.style_btn.setText(self._STYLE_ICONS.get(current, "\u2630"))
        self.style_btn.setToolTip(f"View: {current_name} (click for {next_name})")

    def _toggle_preview(self) -> None:
        """Toggle the live preview on hover setting."""
        enabled = self.preview_btn.isChecked()
        self.app.settings.streamlink.preview_on_hover = enabled
        self.app.save_settings()
        # Hide any active preview when disabling
        if not enabled and self._preview_controller:
            self._preview_controller.on_hover_leave()

    def _toggle_auto_play(self) -> None:
        """Toggle global auto-play setting."""
        enabled = self.auto_play_btn.isChecked()
        self.app.settings.streamlink.auto_play_enabled = enabled
        self.app.save_settings()
        self._update_auto_play_button_style()
        # Refresh stream list to update per-channel "A" button appearance
        self.refresh_stream_list()

    def _update_auto_play_button_style(self) -> None:
        """Update auto-play button appearance based on state."""
        enabled = self.auto_play_btn.isChecked()
        if enabled:
            accent = get_theme().accent
            text_color = contrasting_text_color(accent)
            self.auto_play_btn.setStyleSheet(
                f"QToolButton {{ background-color: {accent}; color: {text_color};"
                f" border: 1px solid {accent}; border-radius: 3px;"
                f" font-weight: bold; padding: 2px 4px; }}"
            )
            self.auto_play_btn.setToolTip("Auto play is ON — click to disable")
        else:
            self.auto_play_btn.setStyleSheet("")
            self.auto_play_btn.setToolTip("Auto play is OFF — click to enable")

    def _is_over_button(self, row: int, pos: Any) -> bool:
        """Check if the position is over any delegate button rect."""
        if not self._stream_delegate:
            return False
        rects = self._stream_delegate._button_rects.get(row, {})
        return any(rect.contains(pos) for rect in rects.values())

    def _ensure_preview_controller(self) -> Any:
        """Lazily create the video preview controller."""
        if self._preview_controller is not None:
            return self._preview_controller
        if self._preview_controller_checked:
            return None
        self._preview_controller_checked = True
        if not self.app.streamlink:
            return None
        try:
            from .stream_list.video_preview import VideoPreviewController

            self._preview_controller = VideoPreviewController(
                settings=self.app.settings,
                launcher=self.app.streamlink,
                main_window=self,
                parent=self,
            )
        except ImportError:
            logger.warning("Video preview unavailable (QtMultimedia not installed)")
        return self._preview_controller

    # --- Trash dialog ---

    def _show_trash_dialog(self) -> None:
        """Show the trash bin dialog."""
        if not self.app.monitor:
            return
        dialog = TrashDialog(self, self.app.monitor)
        dialog.exec()
        if dialog.restored_any:
            self._refresh_with_status()
            self.refresh_stream_list()

    def _toggle_always_on_top(self, checked: bool) -> None:
        """Toggle always-on-top for the main window."""
        self.app.settings.window.always_on_top = checked
        self.app.save_settings()
        apply_always_on_top([self], checked)

    def _quit_app(self) -> None:
        """Quit the application (bypasses minimize-to-tray)."""
        self._force_quit = True
        self.close()


class TrashDialog(QDialog):
    """Dialog for managing trashed channels."""

    def __init__(self, parent: QWidget, monitor: "StreamMonitor") -> None:
        super().__init__(parent)
        self.monitor = monitor
        self.restored_any = False
        self.setWindowTitle("Trash Bin")
        self.resize(450, 400)

        layout = QVBoxLayout(self)

        self.list_widget = QListWidget()
        self.list_widget.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        layout.addWidget(self.list_widget)

        btn_layout = QHBoxLayout()

        restore_btn = QPushButton("Restore Selected")
        restore_btn.clicked.connect(self._restore_selected)
        btn_layout.addWidget(restore_btn)

        delete_btn = QPushButton("Delete Permanently")
        error_color = get_theme().status_error
        delete_btn.setStyleSheet(f"color: {error_color};")
        delete_btn.clicked.connect(self._delete_permanently)
        btn_layout.addWidget(delete_btn)

        empty_btn = QPushButton("Empty Trash")
        empty_btn.setStyleSheet(f"color: {error_color};")
        empty_btn.clicked.connect(self._empty_trash)
        btn_layout.addWidget(empty_btn)

        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        btn_layout.addWidget(close_btn)

        layout.addLayout(btn_layout)

        self._populate()

    def _populate(self) -> None:
        """Populate the list with trashed channels."""
        self.list_widget.clear()
        trash = self.monitor.get_trash()
        if not trash:
            item = QListWidgetItem("Trash is empty")
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsSelectable)
            self.list_widget.addItem(item)
            return

        now = datetime.now(timezone.utc)
        for i, entry in enumerate(trash):
            name = entry.get("display_name") or entry.get("channel_id", "?")
            platform = entry.get("platform", "?")
            trashed_at = entry.get("trashed_at", "")
            age = ""
            if trashed_at:
                try:
                    dt = datetime.fromisoformat(trashed_at)
                    delta = now - dt
                    if delta.days > 0:
                        age = f"{delta.days}d ago"
                    elif delta.seconds >= 3600:
                        age = f"{delta.seconds // 3600}h ago"
                    else:
                        age = f"{max(1, delta.seconds // 60)}m ago"
                except ValueError:
                    pass
            label = f"{name} ({platform})"
            if age:
                label += f" \u2014 trashed {age}"
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, i)
            self.list_widget.addItem(item)

    def _get_selected_indices(self) -> list[int]:
        """Get trash indices of selected items."""
        indices = []
        for item in self.list_widget.selectedItems():
            idx = item.data(Qt.ItemDataRole.UserRole)
            if idx is not None:
                indices.append(idx)
        return indices

    def _restore_selected(self) -> None:
        """Restore selected channels from trash."""
        indices = self._get_selected_indices()
        if not indices:
            return
        self.monitor.restore_from_trash(indices)
        self.restored_any = True
        self._populate()

    def _delete_permanently(self) -> None:
        """Permanently delete selected channels from trash."""
        indices = self._get_selected_indices()
        if not indices:
            return
        reply = QMessageBox.question(
            self,
            "Delete Permanently",
            f"Permanently delete {len(indices)} channel(s)? This cannot be undone.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            self.monitor.permanently_delete_trash(indices)
            self._populate()

    def _empty_trash(self) -> None:
        """Empty the entire trash."""
        trash = self.monitor.get_trash()
        if not trash:
            return
        reply = QMessageBox.question(
            self,
            "Empty Trash",
            f"Permanently delete all {len(trash)} trashed channel(s)? This cannot be undone.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            self.monitor.empty_trash()
            self._populate()
