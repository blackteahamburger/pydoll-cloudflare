"""Integration checks with a local HTTP server. Opt in via PYDOLL_TEST_BROWSER."""

from __future__ import annotations

import asyncio
import unittest
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, cast, override
from unittest.mock import patch

from pydoll import NetworkEvent
from pydoll.commands import TargetCommands
from pydoll.constants import PageLoadState
from pydoll.exceptions import (
    ConnectionException,
    HTTPError,
    NavigationError,
    WaitTimeout,
    WebSocketConnectionClosed,
)
from site_fixture import BINARY, AsyncBrowser, SyncBrowser, options, site

from pydoll_cloudflare import ChallengeTimeout, NavigationResult, navigate
from pydoll_cloudflare.sync import navigate as visit

# PyDoll 3.0.1 only exposes a private hook for the current page.
CLICK_METHOD = "_handle_cloudflare_turnstile"

if TYPE_CHECKING:
    from pydoll.protocol.network.events import ResponseReceivedEventParams


@unittest.skipUnless(BINARY, "set PYDOLL_TEST_BROWSER to a Chrome or Edge executable")
class _BrowserTestCase(unittest.IsolatedAsyncioTestCase):
    """Run each asynchronous test with its own browser and local server."""

    @override
    async def asyncSetUp(self) -> None:
        self.requests: list[str] = []
        self.base, self.requested, self.release = self.enterContext(
            site(requests=self.requests)
        )
        self.browser = await self.enterAsyncContext(
            AsyncBrowser(options=options(BINARY))
        )
        self.tab = await self.browser.start()
        # Keep the first local page load outside the short test deadlines.
        await self.tab.go_to(self.base + "/ok", timeout=12)
        self.requests.clear()


