"""Listen to one tab until the current main document is ready."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from functools import partial
from http import HTTPStatus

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
from ._core import Navigation, NavigationResult, reserve, stop_tasks
from ._embedded import handle_form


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


async def _wait(
    tab: Tab,
    nav: Navigation,
    *,
    auto_click: bool,
    turnstile_response_selector: str | None,
) -> NavigationResult:
    # A fragment change has no new load event. An explicit selector still
    # applies to the current document without starting a second navigation.
    ready = not nav.initial
    if ready:
        nav.result = NavigationResult(await tab.current_url(), None)
        if turnstile_response_selector is None:
            return nav.result
        nav.loader = (await _frame(tab, nav))["loaderId"]

    disconnected = asyncio.create_task(watch_disconnect(tab))
    disconnected.add_done_callback(nav.queue.put_nowait)
    action: asyncio.Task[None] | None = None
    try:
        while True:
            if (
                ready
                and action is None
                and (nav.result is not None or auto_click)
                and nav.matches(await _frame(tab, nav))
            ):
                if (
                    nav.result is not None
                    and nav.result.status_code is not None
                    and nav.result.status_code >= HTTPStatus.BAD_REQUEST
                ):
                    return nav.result

                # A marked document must be replaced. A normal form can
                # become ready in place, without a second navigation.
                operation = (
                    click_turnstile(tab, nav.command_timeout)
                    if nav.result is None
                    else handle_form(
                        tab, nav, turnstile_response_selector, auto_click=auto_click
                    )
                )
                action = asyncio.create_task(operation)
                action.add_done_callback(nav.queue.put_nowait)

            event = await nav.queue.get()
            if isinstance(event, asyncio.Task):
                # A replaced document's completion may still be in the queue.
                if event is disconnected or event is action:
                    event.result()
                    if nav.result is not None and nav.matches(await _frame(tab, nav)):
                        return nav.result
                continue

            previous = nav.loader
            ready = nav.accept(event)
            if previous != nav.loader:
                await stop_tasks(action)
                action = None
                nav.waiting_for_form = False
    finally:
        await stop_tasks(action, disconnected)


async def navigate(
    tab: Tab,
    url: str,
    *,
    timeout: float = 60,  # ruff: ignore[async-function-with-timeout]
    raise_for_status: bool = True,
    auto_click: bool = True,
    turnstile_response_selector: str | None = None,
) -> NavigationResult:
    """Wait for the final document and any applicable Turnstile response.

    Args:
        tab: A PyDoll tab reserved for this operation.
        url: Absolute HTTP(S) address.
        timeout: Shared deadline in seconds for navigation and interaction.
        raise_for_status: Apply PyDoll's HTTP status check to the final response.
        auto_click: Let PyDoll try a checkbox on a marked document or a single
            embedded Turnstile widget. False keeps both waits passive.
        turnstile_response_selector: CSS selector for one required response input.
            By default, detect a single standard widget at document readiness.
            Provide a selector for a late input or a page with multiple forms.

    Returns:
        The final URL, HTTP status and whether a Challenge Page was seen.

    Raises:
        ValueError: A navigation argument is invalid or the selector is ambiguous.

    A timeout raises ChallengeTimeout while waiting for a replacement, or
    PyDoll's WaitTimeout otherwise. HTTP and navigation errors use PyDoll's
    exceptions. Cleanup can outlast the deadline.
    """
    if (
        turnstile_response_selector is not None
        and not turnstile_response_selector.strip()
    ):
        msg = "turnstile_response_selector cannot be empty"
        raise ValueError(msg)
    nav = Navigation(url, timeout, page_load_event(tab))
    async with AsyncExitStack() as stack:
        stack.enter_context(reserve(tab))
        try:
            async with asyncio.timeout(timeout):
                await _listen(tab, nav, stack)
                reply = await tab.execute_command(
                    PageCommands.navigate(url), timeout=nav.command_timeout
                )
                nav.start(reply["result"])
                result = await _wait(
                    tab,
                    nav,
                    auto_click=auto_click,
                    turnstile_response_selector=turnstile_response_selector,
                )
        except (TimeoutError, CommandExecutionTimeout) as exc:
            raise nav.expired() from exc
    if raise_for_status:
        result.raise_for_status()
    return result
