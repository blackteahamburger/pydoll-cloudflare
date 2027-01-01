"""Blocking navigation using the event loop of a caller-owned PyDoll tab."""

from pydoll.sync import Tab

from . import ChallengeTimeout, NavigationResult
from . import navigate as _navigate
from ._compat import run_sync

__all__ = ["ChallengeTimeout", "NavigationResult", "navigate"]


def navigate(
    tab: Tab,
    url: str,
    *,
    timeout: float = 60,
    raise_for_status: bool = True,
    auto_click: bool = True,
    turnstile_response_selector: str | None = None,
) -> NavigationResult:
    """Wait for the final document and any applicable Turnstile response.

    This blocking entry point runs on the tab's event loop and propagates
    the same errors as pydoll_cloudflare.navigate, including ChallengeTimeout
    for a pending Challenge Page and WaitTimeout for other missed deadlines.

    Args:
        tab: A pydoll.sync.Tab reserved for this operation.
        url: Absolute HTTP(S) address.
        timeout: Positive, finite seconds shared by navigation and interaction.
        raise_for_status: Apply PyDoll's HTTP status check to the final response.
        auto_click: Let PyDoll try a checkbox on a marked document or a single
            embedded Turnstile widget. False keeps both waits passive.
        turnstile_response_selector: CSS selector for one required response
            input. It scopes the wait only. With None, detect a single
            standard widget automatically.

    Returns:
        The final URL and HTTP status, plus independent flags for Challenge
        Pages and embedded Turnstile forms seen during this visit.
    """
    return run_sync(
        tab,
        _navigate(
            tab.impl,
            url,
            timeout=timeout,
            raise_for_status=raise_for_status,
            auto_click=auto_click,
            turnstile_response_selector=turnstile_response_selector,
        ),
    )
