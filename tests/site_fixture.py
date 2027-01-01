"""Loopback fixtures. Access to Cloudflare test widgets is strictly opt-in."""

from __future__ import annotations

import os
from contextlib import contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from time import sleep
from typing import TYPE_CHECKING, override
from urllib.parse import urlsplit

from pydoll import Chrome, ChromiumOptions, Edge
from pydoll.constants import PageLoadState
from pydoll.sync import Chrome as SyncChrome
from pydoll.sync import Edge as SyncEdge

if TYPE_CHECKING:
    from collections.abc import Generator

type _Page = tuple[int, dict[str, str], str]

BINARY = os.environ.get("PYDOLL_TEST_BROWSER", "")
AsyncBrowser = Edge if "edge" in BINARY.lower() else Chrome
SyncBrowser = SyncEdge if "edge" in BINARY.lower() else SyncChrome


def options(binary: str, *, test_widget: bool = False) -> ChromiumOptions:
    """Set up a headless browser for loopback tests.

    Returns:
        Browser options that allow the widget host only when explicitly enabled.
    """
    opts = ChromiumOptions()
    opts.binary_location = binary
    # The first Chrome process on a fresh CI runner can take more than 10 seconds.
    opts.start_timeout = 30
    opts.page_load_state = PageLoadState.COMPLETE
    opts.headless = True
    rules = (
        "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1, EXCLUDE localhost"
    )
    if test_widget:
        rules += ", EXCLUDE challenges.cloudflare.com"
    for arg in (
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-sync",
        rules,
        # Avoid background requests from the built-in new tab page.
        "about:blank",
    ):
        if arg not in opts.arguments:
            opts.add_argument(arg)
    return opts


def _widget(path: str) -> str:
    key = {
        "/automatic": "1x00000000000000000000AA",
        "/rejected": "2x00000000000000000000AB",
    }.get(path, "3x00000000000000000000FF")
    target = "/404" if path == "/widget404" else "/ok"
    delay = 6000 if path == "/widget404" else 0
    return (
        f"""<!doctype html><title>Waiting</title>
        <div class="cf-turnstile" data-sitekey="{key}" data-callback="done"
             data-retry="never" data-error-callback="failed"></div>
        <script>
        function done() {{ location.replace('{target}') }}
        function failed() {{ document.title = 'Rejected'; return true }}
        setTimeout(() => {{
            const script = document.createElement('script')
            script.src = 'https://challenges.cloudflare.com/turnstile/v0/api.js'
            document.head.appendChild(script)
        }}, {delay})
        </script>"""
        + " " * 1024
    )


