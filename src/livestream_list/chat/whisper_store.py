"""Local persistence for whisper/DM messages."""

import json
import logging
import os
import stat
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..core.models import StreamPlatform
from ..core.settings import get_data_dir
from .models import ChatMessage, ChatUser

logger = logging.getLogger(__name__)

MAX_MESSAGES_PER_CONVERSATION = 200

# Whispers are private messages: readable by the user only, as the credential
# store does for its fallback file.
_DIR_MODE = stat.S_IRWXU  # 0700
_FILE_MODE = stat.S_IRUSR | stat.S_IWUSR  # 0600


class _UnreadableConversationError(Exception):
    """The conversation file exists but its contents could not be obtained."""


def _whisper_dir() -> Path:
    """Get the whisper storage directory."""
    path = get_data_dir() / "whispers"
    path.mkdir(mode=_DIR_MODE, parents=True, exist_ok=True)
    # mkdir's mode is cut down by the umask and does nothing for a directory
    # an earlier version created 0755. chmod only knows the read-only flag on
    # Windows, where the profile directory is already per-user.
    if sys.platform != "win32":
        try:
            if stat.S_IMODE(path.stat().st_mode) != _DIR_MODE:
                os.chmod(path, _DIR_MODE)
        except OSError as e:
            logger.warning(f"Failed to restrict permissions on {path}: {e}")
    return path


def _conversation_path(partner_name: str) -> Path:
    """Get the file path for a conversation with a given partner."""
    safe_name = partner_name.lower().replace("/", "_").replace("\\", "_")
    return _whisper_dir() / f"{safe_name}.json"


def _msg_to_dict(msg: ChatMessage) -> dict[str, Any]:
    """Serialize a ChatMessage to a dict for JSON storage."""
    return {
        "id": msg.id,
        "text": msg.text,
        "timestamp": msg.timestamp.isoformat(),
        "user_id": msg.user.id,
        "user_name": msg.user.name,
        "user_display_name": msg.user.display_name,
        "user_color": msg.user.color,
        "whisper_target": msg.whisper_target,
    }


def _dict_to_msg(d: dict[str, Any]) -> ChatMessage:
    """Deserialize a dict back to a ChatMessage."""
    user = ChatUser(
        id=d.get("user_id", ""),
        name=d.get("user_name", ""),
        display_name=d.get("user_display_name", ""),
        platform=StreamPlatform.TWITCH,
        color=d.get("user_color"),
    )
    try:
        ts = datetime.fromisoformat(d["timestamp"])
    except (KeyError, ValueError):
        ts = datetime.now(timezone.utc)
    return ChatMessage(
        id=d.get("id", ""),
        user=user,
        text=d.get("text", ""),
        timestamp=ts,
        platform=StreamPlatform.TWITCH,
        is_whisper=True,
        whisper_target=d.get("whisper_target"),
    )


def save_whisper(partner_name: str, message: ChatMessage) -> None:
    """Append a whisper message to the conversation file."""
    path = _conversation_path(partner_name)
    try:
        messages = _load_raw(path)
    except _UnreadableConversationError as e:
        # The file may be perfectly good (a transient I/O error, a permission
        # problem). Writing now would replace the whole conversation with this
        # one message, so lose the one message instead.
        logger.warning(f"Not saving whisper for {partner_name}, cannot read {path}: {e}")
        return
    if messages is None:
        # The contents are damaged. Keep them for recovery under another name
        # and start the conversation again; if they cannot be moved, leave
        # them where they are.
        if not _set_aside(path):
            return
        messages = []
    messages.append(_msg_to_dict(message))
    # Keep only the latest N messages
    messages = messages[-MAX_MESSAGES_PER_CONVERSATION:]
    try:
        _write_private(path, json.dumps(messages, indent=1))
    except Exception as e:
        logger.warning(f"Failed to save whisper for {partner_name}: {e}")


def load_whispers(partner_name: str) -> list[ChatMessage]:
    """Load all stored whisper messages for a conversation partner."""
    path = _conversation_path(partner_name)
    try:
        raw = _load_raw(path) or []
    except _UnreadableConversationError as e:
        logger.warning(f"Failed to read whisper file {path}: {e}")
        return []
    messages = []
    for d in raw:
        try:
            messages.append(_dict_to_msg(d))
        except Exception:
            continue
    return messages


def _load_raw(path: Path) -> list[Any] | None:
    """Load the raw JSON array from a conversation file.

    Returns [] if there is no file yet and None if the file is there but does
    not hold a conversation (damaged or cut short). Raises
    _UnreadableConversationError if the file could not be read at all. The three
    must stay distinct: only the first means "nothing stored yet".
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except UnicodeDecodeError as e:
        logger.warning(f"Whisper file {path} is not valid UTF-8: {e}")
        return None
    except OSError as e:
        raise _UnreadableConversationError(str(e)) from e
    try:
        data = json.loads(text)
    except (ValueError, RecursionError) as e:
        logger.warning(f"Whisper file {path} is damaged: {e}")
        return None
    if not isinstance(data, list):
        logger.warning(f"Whisper file {path} does not hold a message list")
        return None
    return data


def _timestamp() -> int:
    return int(time.time())


def _set_aside(path: Path) -> bool:
    """Rename a damaged conversation file so it is neither read nor overwritten."""
    base = f"{path.name}.corrupt-{_timestamp()}"
    target = path.with_name(base)
    suffix = 0
    while target.exists():
        suffix += 1
        target = path.with_name(f"{base}-{suffix}")
    try:
        os.replace(path, target)
    except OSError as e:
        logger.warning(f"Failed to set aside damaged whisper file {path}: {e}")
        return False
    logger.warning(f"Damaged whisper file kept as {target.name}")
    return True


def _write_private(path: Path, text: str) -> None:
    """Replace `path` with `text`, atomically and readable by the user only.

    The text goes to a temp file that is renamed into place, so a crash or a
    full disk part-way leaves the previous conversation intact rather than a
    truncated file.
    """
    tmp_path = path.with_name(path.name + ".tmp")
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, _FILE_MODE)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            if sys.platform != "win32":
                # The mode given to open() is ignored for a leftover temp file.
                os.fchmod(fd, _FILE_MODE)
            f.write(text)
            f.flush()
            os.fsync(fd)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise
