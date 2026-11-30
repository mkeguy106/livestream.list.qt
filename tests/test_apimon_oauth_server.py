"""Tests for the local OAuth callback server."""

import asyncio
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import livestream_list
from livestream_list.api.oauth_server import CALLBACK_HTML, OAuthServer

# Long enough that a test only passes if the wait ends for the right reason.
WAIT_TIMEOUT = 30.0


def _get(server: OAuthServer, path: str) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(f"http://localhost:{server.port}{path}", timeout=5) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


@pytest.fixture
def server():
    oauth = OAuthServer(port=0)
    oauth.generate_state()
    oauth.start()
    yield oauth
    oauth.stop()


async def _wait_and_request(waiter, server: OAuthServer, path: str):
    """Start a wait, make the browser's request, and time how long the wait took."""
    task = asyncio.ensure_future(waiter(timeout=WAIT_TIMEOUT))
    await asyncio.sleep(0.05)
    started = time.monotonic()
    response = await asyncio.get_running_loop().run_in_executor(None, _get, server, path)
    result = await task
    return result, response, time.monotonic() - started


async def test_code_is_returned(server):
    path = f"/redirect?code=abc123&state={server.expected_state}"

    code, (status, body), _ = await _wait_and_request(server.wait_for_code, server, path)

    assert code == "abc123"
    assert status == 200
    assert "Authorization received" in body
    assert server.error is None


async def test_denied_login_shows_the_error_page_and_ends_the_wait(server):
    path = "/redirect?error=access_denied&error_description=The+user+denied+you+access"

    code, (status, body), took = await _wait_and_request(server.wait_for_code, server, path)

    assert status == 200
    assert "Authorization failed: The user denied you access" in body
    assert code is None
    assert took < 5
    assert server.error == "The user denied you access"


async def test_denied_implicit_login_ends_the_token_wait(server):
    token, (status, _), took = await _wait_and_request(
        server.wait_for_token, server, "/redirect?error=access_denied"
    )

    assert status == 200
    assert token is None
    assert took < 5
    assert server.error == "access_denied"


async def test_error_description_is_escaped_in_the_page(server):
    path = "/redirect?error=x&error_description=%3Cscript%3Ealert(1)%3C%2Fscript%3E%22%27"

    _, (_, body), _ = await _wait_and_request(server.wait_for_code, server, path)

    assert "<script>alert(1)" not in body
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body


async def test_a_reply_with_the_wrong_state_does_not_cancel_the_login(server):
    # A tab left over from an earlier attempt, or any page poking at the
    # port, used to end the wait: the login in progress was reported denied.
    task = asyncio.ensure_future(server.wait_for_code(timeout=WAIT_TIMEOUT))
    await asyncio.sleep(0.05)
    loop = asyncio.get_running_loop()

    status, body = await loop.run_in_executor(None, _get, server, "/redirect?code=abc&state=wrong")
    assert status == 400
    assert "Authorization failed: Invalid state parameter" in body
    await asyncio.sleep(0.1)
    assert not task.done()
    assert server.error is None

    path = f"/redirect?code=real&state={server.expected_state}"
    await loop.run_in_executor(None, _get, server, path)
    assert await task == "real"


async def test_token_is_returned(server):
    path = f"/token?access_token=tok&state={server.expected_state}"

    token, (status, body), _ = await _wait_and_request(server.wait_for_token, server, path)

    assert (token, status, body) == ("tok", 200, "OK")


async def test_token_with_the_wrong_state_is_refused_and_the_wait_goes_on(server):
    task = asyncio.ensure_future(server.wait_for_token(timeout=WAIT_TIMEOUT))
    await asyncio.sleep(0.05)
    loop = asyncio.get_running_loop()

    status, _ = await loop.run_in_executor(
        None, _get, server, "/token?access_token=evil&state=wrong"
    )
    assert status == 400
    await asyncio.sleep(0.1)
    assert not task.done()
    assert server.error is None

    path = f"/token?access_token=tok&state={server.expected_state}"
    await loop.run_in_executor(None, _get, server, path)
    assert await task == "tok"


async def test_error_reported_by_the_callback_page_ends_the_wait(server):
    # Twitch's implicit flow can put the error in the URL fragment, which only
    # the page's script can see; it passes it on.
    token, (status, _), took = await _wait_and_request(
        server.wait_for_token, server, "/token?error=access_denied"
    )

    assert status == 200
    assert token is None
    assert took < 5
    assert server.error == "access_denied"


async def test_port_is_free_again_as_soon_as_a_login_fails():
    first = OAuthServer(port=0)
    first.generate_state()
    first.start()
    port = first.port

    await _wait_and_request(first.wait_for_code, first, "/redirect?error=access_denied")

    retry = OAuthServer(port=port)
    retry.start()
    try:
        assert retry.port == port
    finally:
        retry.stop()


async def test_wait_times_out_without_a_callback(server):
    started = time.monotonic()

    assert await server.wait_for_code(timeout=0.3) is None

    assert 0.25 < time.monotonic() - started < 3
    assert server.error is None


async def test_stopping_the_server_ends_a_pending_wait(server):
    task = asyncio.ensure_future(server.wait_for_token(timeout=WAIT_TIMEOUT))
    await asyncio.sleep(0.05)

    await asyncio.get_running_loop().run_in_executor(None, server.stop)

    assert await asyncio.wait_for(task, timeout=5) is None


def test_callback_page_removes_the_token_from_browser_history():
    # The token arrives in the URL fragment; left alone it stays in history as
    # http://localhost:65433/redirect#access_token=...
    read_fragment = CALLBACK_HTML.index("window.location.hash")
    scrub = CALLBACK_HTML.index("history.replaceState")
    send_token = CALLBACK_HTML.index("fetch(")

    assert read_fragment < scrub < send_token


def test_pending_login_does_not_keep_the_process_alive():
    script = f"""
import asyncio, threading, time
import livestream_list.core
from livestream_list.api.oauth_server import OAuthServer

def login():
    async def go():
        server = OAuthServer(port=0)
        server.generate_state()
        server.start()
        await server.wait_for_token(timeout={WAIT_TIMEOUT})
    asyncio.new_event_loop().run_until_complete(go())

threading.Thread(target=login, daemon=True).start()
time.sleep(0.5)  # the user quits the app with the login still pending
"""
    src = str(Path(livestream_list.__file__).resolve().parents[1])
    env = {**os.environ, "PYTHONPATH": src}
    started = time.monotonic()

    subprocess.run([sys.executable, "-c", script], env=env, check=True, timeout=WAIT_TIMEOUT)

    assert time.monotonic() - started < 10
