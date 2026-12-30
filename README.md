# pydoll-cloudflare

Navigate an existing PyDoll tab, wait for a Cloudflare Challenge Page to be
replaced, and check the final HTTP status. The caller owns the browser, profile,
tabs and any work on the loaded page.

## Installation

Requires Python 3.12 or later. Installing the release candidate also installs
a compatible version of [PyDoll](https://github.com/autoscrape-labs/pydoll)
(`>=3.0.1,<3.1`).

```sh
python -m pip install pydoll-cloudflare==0.1.0rc1
```

The import name is `pydoll_cloudflare`. To install from a local checkout,
run `python -m pip install .` in the project root.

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

`navigate(tab, url, *, timeout=60, raise_for_status=True, auto_click=True)`

- Supply an absolute HTTP(S) URL. Reserve the tab for this visit. Different
  tabs can navigate concurrently.
- The tab's PyDoll load setting determines readiness at the start of each visit.
  `COMPLETE` (the PyDoll default) waits for the window's `load` event.
  `INTERACTIVE` waits for `DOMContentLoaded`. The library never changes the setting.
- The initial navigation, widget lookup and any replacement documents share
  one positive, finite `timeout` in seconds. Cleanup may finish after that deadline.
- By default, PyDoll checks the final HTTP status. Set `raise_for_status=False`
  to inspect error responses and optionally call `result.raise_for_status()` later.

Only a main document with the [Cloudflare response header](https://developers.cloudflare.com/cloudflare-challenges/challenge-types/challenge-pages/detect-response/)
`cf-mitigated: challenge` triggers the challenge flow. An ordinary 403, a child
frame, a fetch request or an embedded form on an unmarked page cannot trigger
the handler.

When a marked document is ready, PyDoll starts looking for a checkbox immediately.
One handler runs per marked document. If the page navigates, the old handler is
cancelled and drained before the next one can start. The library never reloads
a document to trigger interaction. A completed click still requires a new,
unmarked document before the visit can succeed.

## Results and errors

`NavigationResult` is immutable. Its `url` and `status_code` describe the final
HTTP response. A same-document navigation such as a fragment change returns
the tab's current URL and `status_code=None`. The `challenged` flag records
whether any marked document appeared. It cannot tell you whether a click occurred.

| Condition | Exception |
| --- | --- |
| A marked document still needs a replacement at the deadline | `ChallengeTimeout`, a subclass of PyDoll's `WaitTimeout` |
| The navigation or an unmarked document takes too long | `WaitTimeout` |
| The final response fails the requested HTTP check | `HTTPError` |
| Navigation fails, the renderer crashes or the connection closes | PyDoll's `NavigationError`, `TargetCrashed` or `ConnectionException` |
| Invalid URL, timeout or unsupported load state | `ValueError` |
| Another visit is already using the same tab object | `RuntimeError` |

Cancellation propagates after cleanup. The library removes its own listeners,
stops its tasks, and restores the event domains it enabled. It leaves the tab
open. Wait for application-specific DOM changes separately. A future script
redirect can still happen after the function returns.

See [PyDoll compatibility and upstream work](https://github.com/blackteahamburger/pydoll-cloudflare/blob/main/docs/upstream.md)
for the 3.0.1 fallbacks, per-tab settings and known issues.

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
on the same local server. It checks passive waiting, interaction after a second
marked document, rejection, a six-second delay before insertion and a final HTTP
error. It uses no production keys.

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
