# pydoll-cloudflare

Navigate an existing PyDoll tab, wait for Cloudflare Challenge Pages or embedded
Turnstile forms, and check the final HTTP status. The caller owns the browser,
profile, tabs and any work on the loaded page.

## Installation

Requires Python 3.12 or later. Installing the release candidate also installs
a compatible version of [PyDoll](https://github.com/autoscrape-labs/pydoll)
(`>=3.0.1,<3.1`).

```sh
python -m pip install pydoll-cloudflare==0.1.0rc1
```

The import name is `pydoll_cloudflare`. To install from a local checkout,
run `python -m pip install .` in the project root. The checkout pins the
published `pydoll-python==3.0.1` because it uses private tab methods.
Embedded form handling and `turnstile_response_selector` require this checkout.
The published 0.1.0rc1 handles marked Challenge Pages only.

## Use an existing tab

The async entry point accepts a `pydoll.Tab`.

```python
from pydoll_cloudflare import navigate


async def fetch(tab, url):
    result = await navigate(tab, url, timeout=90)
    return result, await tab.page_source()
```

The blocking entry point accepts a `pydoll.sync.Tab` and runs the same operation
on PyDoll's own event loop.

```python
from pydoll_cloudflare.sync import navigate


def fetch(tab, url):
    result = navigate(tab, url, timeout=90)
    return result, tab.page_source()
```

Use automatic interaction only on pages you have permission to automate.
Pass `auto_click=False` to leave any interaction to the user or the page.
The [runnable example](https://github.com/blackteahamburger/pydoll-cloudflare/blob/main/examples/visit.py)
opens a visible browser by default and accepts `--no-auto-click` for this mode.
From a local checkout, pass each Chrome or Edge flag with `--browser-arg=FLAG`.
Keep the `=` before flags that start with a dash.

```sh
uv run examples/visit.py --browser-arg=--headless \
  --browser-arg=--window-size=1280,800 https://example.org
```

## Navigation behavior

`navigate(tab, url, *, timeout=60, raise_for_status=True, auto_click=True, turnstile_response_selector=None)`

- Supply an absolute HTTP(S) URL. Reserve the tab for this visit. Different
  tabs can navigate concurrently.
- The tab's PyDoll load setting determines readiness at the start of each visit.
  `COMPLETE` (the PyDoll default) waits for the window's `load` event.
  `INTERACTIVE` waits for `DOMContentLoaded`. The library never changes the setting.
- The initial navigation, widget lookup and any replacement documents share
  one positive, finite `timeout` in seconds. Cleanup may finish after that deadline.
- By default, PyDoll checks the final HTTP status. Set `raise_for_status=False`
  to inspect error responses and optionally call `result.raise_for_status()` later.

### Challenge Pages

A main document with the [Cloudflare response header](https://developers.cloudflare.com/cloudflare-challenges/challenge-types/challenge-pages/detect-response/)
`cf-mitigated: challenge` requires a replacement. At the configured load event,
PyDoll can look for a checkbox immediately. The visit continues until an
unmarked main document arrives, even if a click finishes earlier. Child frames
and subresource responses cannot mark the visit as challenged. Unmarked HTTP
errors go straight to the status check.

### Embedded forms

An ordinary HTTP 200 page can contain a Turnstile form. Both versions of
`navigate()` detect a single standard `.cf-turnstile` placeholder or
`input[name="cf-turnstile-response"]` at the tab's load event. A placeholder
can appear before its input. Pages without either marker incur no polling
delay. Automatic detection skips multiple widgets, custom field names and
[widgets configured](https://developers.cloudflare.com/turnstile/get-started/client-side-rendering/widget-configurations/)
to run only on submission or to omit the response field.

For a form inserted later, a custom field name or multiple forms, pass a CSS
selector for one required response input. The selector determines which
field must become nonempty. PyDoll 3.0.1 searches the whole page for a
checkbox, so the library never forwards this selector to its click handler.
The example accepts the same selector via `--turnstile-response-selector`.

```python
result = await navigate(
    tab,
    url,
    turnstile_response_selector='form#download input[name="cf-turnstile-response"]',
)
```

By default, PyDoll can try the checkbox once on an unambiguous widget.
When multiple widgets are present, the selector scopes the wait and PyDoll
leaves interaction to the page or the user. `auto_click=False` also keeps
both kinds of navigation passive. A populated field ends the wait immediately.
The value stays on the page. Only the [server's validation](https://developers.cloudflare.com/turnstile/get-started/server-side-validation/)
can confirm acceptance.

The library never submits a form or reloads a page. If a document is replaced
while waiting, the old tasks stop before the next interaction begins. All waits
share the original navigation deadline.

## Results and errors

`NavigationResult` is immutable. Its `url` and `status_code` describe the final
HTTP response. A same-document navigation such as a fragment change returns
the tab's current URL and `status_code=None`. By default it skips widget
detection. An explicit selector still waits in the existing document.
The `challenged` flag records whether any marked document appeared. It cannot
tell you whether a click occurred or an embedded form was present.

| Condition | Exception |
| --- | --- |
| A marked document still needs a replacement at the deadline | `ChallengeTimeout`, a subclass of PyDoll's `WaitTimeout` |
| Navigation, document loading or a form response takes too long | `WaitTimeout` |
| The final response fails the requested HTTP check | `HTTPError` |
| Navigation fails, the renderer crashes or the connection closes | PyDoll's `NavigationError`, `TargetCrashed` or `ConnectionException` |
| Invalid URL, timeout, load state or selector, including multiple matches | `ValueError` |
| Another visit is already using the same tab object | `RuntimeError` |

Cancellation propagates after cleanup. The library removes its own listeners,
stops its tasks, and restores the event domains it enabled. It leaves the tab
open. Wait for application-specific DOM changes separately. A future script
redirect can still happen after the function returns.

See [PyDoll compatibility and upstream work](https://github.com/blackteahamburger/pydoll-cloudflare/blob/main/docs/upstream.md)
for the 3.0.1 implementation, load settings and known issues.

## Tests

From the checkout, run the standard-library tests in an isolated environment.
The browser tests serve their own pages on the loopback interface. Run them
as a regular user with a path to Chrome or Edge.

```sh
uv sync --locked
.venv/bin/python -I -B -m unittest discover -s tests -v
export PYDOLL_TEST_BROWSER=/usr/bin/google-chrome-stable
.venv/bin/python -I -B -m unittest discover -s tests -v
```

The optional online suite loads [Cloudflare's official dummy widgets](https://developers.cloudflare.com/turnstile/troubleshooting/testing/)
on the same local server. It checks automatic, interactive and rejected widgets
on ordinary forms and marked documents. It also covers a second challenge,
a six-second delay before insertion and a final HTTP error. The tests use no
production keys.

```sh
PYDOLL_TEST_TURNSTILE=1 .venv/bin/python -I -B -m unittest discover -s tests -p test_turnstile.py -v
```

## Development

Run these checks from the project root. The lockfile pins the same Ruff and
Pyright versions for local checks and CI. The public API check uses
`--ignoreexternal` to check this package independently of PyDoll's types.

```sh
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked pyright src tests examples
uv run --locked pyright --verifytypes pydoll_cloudflare --ignoreexternal
uv build --no-sources
```

## License

Released under the [MIT License](https://github.com/blackteahamburger/pydoll-cloudflare/blob/main/LICENSE).
