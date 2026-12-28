"""API calls in web tests: the shared helper (`tools/ui-runner/api-calls.ts`) and the check that specs use it.

The helper is tested in the real browser, against a site served from this machine, because what it must get right
(a service worker's copies, a call that comes late, a page that never loads) exists only there.
"""

from __future__ import annotations

import http.server
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from workflows.testing import ui_web

HEAD = "import { test, expect } from '@playwright/test';\n"
HELP = HEAD + "import { watchApi, isCall } from '../api-calls';\n"
OPEN = ("  const calls = watchApi(page);\n  await page.goto('%s');\n"
        "  await calls.loaded(page.getByText('Your orders'));\n")


def spec(extid, body, head=HELP):
    return f"{head}\ntest('{extid}', async ({{ page }}) => {{\n{body}}});\n"


# ---- the check -----------------------------------------------------------------------------------------------------
COUNT = "listens to the page's requests itself"
LOOSE = "matches an API address loosely"


@pytest.mark.parametrize("body, why", [
    ("page.on('request', (r) => { if (r.url().includes('/api/v2/orders')) n.push(r.url()); });", COUNT),
    ("page.on('request', (r) => { const u = r.url(); if (u.includes(WANTED)) n += 1; });", COUNT),
    ("page.context().on(\"response\", (r) => seen.push(r.url()));", COUNT),
    ("const n = await page.evaluate(() => performance.getEntriesByType('resource').length);", COUNT),
    ("await page.waitForRequest((r) => r.url().includes('/api/v2/orders') && r.method() === 'GET');", LOOSE),
    ("await page.waitForResponse('**/api/v2/orders*');", LOOSE),
    ("await page.waitForResponse(/\\/api\\/v2\\/orders/);", LOOSE),
    ("await page.waitForRequest((r) => isCall('/api/v2/orders')(r) || r.url().includes('/api/v2/orders'));", LOOSE),
    ("const mine = urls.filter((u) => u.startsWith('/web/api/v2/orders'));", LOOSE),
    ("const mine = urls.filter((u) => u.indexOf(`/v2/orders`) > 0);", LOOSE),
    ("const mine = urls.filter((u) => /\\/api\\/v2\\/orders/.test(u));", LOOSE),
    ("const mine = urls.filter((u) => u.match(/\\/v2\\/orders/));", LOOSE),
    ("await page.route('**/api/v2/orders*', (route) => { n++; route.continue(); });", "counts requests inside"),
    ("await page.route('**/api/v2/orders*', (route) => { got.push(route.request().url()); route.continue(); });",
     "counts requests inside"),
    ("await page.goto('/orders');\n  const calls = watchApi(page);", "comes after `page.goto`"),
    ("const calls = watchApi(page);\n  await page.goto('/orders');\n  await calls.expectNever('/api/v1/old');",
     "without `await calls.loaded("),
    # a comment is not code: it neither hides a problem nor satisfies the check
    ("const calls = watchApi(page);\n  // await calls.loaded(x)\n  await calls.expectNever('/api/v1/old');",
     "without `await calls.loaded("),
    ("page.on(/* ) */ 'request', (r) => n.push(r));", COUNT),
])
def test_a_loose_match_or_a_count_of_its_own_is_refused(body, why):
    found = ui_web.call_problems(spec("TC-1", f"  {body}\n"))
    assert any(why in f for f in found), found


@pytest.mark.parametrize("body", [
    OPEN % "/orders" + "  await calls.expectCount('GET /api/v2/orders', 1);\n"
                       "  await calls.expectNever('/api/v1/old');\n",
    "  await page.waitForResponse((r) => isCall('GET /api/v2/orders')(r) && r.status() === 200);\n",
    "  const got = page.waitForRequest(isCall('POST /api/v2/orders'));\n  await page.goto('/orders');\n  await got;\n",
    # mocks stay free to say what they answer, whatever brackets, quotes and lists they hold
    "  await page.route('**/api/v2/orders*', (route) => route.fulfill({ json: { text: 'a) \" b' } }));\n",
    "  await page.route((u) => u.pathname.includes('/api/v2/orders'), async (route) => {\n"
    "    const body = await (await route.fetch()).json();\n    body.data.widgets.push({ type: 'x' });\n"
    "    if (/\\/api\\/v2/.test(route.request().url())) await route.fulfill({ json: body }); // it's (fine\n  });\n",
    # not API calls at all
    "  page.on('console', (m) => { if (m.text().includes('orders')) problems.push(m.text()); });\n",
    "  expect(page.url().includes('/orders')).toBe(true);\n  const half = total / 2, rest = total / 3;\n",
    "  // page.on('request', ...) would also count /api/v2/orders/summary\n  await page.goto('/orders');\n",
])
def test_the_helper_and_declared_mocks_pass(body):
    assert ui_web.call_problems(spec("TC-1", body)) == []


