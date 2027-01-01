"""Public result and shared state for one navigation on an exclusively held tab."""

from __future__ import annotations

import asyncio
import logging
from contextlib import contextmanager
from dataclasses import dataclass
from http import HTTPStatus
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
logger = logging.getLogger("pydoll_cloudflare")


class ChallengeTimeout(WaitTimeout):
    """The deadline expired while waiting for a challenge page to be replaced."""


@dataclass(frozen=True, slots=True)
class NavigationResult:
    """Describe the final document and forms observed during a single visit.

    Both flags record observations across document replacements. Neither
    confirms a click or server-side acceptance.

    Attributes:
        url: HTTP response URL or the current URL for a same-document navigation.
        status_code: HTTP status, or None if there was no new document.
        challenged: Whether a marked main document was seen during this call.
        embedded_turnstile: Whether an eligible embedded Turnstile form was
            detected during this call, even if its response was already present.
    """

    url: str
    status_code: int | None
    challenged: bool = False
    embedded_turnstile: bool = False

    def raise_for_status(self) -> None:
        """Raise PyDoll's HTTPError for a status outside the range 200 to 399.

        A same-document navigation has no new status and passes this check.
        """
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


async def stop_tasks(*tasks: asyncio.Task[object] | None) -> None:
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
        super().__init__()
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
            *{PageEvent.DOM_CONTENT_EVENT_FIRED, ready_event},
            InspectorEvent.TARGET_CRASHED,
            InspectorEvent.DETACHED,
        )
        self.frame = ""
        self.initial = ""
        self.loader = ""
        self.loaded = asyncio.Event()
        self.dom_at = -1.0
        self.ready_at = -1.0
        self.response_at = -1.0
        self.challenged = False
        self.embedded_turnstile = False
        self.waiting_for_form = False
        self.result: NavigationResult | None = None

    @property
    def http_error(self) -> bool:
        """Whether the current document should go straight to the HTTP check."""
        return (
            self.result is not None
            and self.result.status_code is not None
            and self.result.status_code >= HTTPStatus.BAD_REQUEST
        )

    def expired(self) -> WaitTimeout:
        """Classify a missed deadline.

        Returns:
            ChallengeTimeout for a pending Challenge Page, or WaitTimeout
            for a document or form that did not become ready.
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

    def _accept_document(self, event: Event) -> bool:
        params = cast("ResponseReceivedEvent", event).get("params")
        if (
            not params
            or params["type"] != "Document"
            or params.get("frameId") != self.frame
        ):
            return False
        if (not self.loader and params["loaderId"] != self.initial) or (
            params["timestamp"] < self.response_at
        ):
            return False
        if self.loader != params["loaderId"]:
            self.loaded.clear()
        self.loader = params["loaderId"]
        self.response_at = params["timestamp"]
        doc = params["response"]
        if any(
            k.lower() == "cf-mitigated" and v == "challenge"
            for k, v in doc["headers"].items()
        ):
            if not self.challenged:
                logger.info(
                    "Waiting for a new document after a Cloudflare Challenge Page."
                )
            self.challenged = True
            self.result = None
        else:
            self.result = NavigationResult(doc["url"], doc["status"], self.challenged)
        return True

    def accept(self, event: Event) -> bool:
        """Apply a queued event to the current main document.

        Returns:
            Whether the current document can start its handler. Embedded forms
            can start at DOMContentLoaded, before the configured load event.

        Raises:
            TargetCrashed: The renderer crashed.
            WebSocketConnectionClosed: The main session detached.
        """
        method = event["method"]
        if method == InspectorEvent.TARGET_CRASHED:
            raise TargetCrashed
        if method == InspectorEvent.DETACHED:
            raise WebSocketConnectionClosed
        if method in {PageEvent.DOM_CONTENT_EVENT_FIRED, self.ready_event}:
            ready = cast("DomContentEventFiredEvent | LoadEventFiredEvent", event).get(
                "params"
            )
            if ready:
                self.dom_at = max(self.dom_at, ready["timestamp"])
                if method == self.ready_event:
                    self.ready_at = max(self.ready_at, ready["timestamp"])
        elif method == NetworkEvent.RESPONSE_RECEIVED and not self._accept_document(
            event
        ):
            return False
        if not self.loader:
            return False
        if self.ready_at >= self.response_at:
            if not self.loaded.is_set():
                logger.debug("Document reached %s.", self.ready_event.value)
                self.loaded.set()
            return True
        return (
            self.dom_at >= self.response_at
            and self.result is not None
            and not self.http_error
        )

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
