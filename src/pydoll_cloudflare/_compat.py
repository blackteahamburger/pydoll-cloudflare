"""PyDoll 3.0.1 operations without public Tab equivalents."""

from __future__ import annotations

from typing import TYPE_CHECKING, TypeVar, cast

from pydoll import PageEvent

if TYPE_CHECKING:
    from collections.abc import Coroutine
    from typing import Any

    from pydoll import Tab
    from pydoll.sync import Tab as SyncTab

T = TypeVar("T")


def page_load_event(tab: Tab) -> PageEvent:
    """Read the tab's effective load event once, without changing its options.

    Returns:
        The event used by PyDoll to complete navigation.

    Raises:
        ValueError: PyDoll has no event for the configured page load state.
    """
    event = getattr(tab, "page_load_event", None)
    if isinstance(event, PageEvent):
        return event
    # PyDoll 3.0.1 resolves this on the owning browser in Tab._wait_page_load.
    state = tab._browser.options.page_load_state  # pyright: ignore[reportPrivateUsage]
    try:
        return tab._PAGE_LOAD_EVENT_MAP[state]  # pyright: ignore[reportPrivateUsage]
    except KeyError as exc:
        msg = f"Unsupported PyDoll page load state: {state}"
        raise ValueError(msg) from exc


async def watch_disconnect(tab: Tab) -> None:
    # PyDoll returns a connection error, including when the tab is already gone.
    raise await tab._connection_handler.wait_disconnected()  # pyright: ignore[reportPrivateUsage]


async def click_turnstile(tab: Tab, command_timeout: int) -> None:
    """Run PyDoll's existing handler on the loaded page without a second load."""
    # In 3.0.1 the required event argument is unused. The public context
    # manager listens for a future load and leaves the callback detached.
    await tab._handle_cloudflare_turnstile(  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType]
        {}, time_to_wait_captcha=command_timeout
    )


def run_sync(tab: SyncTab, operation: Coroutine[Any, Any, T]) -> T:
    """Run a coroutine on the event loop that owns the tab.

    Returns:
        The value returned by the coroutine.
    """
    return cast("T", tab._run(operation))  # pyright: ignore[reportPrivateUsage]
