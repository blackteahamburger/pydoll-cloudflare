"""Deterministic CDP ordering, error policy and cancellation tests."""

from __future__ import annotations

import asyncio
import inspect
import unittest
from typing import TYPE_CHECKING, cast, override
from unittest.mock import MagicMock, patch

from pydoll import NetworkEvent, PageEvent, Response, Tab
from pydoll.constants import PageLoadState
from pydoll.exceptions import (
    CommandExecutionTimeout,
    HTTPError,
    NavigationError,
    TargetCrashed,
    WaitTimeout,
    WebSocketConnectionClosed,
)
from pydoll.protocol.inspector.events import InspectorEvent

from pydoll_cloudflare import ChallengeTimeout, NavigationResult, navigate
from pydoll_cloudflare._compat import page_load_event, run_sync
from pydoll_cloudflare._core import Navigation
from pydoll_cloudflare.sync import navigate as sync_navigate

if TYPE_CHECKING:
    from collections.abc import Callable

    from pydoll.protocol.page.methods import NavigateResult
    from pydoll.protocol.page.types import Frame

    from pydoll_cloudflare._core import Event

URL = "https://example.invalid/"


def _mock_tab(*, page: bool = True, network: bool = True) -> MagicMock:
    tab = MagicMock(
        spec=Tab,
        _browser=MagicMock(),
        _connection_handler=MagicMock(),
        _PAGE_LOAD_EVENT_MAP=Tab._PAGE_LOAD_EVENT_MAP,  # pyright: ignore[reportPrivateUsage]
        page_events_enabled=page,
        network_events_enabled=network,
    )
    tab._browser.options.page_load_state = PageLoadState.INTERACTIVE
    tab.wait_for_script.return_value = "skip"
    tab.on.side_effect = range(1, 9)
    tab._connection_handler.wait_disconnected = asyncio.Event().wait
    return tab


def _document(
    loader: str = "one",
    t: float = 10,
    status: int = 200,
    headers: dict[str, str] | None = None,
    frame: str = "root",
    kind: str = "Document",
) -> Event:
    return {
        "method": NetworkEvent.RESPONSE_RECEIVED,
        "params": {
            "timestamp": t,
            "loaderId": loader,
            "frameId": frame,
            "type": kind,
            "response": {
                "status": status,
                "headers": headers or {},
                "url": URL + loader,
            },
        },
    }


def _snapshot(loader: str, **extra: str) -> Frame:
    return cast("Frame", {"id": "root", "loaderId": loader, **extra})


def _dom(t: float) -> Event:
    return {"method": PageEvent.DOM_CONTENT_EVENT_FIRED, "params": {"timestamp": t}}


def _load(t: float) -> Event:
    return {"method": PageEvent.LOAD_EVENT_FIRED, "params": {"timestamp": t}}


