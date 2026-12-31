"""Public result and shared state for one navigation on an exclusively held tab."""

from __future__ import annotations

import asyncio
import logging
from contextlib import contextmanager
from dataclasses import dataclass
from math import ceil, isfinite
from threading import Lock
from typing import TYPE_CHECKING, cast
from urllib.parse import urlsplit

from pydoll import NetworkEvent, PageEvent, Response
from pydoll.exceptions import (
    NavigationError,
    TargetCrashed,
    WaitTimeout,
    WebSocketConnectionClosed,
)
from pydoll.protocol.inspector.events import InspectorEvent

if TYPE_CHECKING:
    from collections.abc import Generator

    from pydoll.protocol.network.events import ResponseReceivedEvent
    from pydoll.protocol.page.events import (
        DomContentEventFiredEvent,
        LoadEventFiredEvent,
    )
    from pydoll.protocol.page.methods import NavigateResult
    from pydoll.protocol.page.types import Frame

# PyDoll 3.0.1's Tab.on() annotation rejects callbacks typed with CDPEvent.
# See https://github.com/autoscrape-labs/pydoll/pull/494
type Event = dict[str, object]

_busy: set[int] = set()
_lock = Lock()
_log = logging.getLogger("pydoll_cloudflare")


class ChallengeTimeout(WaitTimeout):
    """The deadline expired while waiting for a challenge page to be replaced."""


@dataclass(frozen=True, slots=True)
class NavigationResult:
    """Report metadata for the checked HTTP document.

    Attributes:
        url: HTTP response URL or the current URL for a same-document navigation.
        status_code: HTTP status, or None if there was no new document.
        challenged: Whether a marked main document was seen during this call.
    """

    url: str
    status_code: int | None
    challenged: bool = False

    def raise_for_status(self) -> None:
        """Apply PyDoll's own HTTP error policy when a response exists."""
        if self.status_code is not None:
            Response(self.status_code, url=self.url).raise_for_status()


@contextmanager
def reserve(tab: object) -> Generator[None, None, None]:
    """Reserve one tab for the duration of a visit.

    Raises:
        RuntimeError: A navigation is already using this tab.
    """
    key = id(tab)
    with _lock:
        if key in _busy:
            msg = "Another navigation is using this tab"
            raise RuntimeError(msg)
        _busy.add(key)
    try:
        yield
    finally:
        with _lock:
            _busy.remove(key)


async def stop_tasks(*tasks: asyncio.Task[None] | None) -> None:
    """Cancel and drain all owned tasks, including any that already finished."""
    active = [task for task in tasks if task is not None]
    for task in active:
        task.cancel()
    await asyncio.gather(*active, return_exceptions=True)


class Navigation:
    """Match main-frame responses to the requested load and its replacements."""

    def __init__(self, url: str, timeout: float, ready_event: PageEvent) -> None:
        """Configure the response and readiness events for one visit.

        Raises:
            ValueError: The URL or timeout is invalid.
        """
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            msg = "An absolute HTTP(S) URL is required"
            raise ValueError(msg)
        if not isfinite(timeout) or timeout <= 0:
            msg = "timeout must be finite and positive"
            raise ValueError(msg)
        self.url = url
        # PyDoll expects integer command timeouts. The outer
        # asyncio.timeout still enforces the exact deadline.
        self.command_timeout = ceil(timeout)
        self.queue: asyncio.Queue[Event | asyncio.Task[None]] = asyncio.Queue()
        self.ready_event = ready_event
        self.events = (
            NetworkEvent.RESPONSE_RECEIVED,
            ready_event,
            InspectorEvent.TARGET_CRASHED,
            InspectorEvent.DETACHED,
        )
        self.frame = ""
        self.initial = ""
        self.loader = ""
        self.ready_at = -1.0
        self.response_at = -1.0
        self.challenged = False
        self.waiting_for_form = False
        self.result: NavigationResult | None = None

    def expired(self) -> WaitTimeout:
        """Classify a missed deadline.

        Returns:
            ChallengeTimeout if the latest response was a Challenge Page.
        """
        if self.challenged and self.result is None:
            return ChallengeTimeout(
                "No replacement document arrived before the challenge deadline"
            )
        if self.waiting_for_form:
            return WaitTimeout(
                "The Turnstile form did not become ready before the navigation deadline"
            )
        return WaitTimeout(
            "Document did not become ready before the navigation deadline"
        )

    def start(self, reply: NavigateResult) -> None:
        """Read the target frame and initial loader from Page.navigate.

        Raises:
            NavigationError: The browser rejected the navigation or began a download.
        """
        if error := reply.get("errorText"):
            raise NavigationError(self.url, error)
        if reply.get("isDownload"):
            raise NavigationError(self.url, "File download instead of a document")
        self.frame = reply["frameId"]
        self.initial = reply.get("loaderId", "")

    def record(self, event: Event) -> None:
        """Keep subresources out of the queue even while Page.navigate is pending."""
        # PyDoll also forwards events from attached child sessions.
        if "sessionId" in event:
            return
        if event["method"] == NetworkEvent.RESPONSE_RECEIVED:
            params = cast("ResponseReceivedEvent", event).get("params")
            if not params or params["type"] != "Document":
                return
        self.queue.put_nowait(event)

    def accept(self, event: Event) -> bool:
        """Apply a queued event to the current main document.

        Returns:
            Whether the current main document reached the configured load state.

        Raises:
            TargetCrashed: The renderer crashed.
            WebSocketConnectionClosed: The main session detached.
        """
        method = event["method"]
        if method == InspectorEvent.TARGET_CRASHED:
            raise TargetCrashed
        if method == InspectorEvent.DETACHED:
            raise WebSocketConnectionClosed
        if method == self.ready_event:
            ready = cast("DomContentEventFiredEvent | LoadEventFiredEvent", event).get(
                "params"
            )
            if ready:
                self.ready_at = max(self.ready_at, ready["timestamp"])
        elif method == NetworkEvent.RESPONSE_RECEIVED:
            p = cast("ResponseReceivedEvent", event).get("params")
            if not p or p.get("frameId") != self.frame or p["type"] != "Document":
                return False
            if (not self.loader and p["loaderId"] != self.initial) or (
                p["timestamp"] < self.response_at
            ):
                return False
            self.loader = p["loaderId"]
            self.response_at = p["timestamp"]
            doc = p["response"]
            if any(
                k.lower() == "cf-mitigated" and v == "challenge"
                for k, v in doc["headers"].items()
            ):
                if not self.challenged:
                    _log.info(
                        "Waiting for a new document after a Cloudflare Challenge Page."
                    )
                self.challenged = True
                self.result = None
            else:
                self.result = NavigationResult(
                    doc["url"], doc["status"], self.challenged
                )
        return self.ready_at >= self.response_at and bool(self.loader)

    def matches(self, frame: Frame) -> bool:
        """Compare a frame tree snapshot with the last response.

        Returns:
            Whether the frame and loader still match the response.

        Raises:
            NavigationError: The browser displayed an error page.
        """
        if frame["id"] != self.frame or frame["loaderId"] != self.loader:
            return False
        if frame.get("unreachableUrl"):
            raise NavigationError(self.url, "Browser error page")
        return True
