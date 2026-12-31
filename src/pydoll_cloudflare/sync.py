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
    """Run pydoll_cloudflare.navigate on a pydoll.sync.Tab.

    Returns:
        The same NavigationResult as the asynchronous entry point.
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
