"""Local OAuth callback server for authentication."""

from __future__ import annotations

import asyncio
import html
import logging
import secrets
import socket
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from typing import Any
from urllib.parse import parse_qs, urlparse

logger = logging.getLogger(__name__)

# How often a pending wait checks whether the callback has arrived.
WAIT_POLL_INTERVAL = 0.1

# HTML page for Kick OAuth code flow - shows success and closes
KICK_CALLBACK_HTML = """<!DOCTYPE html>
<html>
<head>
    <title>Kick Authorization</title>
    <style>
        body {
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
            display: flex;
            justify-content: center;
            align-items: center;
            height: 100vh;
            margin: 0;
            background: #0e0e10;
            color: #efeff1;
        }
        .container { text-align: center; padding: 2rem; }
        h1 { color: #53fc18; }
        .success { color: #00ff7f; }
        .error { color: #ff4444; }
    </style>
</head>
<body>
    <div class="container">
        <h1>Livestream List</h1>
        <p id="status" class="success">Authorization received! You can close this window.</p>
    </div>
</body>
</html>
"""

KICK_ERROR_HTML = """<!DOCTYPE html>
<html>
<head>
    <title>Kick Authorization Failed</title>
    <style>
        body {
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
            display: flex; justify-content: center; align-items: center;
            height: 100vh; margin: 0; background: #0e0e10; color: #efeff1;
        }
        .container { text-align: center; padding: 2rem; }
        h1 { color: #53fc18; }
        .error { color: #ff4444; }
    </style>
</head>
<body>
    <div class="container">
        <h1>Livestream List</h1>
        <p class="error">Authorization failed: {error}</p>
    </div>
</body>
</html>
"""

# HTML page served to capture OAuth token from URL fragment (Twitch implicit flow)
CALLBACK_HTML = """<!DOCTYPE html>
<html>
<head>
    <title>Twitch Authorization</title>
    <style>
        body {
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
            display: flex;
            justify-content: center;
            align-items: center;
            height: 100vh;
            margin: 0;
            background: #0e0e10;
            color: #efeff1;
        }
        .container {
            text-align: center;
            padding: 2rem;
        }
        h1 { color: #9147ff; }
        .success { color: #00ff7f; }
        .error { color: #ff4444; }
    </style>
</head>
<body>
    <div class="container">
        <h1>Livestream List</h1>
        <p id="status">Processing authorization...</p>
    </div>
    <script>
        (function() {
            const hash = window.location.hash.substring(1);
            const params = new URLSearchParams(hash);
            // The fragment holds the access token. Drop it from the address
            // bar and from this history entry now that it has been read.
            if (window.history && window.history.replaceState) {
                window.history.replaceState(null, '', window.location.pathname);
            }
            const token = params.get('access_token');
            const state = params.get('state');
            const error = params.get('error');
            const statusEl = document.getElementById('status');

            if (error) {
                statusEl.className = 'error';
                statusEl.textContent = 'Auth failed: ' +
                    (params.get('error_description') || error);
                // Tell the app, so it stops waiting for a token.
                fetch('/token?error=' + encodeURIComponent(error)).catch(() => {});
                return;
            }

            if (token) {
                // Send token and state to server for validation
                let url = '/token?access_token=' + encodeURIComponent(token);
                if (state) {
                    url += '&state=' + encodeURIComponent(state);
                }
                fetch(url)
                    .then(response => {
                        if (response.ok) {
                            statusEl.className = 'success';
                            statusEl.textContent =
                                'Success! You can close this window.';
                        } else if (response.status === 400) {
                            throw new Error('Invalid state - possible CSRF attack');
                        } else {
                            throw new Error('Server error');
                        }
                    })
                    .catch(err => {
                        statusEl.className = 'error';
                        statusEl.textContent = err.message || 'Failed to save token.';
                    });
            } else {
                statusEl.className = 'error';
                statusEl.textContent = 'No access token received. Please try again.';
            }
        })();
    </script>
</body>
</html>
"""


class ReuseAddrHTTPServer(HTTPServer):
    """HTTP server that allows address reuse."""

    allow_reuse_address = True

    # Attributes set by OAuthServer.start() and accessed by OAuthCallbackHandler
    expected_state: str | None
    code_callback: Callable[[str], None] | None
    token_callback: Callable[[str], None] | None
    error_callback: Callable[[str], None] | None


