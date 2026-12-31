"""Inspect the current document without taking the form response out of the page."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING

from ._compat import click_turnstile, require_connection
from ._core import logger, stop_tasks

if TYPE_CHECKING:
    from pydoll import Tab

    from ._core import Navigation

_DEFAULT_FIELD = 'input[name="cf-turnstile-response"]'


async def handle_form(
    tab: Tab, nav: Navigation, selector: str | None, *, auto_click: bool
) -> None:
    """Check the DOM early without shortening the tab's configured load wait."""
    # A placeholder can precede the generated hidden input. An explicit field
    # may appear later still. Only the state of the field crosses the CDP bridge.
    probe = f"""(waiting => {{
        const selector = {json.dumps(selector)};
        const widgets = document.querySelectorAll('.cf-turnstile');
        const settings = widgets[0]?.dataset;
        if (!selector && (widgets.length > 1 ||
            settings?.responseField === 'false' || settings?.execution === 'execute' ||
            (settings?.responseFieldName &&
             settings.responseFieldName !== 'cf-turnstile-response'))) return 'skip';

        const standard = document.querySelectorAll('{_DEFAULT_FIELD}');
        let fields = standard;
        if (selector) {{
            try {{ fields = document.querySelectorAll(selector); }}
            catch {{ return 'invalid'; }}
        }}
        if (fields.length > 1) return selector ? 'invalid' : 'skip';
        if (!fields.length) return !selector && !widgets.length ? 'skip' : false;
        if (!fields[0].matches('input')) return 'invalid';
        if (fields[0].value) return 'ready';
        if (waiting) return false;

        // PyDoll cannot scope its click to a specific form.
        if (widgets.length > 1 || standard.length > 1 ||
            (standard.length && standard[0] !== fields[0]) ||
            (widgets.length && !widgets[0].contains(fields[0])))
            return 'passive';
        return standard.length || widgets.length ? 'click' : 'passive';
    }})"""

    if not nav.loaded.is_set():
        logger.debug("Checking for an embedded Turnstile form at DOMContentLoaded.")
        found = await _check(tab, nav, probe, auto_click=auto_click)
        if found and nav.loaded.is_set():
            return
        # A form can appear or reset between DOMContentLoaded and window.load.
        # Recheck at load, but never start a second interaction in this document.
        auto_click = auto_click and not found
        await nav.loaded.wait()
    await _check(tab, nav, probe, auto_click=auto_click)


async def _check(tab: Tab, nav: Navigation, probe: str, *, auto_click: bool) -> bool:
    """Watch the form until a response arrives or automatic detection no longer applies.

    Returns:
        Whether the initial probe found an applicable form.
    """
    nav.waiting_for_form = True
    state = await _state(tab, f"{probe}(false)", nav.command_timeout)
    # A replacement can cancel this task before the response arrives.
    found = state != "skip"
    nav.embedded_turnstile |= found
    if not found:
        logger.debug("No eligible embedded Turnstile form found.")
    elif state == "ready":
        logger.debug("Embedded Turnstile response is already populated.")
    else:
        # The page can remove a form or add a second one while loading. Apply
        # the same eligibility rules throughout the wait, including selectors.
        condition = f"{probe}(true)"
        if auto_click and state == "click":
            logger.debug("Embedded Turnstile form detected.")
            result = await _interact(tab, condition, nav.command_timeout)
        else:
            logger.debug("Waiting for an embedded Turnstile response without clicking.")
            result = await _state(tab, condition, nav.command_timeout)
        if result == "skip":
            logger.debug("The embedded Turnstile form is no longer eligible.")
        else:
            logger.debug("Embedded Turnstile response is ready.")
    nav.waiting_for_form = False
    return found


async def _state(tab: Tab, script: str, budget: int) -> str:
    require_connection(tab)
    state = await tab.wait_for_script(script, timeout=budget)
    if state == "invalid":
        msg = (
            "turnstile_response_selector must identify a single response field (input)"
        )
        raise ValueError(msg)
    return state


async def _interact(tab: Tab, condition: str, budget: int) -> str:
    # PyDoll can finish without a click, or still be searching when the page
    # completes the widget itself. The field alone signals readiness.
    response = asyncio.create_task(_state(tab, condition, budget))
    click = asyncio.create_task(click_turnstile(tab, budget))
    try:
        await asyncio.wait((response, click), return_when=asyncio.FIRST_COMPLETED)
        if not response.done():
            click.result()
        return await response
    finally:
        await stop_tasks(response, click)
