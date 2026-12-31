"""Keep access to PyDoll 3.0.1 internals in one place."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from pydoll.exceptions import ConnectionException, WebSocketConnectionClosed
from pydoll.protocol.network.methods import NetworkMethod
from pydoll.protocol.page.methods import PageMethod

from ._core import logger

if TYPE_CHECKING:
    from collections.abc import Coroutine
    from typing import Any, Literal

    from pydoll import PageEvent, Tab
    from pydoll.sync import Tab as SyncTab


def page_load_event(tab: Tab) -> PageEvent:
    """Read the tab's effective load event once, without changing its options.

    Returns:
        The event used by PyDoll to complete navigation.

    Raises:
        ValueError: PyDoll has no event for the configured page load state.
    """
    # PyDoll 3.0.1 resolves this on the owning browser in Tab._wait_page_load.
    state = tab._browser.options.page_load_state  # pyright: ignore[reportPrivateUsage]
    try:
        return tab._PAGE_LOAD_EVENT_MAP[state]  # pyright: ignore[reportPrivateUsage]
    except KeyError as exc:
        msg = f"Unsupported PyDoll page load state: {state}"
        raise ValueError(msg) from exc


def require_connection(tab: Tab) -> None:
    """Reject queued work from a closed session before PyDoll can reconnect.

    Raises:
        WebSocketConnectionClosed: The socket or the reader has stopped.
    """
    if not tab._connection_handler._is_connection_healthy():  # pyright: ignore[reportPrivateUsage]
        raise WebSocketConnectionClosed


async def watch_disconnect(tab: Tab) -> None:
    # The connection returns its terminal exception even if it already closed.
    raise await tab._connection_handler.wait_disconnected()  # pyright: ignore[reportPrivateUsage]


async def disable_events(tab: Tab, domain: Literal["Page", "Network"]) -> None:
    """Release a domain enabled by this visit without reopening a lost session."""
    try:
        require_connection(tab)
        if domain == "Page":
            await tab.disable_page_events()
        else:
            await tab.disable_network_events()
    except ConnectionException:
        # The socket can also close while the disable command is in flight.
        pass
    else:
        return

    # A new CDP session starts with every domain off. PyDoll 3.0.1 remembers
    # enables for reconnection separately from the tab's public flags.
    domains = tab._connection_handler._domains_manager  # pyright: ignore[reportPrivateUsage]
    if domain == "Page":
        domains.forget(PageMethod.ENABLE)
        tab._page_events_enabled = False  # pyright: ignore[reportPrivateUsage]
    else:
        domains.forget(NetworkMethod.ENABLE)
        tab._network_events_enabled = False  # pyright: ignore[reportPrivateUsage]


async def click_turnstile(tab: Tab, command_timeout: int) -> None:
    """Run PyDoll's existing handler on the current document."""
    # In 3.0.1 the required event argument is unused. The public context
    # manager listens for a future load and leaves the callback detached.
    require_connection(tab)
    logger.debug("Starting PyDoll's checkbox handler.")
    await tab._handle_cloudflare_turnstile(  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType]
        {}, time_to_wait_captcha=command_timeout
    )
    logger.debug("PyDoll's checkbox handler returned.")


def run_sync[T](tab: SyncTab, operation: Coroutine[Any, Any, T]) -> T:
    """Run a coroutine on the event loop that owns the tab.

    Returns:
        The value returned by the coroutine.
    """
    return cast("T", tab._run(operation))  # pyright: ignore[reportPrivateUsage]