class EmbeddedTests(_BrowserTestCase):
    """Exercise form readiness without external scripts."""

    async def test_both_flags_survive_an_automatic_visit_and_reset_on_reuse(
        self,
    ) -> None:
        result = await navigate(
            self.tab, self.base + "/to-form", timeout=5, auto_click=False
        )
        self.assertEqual(
            result,
            NavigationResult(
                self.base + "/form", 200, challenged=True, embedded_turnstile=True
            ),
        )
        url = self.base + "/ok"
        self.assertEqual(await navigate(self.tab, url), NavigationResult(url, 200))

    async def test_embedded_form(self) -> None:
        url = self.base + "/form"
        with patch.object(self.tab, CLICK_METHOD) as handler:
            result = await navigate(self.tab, url, timeout=5)
            self.assertEqual(
                result, NavigationResult(url, 200, embedded_turnstile=True)
            )
            with self.assertRaises(WaitTimeout):
                await navigate(
                    self.tab,
                    url,
                    turnstile_response_selector="#second input",
                    timeout=0.3,
                )
            handler.assert_not_called()
        self.assertFalse(
            self.tab.page_events_enabled or self.tab.network_events_enabled
        )

    async def test_fragment_honors_an_explicit_selector_without_reloading(self) -> None:
        url = self.base + "/form"
        await navigate(self.tab, url, timeout=3)
        with self.assertRaises(WaitTimeout):
            await navigate(
                self.tab,
                url + "#second",
                turnstile_response_selector="#second input",
                timeout=0.3,
            )
        self.assertEqual(
            await navigate(
                self.tab,
                url + "#first",
                turnstile_response_selector="#first input",
                timeout=3,
            ),
            NavigationResult(url + "#first", None, embedded_turnstile=True),
        )
        self.assertEqual(self.requests, ["/form"])

    async def test_one_form_click_waits_for_the_field(self) -> None:
        clicked = asyncio.Event()
        url = self.base + "/pending-form"

        def mark_click(*_args: object, **_kwargs: object) -> None:
            clicked.set()

        with patch.object(self.tab, CLICK_METHOD, side_effect=mark_click) as handler:
            task = asyncio.create_task(navigate(self.tab, url, timeout=5))
            await asyncio.wait_for(clicked.wait(), 3)
            self.assertFalse(task.done())
            await self.tab.execute_script(
                "document.querySelector('input').value='ready'"
            )
            self.assertEqual(
                await task, NavigationResult(url, 200, embedded_turnstile=True)
            )
            handler.assert_awaited_once()
        self.assertEqual(self.requests, ["/pending-form"])

    async def test_early_form_still_waits_for_the_configured_load_event(self) -> None:
        url = self.base + "/slow-form"
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def hold(*_args: object, **_kwargs: object) -> None:
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        with patch.object(self.tab, CLICK_METHOD, side_effect=hold) as handler:
            async with asyncio.TaskGroup() as tasks:
                task = tasks.create_task(navigate(self.tab, url, timeout=8))
                try:
                    await asyncio.wait_for(started.wait(), 3)
                    self.assertTrue(await asyncio.to_thread(self.requested.wait, 1))
                    await self.tab.execute_script(
                        "document.querySelector('input').value='ready'"
                    )
                    await asyncio.wait_for(stopped.wait(), 2)
                    self.assertFalse(task.done())
                finally:
                    self.release.set()
            self.assertEqual(
                task.result(), NavigationResult(url, 200, embedded_turnstile=True)
            )
            handler.assert_awaited_once()
        self.assertEqual(self.requests, ["/slow-form", "/pixel"])

    async def test_form_inserted_at_window_load(self) -> None:
        url = self.base + "/form-at-load"
        started = asyncio.Event()

        def mark_click(*_args: object, **_kwargs: object) -> None:
            started.set()

        with patch.object(self.tab, CLICK_METHOD, side_effect=mark_click) as handler:
            async with asyncio.TaskGroup() as tasks:
                task = tasks.create_task(navigate(self.tab, url, timeout=8))
                try:
                    self.assertTrue(await asyncio.to_thread(self.requested.wait, 3))
                    await self.tab.wait_for_script(
                        "document.readyState === 'interactive'", timeout=2
                    )
                    handler.assert_not_called()
                finally:
                    self.release.set()
                await asyncio.wait_for(started.wait(), 2)
                await self.tab.execute_script(
                    "document.querySelector('input').value='ready'"
                )
            self.assertEqual(
                task.result(), NavigationResult(url, 200, embedded_turnstile=True)
            )
            handler.assert_awaited_once()

    async def test_early_form_removed_or_duplicated_before_load(self) -> None:
        url = self.base + "/slow-form"
        for change in (
            "document.querySelector('form').remove()",
            "document.body.append(document.querySelector('form').cloneNode(true))",
        ):
            self.release.clear()

            async def update(
                *_args: object, script: str = change, **_kw: object
            ) -> None:
                await self.tab.execute_script(script)
                self.release.set()

            with (
                self.subTest(change=change),
                patch.object(self.tab, CLICK_METHOD, side_effect=update) as handler,
            ):
                result = await navigate(self.tab, url, timeout=4)
                self.assertEqual(
                    result, NavigationResult(url, 200, embedded_turnstile=True)
                )
                handler.assert_awaited_once()

    async def test_automatic_detection_with_a_late_input(self) -> None:
        # The app uses DOMContentLoaded. The placeholder is present at that point.
        self.browser.options.page_load_state = PageLoadState.INTERACTIVE
        with patch.object(self.tab, CLICK_METHOD) as handler:
            url = self.base + "/late-input"
            result = await navigate(self.tab, url, timeout=3, auto_click=False)
            self.assertEqual(
                result, NavigationResult(url, 200, embedded_turnstile=True)
            )
            self.assertEqual(await self.tab.title(), "Ready")
            handler.assert_not_called()

    async def test_explicit_selector_waits_for_a_late_form(self) -> None:
        url = self.base + "/late-form"
        result = await navigate(
            self.tab, url, timeout=4, turnstile_response_selector='input[name="custom"]'
        )
        self.assertEqual(result, NavigationResult(url, 200, embedded_turnstile=True))
        self.assertEqual(await self.tab.title(), "Ready")

    async def test_multi_widget_page_never_clicks_the_wrong_form(self) -> None:
        url = self.base + "/two-forms"
        with patch.object(self.tab, CLICK_METHOD) as handler:
            self.assertEqual(
                await navigate(self.tab, url, timeout=3), NavigationResult(url, 200)
            )
            with self.assertRaisesRegex(ValueError, "single response field"):
                await navigate(
                    self.tab, url, timeout=3, turnstile_response_selector="form input"
                )
            result = await navigate(
                self.tab, url, timeout=3, turnstile_response_selector="#second input"
            )
            self.assertEqual(
                result, NavigationResult(url, 200, embedded_turnstile=True)
            )
            self.assertEqual(await self.tab.title(), "Second ready")
            handler.assert_not_called()

    async def test_widgets_without_a_page_load_response(self) -> None:
        with patch.object(self.tab, CLICK_METHOD) as handler:
            for path in ("on-submit", "no-field", "custom-name"):
                url = f"{self.base}/{path}"
                self.assertEqual(
                    await navigate(self.tab, url, timeout=2), NavigationResult(url, 200)
                )
            handler.assert_not_called()

    async def test_custom_field_name_and_invalid_selectors(self) -> None:
        url = self.base + "/custom-name"
        with patch.object(self.tab, CLICK_METHOD) as handler:
            result = await navigate(
                self.tab,
                url,
                timeout=3,
                turnstile_response_selector='input[name="custom"]',
            )
            self.assertEqual(
                result, NavigationResult(url, 200, embedded_turnstile=True)
            )
            self.assertEqual(await self.tab.title(), "Ready")
            handler.assert_awaited_once()
            for selector in ("div", "input[=bad]"):
                with (
                    self.subTest(selector=selector),
                    self.assertRaisesRegex(ValueError, "turnstile_response_selector"),
                ):
                    await navigate(
                        self.tab, url, timeout=3, turnstile_response_selector=selector
                    )
            handler.assert_awaited_once()

    async def test_unmarked_error_precedes_required_form(self) -> None:
        url = self.base + "/403"
        with self.assertRaises(HTTPError):
            await navigate(
                self.tab, url, timeout=3, turnstile_response_selector="#missing"
            )
        result = await navigate(
            self.tab,
            url,
            timeout=3,
            turnstile_response_selector="#missing",
            raise_for_status=False,
        )
        self.assertEqual(result, NavigationResult(url, 403))

    async def test_form_wait_interrupted_by_a_replacement(self) -> None:
        url = self.base + "/pending-form"
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def hold(*_a: object, **_kw: object) -> None:
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        with patch.object(self.tab, CLICK_METHOD, side_effect=hold) as handler:
            task = asyncio.create_task(navigate(self.tab, url, timeout=6))
            await asyncio.wait_for(started.wait(), 3)
            await self.tab.execute_script("location.replace('/ok')")
            self.assertEqual(
                await task,
                NavigationResult(self.base + "/ok", 200, embedded_turnstile=True),
            )
            handler.assert_awaited_once()
            self.assertTrue(stopped.is_set())
        self.assertEqual(self.requests, ["/pending-form", "/ok"])


