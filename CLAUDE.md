# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Qt port of [livestream.list.linux](https://github.com/mkeguy106/livestream-list-linux) - a Python application for monitoring Twitch, YouTube, Kick, and Chaturbate livestreams. This fork uses PySide6 (Qt6) instead of GTK4/Libadwaita.

**Current state**: PySide6/Qt6 migration complete. Feature parity work in progress.

**Requirements**: Python 3.10+, PySide6, aiohttp, yt-dlp

## Development Commands

### Linux

```bash
# Install (editable mode)
python -m venv .venv
source .venv/bin/activate
pip install -e .

# Install with dev dependencies (ruff, mypy, pytest)
pip install -e ".[dev]"

# Run
livestream-list-qt
# or
.venv/bin/livestream-list-qt

# Relaunch during development (kill existing, launch fresh)
pkill -9 -f livestream-list-qt 2>/dev/null; sleep 0.5
.venv/bin/livestream-list-qt 2>&1 &
```

### Windows

```bash
# Create venv (use full path to Python if not in PATH)
/c/Users/admin/AppData/Local/Programs/Python/Python312/python.exe -m venv .venv

# Install dependencies (hunspell won't build on Windows — skip it, pyspellchecker is the fallback)
.venv/Scripts/python.exe -m pip install aiohttp PySide6 pydantic pydantic-settings desktop-notifier keyring appdirs yt-dlp pytchat pyspellchecker

# Install app in editable mode (skip deps since we installed them manually)
.venv/Scripts/python.exe -m pip install -e . --no-deps

# Run
.venv/Scripts/livestream-list-qt.exe

# Relaunch during development (kill existing, launch fresh)
taskkill //F //IM livestream-list-qt.exe 2>/dev/null; sleep 0.5
.venv/Scripts/livestream-list-qt.exe 2>&1 &
```

### Common (both platforms)

```bash
# Lint
ruff check src/

# Lint with auto-fix
ruff check src/ --fix

# Format code
ruff format src/

# Type check
mypy src/

# Run tests
pytest tests/

# Run single test
pytest tests/test_file.py::test_name -v
```

### Ruff Configuration

- Line length: 100
- Target: Python 3.10
- Selected rules: `E`, `F`, `I`, `N`, `W`, `UP`
- pytest uses `asyncio_mode = "auto"` (no `@pytest.mark.asyncio` needed)
- Widget tests run offscreen (`QT_QPA_PLATFORM=offscreen`). `tests/conftest.py` collects garbage between tests: a widget a test showed and dropped is otherwise freed whenever the cyclic collector next runs, and if that is in the middle of Qt painting it during a later test the process segfaults in `QPainter`. Tests that can reach a browser, a player or a notification must stub the launcher (see the `webbrowser.open()` pitfall)
- Build system: hatchling + hatch-vcs (version derived from git tags)

### Mypy Configuration

- **Strict mode is enabled and CI blocks on errors** — all source files must pass `mypy src/` with zero errors
- mypy must be run from the venv (`pip install -e ".[dev]"`) to resolve PySide6/aiohttp/keyring stubs. System mypy will show false `import-not-found` errors.
- Use `sys.platform == "win32"` (not `IS_WINDOWS`) for Windows-only code guards — mypy narrows `winreg`/`winsound` types with `sys.platform` but doesn't understand custom constants
- Chat connection `disconnect()` methods conflict with `QObject.disconnect()` — use `# type: ignore[override]`

## Architecture

### Module Structure

```
src/livestream_list/
├── api/                  # Platform API clients (Twitch Helix+GraphQL, YouTube/yt-dlp, Kick REST, Chaturbate REST)
├── chat/
│   ├── connections/      # Per-platform WebSocket/IRC connections (BaseChatConnection subclasses)
│   ├── emotes/           # Emote fetching, caching (two-tier LRU+disk), rendering, matching
│   ├── auth/             # Kick OAuth 2.1+PKCE, YouTube auth helpers
│   ├── spellcheck/       # Spellcheck integration + autocorrect
│   ├── manager.py        # ChatManager - orchestrates connections, emotes, EventSub, routing
│   ├── models.py         # ChatMessage, ChatUser, ChatEmote, ChatBadge dataclasses
│   └── chat_log_store.py # JSONL/text per-channel logging with disk rotation
├── core/                 # Data models, settings, theme definitions, monitor, streamlink, platform detection
├── gui/
│   ├── chat/             # Chat UI widgets (ChatWidget, ChatWindow, YouTubeWebChatWidget, ChaturbateWebChatWidget, delegate, emote picker, etc.)
│   ├── dialogs/          # Preferences, theme editor, add channel, import/export dialogs
│   ├── stream_list/      # Stream list model and custom delegate
│   ├── app.py            # Main QApplication, AsyncWorker
│   ├── main_window.py    # QMainWindow, toolbar, stream list container
│   ├── kwin_placement.py # Window position persistence via KWin scripting (Wayland)
│   └── theme.py          # ThemeManager singleton, stylesheet generation
└── notifications/        # Desktop notification integration
```

### Crash Diagnostics

`faulthandler` is enabled in `main.py` at startup (guarded by `sys.stderr is not None` for PyInstaller windowed builds). On SIGSEGV/SIGFPE/SIGABRT, Python prints a traceback to stderr instead of silently crashing. Zero-cost unless a crash occurs.

### Threading Model (Critical)

Qt requires UI updates on the main thread. `AsyncWorker` (in `gui/app.py`) is a QThread subclass that runs async coroutines in a background thread, creating its own event loop. It emits `finished(object)`, `error(str)`, and `progress(str, str)` signals.

**Key rules:**
- Always pass `parent=self` when creating AsyncWorker to prevent QThread garbage collection crashes
- Use Qt Signals for cross-thread communication (thread-safe)
- Call `monitor.reset_all_sessions()` before/after async operations in threads (aiohttp sessions are tied to event loops)
- Never call `QTimer.singleShot` from a background thread — use a Qt Signal instead
- Each API client keeps one aiohttp session **per event loop** (`api/base.py`). `reset_all_sessions()` and `close_all_sessions()` only touch the calling thread's sessions, so one worker can never break another's requests. Only hand the monitor to an AsyncWorker that actually makes HTTP calls.
- `AsyncWorker.finished(object)` shadows `QThread.finished`: it fires when the *operation* is done, while the thread is still running. To act once the thread has really ended (delete the worker, start the next one), use `worker.on_thread_finished(callback)`.
- Never parent a short-lived fetch thread to a widget that can be closed while it runs. Destroying a running `QThread` aborts the process. Chat widgets run fetches through `BackgroundCalls` (`gui/chat/link_preview.py`): daemon threads nothing owns, results delivered by signal and dropped once the owner is gone. The console and hover-preview readers follow the same rule: daemon threads that are never waited on.
- Anything the app owns that is still a `QThread` at quit must be stopped and waited for: `ChatManager.disconnect_all()` does this for every thread parented to the manager, against one shared deadline.

### Untrusted Text and URLs

Chat text, display names, stream titles, bios, emote names, social links and page titles are written by strangers. Qt labels and tooltips auto-detect rich text, so `setText(title)` or `setToolTip(name)` with such a value renders its markup: `<img src="file:///dev/zero">` makes Qt read that file until memory runs out (a remote crash), and `<a href>` forges links. Three small modules exist so every such place does the same safe thing:

- `core/urls.py` — `is_web_url()` accepts only http(s); `open_url()` refuses anything else and always launches the browser off the GUI thread. Use it instead of `webbrowser.open` and instead of `setOpenExternalLinks(True)`.
- `gui/safe_text.py` — `escape()`, `plain_tooltip()` (tooltips have no `setTextFormat`; this wraps escaped text in `<qt>` so it shows literally), `safe_link()` (an `<a>` only for http(s) URLs) and `set_plain_text()`.
- `core/text_offsets.py` — Python offsets are code points, Qt offsets (`cursorPosition`, `setSelection`) are UTF-16 units; they differ once the text contains an emoji. `ChatInput` and the completers keep code-point offsets and convert at the Qt boundary.

Related rules: link previews (hover tooltips) must go through `fetch_title()` in `gui/chat/link_preview.py`, which refuses loopback, private and link-local addresses on every hop. History lines from the third-party recent-messages service are filtered (`PRIVMSG` for the joined channel only, `pinned-chat-*` tags dropped) before they are treated like Twitch data. Log lines that print a command go through `redact_command()` in `core/streamlink.py`, because the Twitch Turbo header is a full web session token.

### Data Flow

