"""Dialog for exporting channels and settings."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QLabel,
    QMessageBox,
    QVBoxLayout,
    QWidget,
)

from ... import __version__

if TYPE_CHECKING:
    from ..app import Application


class ExportDialog(QDialog):
    """Dialog for exporting channels and settings."""

    def __init__(self, parent: QWidget | None, app: Application) -> None:
        super().__init__(parent)
        self.app = app

        self.setWindowTitle("Export")
        self.setMinimumWidth(350)

        layout = QVBoxLayout(self)

        # Info
        monitor = self.app.monitor
        channel_count = len(monitor.channels) if monitor else 0
        info_label = QLabel(f"Export {channel_count} channels")
        layout.addWidget(info_label)

        # Options
        self.include_settings_cb = QCheckBox(
            "Include settings (login tokens and cookies are never exported)"
        )
        self.include_settings_cb.setChecked(True)
        layout.addWidget(self.include_settings_cb)

        # Buttons
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._on_export)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _on_export(self) -> None:
        """Handle export."""
        import json
        from datetime import datetime

        default_name = f"livestream-list-export-{datetime.now().strftime('%Y-%m-%d')}.json"

        file_path, _ = QFileDialog.getSaveFileName(
            self, "Export Channels", default_name, "JSON Files (*.json)"
        )

        if not file_path:
            return

        monitor = self.app.monitor

        try:
            data: dict[str, object] = {
                "meta": {
                    "schema_version": 1,
                    "app_version": __version__,
                    "export_date": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                },
                "channels": [],
            }

            channels_list: list[dict[str, object]] = []
            for channel in monitor.channels if monitor else []:
                ch_data: dict[str, object] = {
                    "channel_id": channel.channel_id,
                    "platform": channel.platform.value,
                    "display_name": channel.display_name,
                    "favorite": channel.favorite,
                    "auto_launch": channel.auto_launch,
                    "dont_notify": channel.dont_notify,
                }
                channels_list.append(ch_data)
            data["channels"] = channels_list

            if self.include_settings_cb.isChecked():
                # Export all settings with secrets (tokens/cookies) stripped
                settings_dict = self.app.settings._to_dict(exclude_secrets=True)
                # Also strip client_id/client_secret (app-specific, not user prefs)
                for platform_key in ("twitch", "kick"):
                    if platform_key in settings_dict:
                        settings_dict[platform_key].pop("client_id", None)
                        settings_dict[platform_key].pop("client_secret", None)
                if "youtube" in settings_dict:
                    settings_dict["youtube"].pop("api_key", None)
                # Remove window geometry (machine-specific) but keep preferences
                if "window" in settings_dict:
                    window_prefs = {
                        "always_on_top": settings_dict["window"].get("always_on_top", False),
                    }
                    settings_dict["window"] = window_prefs
                data["settings"] = settings_dict

            with open(file_path, "w") as f:
                json.dump(data, f, indent=2)

            self.accept()
            parent = self.parent()
            parent_widget = parent if isinstance(parent, QWidget) else None
            QMessageBox.information(parent_widget, "Export Complete", f"Exported to {file_path}")

        except Exception as e:
            QMessageBox.critical(
                self,
                "Export Error",
                f"The export file could not be written. Check that the folder exists "
                f"and that you may write to it.\n\n({e})",
            )
