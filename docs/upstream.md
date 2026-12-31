# PyDoll compatibility

The checkout uses the published `pydoll-python==3.0.1`. This version provides
`TargetCrashed` and the private hooks used for navigation. Recheck
[`_compat.py`](../src/pydoll_cloudflare/_compat.py) before upgrading PyDoll.

## Which load event applies?

The library reads the tab's effective setting once per visit. PyDoll 3.0.1
only exposes this option on the browser. The adapter reads the
same [event map and setting as PyDoll](https://github.com/autoscrape-labs/pydoll/blob/3.0.1/pydoll/browser/tab.py#L2187-L2198)
through the tab, without mutating either. The default is `COMPLETE`.
`PageLoadState.LOADING` has no completion event in that map. The library
raises `ValueError` before registering any listeners.
[PyDoll PR #490](https://github.com/autoscrape-labs/pydoll/pull/490) proposes
a per-tab setting. The adapter uses only the released implementation.

The visit listens for `DOMContentLoaded` as well as the configured event.
For `INTERACTIVE` they are the same event, so the visit registers one listener.
For `COMPLETE`, an ordinary page can begin form handling early, and the
window's `load` event still gates the result. A replacement document resets
that wait. Challenge Pages and HTTP errors keep the configured timing.

## Why use CDP for the visit?

[Tab.go_to()](https://github.com/autoscrape-labs/pydoll/blob/3.0.1/pydoll/browser/tab.py#L914-L937)
consumes the result of `Page.navigate`. Using `Tab.execute_command()` directly
lets this library match the frame and loader IDs to the initial response, ignore
stale events, and handle a fragment change without waiting for a new load.
The library filters child sessions and subresources, compares event timestamps
and confirms the active loader with `Page.getFrameTree`. It checks HTTP status
with PyDoll's `Response.raise_for_status()`.

The caller should replace or recover a crashed tab before reuse. Direct CDP
navigation skips the recovery that `go_to()` runs for an already crashed renderer.
[ConnectionHandler.wait_disconnected()](https://github.com/autoscrape-labs/pydoll/blob/3.0.1/pydoll/connection/connection_handler.py#L150-L169)
provides a disconnect signal even when closing a tab sends no `Inspector.detached`.
The adapter awaits this signal on the tab's connection. This avoids polling
the frame tree while a user is interacting with a page.
[PyDoll PR #495](https://github.com/autoscrape-labs/pydoll/pull/495) proposes
`Tab.wait_disconnected()` so the adapter can wait without accessing the
private connection handler.

## What happens when the connection drops?

PyDoll 3.0.1 reconnects before sending a command. Even a cleanup command
such as `Page.disable` can try to reconnect to a closed tab and produce an
HTTP 500 from the browser's local debugging endpoint. The adapter disables
events on a live session. For a lost session, it clears only the visit's
entries in PyDoll's domain manager and the corresponding tab flags. If the
target still exists, PyDoll can restore the caller's own subscriptions on the
next connection.

Closing the last window can also end the browser process before
`Browser.stop()` runs. PyDoll 3.0.1 can log `Browser does not answer` even
when the process already exited with code zero. The library leaves browser
shutdown and logging to the caller.
[PyDoll PR #499](https://github.com/autoscrape-labs/pydoll/pull/499)
distinguishes a normal exit from a process that stops responding.

## Current-page interaction

[Tab.expect_cloudflare_turnstile()](https://github.com/autoscrape-labs/pydoll/blob/3.0.1/pydoll/browser/tab.py#L1871-L1907)
waits for a future load event. Its `time_to_wait_captcha` starts inside the
callback. In Chrome and Edge, entering the context after a local page had
loaded left it waiting until an external 350 ms timeout fired, even with a
50 ms widget budget. [Tab.on()](https://github.com/autoscrape-labs/pydoll/blob/3.0.1/pydoll/browser/tab.py#L2048-L2103)
starts an async callback in a separate task. In a cancellation test, that
callback continued after the tab had already been reused.

A marked Challenge Page needs a replacement main document. A form on an
unmarked page can become ready in the original document.

On PyDoll 3.0.1, the adapter calls the [current-page handler](https://github.com/autoscrape-labs/pydoll/blob/3.0.1/pydoll/browser/tab.py#L2311-L2342)
in a task owned by the visit. The handler can poll for a widget that appears
later. Its default five-second limit would miss the delayed test widget.
The adapter passes the navigation budget to PyDoll and the outer deadline
bounds the whole visit, including fractional seconds and repeated documents.

For embedded forms, the library waits for a nonempty response field with
`Tab.wait_for_script()`. It stops the checkbox search if the page fills the
field first. The current click handler searches the whole page and accepts no
selector. When several widgets are detected, `turnstile_response_selector`
limits the response wait and the library leaves the click to the user. Only
the field's readiness is returned from the page.

The 3.0.1 handler returns `None` both after a click and when nothing appears.
It also catches errors such as a lost connection or a renderer crash.
The library therefore observes document responses, disconnection and crash
events independently. The sync entry point uses `tab._run()` to stay on the
tab's loop. Use the async entry point when already running on that loop.

## Other issues reproduced in PyDoll 3.0.1

- With an explicit empty `--user-data-dir` and nonempty browser preferences,
  PyDoll [records a backup path](https://github.com/autoscrape-labs/pydoll/blob/3.0.1/pydoll/browser/chromium/base.py#L1318-L1336)
  before checking whether `Default/Preferences` exists. On exit it
  [tries to restore the missing backup](https://github.com/autoscrape-labs/pydoll/blob/3.0.1/pydoll/browser/chromium/base.py#L157-L171).
  Both Chrome and Edge raised `FileNotFoundError` before browser shutdown.
  Let PyDoll manage the temporary directory or use an initialized profile.
  [PyDoll PR #492](https://github.com/autoscrape-labs/pydoll/pull/492) addresses
  profile restoration during shutdown.
- Python 3.14 and 3.15 can report deprecation warnings from PyDoll's
  [Tab.on()](https://github.com/autoscrape-labs/pydoll/blob/3.0.1/pydoll/browser/tab.py#L2081-L2090)
  and [event dispatcher](https://github.com/autoscrape-labs/pydoll/blob/3.0.1/pydoll/connection/managers/events_manager.py#L209).
  [PyDoll PR #494](https://github.com/autoscrape-labs/pydoll/pull/494) updates
  the callback annotations and checks the listener's return value with
  `inspect.isawaitable`. In 3.0.1, `Tab.on()` declares a bare `dict` parameter
  for callbacks. Once the minimum supported PyDoll version includes this fix,
  revisit the [`Event` alias](../src/pydoll_cloudflare/_core.py) and remove
  the two `Tab.on()` Pyright suppressions in [navigation](../src/pydoll_cloudflare/_navigate.py)
  and the [browser tests](../tests/test_browser.py).
- Requiring Python 3.12 or newer avoids the cancellation race described in
  [PyDoll PR #493](https://github.com/autoscrape-labs/pydoll/pull/493).
  Earlier versions of `asyncio.wait_for()` could return a CDP reply even when
  the caller cancelled the operation in the same event loop iteration.
