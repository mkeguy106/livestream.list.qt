# File Logging Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add file logging with 10MB rotation to the app, configurable via Preferences with immediate effect.

**Architecture:** Add a `LoggingSettings` dataclass to settings, a `configure_file_logging()` function in `main.py` that manages a `RotatingFileHandler` on the root logger, a Logging group in the General preferences tab, and include the new setting in import/export.

**Tech Stack:** Python `logging.handlers.RotatingFileHandler`, PySide6 widgets

---

### Task 1: Add `LoggingSettings` dataclass and wire into `Settings`

**Files:**
- Modify: `src/livestream_list/core/settings.py`

- [ ] **Step 1: Add `LoggingSettings` dataclass after `PerformanceSettings`**

```python
@dataclass
class LoggingSettings:
    """File logging settings."""

    enabled: bool = True
    log_directory: str = ""  # empty = default (data_dir / "logs")
    log_level: str = "INFO"  # "INFO" or "DEBUG"
```

- [ ] **Step 2: Add `logging` field to `Settings` class**

Add after `performance` field (line 359):

```python
    logging: LoggingSettings = field(default_factory=LoggingSettings)
```

Note: The field name `logging` shadows the stdlib module at class scope, but that's fine — it's only accessed as `settings.logging` and no code inside `Settings` uses `import logging`.

- [ ] **Step 3: Add deserialization in `_from_dict()`**

Add after the performance block (around line 826), before the `return settings`:

```python
        # Logging
        if "logging" in data:
            settings.logging = cls._simple_dc_from_dict(LoggingSettings, data["logging"])
```

- [ ] **Step 4: Verify settings round-trip**

Run Python to confirm serialization works:

```bash
cd /home/joely/livestream.list.qt && .venv/bin/python -c "
from livestream_list.core.settings import Settings, LoggingSettings
from dataclasses import asdict
s = Settings()
d = asdict(s)
assert 'logging' in d
assert d['logging']['enabled'] is True
assert d['logging']['log_directory'] == ''
assert d['logging']['log_level'] == 'INFO'
s2 = Settings._from_dict(d)
assert s2.logging.enabled is True
print('OK')
"
```

Expected: `OK`

- [ ] **Step 5: Commit**

```bash
git add src/livestream_list/core/settings.py
git commit -m "Add LoggingSettings dataclass to settings"
```

---

### Task 2: Add `configure_file_logging()` to `main.py`

**Files:**
- Modify: `src/livestream_list/main.py`

- [ ] **Step 1: Add imports at the top of `main.py`**

Add after the existing `import logging` (line 6):

```python
from logging.handlers import RotatingFileHandler
from pathlib import Path
```

- [ ] **Step 2: Add `configure_file_logging()` function after `setup_logging()`**

```python
def configure_file_logging(enabled: bool, log_directory: str, log_level: str) -> None:
    """Configure or remove the rotating file handler on the root logger.

    Can be called at startup and again at runtime when settings change.
    """
    root = logging.getLogger()

    # Remove any existing RotatingFileHandler
    for handler in root.handlers[:]:
        if isinstance(handler, RotatingFileHandler):
            handler.close()
            root.removeHandler(handler)

    if not enabled:
        return

    # Resolve log directory
    if log_directory:
        log_dir = Path(log_directory)
    else:
        from livestream_list.core.settings import get_data_dir

        log_dir = get_data_dir() / "logs"

    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "livestream-list-qt.log"

    level = getattr(logging, log_level.upper(), logging.INFO)

    handler = RotatingFileHandler(
        log_path,
        maxBytes=10 * 1024 * 1024,  # 10 MB
        backupCount=2,
        encoding="utf-8",
    )
    handler.setLevel(level)
    handler.setFormatter(logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s"))
    root.addHandler(handler)

    # Ensure root logger level allows the file handler's level through
    if root.level > level:
        root.setLevel(level)
```

- [ ] **Step 3: Call `configure_file_logging()` from `main()` after settings load**

Replace the current `main()` function:

```python
def main() -> int:
    """Main entry point."""
    setup_logging()
    args = parse_args()

    try:
        from livestream_list.core.settings import Settings

        settings = Settings.load()
        configure_file_logging(
            enabled=settings.logging.enabled,
            log_directory=settings.logging.log_directory,
            log_level=settings.logging.log_level,
        )

        from livestream_list.gui.app import run

        return run(allow_multiple=args.allow_multiple)
    except ImportError as e:
        logging.error(f"Failed to import GUI: {e}")
        logging.error("Make sure PySide6 is installed:")
        logging.error("  pip install PySide6")
        return 1
```

- [ ] **Step 4: Run lint and type check**

```bash
cd /home/joely/livestream.list.qt
.venv/bin/ruff check src/livestream_list/main.py
.venv/bin/mypy src/livestream_list/main.py
```

Expected: No errors

- [ ] **Step 5: Commit**

```bash
git add src/livestream_list/main.py
git commit -m "Add rotating file handler with configure_file_logging()"
```

---

### Task 3: Add Logging group to General preferences tab

**Files:**
- Modify: `src/livestream_list/gui/dialogs/preferences/general_tab.py`

- [ ] **Step 1: Add Logging group box in `_setup_ui()` after the Storage group (after line 129)**

Insert after `layout.addWidget(storage_group)`:

```python
        # Logging group
        logging_group = QGroupBox("Logging")
        logging_layout = QFormLayout(logging_group)

        self.logging_enabled_cb = QCheckBox("Enable file logging")
        self.logging_enabled_cb.setChecked(self.app.settings.logging.enabled)
        self.logging_enabled_cb.stateChanged.connect(self._on_logging_changed)
        logging_layout.addRow(self.logging_enabled_cb)

        self.log_level_combo = QComboBox()
        self.log_level_combo.addItem("Info", "INFO")
        self.log_level_combo.addItem("Debug", "DEBUG")
        current_level = self.app.settings.logging.log_level
        for i in range(self.log_level_combo.count()):
            if self.log_level_combo.itemData(i) == current_level:
                self.log_level_combo.setCurrentIndex(i)
                break
        self.log_level_combo.currentIndexChanged.connect(self._on_logging_changed)
        logging_layout.addRow("Log level:", self.log_level_combo)

        self.log_dir_edit = QLineEdit()
        self.log_dir_edit.setPlaceholderText("Default (application data directory)")
        self.log_dir_edit.setText(self.app.settings.logging.log_directory)
        self.log_dir_edit.textChanged.connect(self._on_logging_changed)
        log_dir_browse_btn = QPushButton("Browse...")
        log_dir_browse_btn.clicked.connect(self._on_browse_log_dir)
        log_dir_row = QHBoxLayout()
        log_dir_row.addWidget(self.log_dir_edit)
        log_dir_row.addWidget(log_dir_browse_btn)
        logging_layout.addRow("Log directory:", log_dir_row)

        open_log_dir_btn = QPushButton("Open Log Directory")
        open_log_dir_btn.clicked.connect(self._on_open_log_dir)
        logging_layout.addRow(open_log_dir_btn)

        layout.addWidget(logging_group)
```

- [ ] **Step 2: Add the callback methods before `reset_defaults()`**

```python
    def _on_logging_changed(self, _: object = None) -> None:
        if self._loading:
            return
        self.app.settings.logging.enabled = self.logging_enabled_cb.isChecked()
        self.app.settings.logging.log_level = self.log_level_combo.currentData()
        self.app.settings.logging.log_directory = self.log_dir_edit.text().strip()
        self.app.save_settings()

        from ....main import configure_file_logging

        configure_file_logging(
            enabled=self.app.settings.logging.enabled,
            log_directory=self.app.settings.logging.log_directory,
            log_level=self.app.settings.logging.log_level,
        )

    def _on_browse_log_dir(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "Select Log Directory")
        if path:
            self.log_dir_edit.setText(path)

    def _on_open_log_dir(self) -> None:
        import subprocess

        from ....core.platform import IS_WINDOWS
        from ....core.settings import get_data_dir

        log_dir = self.log_dir_edit.text().strip()
        if not log_dir:
            log_dir = str(get_data_dir() / "logs")

        path = Path(log_dir)
        path.mkdir(parents=True, exist_ok=True)

        if IS_WINDOWS:
            subprocess.Popen(["explorer", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
```