0. `run()` (app.py) creates `SingleInstanceGuard` via `QLocalServer`/`QLocalSocket` — blocks duplicate launches, signals existing instance to raise window. Skipped with `--allow-multiple`.
1. `Application` (app.py) initializes `StreamMonitor` and `Settings`
2. `StreamMonitor` owns API clients and channel/livestream state
3. `AsyncWorker` runs async operations in background threads, emits Qt Signals on completion
4. `MainWindow` receives signals and updates UI on the main thread
5. Channels persist to `channels.json`, settings to `settings.json`

### API Clients

- **Twitch**: Helix API (authenticated) + GraphQL (unauthenticated, for public data). GraphQL batches live-status lookups through the plural `users(logins: $logins)` field (100 channels/request, logins passed as variables). GraphQL works without authentication.
- **YouTube**: yt-dlp subprocess (`yt-dlp --dump-json --no-download <url>`), batch size 5.
- **Kick**: Direct REST API. Uses `start_time` field (not `created_at`) for stream duration.
- **Chaturbate**: REST API (`/api/chatvideocontext/{username}/` for individual, `/api/ts/roomlist/room-list/?follow=true` for bulk). Bulk API requires a `sessionid` cookie (from QWebEngine login): without one the endpoint ignores `follow=true` and returns the whole site, so a first page with `is_following: false` rows or a huge `total_count` is abandoned for the per-channel fallback. Channels the signed-in account is not known to follow (not imported from its follow list, not yet seen in it this session) are checked individually; one that answers offline is asked again at most `UNFOLLOWED_RECHECK_SECONDS` (5 min) later, at a random point so they do not come due together, while live rooms, private shows and failed requests are re-checked on the next refresh. Individual endpoint is public/unauthenticated. WebSocket chat connection for native chat. `room_status` field from individual API detects private/hidden/group shows — bulk API only returns public rooms, so live channels are verified via individual API concurrently during refresh.

