# Global Auto-Play Toggle Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a global toolbar toggle that enables/disables all auto-play with a visually prominent accent-colored button when active, and greys out per-channel "A" buttons when globally disabled.

**Architecture:** New `auto_play_enabled` boolean in `StreamlinkSettings`, a checkable `QToolButton` in the toolbar after the preview button, a gate in `_on_stream_online()`, and a muted color override in the stream delegate.

**Tech Stack:** PySide6, Python dataclasses

---

### File Map

| File | Action | Responsibility |
|------|--------|---------------|
| `src/livestream_list/core/settings.py:84` | Modify | Add `auto_play_enabled` field to `StreamlinkSettings` |
| `src/livestream_list/gui/main_window.py:539-545` | Modify | Add toolbar button after `preview_btn`, add toggle handler |
| `src/livestream_list/gui/app.py:503-508` | Modify | Gate auto-launch on global setting |
| `src/livestream_list/gui/stream_list/stream_delegate.py:465-471` | Modify | Grey out "A" button when global toggle is off |

Export/import needs no changes — `streamlink` is already imported as a whole settings group at `main_window.py:1519`.

---

### Task 1: Add `auto_play_enabled` setting

**Files:**
- Modify: `src/livestream_list/core/settings.py:84`

- [ ] **Step 1: Add the field**

In `StreamlinkSettings`, after `preview_audio: bool = False` (line 84), add:

```python
    # Global auto-play toggle — when False, no channels auto-launch on go-live
    auto_play_enabled: bool = True
```

- [ ] **Step 2: Verify settings load/save round-trips**

Run the app briefly to confirm no crash on startup with the new field:

```bash
pkill -9 -f livestream-list-qt 2>/dev/null; sleep 0.5; .venv/bin/livestream-list-qt 2>&1 &
sleep 3; pkill -9 -f livestream-list-qt
```

- [ ] **Step 3: Commit**

```bash
git add src/livestream_list/core/settings.py
git commit -m "Add auto_play_enabled setting to StreamlinkSettings"
```

---

### Task 2: Gate auto-launch on global setting

**Files:**
- Modify: `src/livestream_list/gui/app.py:503-508`

- [ ] **Step 1: Add the gate**

In `_on_stream_online()`, change the auto-launch check from:

```python
        # Auto-launch if enabled for this channel
        if livestream.channel.auto_launch and self.streamlink:
            if not self.streamlink.is_playing(livestream.channel.unique_key):
                logger.info("Auto-launching %s", livestream.display_name)
                self.streamlink.launch(livestream)
                self.open_stream_requested.emit(livestream)
```

to:

```python
        # Auto-launch if enabled globally AND for this channel
        if (
            self.settings.streamlink.auto_play_enabled
            and livestream.channel.auto_launch
            and self.streamlink
        ):
            if not self.streamlink.is_playing(livestream.channel.unique_key):
                logger.info("Auto-launching %s", livestream.display_name)
                self.streamlink.launch(livestream)
                self.open_stream_requested.emit(livestream)
```

- [ ] **Step 2: Commit**

```bash
git add src/livestream_list/gui/app.py
git commit -m "Gate auto-launch on global auto_play_enabled setting"
```

---

### Task 3: Add toolbar button with accent styling

**Files:**
- Modify: `src/livestream_list/gui/main_window.py:539-545` (toolbar setup)
- Modify: `src/livestream_list/gui/main_window.py:1728-1735` (add handler after `_toggle_preview`)

- [ ] **Step 1: Add the button after `preview_btn`**

After the `preview_btn` block (after line 545 `toolbar.addWidget(self.preview_btn)`), add:

```python
        self.auto_play_btn = QToolButton()
        self.auto_play_btn.setText("A")
        self.auto_play_btn.setObjectName("autoPlayButton")
        self.auto_play_btn.setCheckable(True)
        self.auto_play_btn.setChecked(self.app.settings.streamlink.auto_play_enabled)
        self.auto_play_btn.clicked.connect(self._toggle_auto_play)
        self._update_auto_play_button_style()
        toolbar.addWidget(self.auto_play_btn)
```

- [ ] **Step 2: Add the toggle handler and style updater**

After the `_toggle_preview` method (after line 1735), add:

