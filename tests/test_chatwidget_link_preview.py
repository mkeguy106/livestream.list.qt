"""Link previews fetch a URL a stranger posted, from the user's machine.

So the fetch has to refuse the user's own network, stop on time, read only
HTML, and survive the chat tab being closed while it is still running.
"""

# ruff: noqa: F811
# (pytest fixtures are imported by name and then requested by that same name)

from __future__ import annotations

import http.server
import socket
import threading
import time
from typing import Any

import pytest
from test_chatwidget_support import (  # noqa: F401
    chat_env,
    drain_deferred_deletes,
    make_widget,
    no_real_browser,
    pump,
    qapp,
)

from livestream_list.gui.chat import link_preview
from livestream_list.gui.chat.link_preview import (
    BackgroundCalls,
    LinkPreviewCache,
    _check_target,
    _is_public_address,
    _PublicOnlyResolver,
    _RefusedError,
    fetch_title,
)

# --- which addresses may be fetched -----------------------------------------


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",  # loopback
        "::1",
        "10.1.2.3",  # RFC 1918
        "172.16.0.1",
        "192.168.1.1",
        "169.254.169.254",  # link-local (cloud metadata)
        "fe80::1",
        "fe80::1%eth0",
        "fc00::1",  # unique-local
        "100.64.0.1",  # carrier-grade NAT
        "0.0.0.0",
        "224.0.0.1",  # multicast
        "ff02::1",
        "255.255.255.255",
        "::ffff:127.0.0.1",  # IPv4-mapped loopback
        "::ffff:192.168.1.1",
        "64:ff9b::7f00:1",  # NAT64 wrapping 127.0.0.1
        "2002:c0a8:101::",  # 6to4 wrapping 192.168.1.1
        "not-an-address",
        "",
    ],
)
def test_non_public_addresses_are_refused(address: str) -> None:
    assert not _is_public_address(address)


@pytest.mark.parametrize("address", ["8.8.8.8", "93.184.216.34", "2606:4700::1111"])
def test_public_addresses_are_allowed(address: str) -> None:
    assert _is_public_address(address)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://192.168.1.1/admin",
        "http://[::1]:8080/",
        "http://169.254.169.254/latest/meta-data/",
        "http://2130706433/",  # 127.0.0.1 as one decimal number
        "http://0x7f.0.0.1/",
        "http://127.1/",
        "http://127.000.000.001/",
        "file:///etc/passwd",
        "ftp://example.com/",
        "javascript:alert(1)",
    ],
)
def test_urls_that_must_never_be_requested(url: str) -> None:
    with pytest.raises(_RefusedError):
        _check_target(url)


def test_ordinary_urls_pass_the_literal_check() -> None:
    _check_target("https://example.com/page")
    _check_target("http://8.8.8.8/")


class _FixedResolver:
    def __init__(self, *addresses: str) -> None:
        self._addresses = addresses

    async def resolve(self, host: str, port: int = 0, family: Any = socket.AF_INET) -> list[Any]:
        return [{"hostname": host, "host": a, "port": port} for a in self._addresses]

    async def close(self) -> None:
        pass


async def test_host_name_resolving_to_a_private_address_is_refused() -> None:
    resolver = _PublicOnlyResolver(_FixedResolver("192.168.1.10"))  # type: ignore[arg-type]
    with pytest.raises(OSError):
        await resolver.resolve("router.example", 80)


async def test_one_private_record_among_public_ones_is_enough_to_refuse() -> None:
    resolver = _PublicOnlyResolver(_FixedResolver("8.8.8.8", "127.0.0.1"))  # type: ignore[arg-type]
    with pytest.raises(OSError):
        await resolver.resolve("rebind.example", 80)


async def test_host_name_resolving_to_public_addresses_is_passed_through() -> None:
    resolver = _PublicOnlyResolver(_FixedResolver("8.8.8.8"))  # type: ignore[arg-type]
    results = await resolver.resolve("dns.example", 443)
    assert [r["host"] for r in results] == ["8.8.8.8"]


# --- the fetch itself, against a loopback server ----------------------------


class _Server:
    def __init__(self, host: str = "127.0.0.1") -> None:
        self.hits: list[str] = []
        self.release = threading.Event()
        self.redirect_target = ""
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                outer.hits.append(self.path)
                if self.path == "/ok":
                    self._send(
                        200, "text/html; charset=utf-8", b"<title>Hi &amp; <b>bye</b></title>"
                    )
                elif self.path == "/json":
                    self._send(200, "application/json", b"<title>not a page</title>")
                elif self.path == "/redirect-ok":
                    self._redirect("/ok")
                elif self.path == "/redirect-private":
                    self._redirect(outer.redirect_target)
                elif self.path == "/redirect-file":
                    self._redirect("file:///etc/passwd")
                elif self.path == "/loop":
                    self._redirect("/loop")
                elif self.path == "/slow":
                    outer.release.wait(10)
                    self._send(200, "text/html", b"<title>late</title>")
                else:
                    self._send(404, "text/html", b"<title>nope</title>")

            def _send(self, status: int, content_type: str, body: bytes) -> None:
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass  # the client gave up, which is what the deadline test wants

            def _redirect(self, location: str) -> None:
                self.send_response(302)
                self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args: Any) -> None:
                pass

        self._httpd = http.server.ThreadingHTTPServer((host, 0), Handler)
        self._httpd.daemon_threads = True
        self.base = f"http://{host}:{self._httpd.server_address[1]}"
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.release.set()
        self._httpd.shutdown()
        self._httpd.server_close()


@pytest.fixture
def server() -> Any:
    srv = _Server()
    yield srv
    srv.close()