def _pages(*, test_widget: bool) -> dict[str, _Page]:
    ok: _Page = (200, {}, "<title>OK</title><main>Welcome</main>")
    pages: dict[str, _Page] = {
        "/ok": ok,
        "/form": (
            200,
            {},
            """<!doctype html><title>Form</title>
            <form id="first"><input type="hidden" name="cf-turnstile-response"
                value="ready"></form>
            <form id="second"><input type="hidden" name="custom"></form>""",
        ),
        "/pending-form": (
            200,
            {},
            (
                '<form><div class="cf-turnstile">'
                '<input type="hidden" name="cf-turnstile-response"></div></form>'
            ),
        ),
        "/two-forms": (
            200,
            {},
            """<form id="first"><div class="cf-turnstile">
            <input type="hidden" name="cf-turnstile-response" value="ready">
            </div></form>
            <form id="second"><div class="cf-turnstile">
            <input type="hidden" name="cf-turnstile-response"></div></form>
            <script>setTimeout(() => {
                document.querySelector('#second input').value = 'ready'
                document.title = 'Second ready'
            }, 400)</script>""",
        ),
        "/late-input": (
            200,
            {},
            """<form><div class="cf-turnstile"></div></form>
            <script>
            setTimeout(() => {
                const input = document.createElement('input')
                input.type = 'hidden'
                input.name = 'cf-turnstile-response'
                document.querySelector('.cf-turnstile').append(input)
                setTimeout(() => {input.value = 'ready'; document.title = 'Ready'}, 100)
            }, 100)
            </script>""",
        ),
        "/late-form": (
            200,
            {},
            """<title>No form yet</title>
            <script>setTimeout(() => {
                const input = document.createElement('input')
                input.name = 'custom'
                input.value = 'ready'
                document.body.append(input)
                document.title = 'Ready'
            }, 300)</script>""",
        ),
        "/on-submit": (
            200,
            {},
            (
                '<div class="cf-turnstile" data-execution="execute">'
                '<input type="hidden" name="cf-turnstile-response"></div>'
            ),
        ),
        "/custom-name": (
            200,
            {},
            """<div class="cf-turnstile" data-response-field-name="custom">
            <input type="hidden" name="custom"></div>
            <script>setTimeout(() => {
                document.querySelector('input').value = 'ready'
                document.title = 'Ready'
            }, 350)</script>""",
        ),
        "/no-field": (
            200,
            {},
            '<div class="cf-turnstile" data-response-field="false"></div>',
        ),
        "/deferred": ok,
        "/no-content": (204, {}, ""),
        "/favicon.ico": (204, {}, ""),
        "/redirect": (302, {"Location": "/ok"}, ""),
        "/redirect404": (302, {"Location": "/404"}, ""),
        "/child": (
            200,
            {},
            (
                '<title>Parent</title><iframe src="/hold"></iframe>'
                '<iframe src="/404"></iframe><script>fetch("/hold")</script>'
            ),
        ),
        "/image": (200, {}, '<title>Image</title><img src="/pixel">'),
        "/jump": (
            200,
            {},
            "<title>Intermediate</title><script>location.replace('/404')</script>",
        ),
        "/later": (
            200,
            {},
            (
                "<title>First</title>"
                "<script>setTimeout(()=>location.replace('/404'),550)</script>"
            ),
        ),
    }
    # Hold window.load until the test releases the image request.
    image = '<img src="/pixel">'
    form = pages["/pending-form"][2]
    pages["/slow-form"] = (200, {}, form + image)
    pages["/form-at-load"] = (
        200,
        {},
        image
        + f"""<script>
        window.addEventListener('load', () => {{
            document.body.insertAdjacentHTML('beforeend', '{form}')
        }})
        </script>""",
    )
    for status in (403, 404, 503):
        pages[f"/{status}"] = (
            status,
            {},
            f"<title>{status}</title>" + "Error page " * 75,
        )
    pages["/other"] = (403, {"cf-mitigated": "other"}, pages["/403"][2])
    marked = {"Cf-MiTiGaTeD": "challenge"}
    hold = "<title>Hold</title>" + " " * 1024
    pages["/hold"] = (403, marked, hold)
    pages["/marked200"] = (200, marked, hold)
    pages["/button"] = (
        403,
        marked,
        hold
        + """<button id="continue" onclick="location.replace('/ok')">
            Continue</button>""",
    )
    # A test releases the pending fetch once the first handler has started.
    pages["/to-button"] = (
        403,
        marked,
        hold
        + """<script>
            fetch('/pixel').then(() => location.replace('/button'))
        </script>""",
    )
    for path, target in {
        "/twice": "/pass",
        "/pass": "/ok",
        "/to-form": "/form",
        "/to-error": "/404",
        "/to-jump": "/jump",
    }.items():
        script = f"<script>setTimeout(()=>location.replace('{target}'),90)</script>"
        pages[path] = (403, marked, hold + script)
    if test_widget:
        pages["/chain"] = (
            403,
            marked,
            hold + "<script>setTimeout(()=>location.replace('/widget'),600)</script>",
        )
        pages["/embedded"] = (200, {}, _widget("/embedded"))
        for path in ("/interactive-form", "/automatic-form", "/failed-form"):
            key_path = {
                "/automatic-form": "/automatic",
                "/failed-form": "/rejected",
            }.get(path, "/widget")
            body = _widget(key_path).replace(
                "location.replace('/ok')", "document.title = 'Ready'"
            )
            pages[path] = (200, {}, body)
        for path in ("/widget", "/widget404", "/automatic", "/rejected"):
            pages[path] = (403, marked, _widget(path))
    return pages


@contextmanager
def site(
    *, requests: list[str] | None = None, test_widget: bool = False
) -> Generator[tuple[str, Event, Event], None, None]:
    """Serve deterministic document transitions and a controllable slow image.

    Yields:
        The loopback URL, image request signal and image release signal.
    """
    pages = _pages(test_widget=test_widget)
    release = Event()
    requested = Event()

    class Page(BaseHTTPRequestHandler):
        """Record document requests and serve the local routes."""

        @override
        def log_message(self, *_args: object, **_kwargs: object) -> None:
            pass

        def do_GET(self) -> None:
            path = urlsplit(self.path).path
            if requests is not None and path != "/favicon.ico":
                requests.append(path)
            if path == "/pixel":
                requested.set()
                release.wait(6)
                status, headers = 200, {}
                mime = "image/svg+xml"
                body = '<svg xmlns="http://www.w3.org/2000/svg" width="2" height="2"/>'
            else:
                if path == "/deferred":
                    sleep(0.45)
                mime = "text/html; charset=utf-8"
                status, headers, body = pages.get(path, pages["/404"])
            self.send_response(status)
            for field, value in headers.items():
                self.send_header(field, value)
            raw = body.encode()
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Type", mime)
            self.end_headers()
            with suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(raw)

    with ThreadingHTTPServer(("127.0.0.1", 0), Page) as httpd:
        thread = Thread(
            target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        thread.start()
        try:
            yield "http://127.0.0.1:" + str(httpd.server_port), requested, release
        finally:
            release.set()
            httpd.shutdown()
            thread.join(2)