- [ ] **Step 3: Add `Path` import**

Add `Path` to imports at top of file:

```python
from pathlib import Path
```

- [ ] **Step 4: Add logging defaults to `reset_defaults()`**

In `reset_defaults()`, add the import:

```python
        from ....core.settings import (
            ChannelIconSettings,
            ChannelInfoSettings,
            LoggingSettings,
            NotificationSettings,
            Settings,
        )
```

And add the reset logic before the final `self.app.save_settings()` call:

```python
        # Logging
        logging_defaults = LoggingSettings()
        self.logging_enabled_cb.setChecked(logging_defaults.enabled)
        for i in range(self.log_level_combo.count()):
            if self.log_level_combo.itemData(i) == logging_defaults.log_level:
                self.log_level_combo.setCurrentIndex(i)
                break
        self.log_dir_edit.setText(logging_defaults.log_directory)
```

- [ ] **Step 5: Run lint and type check**

```bash
cd /home/joely/livestream.list.qt
.venv/bin/ruff check src/livestream_list/gui/dialogs/preferences/general_tab.py
.venv/bin/mypy src/livestream_list/gui/dialogs/preferences/general_tab.py
```

Expected: No errors

- [ ] **Step 6: Commit**

```bash
git add src/livestream_list/gui/dialogs/preferences/general_tab.py
git commit -m "Add Logging preferences to General tab"
```

---

### Task 4: Add `logging` to import whitelist

**Files:**
- Modify: `src/livestream_list/gui/main_window.py`

- [ ] **Step 1: Add `"logging"` to the importable fields list**

In `_import_from_file()`, add `"logging"` to the field list after `"performance"` (around line 1536):

```python
                    "performance",
                    "logging",
```

- [ ] **Step 2: After the import loop, apply logging settings immediately**

Add after `self.app.save_settings()` (line 1540), before `settings_imported = True`:

```python
                # Apply imported logging settings immediately
                from ..main import configure_file_logging

                configure_file_logging(
                    enabled=self.app.settings.logging.enabled,
                    log_directory=self.app.settings.logging.log_directory,
                    log_level=self.app.settings.logging.log_level,
                )
```

- [ ] **Step 3: Run lint and type check**

```bash
cd /home/joely/livestream.list.qt
.venv/bin/ruff check src/livestream_list/gui/main_window.py
.venv/bin/mypy src/livestream_list/gui/main_window.py
```

Expected: No errors

- [ ] **Step 4: Commit**

```bash
git add src/livestream_list/gui/main_window.py
git commit -m "Include logging settings in import/export"
```

---

### Task 5: Final verification

**Files:** None (verification only)

- [ ] **Step 1: Run full lint**

```bash
cd /home/joely/livestream.list.qt
.venv/bin/ruff check src/
```

Expected: No errors (or only pre-existing ones)

- [ ] **Step 2: Run full type check**

```bash
.venv/bin/mypy src/
```

Expected: No errors

- [ ] **Step 3: Run tests**

```bash
.venv/bin/pytest tests/ -v
```

Expected: All pass

- [ ] **Step 4: Manual smoke test**

```bash
pkill -9 -f livestream-list-qt 2>/dev/null; sleep 0.5
.venv/bin/livestream-list-qt 2>&1 &
```

Verify:
1. Log file created at `~/.local/share/livestream-list-qt/logs/livestream-list-qt.log`
2. Open Preferences > General, scroll to Logging section
3. Toggle logging off/on — file handler removed/added
4. Change log level to Debug — more verbose output in log file
5. Browse to a custom directory — logs written there instead
6. Click "Open Log Directory" — file manager opens
