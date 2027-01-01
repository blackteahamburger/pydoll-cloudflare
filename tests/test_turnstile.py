"""Optional end-to-end tests with Cloudflare's documented dummy sitekeys."""

import os
import unittest
from typing import override

from pydoll.exceptions import HTTPError, WaitTimeout
from site_fixture import BINARY, AsyncBrowser, SyncBrowser, options, site

from pydoll_cloudflare import ChallengeTimeout, NavigationResult, navigate
from pydoll_cloudflare.sync import navigate as visit

ENABLED = BINARY and os.environ.get("PYDOLL_TEST_TURNSTILE") == "1"
REASON = (
    "set PYDOLL_TEST_BROWSER and PYDOLL_TEST_TURNSTILE=1 for the official test widgets"
)


@unittest.skipUnless(ENABLED, REASON)
class WidgetTests(unittest.IsolatedAsyncioTestCase):
    """Verify local page transitions driven by the official test widgets."""

    @override
    async def asyncSetUp(self) -> None:
        self.requests: list[str] = []
        self.base, *_ = self.enterContext(
            site(requests=self.requests, test_widget=True)
        )
        browser = await self.enterAsyncContext(
            AsyncBrowser(options=options(BINARY, test_widget=True))
        )
        self.tab = await browser.start()

    async def test_automatic_form_succeeds_without_click(self) -> None:
        url = self.base + "/automatic-form"
        result = await navigate(self.tab, url, timeout=20, auto_click=False)
        self.assertEqual(result, NavigationResult(url, 200, embedded_turnstile=True))
        self.assertEqual(await self.tab.title(), "Ready")
        self.assertEqual(self.requests, ["/automatic-form"])

    async def test_rejected_form_never_reports_success(self) -> None:
        with self.assertRaises(WaitTimeout) as raised:
            await navigate(self.tab, self.base + "/failed-form", timeout=6)
        self.assertNotIsInstance(raised.exception, ChallengeTimeout)
        await self.tab.wait_for_script("document.title === 'Rejected'", timeout=15)

    async def test_interactive_form_uses_one_navigation(self) -> None:
        url = self.base + "/interactive-form"
        with self.assertRaises(WaitTimeout) as raised:
            await navigate(self.tab, url, timeout=3, auto_click=False)
        self.assertNotIsInstance(raised.exception, ChallengeTimeout)
        self.requests.clear()
        result = await navigate(self.tab, url, timeout=20)
        self.assertEqual(result, NavigationResult(url, 200, embedded_turnstile=True))
        self.assertEqual(await self.tab.title(), "Ready")
        self.assertEqual(self.requests, ["/interactive-form"])

    async def test_interaction_and_passive_control(self) -> None:
        # With the forced-interaction key the page should stay put unaided.
        url = self.base + "/widget"
        with self.assertRaises(ChallengeTimeout):
            await navigate(self.tab, url, timeout=4, auto_click=False)
        self.assertEqual(self.requests, ["/widget"])
        self.requests.clear()
        result = await navigate(self.tab, url, timeout=20)
        self.assertEqual(
            result, NavigationResult(self.base + "/ok", 200, challenged=True)
        )
        self.assertEqual(self.requests, ["/widget", "/ok"])
        self.assertFalse(
            self.tab.network_events_enabled or self.tab.page_events_enabled
        )

    async def test_second_document_needs_interaction(self) -> None:
        result = await navigate(self.tab, self.base + "/chain", timeout=20)
        self.assertEqual(
            result, NavigationResult(self.base + "/ok", 200, challenged=True)
        )
        self.assertEqual(self.requests, ["/chain", "/widget", "/ok"])

    async def test_failed_widget_never_counts_as_navigation(self) -> None:
        with self.assertRaises(ChallengeTimeout):
            await navigate(self.tab, self.base + "/rejected", timeout=7)
        # The network callback can arrive after the local navigation deadline.
        await self.tab.wait_for_script("document.title === 'Rejected'", timeout=15)
        self.assertEqual(self.requests, ["/rejected"])
        self.assertFalse(
            self.tab.network_events_enabled or self.tab.page_events_enabled
        )

    async def test_automatic_and_unmarked_control(self) -> None:
        result = await navigate(
            self.tab, self.base + "/automatic", timeout=20, auto_click=False
        )
        self.assertEqual(
            result, NavigationResult(self.base + "/ok", 200, challenged=True)
        )
        self.requests.clear()
        result = await navigate(self.tab, self.base + "/embedded", timeout=20)
        self.assertEqual(
            result, NavigationResult(self.base + "/ok", 200, embedded_turnstile=True)
        )
        self.assertEqual(self.requests, ["/embedded", "/ok"])


@unittest.skipUnless(ENABLED, REASON)
class BlockingWidgetTests(unittest.TestCase):
    """Exercise the sync entry point with a late widget."""

    def test_blocking_interactive_form(self) -> None:
        base, *_ = self.enterContext(site(test_widget=True))
        url = base + "/interactive-form"
        with SyncBrowser(options=options(BINARY, test_widget=True)) as browser:
            tab = browser.start()
            result = visit(tab, url, timeout=20)
            self.assertEqual(
                result, NavigationResult(url, 200, embedded_turnstile=True)
            )
            self.assertEqual(tab.title(), "Ready")

    def test_late_interaction_then_http_error(self) -> None:
        requests: list[str] = []
        base, *_ = self.enterContext(site(requests=requests, test_widget=True))
        with SyncBrowser(options=options(BINARY, test_widget=True)) as browser:
            tab = browser.start()
            with self.assertRaises(HTTPError):
                visit(tab, base + "/widget404", timeout=20)
            self.assertEqual(requests, ["/widget404", "/404"])
            self.assertFalse(tab.network_events_enabled or tab.page_events_enabled)