class StateTests(unittest.TestCase):
    """Match response metadata and readiness across document changes."""

    @override
    def setUp(self) -> None:
        self.n = Navigation(URL, 4, PageEvent.DOM_CONTENT_EVENT_FIRED)
        self.n.start({"frameId": "root", "loaderId": "one"})

    def test_ignore_stale_and_child_requests(self) -> None:
        for event in (
            _document(loader="older"),
            _document(frame="other"),
            _document(kind="Fetch"),
            _dom(5),
            _document(),
        ):
            self.assertFalse(self.n.accept(event))
        self.assertTrue(self.n.accept(_dom(11)))
        self.assertFalse(self.n.matches(_snapshot("other")))
        self.assertTrue(self.n.matches(_snapshot("one")))
        self.assertEqual(self.n.result, NavigationResult(URL + "one", 200))

    def test_early_readiness(self) -> None:
        self.assertFalse(self.n.accept(_dom(11)))
        self.assertTrue(self.n.accept(_document()))

    def test_load_milestones_follow_the_current_document(self) -> None:
        nav = Navigation(URL, 4, PageEvent.LOAD_EVENT_FIRED)
        nav.start({"frameId": "root", "loaderId": "one"})
        self.assertFalse(nav.accept(_load(9)))
        self.assertFalse(nav.accept(_dom(11)))
        self.assertTrue(nav.accept(_document()))
        self.assertFalse(nav.loaded.is_set())
        self.assertTrue(nav.accept(_load(12)))
        self.assertTrue(nav.loaded.is_set())
        self.assertFalse(nav.accept(_document("two", 13)))
        self.assertFalse(nav.loaded.is_set())
        self.assertFalse(nav.accept(_load(12)))
        self.assertTrue(nav.accept(_load(14)))  # Missing DOMContentLoaded.
        self.assertTrue(nav.loaded.is_set())

    def test_only_successful_unmarked_pages_start_early(self) -> None:
        for headers in ({"cf-mitigated": "challenge"}, {}):
            nav = Navigation(URL, 4, PageEvent.LOAD_EVENT_FIRED)
            nav.start({"frameId": "root", "loaderId": "one"})
            self.assertFalse(nav.accept(_document(status=403, headers=headers)))
            self.assertFalse(nav.accept(_dom(11)))
            self.assertFalse(nav.loaded.is_set())
            self.assertTrue(nav.accept(_load(12)))
            self.assertTrue(nav.loaded.is_set())

    def test_challenge_replacement(self) -> None:
        held = {"CF-MitIgAtEd": "challenge"}
        for event in (
            _document(headers=held),
            _dom(11),
            _document("two", 12, 403, held),
            _dom(13),
        ):
            self.assertEqual(
                self.n.accept(event),
                event["method"] == PageEvent.DOM_CONTENT_EVENT_FIRED,
            )
            self.assertIsNone(self.n.result)
        self.assertIsInstance(self.n.expired(), ChallengeTimeout)
        self.assertFalse(self.n.accept(_document("three", 14, 503)))
        self.assertNotIsInstance(self.n.expired(), ChallengeTimeout)
        self.assertFalse(self.n.accept(_document("two", 12, 403, held)))
        self.assertTrue(self.n.accept(_dom(15)))
        self.assertTrue(self.n.matches(_snapshot("three")))
        self.assertEqual(
            self.n.result, NavigationResult(URL + "three", 503, challenged=True)
        )
        with self.assertRaises(HTTPError):
            cast("NavigationResult", self.n.result).raise_for_status()

    def test_bad_status_uses_pydoll(self) -> None:
        with patch.object(Response, "raise_for_status", autospec=True) as check:
            NavigationResult(URL, 418).raise_for_status()
            check.assert_called_once()
            called = check.call_args.args[0]
            self.assertEqual((called.url, called.status_code), (URL, 418))
            NavigationResult(URL, None).raise_for_status()
            check.assert_called_once()

    def test_unreachable_document(self) -> None:
        self.n.accept(_document())
        with self.assertRaises(NavigationError):
            self.n.matches(_snapshot("one", unreachableUrl=URL))

    def test_irrelevant_or_missing_event_data(self) -> None:
        self.n.record(_document(kind="Fetch"))
        self.n.record({"method": NetworkEvent.RESPONSE_RECEIVED})
        for method in (
            PageEvent.DOM_CONTENT_EVENT_FIRED,
            InspectorEvent.TARGET_CRASHED,
            InspectorEvent.DETACHED,
        ):
            self.n.record({"method": method, "sessionId": "child"})
        self.n.record({**_document(), "sessionId": "child"})
        self.assertTrue(self.n.queue.empty())
        self.assertFalse(self.n.accept({"method": PageEvent.DOM_CONTENT_EVENT_FIRED}))
        self.assertFalse(self.n.accept({"method": PageEvent.LOAD_EVENT_FIRED}))

    def test_navigation_errors(self) -> None:
        for error in ({"isDownload": True}, {"errorText": "cancelled"}):
            with self.subTest(error=error), self.assertRaises(NavigationError):
                self.n.start(cast("NavigateResult", error))
        self.n.start({"frameId": "root"})
        self.assertEqual(self.n.initial, "")

    def test_renderer_signals(self) -> None:
        with self.assertRaises(TargetCrashed):
            self.n.accept({"method": InspectorEvent.TARGET_CRASHED})
        with self.assertRaises(WebSocketConnectionClosed):
            self.n.accept({"method": InspectorEvent.DETACHED})

    def test_invalid_arguments(self) -> None:
        for value in (-1, 0, float("nan"), float("inf")):
            with self.subTest(timeout=value), self.assertRaises(ValueError):
                Navigation(URL, value, PageEvent.LOAD_EVENT_FIRED)
        for url in ("about:blank", "/relative", "http:///"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                Navigation(url, 4, PageEvent.LOAD_EVENT_FIRED)

    def test_sync_runner_uses_the_owning_tab(self) -> None:
        tab = MagicMock()
        tab._run.side_effect = asyncio.run
        self.assertEqual(run_sync(tab, asyncio.sleep(0, result="ready")), "ready")
        tab._run.assert_called_once()

    def test_same_options_for_both_entry_points(self) -> None:
        async_args = inspect.signature(navigate)
        sync_args = inspect.signature(sync_navigate)
        self.assertEqual(
            list(async_args.parameters.values())[1:],
            list(sync_args.parameters.values())[1:],
        )
        self.assertEqual(async_args.return_annotation, sync_args.return_annotation)


class CleanupTests(unittest.IsolatedAsyncioTestCase):
    """Keep caller-owned state intact on all exit paths."""

    async def test_empty_selector_fails_before_navigation(self) -> None:
        tab = _mock_tab()
        for selector in ("", "  "):
            with self.assertRaisesRegex(ValueError, "turnstile_response_selector"):
                await navigate(tab, URL, turnstile_response_selector=selector)
        tab.on.assert_not_called()
        tab.execute_command.assert_not_called()

    async def test_unsupported_browser_load_state(self) -> None:
        tab = _mock_tab()
        tab._browser.options.page_load_state = PageLoadState.LOADING
        with self.assertRaisesRegex(ValueError, "Unsupported PyDoll"):
            await navigate(tab, URL)
        tab.on.assert_not_called()

    async def test_cancel_during_event_domain_setup(self) -> None:
        # The browser can enable a domain before the command acknowledgement.
        tab = _mock_tab(page=False, network=False)
        pending = asyncio.Event()

        async def enable() -> None:
            pending.set()
            await asyncio.Event().wait()

        tab.enable_network_events = enable
        job = asyncio.create_task(navigate(tab, URL))
        await asyncio.wait_for(pending.wait(), 1)
        job.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await job
        tab.disable_network_events.assert_awaited_once()
        tab.disable_page_events.assert_awaited_once()
        tab.on.assert_not_called()

    async def test_partial_registration_cleanup(self) -> None:
        tab = _mock_tab(page=False, network=False)
        tab.on.side_effect = [17, RuntimeError("listener error")]
        with self.assertRaisesRegex(RuntimeError, "listener error"):
            await navigate(tab, URL)
        tab.remove_callback.assert_awaited_once_with(17)
        tab.disable_network_events.assert_awaited_once()
        tab.disable_page_events.assert_awaited_once()

    async def test_cancel_pending_command_retains_cancellation(self) -> None:
        tab = _mock_tab(network=False)
        tab.disable_network_events.side_effect = CommandExecutionTimeout()
        started = asyncio.Event()

        async def hold(*_args: object, **_kwargs: object) -> None:
            started.set()
            await asyncio.Event().wait()

        tab.execute_command = hold
        task = asyncio.create_task(navigate(tab, URL))
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError) as caught:
            await task
        self.assertIn("restore", caught.exception.__notes__[0])
        self.assertEqual(tab.remove_callback.await_count, 4)
        tab.disable_network_events.assert_awaited_once()
        tab.disable_page_events.assert_not_called()

    async def test_cleanup_after_success(self) -> None:
        tab = _mock_tab(network=False)
        tab.disable_network_events.side_effect = [
            WebSocketConnectionClosed(),
            CommandExecutionTimeout(),
        ]
        tab.execute_command.return_value = {"result": {"frameId": "root"}}
        tab.current_url.return_value = URL
        self.assertEqual(await navigate(tab, URL), NavigationResult(URL, None))
        with self.assertRaises(CommandExecutionTimeout):
            await navigate(tab, URL)
        self.assertEqual(tab.remove_callback.await_count, 8)

    async def test_crash_during_cleanup_keeps_the_original_disconnect(self) -> None:
        tab = _mock_tab(page=False, network=False)
        lost = WebSocketConnectionClosed("Lost the page")
        tab.execute_command.side_effect = lost
        tab.disable_network_events.side_effect = TargetCrashed()
        with self.assertRaises(WebSocketConnectionClosed) as caught:
            await navigate(tab, URL)
        self.assertIs(caught.exception, lost)
        tab.disable_page_events.assert_awaited_once()
        self.assertEqual(tab.remove_callback.await_count, 4)

    async def test_detached_session_forgets_only_owned_domains(self) -> None:
        for page, network in ((True, False), (False, True), (False, False)):
            with self.subTest(page=page, network=network):
                tab = _mock_tab(page=page, network=network)
                connection = tab._connection_handler
                connection._is_connection_healthy.return_value = False
                tab.execute_command.side_effect = WebSocketConnectionClosed()
                with self.assertRaises(WebSocketConnectionClosed):
                    await navigate(tab, URL)
                tab.disable_page_events.assert_not_awaited()
                tab.disable_network_events.assert_not_awaited()
                self.assertEqual(tab.remove_callback.await_count, 4)
                forgotten = connection._domains_manager.forget.call_args_list
                methods = [c.args[0] for c in forgotten]
                self.assertEqual("Page.enable" in methods, not page)
                self.assertEqual("Network.enable" in methods, not network)

    async def test_ordinary_wait_timeout(self) -> None:
        tab = _mock_tab()
        tab.execute_command.return_value = {
            "result": {"frameId": "root", "loaderId": "one"}
        }
        with self.assertRaises(WaitTimeout) as raised:
            await navigate(tab, URL, timeout=0.1)
        self.assertNotIsInstance(raised.exception, ChallengeTimeout)
        self.assertEqual(tab.remove_callback.await_count, 4)