**Refresh**: `StreamMonitor.refresh()` queries every platform concurrently and applies each platform's results as soon as it answers, so a slow platform delays only itself. Each platform has a generous deadline (`platform_deadline()`: 120s, or 0.5s per channel if larger) as a backstop against hangs, and after three operations in a row exhaust their retries, later ones get a single attempt until something succeeds. Because results are applied per platform, the monitor's online callbacks run on the refresh worker's event loop **while other platforms' requests are still in flight**: anything slow there (auto-play's launch, which checks programs and may run yt-dlp) must go to its own thread, or those requests time out.

### Chaturbate Playback Relay (`core/chaturbate_relay.py`)

Since 2026-12-11 Chaturbate's video CDN (`*.live.mmcdn.com`) answers `403` with `x-reason: w3: Forbidden` to **every** request (master playlist, the per-quality playlists the player re-reads every ~2 s, each segment) unless the TLS handshake looks like a browser's and `Referer`/`Origin` name `https://chaturbate.com`. Headers alone do not pass. ffmpeg (inside mpv) cannot do this; yt-dlp's native downloader refuses live HLS and hands it to ffmpeg; streamlink has no Chaturbate plugin. So Chaturbate always plays through the relay, whatever `chaturbate_launch_method` says (that setting is kept only so old settings files load).

- `ChaturbateRelay.open(room, channel_key)` reads `hls_source` from `/api/chatvideocontext/{room}/`, fetches that master playlist **once** (its token is single-use; the per-quality playlists and segments it links to are reusable, from any connection), and returns `http://127.0.0.1:<port>/<session id>/master.m3u8` for the player. All fetches go through `CurlFetcher`: curl_cffi with `impersonate="chrome"`, sessions pooled because they are not thread-safe.
- Every playlist that passes through is rewritten so its links (bare lines and `URI="..."` attributes) point back at the relay; segments pass through unchanged.
- Not an open proxy: the server binds 127.0.0.1, session ids are unguessable, and a session only forwards to the CDN host Chaturbate named for it.
- Sessions are identified by the URL `open()` returned. `StreamlinkLauncher` keeps that URL beside the process in `_relay_urls` (under `_lock`, with `_active_streams`), so ending one stream can never end a newer launch's session. Lifetime:
  - **Owned** (a launched player still running): never times out, because a paused player stops asking once its cache is full.
  - `stop_stream` (the user stopped it) or a failed spawn → `close()`: gone at once.
  - The launched process exits (`cleanup_dead_processes` or `is_playing`, whichever notices first) → `release()`: some players (umpv, Celluloid, single-instance VLC) hand the URL to a running instance and exit at once, so the session stays while it is used and goes after `RELEASED_IDLE_TIMEOUT` (60s) without a request.
  - The hover preview opens sessions with `owned=False` (key `preview:<stream key>`): nothing tells the relay when a preview ends. Its relay URLs are not put in the preview's URL cache.
- The relay is created in `StreamlinkLauncher.__init__` (its server starts on the first `open()`) and exposed as `launcher.chaturbate_relay` for the preview; creating it lazily let parallel auto-play launches build two.
- For mpv the launcher adds `--demuxer-lavf-probe-info=auto` before the user's player arguments (see the pitfall below) and `--force-media-title`; other players get only the URL, since unknown options make them refuse to start.
- curl_cffi sessions are pooled with `use_thread_local_curl=False`: the default gives each thread its own curl handle, and the relay serves each player connection on its own thread, so every one opened a new CDN connection.
- `tests/test_core_chaturbate_relay.py` runs the relay against a fake CDN; nothing there touches the network.

### Flatpak Support

The app runs both natively and in Flatpak. Key patterns:
- `IS_FLATPAK` constant in `core/platform.py` checks for `/.flatpak-info` or `FLATPAK_ID` env var
- `flatpak-spawn --host` wraps commands to run on host (browser launch, streamlink)
- Flatpak builds are the primary distribution method via GitHub releases
- The Chaturbate relay listens on 127.0.0.1 inside the sandbox and the player runs on the host; that works because `--share=network` shares the host's network namespace, loopback included. Removing that permission breaks Chaturbate playback

### Window Position Persistence (`gui/kwin_placement.py`)

Wayland deliberately withholds absolute window position from clients:
`self.pos()` returns `(0, 0)` and `move()` is ignored by the compositor. Qt
alone therefore cannot remember where a window was closed. On KDE the app
drives KWin's scripting interface over D-Bus instead.

**Flow:**
1. Before a window is shown, `KWinPlacement.register_window(role, title, saved)`
   validates the saved geometry against `QGuiApplication.screens()`.
2. A script is generated into `~/.config/livestream-list-qt/kwin-placement.js`
   carrying a JSON payload: our PID, the caption-to-position map, and the D-Bus
   address to call back on. It is loaded via `org.kde.kwin.Scripting.loadScript`.
3. The script hooks `workspace.windowAdded`, matches windows by **Wayland
   app_id** (KWin reports it as `resourceClass`) narrowed to a known caption
   list, applies the saved position as the window maps, and `callDBus`es true
   frame geometry back to the app on every move.
4. `closeEvent` saves the cached position — no D-Bus round-trip while quitting.

**Rules:**
- Position comes from KWin, size comes from Qt. Never mix them; see the frame
  vs. client pitfall below.
- Windows are matched by caption, which Qt composes as
  `"{title} — {applicationDisplayName}"` using U+2014, suppressed when the two
  are equal. `expected_captions()` encodes this; it is why `ChatPopoutWindow`
  ("Chat - <channel>") is never mistaken for `ChatWindow` ("Chat").
- If the saved position is unreachable, **no** placement is emitted and KWin
  places the window per its own policy. Nothing is recentered.
- The app_id is pinned by `QGuiApplication.setDesktopFileName(WAYLAND_APP_ID)`
  in `app.py`, so it is identical for native and Flatpak runs instead of being
  derived by Qt from the executable name.
- Every method no-ops when KWin is not on the session bus, so GNOME, Windows
  and X11 keep their previous behavior.
- Flatpak needs `--talk-name=org.kde.KWin` and `--own-name=app.livestreamlist.Placement.*`.
- Geometry helpers are Qt-free so they unit-test without a QApplication.

### Built-in Chat System

The app has a built-in chat client (alternative to opening browser popout chat).

**Architecture**:
- `ChatManager` (QObject) orchestrates connections, emote loading, and message routing via Qt Signals
- Each platform has a `BaseChatConnection` subclass running in a `ChatConnectionWorker` (QThread with its own event loop)
- `ChatWindow` (QMainWindow) holds a `QTabWidget` of `ChatWidget` instances (one per channel)
- `ChatMessageDelegate` (QStyledItemDelegate) renders messages with badges, emotes, colors

**Twitch chat**: IRC over WebSocket (`wss://irc-ws.chat.twitch.tv`). Uses OAuth implicit flow for auth. Handles PRIVMSG, USERNOTICE (subs/raids), and CLEARCHAT/CLEARMSG moderation.

**Kick chat**: Pusher WebSocket for reading (`wss://ws-{cluster}.pusher.com/app/{key}`). The app key and cluster are fetched at connect time from Kick's realtime descriptor (`POST https://web.kick.com/api/v1/realtime/connection`, accepting only the `pusher` provider), with `PUSHER_APP_KEY`/`PUSHER_CLUSTER` in `chat/connections/kick.py` as the fallback. Uses OAuth 2.1 + PKCE for auth. Sends messages via official API (`POST https://api.kick.com/public/v1/chat`). Kick echoes your own messages back via websocket (no local echo needed, unlike Twitch). The channel info is always fetched once per connection, even when a chatroom id is passed in: it is the only source of the broadcaster's user id, without which nothing can be sent.

**Connection health**: neither Twitch IRC nor Pusher tells the client when a socket has silently died (suspend/resume, network switch). After `KEEPALIVE_IDLE` (60s) of silence the connection pings the server and treats no reply within `KEEPALIVE_PONG_TIMEOUT` (15s) as a dead socket (`BaseChatConnection._next_frame`). `ChatConnectionWorker` then reconnects with exponential backoff capped at 60s, and never gives up on its own: `reconnect_failed` only fires when the connection itself rules out retrying. A send that cannot go out (not connected, token dropped, a rejection NOTICE such as slow mode) is reported through `chat_error`, and the Twitch local echo is shown only after the write succeeded.

**Kick OAuth**: OAuth 2.1 + PKCE flow in `chat/auth/kick_auth.py`. Auto-refreshes expired tokens on 401. Every Kick chat has its own thread and they find the token expired together after a sleep; Kick replaces the refresh token on use, so refreshes are serialised across connections by `_REFRESH_GUARD` in `chat/connections/kick.py`, and a connection that waited takes the token the first one stored. The local callback server (`api/oauth_server.py`) refuses a callback whose `state` is not the pending login's and keeps waiting: ending the wait let a stale tab cancel a login.

**YouTube chat**: Embedded QWebEngineView (`gui/chat/youtube_web_chat.py`) loads YouTube's native popout chat URL. Uses a shared persistent `QWebEngineProfile` ("youtube_chat") that stores cookies to disk automatically. Users sign into Google directly inside the app via `_YouTubeLoginWindow` (persistent top-level QWidget, never destroyed — see Wayland pitfall below). Reading, sending, and rendering are all handled by YouTube's web UI. Title and socials banners are added above the web view, matching the native ChatWidget's banners.

**Chaturbate chat**: Embedded QWebEngineView (`gui/chat/chaturbate_web_chat.py`) loads the Chaturbate room page and injects CSS/JS to isolate just the chat panel, hiding the video player and other content. Uses a shared persistent `QWebEngineProfile` ("chaturbate_chat") with cookie tracking for session persistence. Native WebSocket chat connection (`chat/connections/chaturbate.py`) is also available. Users sign in via `_ChaturbateLoginWindow` in the Accounts tab. DOM isolation uses `data-llqt-*` attributes and a `MutationObserver` for dynamically added elements. Chaturbate's global keyboard event interceptors are neutralized via capture-phase `stopImmediatePropagation()` on both `document` and `window` to allow typing in the `contenteditable` chat input. All 4 native tabs (CHAT, PM, USERS, SETTINGS) are enabled with a tab-switching helper that ensures only one content panel is visible at a time. A `QStackedWidget` hides the web view behind a loading label until isolation JS completes, preventing the full-page flash.

**Emotes**: Supports Twitch, 7TV, BTTV, FFZ. Kick emotes are parsed inline from `[emote:ID:name]` tokens in chat messages (not fetched via a provider API). Loaded async per-channel. Rendered inline via `EmoteCache` (shared pixmap dict). Tab-completion via `EmoteCompleter`.

**Emote Caching**: Two-tier (memory LRU 2000 entries + disk 500MB max). User emotes use stale-while-revalidate pattern.

**Whisper/DM system**: EventSub WebSocket (`WhisperEventSubWorker` in manager.py) for receiving whispers, Helix API for sending. Persisted via `WhisperStore`.

**Reply threading**: Twitch uses `@reply-parent-msg-id` IRC tag, Kick uses the `reply_to_message_id` API field (a UUID string). Reply context text word-wraps (no truncation) with height calculated via `QFontMetrics.boundingRect(TextWordWrap)`. Clicking the reply context opens a `ConversationDialog` showing the full @mention conversation between the two users (not just the narrow reply chain).

**Per-channel badge caching**: `_badge_url_map` is `dict[str, dict[str, tuple[str, str]]]` (channel_key → badge_id → (url, title)). Badge images are cached per-channel to avoid showing wrong channel's sub badges.

**Banners**: `DismissibleBanner` in `chat_widget.py` uses overlay X button pattern (button as child widget, NOT in layout, repositioned in `resizeEvent`). Used for title banner, socials banner. Hype Chat banner is a simpler inline widget. Title banner shows clickable category/game link (Twitch/Kick) via `category_url` property — link is placed outside the opacity `<span>` because Qt's `linkActivated` doesn't fire for `<a>` tags inside styled spans. `ClickableTitleLabel` uses `QTextDocument.documentLayout().anchorAt()` for reliable hit-testing.

**Socials Banner**: Fetched via `SocialsFetchWorker`. Twitch uses GraphQL, YouTube scrapes `/about` page (note: `UC...` IDs need `/channel/UC.../about` format), Kick uses REST API.

**Spellcheck & Autocorrect**: `SpellChecker` in `chat/spellcheck/checker.py` wraps hunspell (Linux, fast C extension) or pyspellchecker (cross-platform, pure Python fallback) with chat-aware skip rules (emotes, URLs, mentions, all-caps). Red wavy underlines drawn in `ChatInput.paintEvent()`. `SpellCompleter` shows click-to-correct popup. Autocorrect (`get_confident_correction`) auto-replaces obvious typos when the user moves past a misspelled word (space + next letter). The decision itself lives in the pure `choose_confident_correction(word, suggestions)` so it unit-tests without a backend. It fires only when: an apostrophe expansion matches (dont→don't), or there is exactly 1 suggestion, or the top suggestion is within Damerau-Levenshtein distance 1 — **and** the word is not capitalized (names: `Kaydop` was being rewritten to `Gaydo`) **and** the replacement is a single word (`Arejay` was becoming `Are jay`). Apostrophe expansions are exempt from the capitalization rule so `Dont`→`Don't` still works. Autocorrect additionally skips any word the caret is currently inside (`caret_inside`), and applies replacements with `setSelection`+`insert` rather than `setText` so Ctrl+Z can revert them. Bundled adult word list (`data/adult.txt`) prevents profanity from being flagged. Custom dictionary additions sync to backend runtime via callback. Corrected words show a green underline for 3 seconds. Both features togglable in Preferences > Chat and the gear menu.

**Chat Logging**: `ChatLogWriter` in `chat/chat_log_store.py` writes buffered JSONL + plain text per-channel logs. Date-based files with configurable disk limit and LRU deletion. History loads from JSONL on channel open.

### Theme System

Two-file architecture:
- `core/theme_data.py` — `ThemeData` dataclass, 40 color fields across 9 categories, 7 built-in theme definitions, theme file I/O (load/save/import/export). Custom themes stored in `~/.config/livestream-list-qt/themes/*.json`.
- `gui/theme.py` — `ThemeManager` singleton, runtime theme state, stylesheet generation with caching, dark/light mode detection via QPalette. Chat color overrides via `ChatColorSettings`.

Theme editor dialog: `gui/dialogs/theme_editor.py`.

**Text over themed backgrounds**: `contrasting_text_color(bg)` in `gui/theme.py`
returns `#000000` or `#ffffff`, whichever measures higher WCAG contrast against
`bg`. Every place that paints text on `theme.accent` must use it — see the
pitfall below. It maximizes measured contrast rather than thresholding on
brightness, because a threshold puts mid-tone colors (Solarized's `#268BD2`) on
the wrong side, landing at 3.68:1 where the other choice reaches 5.71:1. All
seven built-in themes clear the 4.5:1 AA floor; `tests/test_theme_contrast.py`
asserts it, so a new built-in theme with a failing accent breaks the build.

### Key Files

Core architecture files (most other files follow patterns established in these):

| File | Purpose |
|------|---------|
| `gui/app.py` | Main QApplication, AsyncWorker, signal-based threading |
| `gui/main_window.py` | QMainWindow, toolbar, stream list container |
| `gui/theme.py` | ThemeManager singleton, stylesheet generation |
| `gui/kwin_placement.py` | Window position persistence on KDE Wayland via KWin scripting + D-Bus |
| `gui/dialogs/preferences/` | Preferences package — dialog coordinator + per-tab modules (general, playback, chat, accounts) |
| `gui/chat/chat_widget.py` | Single-channel chat widget (message list, input, banners) |
| `gui/chat/youtube_web_chat.py` | YouTube embedded QWebEngineView chat, shared profile, cookie tracker |
| `gui/chat/chaturbate_web_chat.py` | Chaturbate embedded QWebEngineView chat, DOM isolation, shared profile, cookie tracker |
| `api/chaturbate.py` | Chaturbate API client (bulk + individual endpoints) |
| `core/chaturbate_relay.py` | Local HTTP relay that fetches Chaturbate's video with a browser-like TLS client for the player |
| `gui/chat/chat_window.py` | Chat QMainWindow, tab management, pop-out windows |
| `gui/chat/message_delegate.py` | Custom delegate for rendering chat messages (paint + hit-testing) |
| `gui/chat/emote_picker.py` | Searchable emote grid popup with animation/viewport culling |
| `chat/manager.py` | ChatManager - connection lifecycle, emote loading, EventSub, routing |
| `chat/models.py` | ChatMessage, ChatUser, ChatEmote, ChatBadge dataclasses |
| `chat/emotes/cache.py` | Two-tier emote cache (memory LRU 2000 + disk 500MB) |
| `core/monitor.py` | StreamMonitor - channel tracking, refresh logic |
| `core/models.py` | Channel, Livestream, StreamPlatform data classes |
| `core/settings.py` | Settings persistence (JSON), all app preferences |
| `core/theme_data.py` | Theme definitions, built-in themes, theme file I/O |
| `api/twitch.py` | Twitch Helix + GraphQL client |
| `core/platform.py` | Platform detection (`IS_WINDOWS`, `IS_LINUX`, `IS_FLATPAK`, `host_command()`) |
| `core/single_instance.py` | Single-instance guard via `QLocalServer`/`QLocalSocket`, `--allow-multiple` override |
| `core/credential_store.py` | Keyring-based secret storage (tokens, cookies) |
| `core/streamlink.py` | StreamlinkLauncher, subprocess management, Turbo auth, recording, `preflight()` / `last_error`, `redact_command()` |
| `core/urls.py` | `is_web_url()`, `open_url()` — the only way to open a URL |
| `core/text_offsets.py` | Python code-point ↔ Qt UTF-16 offset conversion |
| `gui/safe_text.py` | Showing network text without letting Qt parse it as markup |
| `gui/chat/link_preview.py` | `BackgroundCalls` (widget-scoped background work) and the link-title fetcher with its public-address checks |
| `gui/streamlink_console.py` | Console window for streamlink/yt-dlp output, auto-close on exit |

All paths relative to `src/livestream_list/`.

### Versioning

Version is derived from git tags via `hatch-vcs`. No version file to edit manually.

```bash
# Release: just tag and push
git tag v1.8.0
git push --tags
```

At runtime, `__version__` is read via `importlib.metadata.version("livestream-list-qt")` in `__init__.py`. Dev builds between tags show versions like `1.7.2.dev3+gabcdef`.

### Configuration Paths

**Linux:**
- Settings: `~/.config/livestream-list-qt/settings.json`
- Channels: `~/.config/livestream-list-qt/channels.json`
- Data dir: `~/.local/share/livestream-list-qt/`

**Windows:**
- Settings: `%APPDATA%\livestream-list-qt\livestream-list-qt\settings.json`
- Channels: `%APPDATA%\livestream-list-qt\livestream-list-qt\channels.json`
- Data dir: `%LOCALAPPDATA%\livestream-list-qt\livestream-list-qt\`

### Key Data Structures

- **Channel**: `channel_id`, `platform` (enum), `display_name`, `favorite`, `dont_notify`, `added_at`, `imported_by`
- **Livestream**: Wraps Channel with live status, `viewers`, `title`, `game`, `game_slug` (URL slug for category links), `start_time`, `last_live_time`, `video_id` (YouTube), `chatroom_id` (Kick), `thumbnail_url`, `room_status` (Chaturbate: public/private/hidden/offline)
- **unique_key**: `"{platform}:{channel_id}"` - used as dict key throughout

### Windows Support

Platform detection is centralized in `core/platform.py` (`IS_WINDOWS`, `IS_LINUX`, `IS_FLATPAK`, `host_command()`). Files with platform conditionals:

| File | Windows behaviour |
|------|-------------------|
| `core/autostart.py` | Registry key (`HKCU\...\Run`) instead of `.desktop` file |
| `core/chat.py` | Windows browser executable names (`chrome`, `msedge`) |
| `core/streamlink.py` | `CREATE_NEW_PROCESS_GROUP \| CREATE_NO_WINDOW` instead of `start_new_session` |
| `core/credential_store.py` | Skips `os.chmod(0o600)` on Windows |
| `chat/spellcheck/checker.py` | Bundled hunspell dictionaries via `sys._MEIPASS` or exe-relative path |
| `notifications/notifier.py` | `winsound` for sound playback instead of `paplay` |
| `gui/youtube_login.py` | Windows browser cookie paths (`%LOCALAPPDATA%`, `%APPDATA%`) |
| `gui/dialogs/preferences/general_tab.py` | Hides "notify-send" notification backend option |

**Distribution**: PyInstaller `--onedir` build, wrapped by Inno Setup `.exe` installer. Bundles `yt-dlp.exe`. Users install streamlink and mpv separately. The spec collects curl_cffi's compiled libcurl with `collect_delvewheel_libs_directory("curl_cffi")`: the wheel is delvewheel-repaired, so the DLL sits in `curl_cffi.libs/` beside the package where `collect_dynamic_libs()` does not look, and it is loaded through cffi, which PyInstaller cannot follow from the imports. The release workflow fails the Windows build if `libcurl-impersonate*.dll` is missing from `dist`.

## Interface Text and Dialogs

The app is meant to be learnable without the wiki. When adding or changing anything the user reads:

- **One vocabulary.** "Log in" / "Log out" (verbs; status "Logged in as <name>" / "Not logged in"), "Preferences..." for the settings dialog, "Auto-play", "Selection Mode", "channel" for a list entry and "stream" only for a live broadcast, "Move to Trash" for the restorable removal and "Delete Permanently" for the other. Menu items that open a dialog end in "...".
- **Platform names** come from `platform.label` on `StreamPlatform` ("YouTube"), never `value.title()` or the raw value.
- **Message boxes** say what happened and then what the user can do, as plain text, with buttons that name their action. Use `ask()` and `tell()` in `gui/main_window.py`: they set `PlainText` (message texts carry channel names and error strings) and treat Escape as cancel. A raw exception is never the whole message; put a sentence first and the technical reason after it.
- **A failure the user caused or can fix is shown, not only logged**: a missing streamlink or player (`StreamlinkLauncher.preflight()` / `last_error`), a failed refresh, a login that was denied or timed out, an import that added nothing.
- **The list can be behind or wrong, so it never forbids an action.** A channel shown as offline can still be played: `play_stream` asks first ("Play Anyway"), saying whether it was offline or could not be checked.
- **An error about one moment does not stay on screen for good.** Chat errors in the banner above the input time out (`ERROR_BANNER_DURATION_MS`), and are cleared on reconnect or when a message of ours goes out, restoring the "Not logged in" line (`_clear_banner_error`). Only the "not connected" notice stays until the chat is back.
- **A control that cannot have an effect is disabled, with a line saying why** (a child of an unchecked option, recording without a folder, a feature that needs a login). `set_row_enabled()` and `note_label()` in `gui/dialogs/preferences/form_utils.py` are the helpers.
- **Colours in dialogs come from the theme**: `set_tone()`, `follow_theme()` and `themed_link()` in `gui/dialogs/themed.py`, never `color: green` or `gray`. Hints use `text_secondary`; `text_muted` falls below 4.5:1 on the Nord, Monokai and Solarized themes.
- **Do not reassign existing keyboard shortcuts.** `tests/test_ux_main_window.py` and `tests/test_ux_chat_window.py` pin the current set.
- **Icon-only buttons need a tooltip that explains the effect and an accessible name**, and the tooltip follows the state (favourite on/off, play/stop).

The chat window opens Preferences on the Accounts tab by position (`PREFERENCES_ACCOUNTS_TAB` in `gui/chat/chat_window.py`); a test fails if the tab order changes.

## Known Pitfalls

| Issue | Solution |
|-------|----------|
| QThread destroyed while running | Always pass `parent=self` to AsyncWorker |
| aiohttp session attached to different loop | Call `monitor.reset_all_sessions()` before creating new event loop in thread |
| Notification Watch button does nothing | Use Qt Signal to marshal callback to main thread |
| Port 65432 already in use (OAuth) | `ReuseAddrHTTPServer` with `allow_reuse_address = True` |
| offset-naive/offset-aware datetime mismatch | Use `datetime.now(timezone.utc)` |
| Kick wrong duration | Use `start_time` field, add UTC timezone to parsed datetime |
| Kick chat send 401 | Token expired; auto-refresh handles it. If persists, re-login (check `chat:write` scope in Dev Portal) |
| auth_state_changed affects wrong platform | Handler must check each widget's platform, not apply blindly |
| Kick shows duplicate messages on send | Don't use local echo for Kick (it echoes via websocket unlike Twitch) |
| `livestream.platform` AttributeError | Use `livestream.channel.platform` (Livestream wraps Channel) |
| YouTube socials 404 | UC channel IDs need `/channel/UC.../about` URL format, not `/@UC.../about` |
| QWebEngineView destroys Wayland focus | Never destroy a QWebEngineView that had user interaction on Wayland — hide it and navigate to about:blank instead. The YouTube login window (`_YouTubeLoginWindow`) is a persistent singleton for this reason (QTBUG-73321). |
| QWebEngineView in modal dialog can't receive input | Wayland modality stack: if Preferences is ApplicationModal, a child window must also be ApplicationModal to receive input. Set `setWindowModality(Qt.ApplicationModal)` on the login window. |
| QWebEngineView stacks behind parent on Wayland | Must set transient parent via `windowHandle().setTransientParent()` BEFORE calling `show()`. Call `winId()` first to force native handle creation. |
| QWebEngineView Ctrl+scroll zoom broken | Chromium's built-in Ctrl+scroll zoom doesn't work for zoom-out. Install an event filter on `focusProxy()` (after `loadFinished`) and call `page().setZoomFactor()` manually. |
| QWebEngineView triggers KDE close animation on Wayland | Adding the first QWebEngineView to a visible window causes Qt to recreate the native surface (RasterSurface→OpenGLSurface), triggering KDE's close animation. Fix: in `_ensure_chat_window()` (app.py), add a temporary QWebEngineView and do a show()/processEvents()/hide() cycle before the window is ever visible. `setWindowOpacity(0)` does NOT work (Wayland QPA doesn't support it). KWin's `skipCloseAnimation` doesn't work for surface recreation. |
| Badge images showing wrong channel's sub badges | Per-channel `_badge_url_map` with channel-scoped cache keys |
| Chat scrolls even when user scrolled up | Defer buffer trimming with `_trim_paused` flag, flush on scroll-to-bottom |
| Twitch Turbo token "invalid" | Must use browser `auth-token` cookie (not OAuth access token) with `Authorization=OAuth` prefix. Token is client-ID-bound. |
| Streamlink args dropping values like `debug` | `_validate_additional_args` must allow non-flag values after flags (e.g., `--loglevel debug`) |
| Streamlink `--record-and-play` doesn't exist | Use `--record PATH` (plays AND records when a player is configured). `--record-and-play` is not a valid flag; `--record-and-pipe` (`-R`) exists but is deprecated. |
| Twitch shows own messages twice | `TwitchChatConnection` must skip messages from `self._nick` since `ChatManager.send_message()` creates a local echo (Twitch IRC doesn't echo back, but if it does, skip it) |
| `start_new_session=True` on Windows | Use `creationflags=CREATE_NEW_PROCESS_GROUP \| CREATE_NO_WINDOW` instead (see `core/streamlink.py`) |
| `os.chmod(0o600)` on Windows | No-op on Windows — skip with `IS_WINDOWS` guard (see `core/credential_store.py`) |
| `notify-send` on Windows | Doesn't exist — `desktop-notifier` handles Windows toast notifications. Hidden from Preferences backend list. |
| Notifications silently never appear | Every real notification used to go through `notify-send` only, so a system without it (Windows always, some Flatpak hosts) showed nothing, played no sound and logged nothing. `Notifier` now delivers on a background thread through exactly one backend: `auto` uses notify-send, and falls back to desktop-notifier when it is missing or exits non-zero. Title and body go after `--`, and the body is HTML-escaped: a stream title starting with `-` was read as an option, and Plasma renders markup in bodies. |
| `hunspell` package on Windows | C extension can't compile — `hunspell` is Linux-only in pyproject.toml. `pyspellchecker` is the cross-platform fallback. |
| `pyspellchecker` `candidates()` freezes UI | `candidates()` with `distance=2` takes 600-1000ms for longer words. Always init with `distance=1` — autocorrect only trusts distance-1 anyway. |
| PyInstaller bundled data files | Use `sys._MEIPASS` for base path in frozen builds vs `__file__` in dev (see `chat/spellcheck/checker.py`) |
| `sys.stderr`/`sys.stdout` is `None` in windowed builds | Guard `faulthandler.enable()`, `StreamHandler`, `traceback.print_exc()` — use `logging.NullHandler()` fallback and `logger.error(..., exc_info=True)` instead |
| Chaturbate cookie rotation loses sessionid | QWebEngine fires `cookieRemoved` then `cookieAdded` when rotating cookies. `CookieTracker` (`gui/chat/youtube_web_chat.py`, shared by both web profiles) only honours a removal after a 5 second grace period, so rotation never drops the session while a real logout or expiry still does. Cookies are keyed by (domain, name) and matched by exact host or dot-suffix, never by substring. |
| Chaturbate global keyboard interception | Chaturbate's JS intercepts keydown/keypress on document and window, blocking typing in the contenteditable chat input. Must add capture-phase `stopImmediatePropagation()` on both `document` AND `window` for `keydown`, `keypress`, `keyup`, `beforeinput`, `textInput`. Enter key must be let through for message sending. |
| Chaturbate settings tab blank | Previously hidden. Now enabled — the tab-switching helper in `_ISOLATE_CHAT_JS` manages visibility of all 4 tab content panels including settings. |
| New preferences not in export/import | When adding/removing settings (except cookies/tokens), update both `gui/dialogs/export.py` and `gui/main_window.py:_import_from_file()` to include the new fields |
| Qt `linkActivated` not firing for `<a>` after `<br>` | `ClickableTitleLabel` uses `QTextDocument.documentLayout().anchorAt()` in `mouseReleaseEvent` as fallback — Qt's rich text engine doesn't reliably emit `linkActivated` for links after line breaks or inside styled `<span>` tags |
| `webbrowser.open()` blocks main thread | Python's `webbrowser` module calls `subprocess.wait(5)` internally, blocking for ~4.5s. Always go through `open_url()` in `core/urls.py`, which runs it on a daemon thread and refuses anything that is not http(s). Tests that reach a link click or "open in browser" path must stub `webbrowser.open` and `core.urls._open`: a test run against unfixed code once opened real tabs on the developer's desktop. |
| Unknown platform in channels.json | `_load_channels` in `monitor.py` skips channels with unknown `StreamPlatform` values (e.g., from experimental branches) with a warning instead of crashing |
| Chaturbate streams do not play; yt-dlp and mpv get `403` with `x-reason: w3: Forbidden` | Since 2026-12-11 the CDN refuses non-browser TLS on every request. Chaturbate plays through `core/chaturbate_relay.py` (curl_cffi impersonating Chrome). Do not route Chaturbate back to yt-dlp or streamlink until both can pass this; upstream: yt-dlp issue #18231. |
| Chaturbate opens in mpv, then exits at once ("Errors when loading file") | mpv's `low-latency` profile sets `demuxer-lavf-probe-info=nostreams`, which cannot open HLS with separate audio and video renditions, as Chaturbate's is. The relay launch passes `--demuxer-lavf-probe-info=auto` for mpv, ahead of the user's player arguments. |
| `ImportError: libstdc++.so.6` importing curl_cffi on NixOS | Same as PySide6: run tests and scripts under `steam-run`. |
| Chaturbate private room shows as live | Bulk API returns private rooms as "online". Individual API `room_status` field detects private/hidden/group shows. Live Chaturbate channels are verified via concurrent individual API checks during refresh. Stream delegate shows dimmed color + tooltip for non-public rooms. |
| Stale single-instance socket after crash | `SingleInstanceGuard.start_listening()` calls `QLocalServer.removeServer()` and retries once if `listen()` fails. The socket is `livestream-list-qt` inside `XDG_RUNTIME_DIR` (the shared `app/<id>` folder in Flatpak), user-only; Windows keeps the bare name because it is a named pipe there. A live instance is never pushed off its socket: `removeServer()` only follows a failed connect. |
| Taskbar icon ignores the runtime theme | Setting `setDesktopFileName()` makes the desktop environment resolve the taskbar/launcher icon from the `.desktop` file's `Icon=` key, which points at the static `data/*.svg`. The theme-derived `create_app_icon()` only reaches the tray and the window icon. A static file cannot follow the theme, so `data/app.livestreamlist.LivestreamListQt.svg` is deliberately neutral charcoal rather than a saturated brand colour. Regenerate `data/icon.ico` from the SVG whenever it changes, or Windows drifts out of sync. |
| Autocorrect fights the user editing a word | `_run_check` decided purely on "is there a space+letter after this word", ignoring the caret. Moving the cursor back into a word and deleting a character made the shortened word a *new* misspelling, which was rewritten mid-edit with the caret flung past it. Guard with `caret_inside(start, end, caret)`. The Tauri sibling documents the same bug in `src/utils/autocorrect.js` — it was ported from this code and fixed there first. |
| `QLineEdit.setText()` clears the undo stack | Applying autocorrect with `setText()` left `isUndoAvailable() == False`, so a wrong correction could not be taken back. Use `setSelection(start, n)` + `insert(replacement)` — it goes through the undo stack and Ctrl+Z reverts. Applies to any programmatic edit of user-entered text. |
| White text hardcoded on `theme.accent` | An accent is arbitrary — Obsidian Mono's is near-white (`#e8e8ec`), and the theme editor allows anything. `color: white` on an accent background rendered at 1.22:1 contrast (invisible) in Obsidian Mono and under 2:1 in high-contrast, nord-dark and monokai. Use `contrasting_text_color(theme.accent)` from `gui/theme.py`; never hardcode the text color over a themed background. |
| Window position not remembered on Wayland | Wayland never reports absolute position (`self.pos()` returns `(0, 0)`) and ignores `move()`. Position must go through KWin's scripting interface — see `gui/kwin_placement.py`. Qt-side `move()`/`pos()` cannot be made to work. |
| KWin reports frame geometry, Qt uses client size | `frameGeometry` includes the titlebar (~16px here), `resize()` does not. Feeding KWin's height back into `resize()` grows the window every launch. `KWinPlacement.position()` returns position only, for exactly this reason. |
| `os.getpid()` inside Flatpak is not the PID KWin sees | The sandbox is PID-namespaced, so the app sees pid 2 while KWin reports the host pid. Any window matching keyed on pid silently matches nothing inside Flatpak — it fails *quietly*, placing no windows rather than erroring. Match on the Wayland app_id (`resourceClass`) instead. Also means pid-suffixed D-Bus names collide between Flatpak instances. |
| `MockApplication` missing `placement` / `setWindowIcon` | `scripts/capture_screenshots.py` builds a real `MainWindow` against a mock app. Anything new that `MainWindow` reads off `self.app` must be added there too, or the screenshots workflow breaks. `placement` gets a `NoOpPlacement` — a live one would load its KWin script and move the developer's actually-running copy of the app. |
| KWin script re-applies a placement and yanks the window | `start()` re-runs the script, and it re-attaches to existing windows. `PlacementRegistry` clears a pending placement as soon as that window is reported, so reloading the script to place the chat window cannot move the main window back. |
| Every Twitch channel shows offline; log says `GraphQL batch query failed with status 400` | Since 2026-10-07 Twitch rejects any GraphQL query with more than 15 root field aliases. The old batch sent 35 aliased `user(login:)` fields per request, so every batch 400'd, every Twitch channel came back offline with no error, and *Hide offline* emptied the list. Batch via the plural `users(logins:)` field instead: one root field, results positional with `null` for unknown logins. Never batch with aliases. The warning now logs Twitch's error body. |
| Whole stream list freezes ~4 min; log shows `Refresh already in progress, ignoring request` after `Chaturbate bulk API error` | `StreamMonitor.refresh()` gathers every platform, so the slowest one sets the pace for all. When the Chaturbate bulk API is unavailable (no cookies, or a bulk timeout), the per-channel fallback used to run one request at a time with a 2s sleep: ~229s for 107 channels, with Twitch, YouTube and Kick frozen meanwhile. It now runs `INDIVIDUAL_CONCURRENCY` (6) at once, measured at ~2.4s for 107 channels with no 429s. Never add fixed sleeps to a platform's refresh path. |
| Kick chat never connects; log shows `Chat reconnecting in 1.0s` over and over, with no error (it used to stop after ten with `Chat reconnect exhausted`) | Kick rotated its Pusher app key in October 2026 (`32cbd69e…` → `34bf7a0f…`). Pusher answers a retired key with `pusher:error` 4001 "App key … not in this cluster" and closes the socket. The old code ignored that frame, reported connected, and reset the backoff, so it failed silently every ~1s. The key and cluster now come from Kick's realtime descriptor, and any first frame other than `pusher:connection_established` is logged as a handshake failure. Ask the descriptor for `pusher` only: offered `centrifugo` as well, Kick hands back Centrifugo, which this client doesn't speak. |
| `Fatal Python error: none_dealloc: deallocating None` | PySide6 6.12.0 drops a reference to `None` on every call to a method that returns nothing (`QPainter.save()`, `setRenderHint()`, ...). On Python <3.12 painting drives `None`'s refcount to zero and the interpreter aborts. The Windows build and CI run Python 3.10; the Flatpak's 3.12 runtime makes `None` immortal, which hides the leak. `pyproject.toml` pins `PySide6<6.12`. Before lifting the pin, run `tests/test_pyside_refcounts.py` on Python 3.10 (it skips on 3.12+); CI does this. The release's screenshots job was the first thing to crash, because it is the only CI step that paints. |
| App crashes or eats all memory when a chat message, bio or emote name arrives | Network text reached a `QLabel` or tooltip as rich text. See "Untrusted Text and URLs": use `gui/safe_text.py`, never a bare `setText`/`setToolTip` with text from the network. |
| `QThread: Destroyed while thread is still running`, exit 134, on closing a chat tab or quitting | A fetch thread was parented to a widget or object that was destroyed mid-run (link preview, user card, emote loader, a console reader). See the threading rules: use `BackgroundCalls` for widget-scoped fetches, and stop + wait for manager-owned threads in `disconnect_all()`. |
| Every channel flips offline and back, re-notifying and re-launching everything | A failed poll (`Livestream.error_message` set) used to be applied as "went offline". `StreamMonitor` now keeps a live channel's state through a failed poll and shows it offline only after `FAILED_POLL_OFFLINE_THRESHOLD` (3) failures in a row; a broadcast that is still running when polls recover does not notify again. API clients must return an error, not a bare `live=False`, when they could not ask. |
| All Twitch channels offline while the Twitch login is expired | The live check uses unauthenticated GraphQL and never needed the token. The monitor gates on `client.ready_for_status()`, which Twitch always answers True; do not gate status lookups on `is_authorized()`. |
| Channel list or settings lost after a crash, or half the channels gone | `channels.json`, `trash.json` and `settings.json` are written to a temp file, fsynced and renamed. Channel entries load one at a time. A file that cannot be read in full is copied or renamed to `<name>.corrupt-<time>` before anything is saved over it, and if no copy can be made, saving is refused for the session. `Settings.load()` never raises. |
| Stored logins vanish after `settings.json` got corrupted | Defaults were loaded with empty secrets and the next save "stored" each empty secret, which deletes it from the keyring. `Settings.save()` now deletes a keyring entry only if this `Settings` object once held that secret (`_keyring_secrets`), which is how a logout is told apart from "never loaded". |
| A shared "channel list" file changes which program plays streams | The importer used to copy the file's whole `settings` block onto the live settings. Imports go through `apply_imported_settings()` in `core/settings.py`, which copies preference values in place (sub-objects keep their identity, because the launcher, notifier and API clients hold references to them) and never imports secrets, program paths or arguments, folders, or window geometry. `auto_launch` on imported channels is ignored. |
| Theme file overwrites `settings.json` or injects stylesheet rules | A theme's `slug` was used as a file name and its colour strings were interpolated into the app stylesheet. Slugs are reduced to a plain file name inside the themes folder, and only known colour fields holding a hex colour or a plain colour name survive loading. |
| Console window opens for every stream, or the "authentication failed" check stops working | With the console off, the launcher pipes streamlink's output to read it itself (`_watch_streamlink`), so `process.stdout` exists either way. Whether a console attaches must follow the `show_console` setting, never the presence of a pipe: two readers on one pipe steal each other's lines. |
| Autocorrect or a completer edits the wrong characters after an emoji | Code-point offsets were passed to `QLineEdit.setSelection()`, which counts UTF-16 units. Convert with `core/text_offsets.py` at the Qt boundary. |
| Emote stays as text for the rest of the session after a network blip | `EmoteCache` left a key marked pending when its download was blocked after two failures, and never reset the attempt count. A blocked download now clears the pending mark and starts afresh when the 60s pause ends; an undecodable cache file is deleted and fetched again. |
| Chat rows clipped or overlapping after changing font size or timestamps | Row heights are cached per message; the cache key follows the settings, and `ChatWindow.relayout_all()` must be called when a display setting changes (Preferences reaches the chat window through `update_*` calls, not `settings_changed`). All wrapping in the delegate goes through `_layout_words`, so paint, size hint and hit-testing cannot disagree. |
| Enter stops working in a dialog after its default button was disabled once | `setDefault(True)` on a button that is not yet inside the dialog does not register it as the dialog's default, and the dialog drops it the next time focus moves while the button is disabled. Set the default after the layout is built and again whenever the button is re-enabled (`AddChannelDialog._update_add_button`). Disabling a focused field also moves the focus on: put it back afterwards. |
| A button is disabled until a field is left, and clicking it does nothing | A click on a disabled button does not move the focus, so `editingFinished` never fires and the button never enables. Enable it on `textEdited` and work out the real state when the field is left (theme editor Save/Discard). |
| Reconnect status disappears while chat is still down | The manager batches messages, so the last batch before a drop reaches the widget after `disconnected`. `ChatWidget.add_messages` only hides the connection status while not disconnected. |
| Message history (Up/Down) stuck on one line | Recalled text fires `textChanged`, which opened the mention or emote popup, and an open popup takes Up/Down first. `ChatInput._recall()` dismisses the completers after putting the text in. |
| KWin always-on-top script affects other applications, or breaks on a channel name with a quote | `gui/window_utils.py` built the script by interpolating window titles into JavaScript and matched captions by prefix. Scripts are built with `json.dumps`, filtered by the Wayland app id, and named per instance. |

## CI/CD

The release workflow (`.github/workflows/release.yml`) runs 5 jobs on tag push (`v*`):

1. **create-release** — GitHub-hosted `ubuntu-latest`, creates draft release
2. **build-flatpak** — GitHub-hosted `ubuntu-latest`, builds Flatpak in a privileged container (~9 min)
3. **build-windows** — GitHub-hosted `windows-latest`, builds PyInstaller exe + Inno Setup installer (~7.5 min)
4. **update-screenshots** — Calls the reusable `screenshots.yml` workflow (see below)
5. **publish-release** — Undrafts the release after both builds succeed

**Every job runs on GitHub-hosted runners.** A full release takes ~10 minutes
wall clock, since the Flatpak and Windows jobs run in parallel.

The self-hosted runner on `docker01.dd.local` has not been used by this repo
since #36 (2026-03-22) moved Flatpak builds to GitHub-hosted runners. A
`docker-runner-qt` runner may still be registered and idle; it can be
deregistered. Do not add `runs-on: self-hosted` back without a reason.

**Windows build files**: `livestream-list-qt.spec` (PyInstaller), `installer/livestream-list-qt.iss` (Inno Setup)

### Automated Screenshots (`.github/workflows/screenshots.yml`)

A separate reusable workflow that auto-generates README screenshots. It checks out without credentials and with a read-only job token; `SCREENSHOTS_PAT`, which can push to protected `main`, is given to the final push step alone, because the steps before it install and run unpinned packages. Runs on `ubuntu-latest` with `QT_QPA_PLATFORM=offscreen`. Triggered two ways:
- **Automatically** on every release (called from `release.yml`)
- **Manually** from the GitHub Actions tab (`workflow_dispatch`)

```bash
# Trigger manually
gh workflow run screenshots.yml

# Watch the run
gh run watch <run-id> --exit-status
```

**What it captures** (`scripts/capture_screenshots.py`):

| Screenshot | Description |
|------------|-------------|
| `main-window-dark.png` | Main window, dark theme, 540x700 |
| `main-window-light.png` | Main window, light theme |
| `compact-mode.png` | Compact UIStyle.COMPACT_2, 360x700 |
| `chat-window.png` | Chat with real emotes (static), 450x600 |
| `chat-animated.gif` | Chat with animated emotes cycling |
| `mpv-playback.gif` | Live stream capture via streamlink+ffmpeg |
| `preferences-*.png` | General, Chat, Appearance tabs |

**How it works**:
1. Creates a `MockApplication` (QObject with Qt Signals) that proxies `QApplication` methods — avoids full `Application.initialize()` (no network, no timers, no ChatManager)
2. Injects sample `Channel`/`Livestream` objects directly into `StreamMonitor._channels`/`_livestreams`
3. Creates `MainWindow` with `_initial_check_complete = True` and calls `refresh_stream_list()`
4. Downloads real emotes from 7TV/Twitch CDN, extracts animated frames via `QImageReader`, populates `EmoteCache._memory`/`_animated`/`_frame_delays`
5. Creates `ChatWidget` with `set_connected()`, injects `ChatMessage` objects with `emote_positions` pointing to pre-loaded `ImageSet`/`ImageRef` objects
6. Captures animated GIF by advancing `delegate.set_animation_frame(elapsed_ms)` and grabbing frames via `QWidget.grab()` → PIL
7. mpv capture: finds a live streamer via Twitch GraphQL, runs `streamlink | ffmpeg` to extract frames, composites mpv OSD overlay via PIL

**Testing locally**:
```bash
# With real display (dev machine) — includes mpv live capture
python scripts/capture_screenshots.py

# Simulating CI (offscreen platform) — mpv capture skipped if no streamlink/ffmpeg
QT_QPA_PLATFORM=offscreen python scripts/capture_screenshots.py
```

**Dependencies**: `pip install -e .` + `Pillow` (for GIF creation). CI installs Pillow separately. Local dev needs `streamlink` and `ffmpeg` for the mpv capture.

### Screenshot Pitfalls

| Issue | Solution |
|-------|----------|
| `MockApplication` missing attribute | `MainWindow` uses `self.app` as both `Application` and `QApplication` — proxy any missing QApplication methods (e.g., `styleSheet()`, `setStyleSheet()`) to `QApplication.instance()`. Add missing attributes like `tray_icon = None`. |
| Theme doesn't switch (dark stays dark) | Clear `_stylesheet_cache` before switching. Also clear the app stylesheet (`qt_app.setStyleSheet("")`) before calling `window._apply_theme()` — it skips if the stylesheet matches. |
| Chat shows "Loading channels..." | The `QStackedWidget` defaults to index 0 (loading). Set `window._initial_check_complete = True` and call `refresh_stream_list()` to switch to the stream list. |
| Chat shows "Connecting to chat..." | `ChatWidget` hides `_list_view` and shows `_connecting_label` by default. Call `chat_widget.set_connected()` to swap them. |
| Emotes render as text instead of images | Need `ImageSet` → `ImageRef` → `EmoteCache` pipeline. Put pixmaps in `cache._memory[key]`, create `ImageRef(store=cache)` bound to that key, wrap in `ImageSet`, assign to `ChatEmote.image_set`. Set `delegate.set_image_store(cache)`. |
| Animated emotes don't cycle in GIF | Must call `delegate.set_animation_frame(elapsed_ms)` with advancing values and `viewport().update()` + `processEvents()` between frame captures. Frames stored in `cache._animated[key]` with delays in `cache._frame_delays[key]`. |
| `libgl1-mesa-glx` not available on Ubuntu 24.04 | Replaced by `libgl1`. |
| Qt xcb plugin fails in CI | Use `QT_QPA_PLATFORM=offscreen` — no X11/Xvfb needed. |
| mpv capture fails in CI | Requires `streamlink` + `ffmpeg` + network access + live stream. Script skips gracefully if unavailable. |
| Emote CDN URLs change | 7TV emote IDs are stable. If URLs break, use the 7TV GraphQL API to search: `query SearchEmotes($query: String!) { emotes(query: $query, limit: 1) { items { id host { url files { name format } } } } }` |

### Troubleshooting Release Builds

```bash
# Watch a release run
gh run list --workflow=release.yml --limit 1
gh run watch <run-id> --exit-status

# Inspect a failed job (logs are only available once the run completes)
gh run view <run-id> --log-failed

# Which runner actually ran each job, and how long it took
gh api repos/mkeguy106/livestream.list.qt/actions/runs/<run-id>/jobs \
  -q '.jobs[] | "\(.name) \(.runner_name) \(.labels|join(","))"'
```

**Known failure modes:**

| Symptom | Cause |
|---------|-------|
| Windows job fails at "Download yt-dlp.exe" with `API rate limit exceeded` | Unauthenticated `api.github.com` calls are capped at 60/hour per shared runner IP. The step sends `secrets.GITHUB_TOKEN`; if this recurs, check the token is still being passed. |
| `Publish Release` skipped, release stays a draft or ships partial assets | It depends on **both** build jobs. One build failing leaves the other's asset uploaded but the release unpublished. Fix the failing job and re-tag. |
| Screenshots job fails with `'MockApplication' object has no attribute ...` | `MainWindow` gained a new `self.app.<attr>` access. Add it to `MockApplication` in `scripts/capture_screenshots.py`. |
| Release job fails on storage | Prune old releases — see [Release Hygiene](#release-hygiene). |

## Before Creating a Release

**ALWAYS test the changes locally before pushing a release.** Run the app and verify the fix/feature works:

```bash
# Kill existing and launch fresh from dev environment
pkill -9 -f livestream-list-qt 2>/dev/null; sleep 0.5
.venv/bin/livestream-list-qt 2>&1 &
```

Test the specific functionality that was changed. Only after confirming it works should you create the release.

## Release Hygiene

After pushing a new release, perform these cleanup checks:

1. **Prune old releases (CRITICAL)**: The free GitHub Actions plan has **0.5 GB storage**. Each release is ~357MB (172MB exe + 184MB flatpak), so **only one release can exist at a time**. Delete the previous release **before or immediately after** publishing a new one. Failure to do this will block CI.
   ```bash
   gh release list
   # Delete ALL previous releases before the new one consumes storage
   gh release delete <tag> --yes --cleanup-tag
   ```

2. **Delete merged branches**: Remove remote branches that have been merged.
   ```bash
   git branch -r --merged origin/main | grep -v main | sed 's|origin/||' | xargs -r git push origin --delete
   ```

3. **Sync documentation**: Review all changes since the last release and ensure CLAUDE.md, README.md, and the wiki are up to date. Use the decision matrix in the [Documentation Maintenance](#documentation-maintenance) section to determine what needs updating. At minimum:
   - Compare `git log <previous-tag>..HEAD` to identify all changes included in the release
   - Update CLAUDE.md for any new pitfalls, architecture changes, or API changes
   - Update README.md feature list, keyboard shortcuts, and roadmap checkboxes
   - Clone/pull the wiki and update relevant pages (Features, Chat, Preferences, Troubleshooting, etc.)
   - Commit and push wiki changes

## Git Workflow

**Branch protection is enabled on `main`.** Direct commits to `main` are not allowed.

### Making Changes

1. **Create a feature branch** from `main` (e.g., `fix/description`, `feature/description`, `refactor/description`)
2. **Commit changes** to the feature branch
3. **Push the branch** and **create a pull request** to merge into `main`
4. PR requires 1 approving review and all conversations resolved before merge
5. Linear history is enforced — use squash or rebase merges, not merge commits

### Commit Messages

Never include in commit messages:
- "Generated with Claude Code"
- "Co-Authored-By: Claude"
- Any reference to AI, Claude, or automated generation

### Releases

Releases are tag-driven. After a PR is merged to `main`, tag and push — no version file to edit:

```bash
git tag v1.8.0
git push --tags
```

The CI workflow triggers on `v*` tags and builds Flatpak + Windows installer. Always test locally before tagging. See [Before Creating a Release](#before-creating-a-release) and [Release Hygiene](#release-hygiene).

## Documentation Maintenance

When making changes to the codebase, **all four documentation targets must be kept in sync**: CLAUDE.md, README.md, the wiki, and this project's Obsidian note. Each serves a different audience and purpose — update the relevant ones for every change.

### When to Update

| Change type | CLAUDE.md | README.md | Wiki |
|-------------|-----------|-----------|------|
| New feature added | Architecture/chat/theme sections if non-trivial | Features list, keyboard shortcuts | `Features.md`, `Chat.md`, `Preferences.md`, `Keyboard-Shortcuts.md` |
| Feature removed | Remove from relevant sections | Remove from features list, roadmap | Remove from all relevant pages |
| New setting/preference | Only if architecturally significant | — | `Preferences.md` |
| New keyboard shortcut | — | Keyboard Shortcuts section | `Keyboard-Shortcuts.md` |
| Architecture change | Module structure, threading, data flow sections | — | `Architecture.md`, `Contributing.md` |
| New API endpoint or auth flow | API Clients section | — | `API-Clients.md` |
| Chat system change | Built-in Chat System section | — | `Chat-System.md`, `Chat.md` |
| New platform added | Multiple sections (API, chat, models, etc.) | Features, requirements, adding channels | Multiple wiki pages |
| New pitfall discovered | Known Pitfalls table | — | `Troubleshooting.md` or `Known-Issues.md` |
| New known issue/limitation | Known Pitfalls table (if dev-facing) | — | `Known-Issues.md` |
| CI/CD or build change | CI/CD section | — | `Contributing.md` |
| Streamlink/playback change | — | Streamlink Settings section | `Streamlink.md` |
| New export/import fields | Known Pitfalls (the existing reminder) | — | `Preferences.md` |
| Windows support change | Windows Support table | — | `Installation.md`, `Contributing.md` |
| Flatpak change | Flatpak Support section | Installation section | `Installation.md` |
| Roadmap item completed | — | Move from `[ ]` to `[x]` in Roadmap | `Features.md` if not already listed |
| FAQ-worthy behavior | — | — | `FAQ.md` |

### What Goes Where

- **CLAUDE.md** — Developer-facing: architecture, threading rules, pitfalls, data structures, API details, CI/CD. Things that require reading multiple files to understand. Don't duplicate what's obvious from reading a single file.
- **README.md** — User-facing: feature list, installation, usage, keyboard shortcuts, configuration, roadmap. Keep the feature list comprehensive but concise (one line per feature with sub-bullets for details).
- **Wiki** — Both audiences, expanded: detailed guides, step-by-step instructions, troubleshooting, FAQ. The wiki is the most detailed reference and should be the most thorough.
- **Obsidian** (`~/GoogleDrive/obsidian/notes/Livestream List Qt.md`) — personal high-level snapshot: what the project is, architecture summary, current status. Update only when status or architecture changes meaningfully; it's a summary, not a substitute for the wiki's detail.

### How to Update the Wiki

```bash
# Clone the wiki repo (if not already cloned)
git clone https://github.com/mkeguy106/livestream.list.qt.wiki.git /tmp/wiki
cd /tmp/wiki

# Or pull latest if already cloned
cd /tmp/wiki && git pull

# Edit relevant pages, then commit and push
git add -A && git commit -m "Update wiki for <feature>" && git push origin master
```

### Wiki Page Reference

**User Guide:**

| Page | Covers |
|------|--------|
| `Home.md` | Landing page with navigation links |
| `Installation.md` | Flatpak, Windows, and source install instructions |
| `Getting-Started.md` | First launch walkthrough, basic usage |
| `Adding-Channels.md` | URL detection, importing follows, manual entry |
| `Features.md` | Comprehensive feature list |
| `Preferences.md` | All settings tabs: General, Playback, Accounts, Chat, Themes, Notifications |

**User Reference:**

| Page | Covers |
|------|--------|
| `Chat.md` | Built-in chat UI, tabs, pop-out, banners, emotes, badges, sending |
| `Keyboard-Shortcuts.md` | All shortcuts: main window, channel list, chat, selection mode |
| `Streamlink.md` | Player setup, quality, latency, Turbo auth, recording |
| `Troubleshooting.md` | Stream launch, chat connection, player, performance, crash logs |
| `Known-Issues.md` | Current limitations (YouTube, Kick rate limits, etc.) |
| `FAQ.md` | Organized by topic: General, YouTube, Kick, Twitch, Chaturbate, Notifications |

**Developer Documentation:**

| Page | Covers |
|------|--------|
| `Architecture.md` | Threading model, data flow, key patterns |
| `API-Clients.md` | Twitch (Helix + GraphQL), YouTube (yt-dlp), Kick (REST), Chaturbate (bulk + individual) |
| `Chat-System.md` | ChatManager, connections, emotes, message rendering, event routing |
| `Contributing.md` | Dev setup (Linux/Windows), commands, coding patterns, project structure |
