// API calls a page makes, matched by their whole path. The testing workflow (ui_web.prepare) copies this file
// beside every run's specs before each check and each run; edits to a copy are overwritten.
//
//   import { watchApi, isCall } from '../api-calls';
//
//   const calls = watchApi(page);                                   // before the page opens
//   await page.goto('/orders');
//   await calls.loaded(page.getByRole('heading', { name: 'Your orders' }));
//   await calls.expectCount('GET /api/v2/orders', 1);
//   await calls.expectNever('POST /api/v1/orders/:id/legacy');      // `:id` is any one path segment
import { expect, type Locator, type Page, type Request, type Response } from '@playwright/test';

const QUIET_MS = 2000; // no API call started or running for this long: the page has settled
const SETTLE_MS = 15000; // a page that polls for ever is judged after this
const ARRIVE_MS = 10000; // how long an expected call may take to be made

type Call = { method: string; segments: string[] };

const segmentsOf = (path: string) => path.split('/').filter(Boolean);

function parse(call: string): Call {
  const m = /^(?:([A-Z]+)\s+)?(\/\S+)$/.exec(call.trim());
  if (!m || /[?#*]/.test(m[2])) {
    throw new Error(`api-calls: write "${call}" as '/api/path' or 'GET /api/path': no host, query string or wildcard ` +
      '(`:id` stands for one path segment)');
  }
  const segments = segmentsOf(m[2]);
  if (segments.length < 2) throw new Error(`api-calls: "${call}" is too short to name one API: give its full path`);
  return { method: m[1] || '', segments };
}

function pathOf(url: string): string[] {
  try {
    return segmentsOf(new URL(url).pathname);
  } catch {
    return [];
  }
}

// The whole path, segment by segment from its end, so a site prefix (/web-api/api/v1/x for /api/v1/x) is allowed
// and a longer path (/api/v1/x/y) is not. The query string never counts.
function matches(call: Call, method: string, path: string[]): boolean {
  if (call.method && call.method !== method) return false;
  const tail = path.slice(-call.segments.length);
  return tail.length === call.segments.length && call.segments.every((s, i) => s.startsWith(':') || s === tail[i]);
}

/** For `page.waitForRequest(isCall('GET /api/v2/orders'))` and `page.waitForResponse(…)`. */
export function isCall(call: string): (r: Request | Response) => boolean {
  const wanted = parse(call);
  return (r) => {
    const request = 'request' in r ? r.request() : r;
    return !request.serviceWorker() && matches(wanted, request.method(), pathOf(request.url()));
  };
}

// Paths only: a query string, header or body can hold personal data, and so can a segment (a number, an address).
const shown = (method: string, path: string[]) =>
  `${method} /${path.map((s) => (/\d{7,}|@|%40/i.test(s) ? '***' : s)).join('/')}`;

class ApiCalls {
  private seen: { method: string; path: string[] }[] = [];
  private running = new Set<Request>();
  private lastActivity = Date.now();
  private isLoaded = false;

  constructor(private page: Page) {
    if (page.url() !== 'about:blank') {
      throw new Error('api-calls: watchApi(page) comes before the first page.goto(), or early calls are missed');
    }
    const api = (r: Request) => ['xhr', 'fetch'].includes(r.resourceType());
    const ended = (r: Request) => {
      if (this.running.delete(r)) this.lastActivity = Date.now();
    };
    page.on('request', (r) => {
      if (r.serviceWorker()) return; // the service worker's own copy of a call the page already made
      const path = pathOf(r.url());
      const from = r.redirectedFrom();
      if (from && pathOf(from.url()).join('/') === path.join('/')) return; // the same call, redirected
      this.seen.push({ method: r.method(), path });
      if (api(r)) {
        this.running.add(r);
        this.lastActivity = Date.now();
      }
    });
    page.on('requestfinished', ended);
    page.on('requestfailed', ended);
  }

  private count(call: Call) {
    return this.seen.filter((s) => matches(call, s.method, s.path));
  }

  private async until(done: () => boolean, ms: number): Promise<void> {
    await expect.poll(done, { timeout: ms, intervals: [100] }).toBe(true).catch(() => {});
  }

  private async settle(): Promise<void> {
    await this.until(() => !this.running.size && Date.now() - this.lastActivity >= QUIET_MS, SETTLE_MS);
  }

  /**
   * The page has loaded: `proof` is an element it shows only then. Counts are judged only after this.
   * `after`: a call the page always makes on opening. Give it when the server sends the page already filled in,
   * since `proof` is then visible before the page's own code has run.
   */
  async loaded(proof: Locator, after = ''): Promise<void> {
    await expect(proof, 'the page did not load, so its API calls cannot be judged').toBeVisible({ timeout: 20000 });
    await this.page.waitForLoadState('load');
    if (after) {
      const call = parse(after);
      await this.until(() => this.count(call).length > 0, ARRIVE_MS);
      if (!this.count(call).length) {
        throw new Error(`the page did not load, so its API calls cannot be judged: it never called ${after}`);
      }
    }
    this.lastActivity = Math.max(this.lastActivity, Date.now()); // the quiet time starts once the page is there
    await this.settle();
    this.isLoaded = true;
  }

  /** Count from here, for calls an action makes. Follow the action with `loaded(…)` again. */
  reset(): void {
    this.seen = [];
    this.isLoaded = false;
  }

  /** Exactly `times` calls. */
  async expectCount(call: string, times: number): Promise<void> {
    const wanted = parse(call);
    if (!this.isLoaded) throw new Error('api-calls: await calls.loaded(…) first: a page that did not load makes no calls');
    if (this.count(wanted).length < times) await this.until(() => this.count(wanted).length >= times, ARRIVE_MS);
    await this.settle();
    const found = this.count(wanted);
    if (found.length !== times) {
      const list = found.map((s) => `  - ${shown(s.method, s.path)}`).join('\n') || '  (none)';
      throw new Error(`expected ${times} call(s) to ${call}, the page made ${found.length}:\n${list}`);
    }
  }

  async expectNever(call: string): Promise<void> {
    await this.expectCount(call, 0);
  }
}

export function watchApi(page: Page): ApiCalls {
  return new ApiCalls(page);
}