class AsyncTests(_BrowserTestCase):
    """Exercise the event loop and concurrent visits in a real browser."""

    async def test_documents(self) -> None:
        for path in ("ok", "redirect", "child", "pass", "twice"):
            with self.subTest(path=path):
                result = await navigate(self.tab, self.base + "/" + path, timeout=5)
                self.assertEqual(result.status_code, 200)
                self.assertEqual(result.challenged, path in {"pass", "twice"})
                self.assertEqual(
                    result.url, self.base + ("/child" if path == "child" else "/ok")
                )
        url = self.base + "/ok#text"
        self.assertEqual(
            await navigate(self.tab, url, timeout=3), NavigationResult(url, None)
        )

    async def test_http_errors_and_immediate_redirects(self) -> None:
        for path in (
            "403",
            "other",
            "404",
            "503",
            "redirect404",
            "to-error",
            "jump",
            "to-jump",
        ):
            with self.subTest(path=path), self.assertRaises(HTTPError):
                await navigate(self.tab, self.base + "/" + path, timeout=5)
        result = await navigate(
            self.tab, self.base + "/to-error", raise_for_status=False, timeout=4
        )
        self.assertEqual(
            result, NavigationResult(self.base + "/404", 404, challenged=True)
        )
        with self.assertRaises(NavigationError):
            await navigate(self.tab, self.base + "/no-content", timeout=3)

    async def test_wait_and_user_action(self) -> None:
        task = asyncio.create_task(
            navigate(self.tab, self.base + "/button", timeout=8, auto_click=False)
        )
        button = await self.tab.query("#continue", timeout=4)
        self.assertFalse(task.done())
        await button.click()
        self.assertEqual(
            await task, NavigationResult(self.base + "/ok", 200, challenged=True)
        )

    async def test_click_on_current_document_only(self) -> None:
        stopped = asyncio.Event()

        async def press_button(*_args: object, **_kwargs: object) -> None:
            try:
                button = await self.tab.query("#continue", timeout=2)
                await button.click()
                await asyncio.Event().wait()
            finally:
                stopped.set()

        with patch.object(self.tab, CLICK_METHOD, side_effect=press_button) as handler:
            result = await navigate(self.tab, self.base + "/button", timeout=5)
            self.assertEqual(
                result, NavigationResult(self.base + "/ok", 200, challenged=True)
            )
            self.assertEqual(self.requests, ["/button", "/ok"])
            self.assertTrue(stopped.is_set())
            self.assertFalse(
                self.tab.network_events_enabled or self.tab.page_events_enabled
            )
            await navigate(self.tab, self.base + "/ok", timeout=4)
            handler.assert_awaited_once()

    async def test_unmarked_or_disabled_interaction(self) -> None:
        with patch.object(self.tab, CLICK_METHOD) as handler:
            for path in ("ok", "child", "403", "other", "pass", "twice"):
                marked = path in {"pass", "twice"}
                result = await navigate(
                    self.tab,
                    self.base + "/" + path,
                    timeout=4,
                    auto_click=not marked,
                    raise_for_status=False,
                )
                self.assertEqual(result.challenged, marked)
            handler.assert_not_called()

    async def test_restarts_on_second_marked_document(self) -> None:
        stopped = asyncio.Event()

        async def interact(*_args: object, **_kwargs: object) -> None:
            if await self.tab.current_url() == self.base + "/to-button":
                self.release.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    stopped.set()
            self.assertTrue(stopped.is_set())
            button = await self.tab.query("#continue", timeout=2)
            await button.click()

        with patch.object(self.tab, CLICK_METHOD, side_effect=interact) as handler:
            result = await navigate(self.tab, self.base + "/to-button", timeout=5)
        self.assertEqual(
            result, NavigationResult(self.base + "/ok", 200, challenged=True)
        )
        self.assertEqual(handler.await_count, 2)
        self.assertEqual(self.requests, ["/to-button", "/pixel", "/button", "/ok"])

    async def test_concurrent_interaction_modes(self) -> None:
        other = await self.browser.new_tab()

        async def press_button(*_args: object, **_kwargs: object) -> None:
            button = await self.tab.query("#continue", timeout=2)
            await button.click()

        with (
            patch.object(other, CLICK_METHOD) as disabled,
            patch.object(self.tab, CLICK_METHOD, side_effect=press_button) as active,
        ):
            url = self.base + "/button"
            passive = asyncio.create_task(
                navigate(other, url, timeout=8, auto_click=False)
            )
            button = await other.query("#continue", timeout=3)
            expected = NavigationResult(self.base + "/ok", 200, challenged=True)
            self.assertEqual(await navigate(self.tab, url, timeout=4), expected)
            self.assertFalse(passive.done())
            await button.click()
            self.assertEqual(await passive, expected)
            active.assert_awaited_once()
            disabled.assert_not_called()

    async def test_cancel_inside_handler_and_reuse(self) -> None:
        stopped = asyncio.Event()

        async def cancel_navigation(*_args: object, **_kwargs: object) -> None:
            job.cancel()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        with patch.object(self.tab, CLICK_METHOD, side_effect=cancel_navigation):
            job = asyncio.create_task(
                navigate(self.tab, self.base + "/hold", timeout=8)
            )
            with self.assertRaises(asyncio.CancelledError):
                await job
            self.assertTrue(stopped.is_set())
            self.assertFalse(
                self.tab.network_events_enabled or self.tab.page_events_enabled
            )
            result = await navigate(self.tab, self.base + "/ok", timeout=3)
            self.assertFalse(result.challenged)

    async def test_timeout_during_initial_response_and_reuse(self) -> None:
        with self.assertRaises(WaitTimeout) as caught:
            await navigate(self.tab, self.base + "/deferred", timeout=0.15)
        self.assertNotIsInstance(caught.exception, ChallengeTimeout)
        self.assertFalse(
            self.tab.network_events_enabled or self.tab.page_events_enabled
        )
        result = await navigate(self.tab, self.base + "/ok", timeout=3)
        self.assertEqual(result, NavigationResult(self.base + "/ok", 200))

    async def test_timeout_and_later_reuse(self) -> None:
        for path in ("hold", "marked200"):
            with (
                self.subTest(path=path),
                patch.object(self.tab, CLICK_METHOD) as handler,
            ):
                with self.assertRaises(ChallengeTimeout):
                    await navigate(
                        self.tab,
                        self.base + "/" + path,
                        timeout=0.7,
                        raise_for_status=False,
                    )
                # A completed handler does not imply a successful navigation.
                handler.assert_awaited_once()
            self.assertFalse(
                self.tab.network_events_enabled or self.tab.page_events_enabled
            )
            (await navigate(self.tab, self.base + "/ok", timeout=3)).raise_for_status()

    async def test_ownership_and_cancel(self) -> None:
        tab = self.tab
        await tab.enable_network_events()
        await tab.enable_page_events()
        hits: list[int] = []
        seen = asyncio.Event()

        # PyDoll 3.0.1 annotates Tab.on() with raw dict callbacks (PR #494).
        def record(event: dict[str, object]) -> None:
            p = cast("ResponseReceivedEventParams", event["params"])
            # A new-tab subframe can finish loading after we subscribe.
            if p["type"] == "Document" and p["response"]["url"].startswith(
                self.base + "/"
            ):
                hits.append(p["response"]["status"])
                seen.set()

        ident = await tab.on(NetworkEvent.RESPONSE_RECEIVED, record)  # pyright: ignore[reportUnknownMemberType]
        try:
            async with asyncio.timeout(8), asyncio.TaskGroup() as tasks:
                job = tasks.create_task(navigate(tab, self.base + "/hold"))
                await seen.wait()
                with self.assertRaises(RuntimeError):
                    await navigate(tab, self.base + "/ok", timeout=4)
                job.cancel()
            self.assertTrue(job.cancelled())
            self.assertTrue(tab.page_events_enabled and tab.network_events_enabled)
            await navigate(tab, self.base + "/ok", timeout=4)
            self.assertEqual(hits, [403, 200])
        finally:
            await tab.remove_callback(ident)
            await tab.disable_network_events()
            await tab.disable_page_events()

    async def test_load_state_is_captured_for_each_navigation(self) -> None:
        other = await self.browser.new_tab()
        async with asyncio.TaskGroup() as tasks:
            slow = tasks.create_task(
                navigate(self.tab, self.base + "/image", timeout=9)
            )
            try:
                self.assertTrue(await asyncio.to_thread(self.requested.wait, 3))
                self.browser.options.page_load_state = PageLoadState.INTERACTIVE
                early = await navigate(other, self.base + "/image", timeout=3)
                self.assertEqual(early.status_code, 200)
                self.assertFalse(slow.done())
            finally:
                self.release.set()
        self.assertEqual(slow.result().status_code, 200)
        self.assertEqual(
            self.browser.options.page_load_state, PageLoadState.INTERACTIVE
        )

    async def test_close_while_waiting(self) -> None:
        await self.browser.new_tab()
        task = asyncio.create_task(
            navigate(self.tab, self.base + "/button", timeout=8, auto_click=False)
        )
        await self.tab.query("#continue", timeout=4)
        await self.tab.close()
        with self.assertRaises(ConnectionException):
            await asyncio.wait_for(task, 1.5)

    async def test_window_close_during_load_does_not_reconnect(self) -> None:
        other = await self.browser.new_tab()
        target = self.tab.target_id
        if target is None:
            self.fail("Missing target for the initial tab")
        with self.assertNoLogs("pydoll.connection.connection_handler", "WARNING"):
            task = asyncio.create_task(navigate(self.tab, self.base + "/image"))
            try:
                self.assertTrue(await asyncio.to_thread(self.requested.wait, 4))
                # Closing the target outside Tab.close() leaves the Tab object
                # and its listeners in place, just like a user's close button.
                await self.browser.execute_command(TargetCommands.close_target(target))
                with self.assertRaises(WebSocketConnectionClosed):
                    await asyncio.wait_for(task, 2)
            finally:
                self.release.set()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertFalse(
            self.tab.page_events_enabled or self.tab.network_events_enabled
        )
        self.assertEqual((await navigate(other, self.base + "/ok")).status_code, 200)

    async def test_socket_loss_keeps_caller_domains_on_reconnect(self) -> None:
        tab = self.tab
        await tab.enable_network_events()
        task = asyncio.create_task(navigate(tab, self.base + "/image"))
        try:
            self.assertTrue(await asyncio.to_thread(self.requested.wait, 4))
            # Drop only the socket. The same target must be reusable.
            socket = tab._connection_handler._ws_connection  # pyright: ignore[reportPrivateUsage]
            if socket is None:
                self.fail("Expected a live CDP connection")
            await socket.close()
            with self.assertRaises(WebSocketConnectionClosed):
                await asyncio.wait_for(task, 2)
        finally:
            self.release.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(tab.network_events_enabled)
        self.assertFalse(tab.page_events_enabled)
        # Navigation needs the Network events that PyDoll restores on reconnect.
        self.assertEqual(
            (await navigate(tab, self.base + "/ok", timeout=4)).status_code, 200
        )
        self.assertTrue(tab.network_events_enabled)
        self.assertFalse(tab.page_events_enabled)
        await tab.disable_network_events()

    async def test_future_navigation_is_out_of_scope(self) -> None:
        first = await navigate(self.tab, self.base + "/later", timeout=4)
        self.assertEqual(first.status_code, 200)
        await self.tab.wait_for_url(self.base + "/404", timeout=4)