class OAuthCallbackHandler(BaseHTTPRequestHandler):
    """HTTP request handler for OAuth callbacks."""

    server: ReuseAddrHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        """Suppress default logging."""
        pass

    def _send_error_page(self, status: int, message: str, *, final: bool = True) -> None:
        """Serve the "authorization failed" page and, if ``final``, end the app's wait."""
        # str.format() cannot fill this template: the braces of its CSS are
        # read as fields and raise KeyError, which used to leave the browser
        # with an empty reply and the app waiting out its whole timeout. The
        # message can come straight from the request, so it is escaped.
        page = KICK_ERROR_HTML.replace("{error}", html.escape(message))
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(page.encode())
        if final:
            self._report_error(message)

    def _report_error(self, message: str) -> None:
        if self.server.error_callback:
            self.server.error_callback(message)

    def do_GET(self) -> None:
        """Handle GET requests."""
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)

        if parsed.path == "/redirect":
            # Check if this is a code flow (Kick) or implicit flow (Twitch)
            code = params.get("code", [None])[0]
            error = params.get("error", [None])[0]
            state = params.get("state", [None])[0]

            if error:
                # OAuth error (for example the user clicked Deny)
                desc = params.get("error_description", [error])[0]
                self._send_error_page(200, desc)
            elif code:
                # Authorization code flow (Kick) - code in query param
                # Validate state parameter to prevent CSRF attacks
                if self.server.expected_state and state != self.server.expected_state:
                    # Not ours: a tab left over from an earlier attempt, or a
                    # page poking at the port. The login in progress carries
                    # on waiting for its own reply; ending it here let either
                    # of those cancel a login.
                    logger.warning("OAuth state mismatch - possible CSRF attack")
                    self._send_error_page(400, "Invalid state parameter", final=False)
                    return

                if self.server.code_callback:
                    self.server.code_callback(code)
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(KICK_CALLBACK_HTML.encode())
            else:
                # Twitch implicit flow - token will be in URL fragment
                # Serve HTML that extracts it via JavaScript
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(CALLBACK_HTML.encode())

        elif parsed.path == "/token":
            # Receive the token from JavaScript (Twitch implicit flow)
            token = params.get("access_token", [None])[0]
            state = params.get("state", [None])[0]
            error = params.get("error", [None])[0]

            if error:
                # The callback page found an error in the URL fragment
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"OK")
                self._report_error(error)
                return

            # Validate state parameter to prevent CSRF attacks
            if self.server.expected_state and state != self.server.expected_state:
                logger.warning("OAuth state mismatch in implicit flow - possible CSRF attack")
                self.send_response(400)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"Invalid state parameter")
                # Not ours; keep waiting for the reply that is (see /redirect)
                return

            if token and self.server.token_callback:
                self.server.token_callback(token)
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"OK")
            else:
                self.send_response(400)
                self.end_headers()

        else:
            self.send_response(404)
            self.end_headers()


class OAuthServer:
    """Local HTTP server for OAuth callback handling."""

    def __init__(self, port: int = 0):
        """
        Initialize the OAuth server.

        Args:
            port: Port to listen on. Use 0 to auto-select an available port.
        """
        self._port = port
        self._server: HTTPServer | None = None
        self._thread: Thread | None = None
        self._token: str | None = None
        self._code: str | None = None
        self._error: str | None = None
        self._token_event = threading.Event()
        self._code_event = threading.Event()
        self._stopped = False
        self._expected_state: str | None = None

    @property
    def port(self) -> int:
        """Get the actual port the server is listening on."""
        if self._server:
            return self._server.server_address[1]
        return self._port

    @property
    def redirect_uri(self) -> str:
        """Get the redirect URI for OAuth."""
        return f"http://localhost:{self.port}/redirect"

    def generate_state(self) -> str:
        """Generate and store a cryptographically secure state parameter.

        Returns:
            The generated state string to include in the OAuth request.
        """
        self._expected_state = secrets.token_urlsafe(32)
        return self._expected_state

    @property
    def expected_state(self) -> str | None:
        """Get the expected state for validation."""
        return self._expected_state

    @property
    def error(self) -> str | None:
        """Why authorization failed (denied, state mismatch), if it did.

        Comes from the callback request, so treat it as untrusted text.
        """
        return self._error

    def _on_error(self, error: str) -> None:
        """Callback when authorization failed. Ends any pending wait."""
        self._error = error
        self._token_event.set()
        self._code_event.set()

    def _on_token(self, token: str) -> None:
        """Callback when token is received (implicit flow)."""
        self._token = token
        self._token_event.set()

    def _on_code(self, code: str) -> None:
        """Callback when authorization code is received (code flow)."""
        self._code = code
        self._code_event.set()

    def start(self) -> None:
        """Start the OAuth server."""
        # Find an available port if not specified
        if self._port == 0:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("localhost", 0))
                self._port = s.getsockname()[1]

        self._server = ReuseAddrHTTPServer(("localhost", self._port), OAuthCallbackHandler)
        self._server.token_callback = self._on_token
        self._server.code_callback = self._on_code
        self._server.error_callback = self._on_error
        self._server.expected_state = self._expected_state

        self._thread = Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

        logger.info(f"OAuth server started on port {self.port}")

    def stop(self) -> None:
        """Stop the OAuth server. Safe to call multiple times."""
        if self._stopped:
            return
        self._stopped = True

        if self._server:
            self._server.shutdown()
            self._server = None

        if self._thread:
            self._thread.join(timeout=5)
            self._thread = None

        logger.info("OAuth server stopped")

    async def _wait(self, event: threading.Event, timeout: float) -> bool:
        """Wait until the event is set. False on timeout or when stopped.

        Polled from the event loop instead of blocking an executor thread in
        Event.wait(): executor threads are joined when the interpreter exits,
        so quitting the app during a pending login kept the process alive for
        the rest of the timeout.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while not event.is_set():
            if self._stopped or loop.time() >= deadline:
                return False
            await asyncio.sleep(WAIT_POLL_INTERVAL)
        return True

    async def wait_for_token(self, timeout: float = 300) -> str | None:
        """
        Wait for the OAuth token to be received.

        Args:
            timeout: Maximum seconds to wait.

        Returns:
            The access token, or None if timed out or authorization failed
            (see the error property).
        """
        try:
            await self._wait(self._token_event, timeout)
            return self._token
        finally:
            self.stop()

    async def wait_for_code(self, timeout: float = 300) -> str | None:
        """
        Wait for the authorization code to be received (code flow).

        Args:
            timeout: Maximum seconds to wait.

        Returns:
            The authorization code, or None if timed out or authorization
            failed (see the error property).
        """
        try:
            await self._wait(self._code_event, timeout)
            return self._code
        finally:
            self.stop()

    def __enter__(self) -> OAuthServer:
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: Any,
    ) -> None:
        self.stop()