@pytest.fixture
def allow_test_server(monkeypatch: pytest.MonkeyPatch) -> None:
    """Treat 127.0.0.1 (and nothing else on loopback) as a public address."""
    monkeypatch.setattr(link_preview, "_is_public_address", lambda a: a == "127.0.0.1")


def test_loopback_is_never_contacted(server: _Server) -> None:
    assert fetch_title(f"{server.base}/ok") == ""
    assert server.hits == []


def test_html_title_is_returned_as_plain_text(server: _Server, allow_test_server: None) -> None:
    # Entities are decoded and inner tags kept as text; the tooltip escapes it.
    assert fetch_title(f"{server.base}/ok") == "Hi & <b>bye</b>"


def test_non_html_responses_are_ignored(server: _Server, allow_test_server: None) -> None:
    assert fetch_title(f"{server.base}/json") == ""


def test_redirect_to_a_public_page_is_followed(server: _Server, allow_test_server: None) -> None:
    assert fetch_title(f"{server.base}/redirect-ok") == "Hi & <b>bye</b>"


def test_redirect_to_a_private_address_is_refused(server: _Server, allow_test_server: None) -> None:
    # A second listener stands in for a device on the user's network. Only
    # 127.0.0.1 counts as public here, so the redirect must not be followed.
    try:
        private = _Server("127.0.0.2")
    except OSError:
        pytest.skip("cannot listen on a second loopback address on this platform")
    try:
        server.redirect_target = f"{private.base}/ok"
        assert fetch_title(f"{server.base}/redirect-private") == ""
        assert server.hits == ["/redirect-private"]
        assert private.hits == []
    finally:
        private.close()


def test_redirect_to_another_scheme_is_refused(server: _Server, allow_test_server: None) -> None:
    assert fetch_title(f"{server.base}/redirect-file") == ""


def test_redirect_loops_end(server: _Server, allow_test_server: None) -> None:
    assert fetch_title(f"{server.base}/loop") == ""
    assert len(server.hits) == link_preview.MAX_REDIRECTS + 1


def test_slow_server_is_cut_off_at_the_deadline(
    server: _Server, allow_test_server: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(link_preview, "FETCH_DEADLINE", 0.4)
    started = time.monotonic()
    assert fetch_title(f"{server.base}/slow") == ""
    assert time.monotonic() - started < 3


# --- running it off the GUI thread ------------------------------------------


def test_background_call_delivers_its_result_on_the_gui_thread(qapp: Any) -> None:
    calls = BackgroundCalls()
    seen: list[tuple[object, bool]] = []
    main = threading.current_thread()
    calls.start(lambda: 42, lambda r: seen.append((r, threading.current_thread() is main)))
    assert pump(qapp, lambda: bool(seen))
    assert seen == [(42, True)]
    assert calls.pending_count() == 0


def test_background_call_runs_coroutine_functions(qapp: Any) -> None:
    async def task() -> str:
        return "done"

    calls = BackgroundCalls()
    seen: list[object] = []
    calls.start(task, seen.append)
    assert pump(qapp, lambda: bool(seen))
    assert seen == ["done"]


def test_failed_background_call_does_not_call_back(qapp: Any) -> None:
    def task() -> None:
        raise ValueError("boom")

    calls = BackgroundCalls()
    seen: list[object] = []
    calls.start(task, seen.append)
    assert pump(qapp, lambda: calls.pending_count() == 0)
    assert seen == []


def test_result_arriving_after_the_owner_is_deleted_is_dropped(qapp: Any) -> None:
    from PySide6.QtCore import QObject

    release = threading.Event()
    finished = threading.Event()
    seen: list[object] = []

    def task() -> str:
        release.wait(10)
        finished.set()
        return "late"

    owner = QObject()
    calls = BackgroundCalls(owner)
    calls.start(task, seen.append)
    owner.deleteLater()
    drain_deferred_deletes(qapp)

    release.set()
    assert finished.wait(5)
    pump(qapp, lambda: False, timeout=0.2)
    assert seen == []


def test_cache_fetches_once_and_then_answers_from_memory(
    qapp: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetched: list[str] = []

    def fake_fetch(url: str) -> str:
        fetched.append(url)
        return "A title"

    monkeypatch.setattr(link_preview, "fetch_title", fake_fetch)
    cache = LinkPreviewCache()
    ready: list[str] = []
    cache.preview_ready.connect(ready.append)

    assert cache.get_or_fetch("https://example.com/a") is None
    assert cache.get_or_fetch("https://example.com/a") is None  # still pending
    assert pump(qapp, lambda: bool(ready))
    assert ready == ["https://example.com/a"]
    assert cache.get_or_fetch("https://example.com/a") == "A title"
    assert fetched == ["https://example.com/a"]


def test_closing_a_tab_during_a_preview_fetch_is_harmless(
    chat_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Used to abort the process: the fetch thread was a child of the widget."""
    release = threading.Event()
    finished = threading.Event()

    def slow_fetch(url: str) -> str:
        release.wait(10)
        finished.set()
        return "late title"

    monkeypatch.setattr(link_preview, "fetch_title", slow_fetch)
    widget = make_widget()
    cache = widget._link_preview_cache
    assert cache.get_or_fetch("https://example.com/slow") is None

    started = time.monotonic()
    widget.cleanup()  # what ChatWindow does when the tab closes
    widget.deleteLater()
    drain_deferred_deletes(chat_env)
    assert time.monotonic() - started < 1  # closing does not wait for the fetch

    release.set()
    assert finished.wait(5)
    pump(chat_env, lambda: False, timeout=0.2)  # the late result goes nowhere