@unittest.skipUnless(BINARY, "set PYDOLL_TEST_BROWSER to a Chrome or Edge executable")
class SyncTests(unittest.TestCase):
    """Run the same navigation policy on PyDoll's blocking facade."""

    @override
    def setUp(self) -> None:
        self.base, self.requested, self.release = self.enterContext(site())
        self.browser = self.enterContext(SyncBrowser(options=options(BINARY)))
        self.tab = self.browser.start()
        self.tab.go_to(self.base + "/ok", timeout=12)

    def test_embedded_form(self) -> None:
        url = self.base + "/form"
        self.assertEqual(
            visit(self.tab, url, timeout=5),
            NavigationResult(url, 200, embedded_turnstile=True),
        )
        with self.assertRaises(WaitTimeout):
            visit(
                self.tab, url, turnstile_response_selector="#second input", timeout=0.3
            )
        self.assertEqual(self.tab.current_url(), url)

    def test_blocking_navigation(self) -> None:
        for path in ("ok", "redirect", "child", "pass", "twice"):
            result = visit(self.tab, self.base + "/" + path, timeout=5)
            self.assertEqual(result.challenged, path in {"pass", "twice"})
            self.assertEqual(result.status_code, 200)
        self.assertIsNone(
            visit(self.tab, self.base + "/ok#part", timeout=4).status_code
        )
        for path in ("403", "other", "redirect404", "to-error", "jump", "to-jump"):
            with self.subTest(path=path), self.assertRaises(HTTPError):
                visit(self.tab, self.base + "/" + path, timeout=5)
        with self.assertRaises(ChallengeTimeout):
            visit(self.tab, self.base + "/hold", timeout=0.6)
        self.assertFalse(
            self.tab.page_events_enabled or self.tab.network_events_enabled
        )
        self.assertEqual(visit(self.tab, self.base + "/ok", timeout=4).status_code, 200)

    def test_blocking_interaction_and_status_opt_out(self) -> None:
        async def press_button(*_args: object, **_kwargs: object) -> None:
            button = await self.tab.impl.query("#continue", timeout=2)
            await button.click()

        with patch.object(
            self.tab.impl, CLICK_METHOD, side_effect=press_button
        ) as handler:
            with self.assertRaises(ChallengeTimeout):
                visit(self.tab, self.base + "/button", timeout=0.7, auto_click=False)
            handler.assert_not_called()
            result = visit(self.tab, self.base + "/button", timeout=5)
            self.assertEqual(
                result, NavigationResult(self.base + "/ok", 200, challenged=True)
            )
            handler.assert_awaited_once()
        result = visit(self.tab, self.base + "/404", timeout=5, raise_for_status=False)
        self.assertEqual(result, NavigationResult(self.base + "/404", 404))

    def test_threaded_tabs(self) -> None:
        self.tab.enable_network_events()
        other = self.browser.new_tab()
        with ThreadPoolExecutor(2) as workers:
            pending = workers.submit(visit, self.tab, self.base + "/image", timeout=9)
            try:
                self.assertTrue(self.requested.wait(3))
                with self.assertRaises(RuntimeError):
                    visit(self.tab, self.base + "/ok", timeout=2)
                fast = workers.submit(visit, other, self.base + "/ok", timeout=4)
                self.assertEqual(fast.result(5).status_code, 200)
                self.assertFalse(pending.done())
            finally:
                self.release.set()
            self.assertEqual(pending.result(5).status_code, 200)
        self.assertTrue(self.tab.network_events_enabled)
        self.assertFalse(self.tab.page_events_enabled)
        self.tab.disable_network_events()
