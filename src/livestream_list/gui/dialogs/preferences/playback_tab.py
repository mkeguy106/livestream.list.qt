"""Playback tab for Preferences dialog."""

from __future__ import annotations

import logging
import os
import shutil
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ....core.platform import IS_FLATPAK
from ....core.streamlink import _lookup_names
from ...safe_text import set_plain_text
from ..themed import set_tone
from .form_utils import note_label, row_widget, set_row_enabled

if TYPE_CHECKING:
    from .dialog import PreferencesDialog

logger = logging.getLogger(__name__)

_TURBO_NEEDS = "Needs Twitch Turbo or a subscription to the channel."
_TURBO_NEEDS_LOGIN = "Log in to Twitch in the Accounts tab to use this."


def find_program(program: str) -> str | None:
    """Where ``program`` is on this machine, or None if it cannot be found.

    Looks the same way the launcher does before it starts a stream, so the
    indicator in Preferences and the error at launch agree.
    """
    for name in _lookup_names(program):
        found = shutil.which(name)
        if found:
            return found
    return None


def recording_problem(enabled: bool, directory: str) -> str:
    """Why nothing will be recorded although recording is switched on, or "".

    The launcher records only into a folder that is set and exists; with
    anything else it used to play the stream and silently record nothing.
    """
    if not enabled:
        return ""
    directory = directory.strip()
    if not directory:
        return "Choose a folder to enable recording."
    if not os.path.isdir(os.path.expanduser(directory)):
        return "This folder does not exist, so nothing will be recorded."
    return ""


def recording_scope_note(ytdlp_platforms: list[str]) -> str:
    """Which launches recording covers, naming the platforms it skips."""
    note = "Only applies to platforms launched with Streamlink."
    if ytdlp_platforms:
        names = ytdlp_platforms[-1]
        if len(ytdlp_platforms) > 1:
            names = ", ".join(ytdlp_platforms[:-1]) + " and " + names
        verb = "is" if len(ytdlp_platforms) == 1 else "are"
        note += f" {names} {verb} set to yt-dlp below and will not be recorded."
    return note


