# PyDoll compatibility

The package supports `pydoll-python>=3.0.1,<3.1` and has been tested against
3.0.1. Version 3.0.0 lacks `TargetCrashed`. Recheck the private API calls in
[`_compat.py`](../src/pydoll_cloudflare/_compat.py) before widening the range.

## API selection

The adapter selects each operation independently. A checkout containing only
one of the upstream changes can use that API immediately. The released
3.0.1 dependency still works without local patches.

| Operation | Preferred public API | PyDoll 3.0.1 fallback |
| --- | --- | --- |
| Resolve the load event | `tab.page_load_event` | Read the tab's existing event map and the browser setting |
| Observe connection loss | `await tab.wait_disconnected()` | Await the same signal on the tab's connection |
| Interact with the loaded page | `await tab.click_cloudflare_turnstile(timeout=...)` | Call the existing private handler with its unused event argument |
| Run on the sync tab's loop | `pydoll.sync.run_sync(operation)` | `tab._run(operation)` |

These public interfaces are being tested together on a local PyDoll branch.
Their availability in a published release has not been assumed.

## Which load event applies?

The library captures the event once for each navigation. It first checks for
`tab.page_load_event`, proposed in [PyDoll PR #490](https://github.com/autoscrape-labs/pydoll/pull/490).
With that API, `tab.page_load_state` follows the browser's current setting by
default. An explicit override affects one tab. Setting it to `None` restores
inheritance. The same behavior applies to the sync API.

PyDoll 3.0.1 only exposes the option on the browser. The adapter reads the
same [event map and setting as PyDoll](https://github.com/autoscrape-labs/pydoll/blob/3.0.1/pydoll/browser/tab.py#L2187-L2198)
through the tab, without mutating either. The default is `COMPLETE`.
`PageLoadState.LOADING` has no completion event in that map. The library
raises `ValueError` before registering any listeners.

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

## Current-page interaction

[Tab.expect_cloudflare_turnstile()](https://github.com/autoscrape-labs/pydoll/blob/3.0.1/pydoll/browser/tab.py#L1871-L1907)
waits for a future load event. Its `time_to_wait_captcha` starts inside the
callback. In Chrome and Edge, entering the context after a local page had
loaded left it waiting until an external 350 ms timeout fired, even with a
50 ms widget budget. [Tab.on()](https://github.com/autoscrape-labs/pydoll/blob/3.0.1/pydoll/browser/tab.py#L2048-L2103)
starts an async callback in a separate task. In a cancellation test, that
callback continued after the tab had already been reused.

The public current-page action starts immediately. It finishes when the
browser click completes and raises `WaitTimeout` if the control is unavailable.
A new main document without the challenge marker is still required before
navigation can succeed.

On PyDoll 3.0.1, the adapter calls the [current-page handler](https://github.com/autoscrape-labs/pydoll/blob/3.0.1/pydoll/browser/tab.py#L2311-L2342)
in a task owned by the visit. The handler can poll for a widget that appears
later. Its default five-second limit would miss the delayed test widget.
The adapter passes the navigation budget to PyDoll and the outer deadline
bounds the whole visit, including fractional seconds and repeated documents.

The 3.0.1 handler returns `None` both after a click and when nothing appears.
It also catches errors such as a lost connection or a renderer crash.
The library therefore observes document responses, disconnection and crash
events independently. The sync entry point also uses the same loop as the
tab. Use the async entry point when already running on that loop.

## Other issues reproduced in PyDoll 3.0.1

- With an explicit empty `--user-data-dir` and nonempty browser preferences,
  PyDoll [records a backup path](https://github.com/autoscrape-labs/pydoll/blob/3.0.1/pydoll/browser/chromium/base.py#L1318-L1336)
  before checking whether `Default/Preferences` exists. On exit it
  [tries to restore the missing backup](https://github.com/autoscrape-labs/pydoll/blob/3.0.1/pydoll/browser/chromium/base.py#L157-L171).
  Both Chrome and Edge raised `FileNotFoundError` before browser shutdown.
  Let PyDoll manage the temporary directory or use an initialized profile.
  Browser startup and shutdown remain the caller's responsibility.
- Python 3.14 and 3.15 can report deprecation warnings from PyDoll's
  [Tab.on()](https://github.com/autoscrape-labs/pydoll/blob/3.0.1/pydoll/browser/tab.py#L2081-L2090)
  and [event dispatcher](https://github.com/autoscrape-labs/pydoll/blob/3.0.1/pydoll/connection/managers/events_manager.py#L209).
  Those call sites use `asyncio.iscoroutinefunction`. The local dispatcher
  calls the listener once and uses `inspect.isawaitable` on its return value.
  This also covers asynchronous callable objects and regular functions
  that return a coroutine. The sync API rejects asynchronous callbacks.