class _InteractionCase(unittest.IsolatedAsyncioTestCase):
    """Drive real navigation logic with ordered and deliberately stale CDP events."""

    @override
    def setUp(self) -> None:
        self.tab = _mock_tab()
        self.handlers: dict[str, Callable[[Event], None]] = {}
        self.tab.on.side_effect = self.on
        self.tab.remove_callback.side_effect = self.handlers.pop
        self.tab.execute_command.side_effect = self.execute
        self.frame = "one"
        self.first = _document(headers={"cf-mitigated": "challenge"})
        self.visits = 0
        self.addCleanup(self.assert_clean)

    def assert_clean(self) -> None:
        self.assertEqual(self.handlers, {})
        self.assertLessEqual(self.visits, 1)

    def on(self, method: str, callback: Callable[[Event], None]) -> str:
        self.handlers[method] = callback
        return method

    def emit(self, event: Event) -> None:
        self.handlers[cast("str", event["method"])](event)

    def execute(self, command: dict[str, object], *, timeout: int) -> dict[str, object]:
        self.assertGreaterEqual(timeout, 1)
        if command["method"] == "Page.navigate":
            self.visits += 1
            self.emit(self.first)
            self.emit(_dom(11))
            return {"result": {"frameId": "root", "loaderId": "one"}}
        self.assertEqual(command["method"], "Page.getFrameTree")
        frame = {"id": "root", "loaderId": self.frame}
        return {"result": {"frameTree": {"frame": frame}}}


