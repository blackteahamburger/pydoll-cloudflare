"""Visit supplied public URLs in one tab and print the observed result."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from contextlib import suppress
from typing import cast
from urllib.parse import urlsplit

from pydoll import Chrome, ChromiumOptions, Edge
from pydoll.exceptions import ConnectionException, PydollException

from pydoll_cloudflare import ChallengeTimeout, navigate


async def main() -> int:
    """Visit the requested URLs in order.

    Returns:
        Zero if each document was loaded successfully, one otherwise.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("urls", nargs="+")
    parser.add_argument("--browser", choices=["chrome", "edge"], default="chrome")
    parser.add_argument("--binary")
    parser.add_argument(
        "--browser-arg",
        action="append",
        default=[],
        metavar="ARG",
        help="Pass a browser flag, e.g. --browser-arg=--headless (repeatable).",
    )
    parser.add_argument("--timeout", type=float, default=120)
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Show navigation and form diagnostics on stderr.",
    )
    parser.add_argument(
        "--keep-open",
        action="store_true",
        help="Wait for Enter after the last URL if the tab is still connected.",
    )
    parser.add_argument(
        "--no-auto-click",
        dest="auto_click",
        action="store_false",
        help="Wait for the user or the page to complete any interaction",
    )
    parser.add_argument(
        "--turnstile-response-selector",
        metavar="CSS",
        help="Wait for this Turnstile response input on each loaded page.",
    )
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.WARNING,
        format=("%(asctime)s " if args.debug else "") + logging.BASIC_FORMAT,
    )
    logging.getLogger("pydoll_cloudflare").setLevel(
        logging.DEBUG if args.debug else logging.INFO
    )
    options = ChromiumOptions()
    if args.binary:
        options.binary_location = args.binary
    options.block_popups = True
    options.block_notifications = True
    options.password_manager_enabled = False
    engine = Edge if args.browser == "edge" else Chrome
    failed = False
    async with engine(options=options) as browser:
        # PyDoll adds its own default arguments when creating the browser.
        for arg in cast("list[str]", args.browser_arg):
            if arg not in options.arguments:
                options.add_argument(arg)
        tab = await browser.start()
        for url in cast("list[str]", args.urls):
            host = urlsplit(url).hostname
            print(f"Opening {host}", flush=True)
            try:
                result = await navigate(
                    tab,
                    url,
                    timeout=args.timeout,
                    auto_click=args.auto_click,
                    turnstile_response_selector=args.turnstile_response_selector,
                )
                print(
                    result.status_code,
                    await tab.title(),
                    f"challenged={result.challenged}",
                    f"embedded_turnstile={result.embedded_turnstile}",
                    sep="  ",
                    flush=True,
                )
            except ChallengeTimeout:
                print(f"{host}  challenge still pending", file=sys.stderr)
                failed = True
            except ConnectionException as exc:
                print(f"{host}  {type(exc).__name__}: {exc}", file=sys.stderr)
                return 1
            except (PydollException, ValueError) as exc:
                print(f"{host}  {type(exc).__name__}", file=sys.stderr)
                failed = True
        if args.keep_open:
            with suppress(EOFError):
                await asyncio.to_thread(input, "Press Enter to close the browser.")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
