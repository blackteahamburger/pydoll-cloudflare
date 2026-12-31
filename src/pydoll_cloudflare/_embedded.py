"""Inspect the current document without taking the form response out of the page."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING

from ._compat import click_turnstile
from ._core import stop_tasks

if TYPE_CHECKING:
    from pydoll import Tab

    from ._core import Navigation

_DEFAULT_FIELD = 'input[name="cf-turnstile-response"]'


async def _ready(tab: Tab, field: str, budget: int) -> None:
    condition = f"""(() => {{
        const fields = document.querySelectorAll({field});
        return fields.length === 1 && Boolean(fields[0].value);
    }})()"""
    await tab.wait_for_script(condition, timeout=budget)


async def handle_form(
    tab: Tab, nav: Navigation, selector: str | None, *, auto_click: bool
) -> None:
    """Watch one response field and stop looking for a checkbox once it is ready.

    Raises:
        ValueError: The explicit selector is invalid or matches the wrong elements.
    """
    field = json.dumps(selector or _DEFAULT_FIELD)
    # A placeholder can precede the generated hidden input. An explicit field
    # may appear later still. Only the state of the field crosses the CDP bridge.
    probe = f"""(() => {{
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

        // PyDoll cannot scope its click to a specific form.
        if (widgets.length > 1 || standard.length > 1 ||
            (standard.length && standard[0] !== fields[0]) ||
            (widgets.length && !widgets[0].contains(fields[0])))
            return 'passive';
        return standard.length || widgets.length ? 'click' : 'passive';
    }})()"""
    nav.waiting_for_form = True
    state = await tab.wait_for_script(probe, timeout=nav.command_timeout)
    if state == "invalid":
        msg = (
            "turnstile_response_selector must identify a single response field (input)"
        )
        raise ValueError(msg)
    if state in {"skip", "ready"}:
        return
    if not auto_click or state != "click":
        await _ready(tab, field, nav.command_timeout)
        return

    # PyDoll can finish without a click, or still be searching when the page
    # completes the widget itself. The field alone signals readiness.
    response = asyncio.create_task(_ready(tab, field, nav.command_timeout))
    click = asyncio.create_task(click_turnstile(tab, nav.command_timeout))
    try:
        await asyncio.wait((response, click), return_when=asyncio.FIRST_COMPLETED)
        if not response.done():
            click.result()
        await response
    finally:
        await stop_tasks(response, click)