class FormTests(_InteractionCase):
    """Check cleanup and timeout handling when a document stays in place."""

    @override
    def setUp(self) -> None:
        super().setUp()
        self.first = _document()
        self.tab.wait_for_script.side_effect = self.probe
        self.response = asyncio.Event()
        self.waiting = asyncio.Event()
        self.drained = asyncio.Event()
        self.clicking = asyncio.Event()
        self.stopped = asyncio.Event()

    async def probe(self, _script: str, **options: int) -> str:
        self.assertGreaterEqual(options["timeout"], 1)
        if self.tab.wait_for_script.await_count == 1:
            return "click"
        self.waiting.set()
        try:
            await self.response.wait()
            return "ready"
        finally:
            self.drained.set()

    async def hold_click(self, *_args: object, **_kwargs: object) -> None:
        self.clicking.set()
        try:
            await asyncio.Event().wait()
        finally:
            self.stopped.set()

    async def test_click_completion_does_not_complete_form(self) -> None:
        with self.assertRaisesRegex(WaitTimeout, "form") as error:
            await navigate(self.tab, URL, timeout=0.1)
        self.assertNotIsInstance(error.exception, ChallengeTimeout)
        self.tab._handle_cloudflare_turnstile.assert_awaited_once()
        self.assertTrue(self.drained.is_set())

    async def test_already_populated_form_counts_without_interaction(self) -> None:
        self.tab.wait_for_script.side_effect = ["ready"]
        result = await navigate(self.tab, URL, timeout=1)
        self.assertEqual(
            result, NavigationResult(URL + "one", 200, embedded_turnstile=True)
        )
        self.tab._handle_cloudflare_turnstile.assert_not_called()

    async def test_passive_selector_counts_without_interaction(self) -> None:
        self.tab.wait_for_script.side_effect = ["passive", "ready"]
        result = await navigate(
            self.tab, URL, timeout=1, turnstile_response_selector="#form input"
        )
        self.assertEqual(
            result, NavigationResult(URL + "one", 200, embedded_turnstile=True)
        )
        self.tab._handle_cloudflare_turnstile.assert_not_called()

    async def test_load_does_not_repeat_or_finish_a_pending_action(self) -> None:
        self.tab._browser.options.page_load_state = PageLoadState.COMPLETE
        self.tab._handle_cloudflare_turnstile.side_effect = self.hold_click
        job = asyncio.create_task(navigate(self.tab, URL, timeout=2))
        await asyncio.wait_for(self.clicking.wait(), 1)
        self.emit(_dom(11))
        self.emit(_load(12))
        self.emit(_load(12))
        await asyncio.sleep(0)
        self.assertFalse(job.done())
        self.response.set()
        self.assertEqual(
            await job, NavigationResult(URL + "one", 200, embedded_turnstile=True)
        )
        self.assertTrue(self.stopped.is_set())
        self.tab._handle_cloudflare_turnstile.assert_awaited_once()

    async def test_form_ready_before_load_can_still_time_out_on_document(self) -> None:
        self.tab._browser.options.page_load_state = PageLoadState.COMPLETE
        self.tab.wait_for_script.side_effect = ["ready"]
        with (
            self.assertLogs("pydoll_cloudflare", "DEBUG") as logs,
            self.assertRaisesRegex(WaitTimeout, "Document"),
        ):
            await navigate(self.tab, URL, timeout=0.15)
        output = " ".join(logs.output)
        self.assertIn("DOMContentLoaded", output)
        self.assertIn("already populated", output)
        self.assertIn("Document did not become ready", output)
        self.tab._handle_cloudflare_turnstile.assert_not_called()
        self.assertEqual(self.tab.remove_callback.await_count, 5)

    async def test_replacement_cancels_an_early_form_and_requires_its_own_load(
        self,
    ) -> None:
        self.tab._browser.options.page_load_state = PageLoadState.COMPLETE
        self.tab._handle_cloudflare_turnstile.side_effect = self.hold_click
        job = asyncio.create_task(navigate(self.tab, URL, timeout=2))
        await asyncio.wait_for(self.clicking.wait(), 1)
        self.frame = "two"
        self.emit(_document("two", 13))
        self.emit(_load(12))
        await asyncio.wait_for(self.stopped.wait(), 1)
        self.assertFalse(job.done())
        self.tab.wait_for_script.side_effect = ["skip"]
        self.emit(_load(14))
        self.assertEqual(
            await job, NavigationResult(URL + "two", 200, embedded_turnstile=True)
        )
        self.assertTrue(self.drained.is_set())
        self.tab._handle_cloudflare_turnstile.assert_awaited_once()

    async def test_debug_records_attempt_and_response_without_page_data(self) -> None:
        self.response.set()
        with self.assertLogs("pydoll_cloudflare", "DEBUG") as logs:
            await navigate(self.tab, URL, turnstile_response_selector="#private")
        output = " ".join(logs.output)
        self.assertIn("Starting PyDoll's checkbox handler", output)
        self.assertIn("response is ready", output)
        self.assertNotIn("#private", output)
        self.assertNotIn(URL, output)
        self.assertNotIn("clicked", output)

    async def test_passive_form_still_waits_for_a_response(self) -> None:
        job = asyncio.create_task(navigate(self.tab, URL, auto_click=False, timeout=2))
        await asyncio.wait_for(self.waiting.wait(), 1)
        self.assertFalse(job.done())
        self.response.set()
        self.assertEqual(
            await job, NavigationResult(URL + "one", 200, embedded_turnstile=True)
        )
        self.tab._handle_cloudflare_turnstile.assert_not_called()

    async def test_response_stops_pending_checkbox_search(self) -> None:
        self.tab._handle_cloudflare_turnstile.side_effect = self.hold_click
        job = asyncio.create_task(navigate(self.tab, URL, timeout=2))
        await asyncio.wait_for(self.clicking.wait(), 1)
        self.emit(_dom(12))
        self.response.set()
        self.assertEqual(
            await job, NavigationResult(URL + "one", 200, embedded_turnstile=True)
        )
        self.assertTrue(self.stopped.is_set())
        self.tab._handle_cloudflare_turnstile.assert_awaited_once()

    async def test_form_cancellation_keeps_exclusive_access_until_cleanup(self) -> None:
        self.tab._handle_cloudflare_turnstile.side_effect = self.hold_click
        job = asyncio.create_task(navigate(self.tab, URL, timeout=2))
        await asyncio.wait_for(self.clicking.wait(), 1)
        with self.assertRaisesRegex(RuntimeError, "using this tab"):
            await navigate(self.tab, URL)
        job.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await job
        self.assertTrue(self.drained.is_set() and self.stopped.is_set())

    async def test_disconnect_while_waiting_for_a_form(self) -> None:
        async def disconnect() -> WebSocketConnectionClosed:
            await self.clicking.wait()
            return WebSocketConnectionClosed()

        self.tab._connection_handler.wait_disconnected = disconnect
        self.tab._handle_cloudflare_turnstile.side_effect = self.hold_click
        with self.assertRaises(WebSocketConnectionClosed):
            await navigate(self.tab, URL, timeout=1)
        self.assertTrue(self.drained.is_set() and self.stopped.is_set())

    async def test_failed_click_cancels_response_wait(self) -> None:
        handler = self.tab._handle_cloudflare_turnstile
        handler.side_effect = RuntimeError("handler failed")
        with self.assertRaisesRegex(RuntimeError, "handler failed"):
            await navigate(self.tab, URL, timeout=1)
        handler.assert_awaited_once_with({}, time_to_wait_captcha=1)
        self.assertTrue(self.drained.is_set())

    async def test_marked_page_replaced_by_an_embedded_form(self) -> None:
        self.first = _document(headers={"cf-mitigated": "challenge"})

        def replace(*_args: object, **_kwargs: object) -> None:
            if self.frame == "one":
                self.frame = "two"
                self.emit(_document("two", 12))
                self.emit(_dom(13))
            else:
                self.response.set()

        self.tab._handle_cloudflare_turnstile.side_effect = replace
        result = await navigate(self.tab, URL, timeout=1)
        self.assertEqual(
            result,
            NavigationResult(
                URL + "two", 200, challenged=True, embedded_turnstile=True
            ),
        )
        self.assertEqual(self.tab._handle_cloudflare_turnstile.await_count, 2)