```python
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
            # Choose contrasting text: white for dark accents, black for light
            r, g, b = int(accent[1:3], 16), int(accent[3:5], 16), int(accent[5:7], 16)
            luminance = 0.299 * r + 0.587 * g + 0.114 * b
            text_color = "#000000" if luminance > 140 else "#ffffff"
            self.auto_play_btn.setStyleSheet(
                f"QToolButton {{ background-color: {accent}; color: {text_color};"
                f" border: 1px solid {accent}; border-radius: 3px;"
                f" font-weight: bold; padding: 2px 4px; }}"
            )
            self.auto_play_btn.setToolTip("Auto play is ON — click to disable")
        else:
            self.auto_play_btn.setStyleSheet("")
            self.auto_play_btn.setToolTip("Auto play is OFF — click to enable")
```

- [ ] **Step 3: Add `get_theme` import if not already present**

Check the imports at the top of `main_window.py`. If `get_theme` is not already imported from `..gui.theme` or `..theme`, add it. It's likely already there — verify and add only if missing:

```python
from .theme import get_theme
```

- [ ] **Step 4: Update button style on theme change**

Find the method that handles theme changes (likely `_apply_theme` or similar) and add a call to `self._update_auto_play_button_style()` so the accent color updates when the theme switches.

- [ ] **Step 5: Test visually**

```bash
pkill -9 -f livestream-list-qt 2>/dev/null; sleep 0.5; .venv/bin/livestream-list-qt 2>&1 &
```

Verify:
- Button appears after `👁`, before the filter area
- When checked: accent-colored background, bold "A", contrasting text
- When unchecked: flat appearance matching other toolbar buttons
- Tooltip changes between states
- State persists across app restarts

- [ ] **Step 6: Commit**

```bash
git add src/livestream_list/gui/main_window.py
git commit -m "Add global auto-play toggle button to toolbar"
```

---

### Task 4: Grey out per-channel "A" buttons when global toggle is off

**Files:**
- Modify: `src/livestream_list/gui/stream_list/stream_delegate.py:465-471`

- [ ] **Step 1: Modify the auto-launch button color logic**

Change the auto-launch button drawing block (lines 465-471) from:

```python
        # Auto-launch button
        if self._settings.channel_icons.show_favorite:
            btn_rect = QRect(btn_x, btn_y, icon_size + BUTTON_PADDING, btn_height)
            button_rects["auto_launch"] = btn_rect
            al_color = self._accent if channel.auto_launch else None
            self._draw_button(painter, btn_rect, "A", is_selected, text_color=al_color)
            btn_x += icon_size + BUTTON_PADDING + btn_spacing
```

to:

```python
        # Auto-launch button
        if self._settings.channel_icons.show_favorite:
            btn_rect = QRect(btn_x, btn_y, icon_size + BUTTON_PADDING, btn_height)
            button_rects["auto_launch"] = btn_rect
            global_auto_play = self._settings.streamlink.auto_play_enabled
            if channel.auto_launch and global_auto_play:
                al_color = self._accent
            elif channel.auto_launch and not global_auto_play:
                al_color = self._text_muted
            else:
                al_color = None
            self._draw_button(painter, btn_rect, "A", is_selected, text_color=al_color)
            btn_x += icon_size + BUTTON_PADDING + btn_spacing
```

When global auto-play is OFF: channels with `auto_launch=True` show the "A" in muted text (greyed out) instead of accent color. Channels with `auto_launch=False` show default color (no change). The button remains fully clickable.

- [ ] **Step 2: Test visually**

```bash
pkill -9 -f livestream-list-qt 2>/dev/null; sleep 0.5; .venv/bin/livestream-list-qt 2>&1 &
```

Verify:
- With global toggle ON: per-channel "A" buttons show accent color when enabled (existing behavior)
- With global toggle OFF: per-channel "A" buttons show muted/grey when enabled
- Clicking per-channel "A" while global is OFF still toggles the channel's auto_launch flag
- Toggling global back ON restores accent color on per-channel buttons

- [ ] **Step 3: Commit**

```bash
git add src/livestream_list/gui/stream_list/stream_delegate.py
git commit -m "Grey out per-channel auto-launch buttons when global auto-play is off"
```

---

### Task 5: Lint, type check, and final verification

- [ ] **Step 1: Run linter**

```bash
ruff check src/ --fix
ruff format src/
```

Fix any issues.

- [ ] **Step 2: Run type checker**

```bash
mypy src/
```

Fix any type errors introduced.

- [ ] **Step 3: Run tests**

```bash
pytest tests/ -v
```

All tests should pass.

- [ ] **Step 4: Final commit if any fixes were needed**

```bash
git add -A
git commit -m "Fix lint/type issues for global auto-play toggle"
```
