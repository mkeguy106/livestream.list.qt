# File Logging with Rotation

## Overview

Add file logging with rotation to capture application issues for debugging. Logs rotate at 10MB with 2 backups (~30MB max disk usage). Enabled by default. Settings are configurable in Preferences and included in import/export.

## Settings

New `LoggingSettings` dataclass in `core/settings.py`:

```python
@dataclass
class LoggingSettings:
    enabled: bool = True
    log_directory: str = ""  # empty = default data dir logs/ subfolder
    log_level: str = "INFO"  # "INFO" or "DEBUG"
```

Fixed constants (not user-configurable):
- Max file size: 10MB
- Backup count: 2
- Filename: `livestream-list-qt.log`

Default log directory:
- Linux: `~/.local/share/livestream-list-qt/logs/`
- Windows: `%LOCALAPPDATA%\livestream-list-qt\livestream-list-qt\logs\`

Resolved via `appdirs.user_data_dir()` — works inside Flatpak sandbox.

## Logging Setup

### Startup (`main.py`)

Refactor `setup_logging()` to:
1. Configure the root logger and console handler (existing behavior)
2. Load settings and call `configure_file_logging(settings.logging)` to add the file handler

### Runtime Handler Swap

Extract `configure_file_logging(logging_settings)` as a module-level function that can be called both at startup and from Preferences when settings change:

1. Find and remove any existing `RotatingFileHandler` on the root logger
2. If `enabled` is True:
   - Resolve log directory (default or custom)
   - Create directory if needed
   - Add new `RotatingFileHandler` with the configured level
3. If `enabled` is False: just remove the handler (no-op if none exists)

The console handler remains unchanged — always active, always INFO level.

## Preferences UI

Add a "Logging" group box to the **General** tab (`gui/dialogs/preferences/general_tab.py`), after the existing Storage section.

Controls:
- **Checkbox**: "Enable file logging" — toggles the file handler on/off immediately
- **Dropdown**: Log level — "INFO" / "DEBUG", applied immediately
- **Path display + Browse button**: Shows current log directory, file dialog to change it. Changing path swaps the handler to the new location immediately.
- **"Open log directory" button**: Opens the log directory in the system file manager

All changes call `configure_file_logging()` immediately after saving settings.

## Import/Export

- Add `"logging"` to the importable fields whitelist in `main_window.py:_import_from_file()`
- Export is automatic — `asdict()` already serializes all dataclass fields
- On import, call `configure_file_logging()` to apply the imported logging settings immediately

## Files to Modify

| File | Change |
|------|--------|
| `core/settings.py` | Add `LoggingSettings` dataclass, add `logging` field to `Settings`, update `_from_dict()` |
| `main.py` | Refactor `setup_logging()`, add `configure_file_logging()` |
| `gui/dialogs/preferences/general_tab.py` | Add Logging group box with controls |
| `gui/main_window.py` | Add `"logging"` to import whitelist |