class PlaybackTab(QScrollArea):
    """Playback / Streamlink settings tab."""

    def __init__(self, dialog: PreferencesDialog, parent: QWidget | None = None):
        super().__init__(parent)
        self.dialog = dialog
        self.app = dialog.app
        self._setup_ui()

    def _setup_ui(self) -> None:
        self.setWidgetResizable(True)
        self.setFrameShape(QScrollArea.Shape.NoFrame)
        widget = QWidget()
        layout = QVBoxLayout(widget)

        layout.addWidget(note_label("Changes apply the next time you play a stream."))

        # Streamlink group
        sl_group = QGroupBox("Streamlink")
        sl_layout = QFormLayout(sl_group)
        self._sl_layout = sl_layout

        self.sl_path_edit = QLineEdit()
        self.sl_path_edit.setText(self.app.settings.streamlink.path)
        self.sl_path_edit.setPlaceholderText("streamlink")
        self.sl_path_edit.textChanged.connect(self._on_streamlink_changed)
        sl_layout.addRow(
            "Streamlink location:",
            self._location_row(self.sl_path_edit, "Select the Streamlink Program"),
        )
        self.sl_path_status = QLabel()
        sl_layout.addRow("", self.sl_path_status)

        self.sl_args_edit = QLineEdit()
        self.sl_args_edit.setText(self.app.settings.streamlink.additional_args)
        self.sl_args_edit.setPlaceholderText("--twitch-low-latency")
        # Show the start of a long value, not its tail.
        self.sl_args_edit.setCursorPosition(0)
        self.sl_args_edit.textChanged.connect(self._on_streamlink_changed)
        sl_layout.addRow("Arguments:", self.sl_args_edit)

        self.twitch_turbo_cb = QCheckBox("Use my Twitch login to skip ads")
        self.twitch_turbo_cb.setChecked(self.app.settings.streamlink.twitch_turbo)
        self.twitch_turbo_cb.toggled.connect(self._on_streamlink_changed)
        sl_layout.addRow("", self.twitch_turbo_cb)
        # What it takes, and (a disabled checkbox cannot show its tooltip on
        # every desktop) why it is greyed out when it is.
        self.twitch_turbo_note = note_label()
        sl_layout.addRow("", self.twitch_turbo_note)
        self.update_twitch_turbo_state(bool(self.app.settings.twitch.access_token))

        self.show_console_cb = QCheckBox("Show streamlink console output")
        self.show_console_cb.setChecked(self.app.settings.streamlink.show_console)
        self.show_console_cb.setToolTip(
            "Open a window showing streamlink/yt-dlp output when launching a stream"
        )
        self.show_console_cb.toggled.connect(self._on_streamlink_changed)
        sl_layout.addRow("", self.show_console_cb)

        self.auto_close_console_cb = QCheckBox("Auto-close console when stream ends")
        self.auto_close_console_cb.setChecked(self.app.settings.streamlink.auto_close_console)
        self.auto_close_console_cb.setToolTip(
            "Automatically close the console window when the streamlink process exits"
        )
        self.auto_close_console_cb.toggled.connect(self._on_streamlink_changed)
        sl_layout.addRow("", self.auto_close_console_cb)

        layout.addWidget(sl_group)

        # Player group
        player_group = QGroupBox("Player")
        player_layout = QFormLayout(player_group)

        self.player_path_edit = QLineEdit()
        self.player_path_edit.setText(self.app.settings.streamlink.player)
        self.player_path_edit.setPlaceholderText("mpv")
        self.player_path_edit.textChanged.connect(self._on_streamlink_changed)
        player_layout.addRow(
            "Player location:",
            self._location_row(self.player_path_edit, "Select the Video Player Program"),
        )
        self.player_path_status = QLabel()
        self.player_path_status.setWordWrap(True)
        player_layout.addRow("", self.player_path_status)

        self.player_args_edit = QLineEdit()
        self.player_args_edit.setText(self.app.settings.streamlink.player_args)
        self.player_args_edit.setPlaceholderText("--fullscreen")
        # The default is long; show its start, not its tail.
        self.player_args_edit.setCursorPosition(0)
        self.player_args_edit.textChanged.connect(self._on_streamlink_changed)
        player_layout.addRow("Arguments:", self.player_args_edit)

        layout.addWidget(player_group)

        # Recording group
        record_group = QGroupBox("Recording")
        record_layout = QFormLayout(record_group)
        self._record_layout = record_layout

        self.record_streams_cb = QCheckBox("Record streams to disk")
        self.record_streams_cb.setChecked(self.app.settings.streamlink.record_streams)
        self.record_streams_cb.setToolTip(
            "Save a copy of the stream to disk while watching (streamlink only)"
        )
        self.record_streams_cb.toggled.connect(self._on_streamlink_changed)
        record_layout.addRow("", self.record_streams_cb)

        dir_row = QHBoxLayout()
        self.record_dir_edit = QLineEdit()
        self.record_dir_edit.setText(self.app.settings.streamlink.record_directory)
        self.record_dir_edit.setPlaceholderText("Select a directory...")
        self.record_dir_edit.textChanged.connect(self._on_streamlink_changed)
        dir_row.addWidget(self.record_dir_edit)
        browse_btn = QPushButton("Browse...")
        browse_btn.clicked.connect(self._on_browse_record_directory)
        dir_row.addWidget(browse_btn)
        self.record_dir_row = row_widget(dir_row)
        record_layout.addRow("Save to:", self.record_dir_row)

        # Shown only while recording is on but cannot happen.
        self.record_problem_label = note_label(tone="error")
        record_layout.addRow("", self.record_problem_label)
        self.record_scope_label = note_label()
        record_layout.addRow("", self.record_scope_label)

        layout.addWidget(record_group)

        # Video Preview group
        preview_group = QGroupBox("Video Preview")
        preview_layout = QFormLayout(preview_group)

        self.preview_hover_cb = QCheckBox("Show live preview on hover")
        self.preview_hover_cb.setChecked(self.app.settings.streamlink.preview_on_hover)
        self.preview_hover_cb.setToolTip(
            "Show a small live video preview when hovering over a live channel"
        )
        self.preview_hover_cb.toggled.connect(self._on_streamlink_changed)
        preview_layout.addRow("", self.preview_hover_cb)

        self.preview_audio_cb = QCheckBox("Enable audio in preview")
        self.preview_audio_cb.setChecked(self.app.settings.streamlink.preview_audio)
        self.preview_audio_cb.setToolTip("Play audio in the hover preview (muted by default)")
        self.preview_audio_cb.toggled.connect(self._on_streamlink_changed)
        preview_layout.addRow("", self.preview_audio_cb)

        layout.addWidget(preview_group)

        # Launch Method group (per-platform)
        launch_group = QGroupBox("Launch Method")
        launch_layout = QFormLayout(launch_group)
        launch_layout.addRow(
            note_label(
                "How the stream is handed to the player. Switch a platform to the "
                "other method if playback fails."
            )
        )

        # Twitch launch method
        self.twitch_launch_combo = QComboBox()
        self.twitch_launch_combo.addItem("Streamlink", "streamlink")
        self.twitch_launch_combo.addItem("yt-dlp (via player)", "yt-dlp")
        current_twitch = self.app.settings.streamlink.twitch_launch_method.value
        for i in range(self.twitch_launch_combo.count()):
            if self.twitch_launch_combo.itemData(i) == current_twitch:
                self.twitch_launch_combo.setCurrentIndex(i)
                break
        self.twitch_launch_combo.currentIndexChanged.connect(self._on_launch_method_changed)
        launch_layout.addRow("Twitch:", self.twitch_launch_combo)

        # YouTube launch method
        self.youtube_launch_combo = QComboBox()
        self.youtube_launch_combo.addItem("Streamlink", "streamlink")
        self.youtube_launch_combo.addItem("yt-dlp (via player)", "yt-dlp")
        current_youtube = self.app.settings.streamlink.youtube_launch_method.value
        for i in range(self.youtube_launch_combo.count()):
            if self.youtube_launch_combo.itemData(i) == current_youtube:
                self.youtube_launch_combo.setCurrentIndex(i)
                break
        self.youtube_launch_combo.currentIndexChanged.connect(self._on_launch_method_changed)
        launch_layout.addRow("YouTube:", self.youtube_launch_combo)

        # Kick launch method
        self.kick_launch_combo = QComboBox()
        self.kick_launch_combo.addItem("Streamlink", "streamlink")
        self.kick_launch_combo.addItem("yt-dlp (via player)", "yt-dlp")
        current_kick = self.app.settings.streamlink.kick_launch_method.value
        for i in range(self.kick_launch_combo.count()):
            if self.kick_launch_combo.itemData(i) == current_kick:
                self.kick_launch_combo.setCurrentIndex(i)
                break
        self.kick_launch_combo.currentIndexChanged.connect(self._on_launch_method_changed)
        launch_layout.addRow("Kick:", self.kick_launch_combo)

        # Chaturbate launch method
        self.chaturbate_launch_combo = QComboBox()
        self.chaturbate_launch_combo.addItem("Streamlink", "streamlink")
        self.chaturbate_launch_combo.addItem("yt-dlp (via player)", "yt-dlp")
        current_chaturbate = self.app.settings.streamlink.chaturbate_launch_method.value
        for i in range(self.chaturbate_launch_combo.count()):
            if self.chaturbate_launch_combo.itemData(i) == current_chaturbate:
                self.chaturbate_launch_combo.setCurrentIndex(i)
                break
        self.chaturbate_launch_combo.currentIndexChanged.connect(self._on_launch_method_changed)
        launch_layout.addRow("Chaturbate:", self.chaturbate_launch_combo)

        layout.addWidget(launch_group)

        reset_btn = QPushButton("Reset to Defaults")
        reset_btn.clicked.connect(self.reset_defaults)
        layout.addWidget(reset_btn, 0, Qt.AlignmentFlag.AlignLeft)

        layout.addStretch()
        self.setWidget(widget)
        self._update_dependents()

    def _location_row(self, edit: QLineEdit, browse_title: str) -> QWidget:
        """A program-location field, with a Browse button where one can work."""
        row = QHBoxLayout()
        row.addWidget(edit)
        # Inside Flatpak the programs run on the host, and a file picked
        # through the sandbox's portal is not a path the host can run.
        if not IS_FLATPAK:
            browse_btn = QPushButton("Browse...")
            browse_btn.clicked.connect(lambda: self._on_browse_program(edit, browse_title))
            row.addWidget(browse_btn)
        return row_widget(row)

    def _on_browse_program(self, edit: QLineEdit, title: str) -> None:
        path, _ = QFileDialog.getOpenFileName(self, title, edit.text())
        if path:
            edit.setText(path)

    def _show_program_status(self, label: QLabel, program: str, what: str) -> None:
        """Say under a location field whether the program is there."""
        if IS_FLATPAK:
            # It runs on the host, which cannot be searched from in here.
            label.hide()
            return
        found = find_program(program)
        if found:
            set_plain_text(label, f"Found: {found}")
            set_tone(label, "success")
        else:
            set_plain_text(label, f"Not found. Install {what}, or enter the full path to it.")
            set_tone(label, "error")

    def _ytdlp_platforms(self) -> list[str]:
        """Names of the platforms currently launched with yt-dlp."""
        combos = (
            ("Twitch", self.twitch_launch_combo),
            ("YouTube", self.youtube_launch_combo),
            ("Kick", self.kick_launch_combo),
            ("Chaturbate", self.chaturbate_launch_combo),
        )
        return [name for name, combo in combos if combo.currentData() == "yt-dlp"]

    def _update_dependents(self) -> None:
        """Disable settings whose parent is off, and refresh the explanatory lines."""
        self.auto_close_console_cb.setEnabled(self.show_console_cb.isChecked())
        self.preview_audio_cb.setEnabled(self.preview_hover_cb.isChecked())

        recording = self.record_streams_cb.isChecked()
        set_row_enabled(self._record_layout, self.record_dir_row, recording)
        problem = recording_problem(recording, self.record_dir_edit.text())
        self.record_problem_label.setText(problem)
        self.record_problem_label.setVisible(bool(problem))
        self.record_scope_label.setText(recording_scope_note(self._ytdlp_platforms()))

        self._show_program_status(
            self.sl_path_status, self.sl_path_edit.text().strip() or "streamlink", "Streamlink"
        )
        player = self.player_path_edit.text().strip()
        if player or IS_FLATPAK:
            self._show_program_status(self.player_path_status, player, "the player")
        else:
            # With nothing set, each launch method has its own default.
            self.player_path_status.setText(
                "Not set. Streamlink picks a player itself; yt-dlp launches use mpv."
            )
            set_tone(self.player_path_status, "hint")

    # --- Public method for cross-tab interaction ---

    def update_twitch_turbo_state(self, is_logged_in: bool) -> None:
        """Enable/disable the Twitch Turbo checkbox based on login state."""
        self.twitch_turbo_cb.setEnabled(is_logged_in)
        self.twitch_turbo_note.setText(
            _TURBO_NEEDS if is_logged_in else f"{_TURBO_NEEDS} {_TURBO_NEEDS_LOGIN}"
        )
        if is_logged_in:
            self.twitch_turbo_cb.setToolTip(
                "Streamlink is given your Twitch session so that Twitch Turbo and channel "
                "subscriptions skip ads.\nThe session is read from the Twitch login in your "
                "web browser."
            )
        else:
            self.twitch_turbo_cb.setToolTip(_TURBO_NEEDS_LOGIN)

    # --- Callbacks ---

    def _on_streamlink_changed(self) -> None:
        self._update_dependents()
        self.app.settings.streamlink.path = self.sl_path_edit.text()
        self.app.settings.streamlink.additional_args = self.sl_args_edit.text()
        self.app.settings.streamlink.player = self.player_path_edit.text()
        self.app.settings.streamlink.player_args = self.player_args_edit.text()
        turbo_was_on = self.app.settings.streamlink.twitch_turbo
        self.app.settings.streamlink.twitch_turbo = self.twitch_turbo_cb.isChecked()
        self.app.settings.streamlink.show_console = self.show_console_cb.isChecked()
        self.app.settings.streamlink.auto_close_console = self.auto_close_console_cb.isChecked()
        self.app.settings.streamlink.record_streams = self.record_streams_cb.isChecked()
        self.app.settings.streamlink.record_directory = self.record_dir_edit.text()
        self.app.settings.streamlink.preview_on_hover = self.preview_hover_cb.isChecked()
        self.app.settings.streamlink.preview_audio = self.preview_audio_cb.isChecked()
        self.app.save_settings()
        if self.app.settings.streamlink.twitch_turbo and not turbo_was_on:
            # The option does nothing without the browser's Twitch cookie,
            # which is otherwise only looked for at startup and at login.
            self.app.refresh_twitch_browser_token()

    def _on_browse_record_directory(self) -> None:
        directory = QFileDialog.getExistingDirectory(
            self, "Select Recording Directory", self.record_dir_edit.text()
        )
        if directory:
            self.record_dir_edit.setText(directory)

    def _on_launch_method_changed(self) -> None:
        from ....core.models import LaunchMethod

        self.app.settings.streamlink.twitch_launch_method = LaunchMethod(
            self.twitch_launch_combo.currentData()
        )
        self.app.settings.streamlink.youtube_launch_method = LaunchMethod(
            self.youtube_launch_combo.currentData()
        )
        self.app.settings.streamlink.kick_launch_method = LaunchMethod(
            self.kick_launch_combo.currentData()
        )
        self.app.settings.streamlink.chaturbate_launch_method = LaunchMethod(
            self.chaturbate_launch_combo.currentData()
        )
        self.app.save_settings()
        # Which platforms recording skips depends on these.
        self._update_dependents()

    def reset_defaults(self) -> None:
        """Reset Playback tab settings to defaults."""
        from ....core.settings import StreamlinkSettings

        result = QMessageBox.question(
            self,
            "Reset to Defaults",
            "Reset all Playback settings to their default values?",
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if result != QMessageBox.StandardButton.Ok:
            return

        defaults = StreamlinkSettings()
        self.sl_path_edit.setText(defaults.path)
        self.sl_args_edit.setText(defaults.additional_args)
        self.player_path_edit.setText(defaults.player)
        self.player_args_edit.setText(defaults.player_args)
        self.twitch_turbo_cb.setChecked(defaults.twitch_turbo)
        self.show_console_cb.setChecked(defaults.show_console)
        self.auto_close_console_cb.setChecked(defaults.auto_close_console)
        self.record_streams_cb.setChecked(defaults.record_streams)
        self.record_dir_edit.setText(defaults.record_directory)
        self.preview_hover_cb.setChecked(defaults.preview_on_hover)
        self.preview_audio_cb.setChecked(defaults.preview_audio)
        for combo, value in (
            (self.twitch_launch_combo, defaults.twitch_launch_method.value),
            (self.youtube_launch_combo, defaults.youtube_launch_method.value),
            (self.kick_launch_combo, defaults.kick_launch_method.value),
            (self.chaturbate_launch_combo, defaults.chaturbate_launch_method.value),
        ):
            for i in range(combo.count()):
                if combo.itemData(i) == value:
                    combo.setCurrentIndex(i)
                    break
        self._on_streamlink_changed()
