# Browser tests

These tests use Playwright with Django's existing test runner. The server and
database are created by `StaticLiveServerTestCase`; no running demo or admin
account is required. Uploaded files use a temporary media directory.

## Installing the test environment

The quick way to set up for E2E tests:
```bash
make e2e_env
```

The following steps are more detailed instructions if the `make` command does not work for you.

From the repository root, install the Python dependencies and Chromium:

```bash
uv sync --group test --group e2e
uv run --group e2e playwright install chromium
```

On Linux, use `uv run --group e2e playwright install --with-deps chromium` to install the browser's
system dependencies as well.

Build the frontend dependencies so the browser can load the application's CSS
and JavaScript. Node.js and Corepack are required; Corepack selects the Yarn
version declared in `package.json`.

```bash
corepack enable
yarn install --immutable
make static-vendor
```

## Running the tests

Run all browser scenarios:

```bash
make test_e2e
```

Or alternatively (use exact argument string shown even on Windows):

```bash
uv run --group e2e quicktest.py -v 2 tests/e2e
```

Run a specific test by giving its full dotted path:

```bash
uv run --group e2e quicktest.py -v 2 tests.e2e.test_staff_ticket_reply.StaffTicketReplyTests.test_customer_sees_staff_public_reply_after_reload
```

Run all tests in a specified module:

```bash
uv run --group e2e quicktest.py -v 2 tests.e2e.test_staff_ticket_reply
```

To watch the browser with a one-second delay between actions:

```bash
HEADED=1 SLOW_MO=1000 uv run --group e2e quicktest.py tests.e2e.test_public_ticket_creation -v 2
```

`HEADED=1` opens the browser window. `SLOW_MO` is a delay in milliseconds;
the defaults are headless execution with no delay.

Browser tests are excluded from the default `make test` discovery by the
package's `load_tests` hook. Run each browser module explicitly, as above.
The `e2e` CI job installs Chromium and runs these tests separately from the
backend matrix.

The staff reply scenario logs in as an employee, sends a public reply, and checks
that the customer can read it after reloading in a separate anonymous context.
Run it on its own with:

```bash
uv run --group e2e quicktest.py tests.e2e.test_staff_ticket_reply -v 2
```

The image scenario uses `tests/e2e/fixtures/ticket-attachment.png`. Include this small PNG
alongside the test code when submitting changes.
