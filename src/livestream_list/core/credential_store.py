"""Credential store using system keyring for secure secret storage.

Stores sensitive data (cookies, OAuth tokens) in the system keyring
(GNOME Keyring, KWallet, etc.) instead of plaintext settings.json.
Falls back to settings.json storage if keyring is unavailable.
"""

import logging
import os
import stat
import sys
import time

logger = logging.getLogger(__name__)

SERVICE_NAME = "livestream-list-qt"

# Keys for stored secrets
KEY_TWITCH_ACCESS_TOKEN = "twitch_access_token"
KEY_TWITCH_REFRESH_TOKEN = "twitch_refresh_token"
KEY_TWITCH_BROWSER_AUTH_TOKEN = "twitch_browser_auth_token"
KEY_YOUTUBE_COOKIES = "youtube_cookies"
KEY_KICK_ACCESS_TOKEN = "kick_access_token"
KEY_KICK_REFRESH_TOKEN = "kick_refresh_token"
KEY_TWITCH_CLIENT_SECRET = "twitch_client_secret"
KEY_KICK_CLIENT_SECRET = "kick_client_secret"

_keyring_available: bool | None = None
# When the probe last failed (monotonic seconds). A failure is only remembered
# for PROBE_RETRY_SECONDS: a wallet that was locked or still starting at login
# must not leave secrets in the plaintext fallback for the rest of the session.
_keyring_checked_at: float = 0.0
PROBE_RETRY_SECONDS = 60.0
_monotonic = time.monotonic


def _check_keyring() -> bool:
    """Check if keyring is available and functional."""
    global _keyring_available, _keyring_checked_at
    if _keyring_available:
        return True
    if _keyring_available is False and _monotonic() - _keyring_checked_at < PROBE_RETRY_SECONDS:
        return False

    available = False
    try:
        import keyring
        from keyring.backends.fail import Keyring as FailKeyring

        backend = keyring.get_keyring()
        if isinstance(backend, FailKeyring):
            logger.info("Keyring backend is FailKeyring - keyring unavailable")
        else:
            # Test with a probe write/read/delete
            keyring.set_password(SERVICE_NAME, "_probe", "test")
            result = keyring.get_password(SERVICE_NAME, "_probe")
            keyring.delete_password(SERVICE_NAME, "_probe")
            available = result == "test"
            if available:
                logger.info(f"Keyring available: {type(backend).__name__}")
            else:
                logger.info("Keyring probe failed")
    except Exception as e:
        logger.info(f"Keyring unavailable: {e}")

    _keyring_available = available
    _keyring_checked_at = _monotonic()
    return available


def store_secret(key: str, value: str) -> bool:
    """Store a secret in the system keyring.

    Returns True if stored in keyring, False if caller should use fallback.
    """
    if not value:
        delete_secret(key)
        return True

    if not _check_keyring():
        return False

    try:
        import keyring

        keyring.set_password(SERVICE_NAME, key, value)
        return True
    except Exception as e:
        logger.warning(f"Failed to store secret '{key}' in keyring: {e}")
        return False


def get_secret(key: str) -> str | None:
    """Retrieve a secret from the system keyring.

    Returns the secret value, or None if not found or keyring unavailable.
    """
    if not _check_keyring():
        return None

    try:
        import keyring

        return keyring.get_password(SERVICE_NAME, key)
    except Exception as e:
        logger.warning(f"Failed to get secret '{key}' from keyring: {e}")
        return None


def delete_secret(key: str) -> None:
    """Delete a secret from the system keyring."""
    if not _check_keyring():
        return

    try:
        import keyring

        keyring.delete_password(SERVICE_NAME, key)
    except Exception:
        pass  # Not found or unavailable


def is_available() -> bool:
    """Check if the keyring is available for use."""
    return _check_keyring()


def secure_file_permissions(filepath: str) -> None:
    """Set file permissions to owner-only (chmod 600) as fallback protection.

    Skipped on Windows where chmod only supports the read-only flag.
    """
    if sys.platform == "win32":
        return
    try:
        os.chmod(filepath, stat.S_IRUSR | stat.S_IWUSR)
    except OSError as e:
        logger.debug(f"Could not set permissions on {filepath}: {e}")
