"""Listen to one tab until the current main document is ready."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from functools import partial

from pydoll import Tab
from pydoll.commands import PageCommands
from pydoll.exceptions import (
    CommandExecutionTimeout,
    ConnectionException,
    ProtocolException,
    TargetCrashed,
)
from pydoll.protocol.page.types import Frame

from ._compat import click_turnstile, page_load_event, watch_disconnect
from ._core import Navigation, NavigationResult, reserve


async def _disable(
    disable: Callable[[], Awaitable[object]],
    _exc_type: object,
    error: BaseException | None,
    _tb: object,
) -> None:
    # Preserve the original error if cleanup itself times out.
    try:
        await disable()
    except (ConnectionException, TargetCrashed):
        # A closed target no longer has event domains to restore.
        pass
    except ProtocolException as exc:
        if error is None:
            raise
        error.add_note(f"Failed to restore a PyDoll event domain: {exc}")


async def _listen(tab: Tab, nav: Navigation, stack: AsyncExitStack) -> None:
    # CDP can accept an enable command before its reply is cancelled.
    if not tab.page_events_enabled:
        stack.push_async_exit(partial(_disable, tab.disable_page_events))
        await tab.enable_page_events()
    if not tab.network_events_enabled:
        stack.push_async_exit(partial(_disable, tab.disable_network_events))
        await tab.enable_network_events()
    for event in nav.events:
        # PyDoll 3.0.1 uses a bare dict in the callback type (PyDoll PR #494).
        ident = await tab.on(event, nav.record)  # pyright: ignore[reportUnknownMemberType]
        stack.push_async_callback(tab.remove_callback, ident)


async def _frame(tab: Tab, nav: Navigation) -> Frame:
    tree = await tab.execute_command(
        PageCommands.get_frame_tree(), timeout=nav.command_timeout
    )
    return tree["result"]["frameTree"]["frame"]


async def _stop(*tasks: asyncio.Task[None] | None) -> None:
    active = [task for task in tasks if task is not None]
    for task in active:
        task.cancel()
    await asyncio.gather(*active, return_exceptions=True)


async def _wait(tab: Tab, nav: Navigation, *, auto_click: bool) -> NavigationResult:
    disconnected = asyncio.create_task(watch_disconnect(tab))
    disconnected.add_done_callback(nav.queue.put_nowait)
    action: asyncio.Task[None] | None = None
    try:
        while True:
            event = await nav.queue.get()
            if isinstance(event, asyncio.Task):
                # A replaced document's completion may still be in the queue.
                if event is disconnected or event is action:
                    event.result()
                continue

            previous = nav.loader
            ready = nav.accept(event)
            if previous != nav.loader:
                await _stop(action)
                action = None
            if not ready:
                continue
            if nav.result is None and (not auto_click or action is not None):
                continue
            if not nav.matches(await _frame(tab, nav)):
                continue
            if nav.result is not None:
                return nav.result

            # Keep the task even after completion to handle each document once.
            action = asyncio.create_task(click_turnstile(tab, nav.command_timeout))
            action.add_done_callback(nav.queue.put_nowait)
    finally:
        await _stop(action, disconnected)


async def navigate(
    tab: Tab,
    url: str,
    *,
    timeout: float = 60,  # ruff: ignore[async-function-with-timeout]
    raise_for_status: bool = True,
    auto_click: bool = True,
) -> NavigationResult:
    """Wait for the final unmarked main document at the tab's PyDoll load state.

    Args:
        tab: A PyDoll tab reserved for this operation.
        url: Absolute HTTP(S) address.
        timeout: Shared deadline in seconds for navigation and interaction.
        raise_for_status: Apply PyDoll's HTTP status check to the final response.
        auto_click: Start PyDoll's handler once per ready, marked main document.
            Set to False to leave interaction to the user or the page.

    Returns:
        The final URL, HTTP status and whether a Challenge Page was seen.

    Invalid arguments raise ValueError. A timeout raises ChallengeTimeout while
    waiting for a replacement, or PyDoll's WaitTimeout otherwise. HTTP and
    navigation errors use PyDoll's exceptions. Cleanup can outlast the deadline.
    """
    nav = Navigation(url, timeout, page_load_event(tab))
    async with AsyncExitStack() as stack:
        stack.enter_context(reserve(tab))
        try:
            async with asyncio.timeout(timeout):
                await _listen(tab, nav, stack)
                reply = await tab.execute_command(
                    PageCommands.navigate(url), timeout=nav.command_timeout
                )
                if not nav.start(reply["result"]):
                    return NavigationResult(await tab.current_url(), None)
                result = await _wait(tab, nav, auto_click=auto_click)
        except (TimeoutError, CommandExecutionTimeout) as exc:
            raise nav.expired() from exc
    if raise_for_status:
        result.raise_for_status()
    return result