def test_the_helper_must_be_the_shared_one():
    own = "function watchApi(p) { return p; }\n"
    assert any("without `import" in f for f in ui_web.call_problems(spec("TC-1", OPEN % "/orders", HEAD + own)))


def test_what_follows_a_mock_is_still_checked():
    body = ("  await page.route('**/api/v2/orders', (r) => r.fulfill({ json: { a: ')' } }));\n"
            "  page.on('request', (r) => seen.push(r.url()));\n")
    assert any(COUNT in f for f in ui_web.call_problems(spec("TC-1", body)))


# ---- the helper, in the browser ------------------------------------------------------------------------------------
SHOW = "document.body.insertAdjacentHTML('beforeend', '<h1>Your orders</h1>');"
API = "/web-api/api/v2/orders"
PAGES = {
    "/orders": f"fetch('{API}/summary'); fetch('{API}?phone=5550001111&page=2').then(() => {{ {SHOW} }});",
    "/twice": f"fetch('{API}'); fetch('{API}').then(() => {{ {SHOW} }});",
    "/late": f"{SHOW} setTimeout(() => fetch('{API}'), 1500);",
    "/late-extra": f"fetch('{API}'); {SHOW} setTimeout(() => fetch('{API}'), 1500);",
    "/item": f"fetch('{API}/5550001111/lines', {{ method: 'POST' }}).then(() => {{ {SHOW} }});",
    "/broken": "throw new Error('no page');",
    "/tap": f"fetch('{API}'); {SHOW} document.body.insertAdjacentHTML('beforeend', "
            f"'<button onclick=\"fetch(\\'{API}\\')\">More</button>');",
    "/worker": "navigator.serviceWorker.register('/sw.js').then(() => navigator.serviceWorker.ready).then(async () => {"
               " if (!navigator.serviceWorker.controller) await new Promise((ok) =>"
               " navigator.serviceWorker.addEventListener('controllerchange', ok));"
               f" await fetch('{API}'); {SHOW} }});",
}
WORKER = ("self.addEventListener('install', () => self.skipWaiting());"
          "self.addEventListener('activate', (e) => e.waitUntil(self.clients.claim()));"
          "self.addEventListener('fetch', (e) => {"
          " if (e.request.url.includes('/api/')) e.respondWith(fetch(e.request)); });")


