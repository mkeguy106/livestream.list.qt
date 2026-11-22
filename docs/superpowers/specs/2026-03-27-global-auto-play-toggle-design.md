# Global Auto-Play Toggle

## Summary

Add a toolbar button next to the live preview toggle (`👁`) that enables/disables all auto-play globally. When enabled, the button has a strong accent-colored background to make it immediately obvious. When disabled, auto-launching is suppressed for all channels regardless of per-channel settings.

## Motivation

Currently auto-launch is per-channel only (the "A" button on each stream row). There's no way to quickly disable all auto-launching — e.g., when stepping away from the desk or when you want silence. A global toggle provides this without having to disable each channel individually.

## Design

### Setting

Add `auto_play_enabled: bool = True` to `StreamlinkSettings` in `core/settings.py`. Default `True` preserves current behavior for existing users.

### Toolbar Button

**Placement**: After the live preview button (`preview_btn`), before the spacer. Same row as `☑` and `👁`.

**Button properties**:
- Text: `"A"` (matches the per-channel button letter)
- Tooltip: `"Toggle auto play (globally enable/disable)"` (when off), `"Auto play is ON — streams will launch automatically"` (when on)
- Checkable: Yes
- Object name: `"autoPlayButton"` (for stylesheet targeting)

**Visual states**:
- **ON (checked)**: Accent-colored background with contrasting text. Applied via stylesheet on the button's `objectName` when checked. Should be clearly distinct from every other toolbar element — the goal is that a user glancing at the window immediately sees auto-play is active.
- **OFF (unchecked)**: Standard flat toolbar button appearance, same as `☑` and `👁`.

**Styling approach**: Use `setStyleSheet()` directly on the button, toggled in the click handler. The accent color comes from `ThemeManager.get_colors().accent`. Use a contrasting text color (white or black depending on accent luminance).

### Auto-Launch Gate

In `app.py` `_on_stream_online()`, add a check before the existing `channel.auto_launch` check:

```python
if (
    self.settings.streamlink.auto_play_enabled
    and livestream.channel.auto_launch
    and self.streamlink
):
```

No other launch paths are affected — manual play (double-click, play button) works regardless of this setting.

### Per-Channel "A" Button (Stream Delegate)

When global auto-play is OFF:
- The "A" button text is drawn in a muted/greyed color (e.g., `text_color` with reduced opacity or a fixed grey) regardless of the channel's `auto_launch` state
- The button remains clickable — users can still toggle per-channel auto-launch
- When clicked while globally disabled, the channel's `auto_launch` flag is still toggled and saved normally

This requires the delegate to know the global setting. Pass it via the existing `_settings` reference (which already points to `Settings`).

### Persistence

- Saved/loaded via `settings.json` through the existing `StreamlinkSettings` dataclass (automatic with `save_settings()`/`load_settings()`)
- Add to export/import in `gui/dialogs/export.py` and `gui/main_window.py:_import_from_file()`

### Keyboard Shortcut

None initially. Can be added later if requested.

## Files to Modify

| File | Change |
|------|--------|
| `core/settings.py` | Add `auto_play_enabled: bool = True` to `StreamlinkSettings` |
| `gui/main_window.py` | Add toolbar button after `preview_btn`, add `_toggle_auto_play()` handler, style button on state change |
| `gui/app.py` | Gate `_on_stream_online()` auto-launch on `settings.streamlink.auto_play_enabled` |
| `gui/stream_list/stream_delegate.py` | Grey out "A" button text when global auto-play is OFF |
| `gui/dialogs/export.py` | Include `auto_play_enabled` in export |
| `gui/main_window.py` | Include `auto_play_enabled` in `_import_from_file()` |

## Out of Scope

- Per-platform auto-play toggles
- Keyboard shortcut (can add later)
- Notification or toast when toggling (button state is sufficient)