class InteractionTests(_InteractionCase):
    """Check handler lifetimes and the configured load event."""

    def test_load_event_follows_the_browser_setting_for_each_visit(self) -> None:
        self.assertEqual(page_load_event(self.tab), PageEvent.DOM_CONTENT_EVENT_FIRED)
        self.tab._browser.options.page_load_state = PageLoadState.COMPLETE
        self.assertEqual(page_load_event(self.tab), PageEvent.LOAD_EVENT_FIRED)
        self.assertEqual(
            self.tab._browser.options.page_load_state, PageLoadState.COMPLETE
        )

    async def test_disconnect_with_load_events_already_queued(self) -> None:
        # Both events can precede the disconnect notification in the queue.
        self.first = _document()
        self.tab._connection_handler._is_connection_healthy.return_value = False
        with self.assertRaises(WebSocketConnectionClosed):
            await navigate(self.tab, URL, timeout=1)
        self.tab.execute_command.assert_awaited_once()
        self.tab.wait_for_script.assert_not_awaited()

    async def test_disconnect_after_frame_lookup_skips_the_form_probe(self) -> None:
        self.first = _document()

        def reply(command: dict[str, object], *, timeout: int) -> dict[str, object]:
            result = self.execute(command, timeout=timeout)
            if command["method"] == "Page.getFrameTree":
                self.tab._connection_handler._is_connection_healthy.return_value = False
            return result

        self.tab.execute_command.side_effect = reply
        with self.assertRaises(WebSocketConnectionClosed):
            await navigate(self.tab, URL, timeout=1)
        self.tab.wait_for_script.assert_not_awaited()

    async def test_same_document_lookup_after_disconnect(self) -> None:
        self.tab.execute_command.side_effect = None
        self.tab.execute_command.return_value = {"result": {"frameId": "root"}}
        self.tab._connection_handler._is_connection_healthy.return_value = False
        with self.assertRaises(WebSocketConnectionClosed):
            await navigate(self.tab, URL, timeout=1)
        self.tab.current_url.assert_not_awaited()

    async def test_interactive_document_is_ready_without_window_load(self) -> None:
        self.first = _document()
        result = await navigate(self.tab, URL, timeout=1)
        self.assertEqual(result, NavigationResult(URL + "one", 200))
        self.assertFalse(result.embedded_turnstile)

    async def test_replacement_drains_previous_handler(self) -> None:
        stopped = asyncio.Event()

        async def interact(*_args: object, **_kwargs: object) -> None:
            if self.frame == "one":
                self.frame = "two"
                self.emit(_document("two", 12, 403, {"Cf-Mitigated": "challenge"}))
                self.emit(_dom(13))
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError as exc:
                    await asyncio.sleep(0)
                    stopped.set()
                    msg = "late failure in the replaced document"
                    raise RuntimeError(msg) from exc
            self.assertTrue(stopped.is_set())
            self.frame = "three"
            self.emit(_document("three", 14))
            self.emit(_dom(15))

        handler = self.tab._handle_cloudflare_turnstile
        handler.side_effect = interact
        result = await navigate(self.tab, URL, timeout=1)
        self.assertEqual(result, NavigationResult(URL + "three", 200, challenged=True))
        self.assertEqual(handler.await_count, 2)

    async def test_completed_handler_does_not_run_again_on_duplicate_events(
        self,
    ) -> None:
        def repeat(*_args: object, **_kwargs: object) -> None:
            self.emit(_dom(11))
            self.emit(self.first)
            asyncio.get_running_loop().call_soon(self.emit, _dom(11))

        handler = self.tab._handle_cloudflare_turnstile
        handler.side_effect = repeat
        with self.assertRaises(ChallengeTimeout):
            await navigate(self.tab, URL, timeout=0.1)
        handler.assert_awaited_once()

    async def test_longer_visit_does_not_inherit_a_five_second_widget_limit(
        self,
    ) -> None:
        def interact(_event: object, *, time_to_wait_captcha: float) -> None:
            self.assertEqual(time_to_wait_captcha, 20)
            self.frame = "two"
            self.emit(_document("two", 12))
            self.emit(_dom(13))

        self.tab._handle_cloudflare_turnstile.side_effect = interact
        result = await navigate(self.tab, URL, timeout=20)
        self.assertEqual(result, NavigationResult(URL + "two", 200, challenged=True))
        self.tab._handle_cloudflare_turnstile.assert_awaited_once()

    async def test_form_selector_is_never_forwarded_to_the_page_handler(self) -> None:
        def replace(_event: object, *, time_to_wait_captcha: float) -> None:
            self.assertEqual(time_to_wait_captcha, 2)
            self.frame = "two"
            self.emit(_document("two", 12))
            self.emit(_dom(13))

        handler = self.tab._handle_cloudflare_turnstile
        handler.side_effect = replace
        self.tab.wait_for_script.return_value = "ready"
        result = await navigate(
            self.tab, URL, timeout=2, turnstile_response_selector="#form input"
        )
        self.assertEqual(
            result,
            NavigationResult(
                URL + "two", 200, challenged=True, embedded_turnstile=True
            ),
        )
        handler.assert_awaited_once_with({}, time_to_wait_captcha=2)
        self.assertIn("#form input", self.tab.wait_for_script.await_args.args[0])

    async def test_failed_interaction_is_not_silently_retried(self) -> None:
        self.tab._handle_cloudflare_turnstile.side_effect = RuntimeError("bad handler")
        with self.assertRaisesRegex(RuntimeError, "bad handler"):
            await navigate(self.tab, URL, timeout=1)
        self.tab._handle_cloudflare_turnstile.assert_awaited_once()

    async def test_stale_document_before_action(self) -> None:
        self.frame = "newer"
        with self.assertRaises(ChallengeTimeout):
            await navigate(self.tab, URL, timeout=0.1)
        self.tab._handle_cloudflare_turnstile.assert_not_called()

    async def test_early_load_is_superseded_before_frame_check(self) -> None:
        self.first = _document()
        self.frame = "newer"
        with self.assertRaises(WaitTimeout) as caught:
            await navigate(self.tab, URL, timeout=0.1)
        self.assertNotIsInstance(caught.exception, ChallengeTimeout)
        self.tab._handle_cloudflare_turnstile.assert_not_called()

    async def test_connection_loss_during_interaction(self) -> None:
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def disconnect() -> WebSocketConnectionClosed:
            await started.wait()
            return WebSocketConnectionClosed()

        async def hold(*_args: object, **_kwargs: object) -> None:
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        self.tab._connection_handler.wait_disconnected = disconnect
        self.tab._handle_cloudflare_turnstile.side_effect = hold
        with self.assertRaises(WebSocketConnectionClosed):
            await navigate(self.tab, URL, timeout=1)
        self.assertTrue(stopped.is_set())

    async def test_expiration_while_interacting(self) -> None:
        stopped = asyncio.Event()

        async def hold(*_args: object, **_kwargs: object) -> None:
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        self.tab._handle_cloudflare_turnstile.side_effect = hold
        with self.assertRaises(ChallengeTimeout):
            await navigate(self.tab, URL, timeout=0.1)
        self.assertTrue(stopped.is_set())

    async def test_passive_mode_never_starts_handler(self) -> None:
        with self.assertRaises(ChallengeTimeout):
            await navigate(self.tab, URL, timeout=0.1, auto_click=False)
        self.tab._handle_cloudflare_turnstile.assert_not_called()

    async def test_cancel_while_interacting(self) -> None:
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def hold(*_args: object, **_kwargs: object) -> None:
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                stopped.set()

        self.tab._handle_cloudflare_turnstile.side_effect = hold
        job = asyncio.create_task(navigate(self.tab, URL, timeout=4))
        await asyncio.wait_for(started.wait(), 1)
        job.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await job
        self.assertTrue(stopped.is_set())