class Site(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/sw.js":
            kind, text = "text/javascript", WORKER
        elif path == "/filled":  # the server's own first version of the page; its code runs much later
            kind = "text/html"
            text = f"<body><h1>Your orders</h1><script>setTimeout(() => fetch('{API}'), 3500)</script></body>"
        elif path in PAGES:
            kind, text = "text/html", f"<body><script>{PAGES[path]}</script></body>"
        else:
            kind, text = "application/json", "{}"
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.end_headers()
        self.wfile.write(text.encode())

    do_POST = do_GET

    def log_message(self, *args):
        pass


ONE = "  await calls.expectCount('GET /api/v2/orders', 1);\n"
#: case -> (the test's body, its verdict, what its failure must say)
BROWSER = {
    # /orders also calls …/orders/summary, and the call has a query string and a site prefix
    "TC-A-ONE": (OPEN % "/orders" + ONE + "  await calls.expectCount('/api/v2/orders/summary', 1);\n", "PASS", ""),
    "TC-A-TWO": (OPEN % "/orders" + "  await calls.expectCount('GET /api/v2/orders', 2);\n", "FAIL",
                 "the page made 1:"),
    "TC-A-METHOD": (OPEN % "/orders" + "  await calls.expectNever('POST /api/v2/orders');\n", "PASS", ""),
    "TC-A-TWICE": (OPEN % "/twice" + ONE, "FAIL", "the page made 2:"),
    "TC-B-ID": (OPEN % "/item" + "  await calls.expectCount('POST /api/v2/orders/:id/lines', 1);\n"
                "  await calls.expectNever('/api/v2/orders/:id');\n", "PASS", ""),
    "TC-B-PATHS": (OPEN % "/item" + "  await calls.expectNever('POST /api/v2/orders/:id/lines');\n", "FAIL",
                   "- POST /web-api/api/v2/orders/***/lines"),
    "TC-B-LATE": (OPEN % "/late" + ONE, "PASS", ""),
    "TC-B-LATENEVER": (OPEN % "/late" + "  await calls.expectNever('/api/v2/orders');\n", "FAIL", "the page made 1:"),
    "TC-B-LATEEXTRA": (OPEN % "/late-extra" + ONE, "FAIL", "the page made 2:"),
    "TC-C-BROKEN": (OPEN % "/broken" + "  await calls.expectNever('/api/v1/old');\n", "FAIL",
                    "the page did not load, so its API calls cannot be judged"),
    "TC-C-UNPROVEN": ("  const calls = watchApi(page);\n  await page.goto('/orders');\n"
                      "  await calls.expectNever('/api/v1/old');\n", "FAIL", "await calls.loaded"),
    "TC-C-AFTERGOTO": ("  await page.goto('/orders');\n  watchApi(page);\n", "FAIL", "before the first page.goto()"),
    "TC-C-SHORT": (OPEN % "/orders" + "  await calls.expectNever('/orders');\n", "FAIL", "too short"),
    "TC-C-WILD": (OPEN % "/orders" + "  await calls.expectNever('**/orders*');\n", "FAIL", "no host, query string"),
    "TC-D-WORKER": ("  const all: string[] = [];\n  page.context().on('request', (r) => {\n"
                    "    if (r.serviceWorker() && r.url().includes('/api/')) all.push(r.url());\n  });\n" +
                    OPEN % "/worker" + ONE + "  expect(all).toHaveLength(1);\n", "PASS", ""),
    "TC-D-FILLED": ((OPEN % "/filled").replace("'Your orders')", "'Your orders'), 'GET /api/v2/orders'") +
                    "  await calls.expectNever('/api/v1/old');\n" + ONE, "PASS", ""),
    "TC-D-RESET": (OPEN % "/tap" + ONE + "  calls.reset();\n  await page.getByText('More').click();\n"
                   "  await calls.loaded(page.getByText('Your orders'));\n" + ONE, "PASS", ""),
    "TC-D-WAIT": ("  const got = page.waitForResponse(isCall('GET /api/v2/orders'));\n  await page.goto('/orders');\n"
                  "  expect(new URL((await got).url()).pathname).toBe('/web-api/api/v2/orders');\n", "PASS", ""),
    "TC-D-MOCK": ("  await page.route('**/api/v2/orders?*', (r) => r.fulfill({ json: {} }));\n"
                  + OPEN % "/orders" + ONE, "PASS", ""),
}


@pytest.fixture(scope="module")
def browser_rows(tmp_path_factory):
    """Every case once, in six browsers at a time. -> {case: its result}"""
    if ui_web.runner_problem() or ui_web.browser_problem():
        pytest.skip("Playwright not installed")
    ui = tmp_path_factory.mktemp("run") / "qa" / "ui"
    (ui / ui_web.TESTS_DIR).mkdir(parents=True)
    for extid, (body, _, _) in BROWSER.items():
        (ui / ui_web.TESTS_DIR / ui_web.spec_name(extid)).write_text(spec(extid, body))
    assert ui_web.list_titles(ui)[1] == ""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    names = list(BROWSER)

    def part(n):
        report, err = ui_web.run(ui, base_url=f"http://127.0.0.1:{server.server_port}", device="Pixel 7",
                                 timeout_s=50, only=names[n::6], part=str(n))
        assert err == ""
        return ui_web.results(report)
    try:
        with ThreadPoolExecutor(6) as pool:
            return {r["extid"]: r for rows in pool.map(part, range(6)) for r in rows}
    finally:
        server.shutdown()


@pytest.mark.parametrize("extid", BROWSER)
def test_calls_are_counted_as_the_page_made_them(browser_rows, extid):
    _, status, says = BROWSER[extid]
    row = browser_rows[extid]
    assert row["status"] == status and says in row["detail"], row["detail"]
    message = row["detail"].split("\n\n")[0]  # what the helper said, before Playwright's extract of the test itself
    assert "5550001111" not in message and "phone=" not in message
