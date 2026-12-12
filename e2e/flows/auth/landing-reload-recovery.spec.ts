// AUTH-E2E-022 follow-up: the landing reload must never show the application
// error page because a route chunk was slow. Under load the Develop route chunk
// (and its graph) can take longer than CHUNK_IMPORT_TIMEOUT_MS on two documents
// of the same tab: the first time the app reloads itself once, silently; the
// second time, after the user's own reload, that one-time guard is spent and
// the timeout used to reach the app ErrorBoundary ("Something went wrong").
//
// This spec forces that sequence without load. It holds the Develop chunk
// response (frontend/src/routes/sections/dashboard.jsx Develop) past the import
// timeout on the landing visit and again on the reload; the chunk still
// arrives, just late, as it does on a busy machine. Every other request goes
// through the walk boundary unchanged. The receipt is value-free: request
// paths are reduced to their route-chunk name, console text is reduced to an
// error class and a fixed message shape, and no token, email or id is kept.
import { writeFileSync } from 'node:fs';
import type { Page, Request } from '@playwright/test';
import { test, expect } from '../../lib/scope-actors';
import { seedLandingFixture, type LandingFixture } from '../../lib/landing-fixtures';
import { WalkBoundary } from '../../lib/walk/boundary';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';

const LOGIN = '/auth/jwt/login';
const LANDING = '/dashboard/develop';
const TOKEN = '/accounts/token/';
const UI_READY = 60_000;
// frontend/src/config/runtime_limits.js CHUNK_IMPORT_TIMEOUT_MS default.
const IMPORT_TIMEOUT_MS = 10_000;
// Late enough that the import timer fires first, early enough that the chunk
// would have rendered the page had the app kept waiting for it.
const HOLD_MS = IMPORT_TIMEOUT_MS + 2_500;
const DEVELOP_CHUNK = /\/assets\/Develop-[\w-]+\.js(\?.*)?$/;
const GUARD_KEY = 'chunk_reload_attempted';

type Event = { at: number; kind: string; what: string };

/** Reduce a URL to something that carries no ids: a named asset or a fixed API path. */
function shape(url: string): string {
  const u = new URL(url);
  const asset = /^\/assets\/([A-Za-z]+)[-.]/.exec(u.pathname);
  if (asset) return `asset:${asset[1]}`;
  if (u.pathname === '/accounts/handoff/ws-ticket/') return 'ws-ticket';
  if (u.pathname === LANDING) return 'document:landing';
  return `${u.origin === new URL(E2E.apiUrl).origin ? 'api' : 'app'}:${u.pathname.split('/').slice(0, 3).join('/')}`;
}

/** Error class and a fixed message shape; never the message body itself. */
function consoleShape(text: string): string {
  const cls = /\b(ChunkLoadError|TypeError|AbortError|Error)\b/.exec(text)?.[1] ?? 'other';
  const markers = ['timed out after', 'Failed to fetch dynamically imported module', 'resolved without a default export',
    'The above error occurred in', 'ERR_ABORTED'].filter(m => text.includes(m));
  const component = /The above error occurred in the <(\w+)> component/.exec(text)?.[1];
  return [cls, ...markers, component ? `component:${component}` : ''].filter(Boolean).join('|');
}

test.use({ scopeEvidence: 'digest', trace: 'off', screenshot: 'off', video: 'off' });

test('AUTH-E2E-022b: a slow route chunk on the landing reload never shows the application error page', {
  tag: ['@flow', '@workspace-landing', '@landing-reload'],
  annotation: flowAnnotation({
    id: 'AUTH-E2E-022b', area: 'auth',
    userGoal: 'Sign in as a member with no workspace membership, land on Datasets, reload on a slow connection and still get the page, never the error screen',
    steps: [
      'seed the member-without-membership landing case and sign in through the password form',
      'hold the Develop route chunk past the import timeout on the landing visit; the app recovers with its one silent reload',
      'hold the same chunk past the timeout again on the user reload',
      'the Datasets page renders once the chunk arrives; the application error page never appears',
    ],
    backendChecks: ['the one-time chunk reload guard for the landing route is spent before the user reload (the precondition)'],
  }),
}, async ({ browser, scopeActors: scopes }, testInfo) => {
  test.setTimeout(6 * UI_READY);
  let fixture: LandingFixture | undefined;
  const boundary = new WalkBoundary('AUTH018b-landing-reload');
  const context = await browser.newContext({ baseURL: E2E.appUrl, serviceWorkers: 'block' });
  const events: Event[] = [];
  let t0 = Date.now();
  const note = (kind: string, what: string) => events.push({ at: Date.now() - t0, kind, what });
  const receipt: Record<string, unknown> = { events };
  try {
    fixture = await seedLandingFixture(scopes.ownerA, scopes.ownerB, scopes.member, 'member-without-membership');
    expect(fixture.expected, 'member-without-membership lands without a workspace').toBeNull();
    await boundary.install(context, 'member-without-membership');
    // Registered after the boundary, so this handler runs first and then hands
    // the request to the boundary's own handler unchanged.
    let holds = 0;
    await context.route(DEVELOP_CHUNK, async route => {
      if (holds > 0) {
        holds -= 1;
        note('hold', 'asset:Develop');
        await new Promise(resolve => setTimeout(resolve, HOLD_MS));
      }
      // The held request may belong to a document the app already replaced.
      await route.fallback().catch(() => undefined);
    });
    const page = await context.newPage();
    page.setDefaultTimeout(UI_READY);
    page.setDefaultNavigationTimeout(UI_READY);
    const tracked = (r: Request) => /asset:(Develop|DashboardLayout|AddDataSheet)|ws-ticket|document:landing/.test(shape(r.url()));
    page.on('request', r => { if (tracked(r)) note(r.isNavigationRequest() ? 'navigate' : 'request', shape(r.url())); });
    page.on('requestfailed', r => { if (tracked(r)) note('failed', `${shape(r.url())}|${r.failure()?.errorText ?? ''}`); });
    page.on('requestfinished', r => { if (tracked(r)) note('finished', shape(r.url())); });
    page.on('console', m => { if (m.type() === 'error') note('console', consoleShape(m.text())); });
    page.on('pageerror', e => note('pageerror', consoleShape(`${e.name} ${e.message}`)));
    const errorPage = page.getByRole('heading', { name: 'Something went wrong', exact: true });
    const datasets = page.getByRole('heading', { name: 'Datasets', exact: true, level: 1 });
    const guardScopes = (p: Page) => p.evaluate(key => {
      const raw = sessionStorage.getItem(key);
      const parsed = raw ? JSON.parse(raw) : null;
      // Only the route part of each scope; the entry script URL stays in the browser.
      return (parsed?.scopes ?? []).map((s: string) => s.slice(s.indexOf('|') + 1));
    }, GUARD_KEY);

    await test.step('sign in as a member without a workspace membership', async () => {
      await page.goto(`${LOGIN}?returnTo=${encodeURIComponent(LANDING)}`, { waitUntil: 'domcontentloaded' });
      await page.getByLabel(/email/i).fill(scopes.member.email);
      await page.getByLabel('Password', { exact: true }).fill(`H1-${scopes.prefix}-member!`);
      const [response] = await Promise.all([
        page.waitForResponse(r => new URL(r.url()).pathname === TOKEN && r.request().method() === 'POST'),
        page.getByRole('button', { name: 'Continue', exact: true }).click(),
      ]);
      expect(response.status(), 'password login').toBe(200);
      await expect(page).toHaveURL(new RegExp(`${LANDING}$`));
      await expect(datasets).toBeVisible();
    });

    await test.step('a slow chunk on the landing visit is recovered with one silent reload', async () => {
      t0 = Date.now(); note('mark', 'landing-goto');
      holds = 1;
      let documents = 0;
      const countDocuments = (r: Request) => { if (r.isNavigationRequest() && r.frame() === page.mainFrame()) documents += 1; };
      page.on('request', countDocuments);
      await page.goto(LANDING, { waitUntil: 'domcontentloaded' });
      // The app's own recovery reload is the second document for this visit.
      await expect.poll(() => documents, { timeout: HOLD_MS + UI_READY / 2, message: 'silent recovery reload' }).toBe(2);
      page.off('request', countDocuments);
      await expect(datasets).toBeVisible();
      expect(await errorPage.isVisible(), 'no error page on the recovered landing').toBe(false);
      const spent = await guardScopes(page);
      receipt.guardBeforeReload = spent;
      expect(spent, 'the landing route spent its one silent reload').toContain(LANDING);
    });

    await test.step('a slow chunk on the user reload still renders Datasets, never the error page', async () => {
      t0 = Date.now(); note('mark', 'user-reload');
      holds = 1;
      await page.reload({ waitUntil: 'domcontentloaded' });
      // Whichever paints first: the page once the late chunk arrives, or the
      // error page at the import timeout.
      await expect(datasets.or(errorPage).first()).toBeVisible({ timeout: HOLD_MS + UI_READY / 2 });
      // A late error page would paint at the import timeout; wait past the hold.
      await page.waitForTimeout(2_000);
      const shown = await errorPage.isVisible();
      if (shown) note('error-page', 'visible');
      receipt.errorPage = shown;
      expect(shown, 'the application error page appeared after the reload').toBe(false);
      await expect(datasets).toBeVisible();
    });
  } finally {
    receipt.boundary = (() => { const r = boundary.receipt(); return { local: r.continuedLocal, refused: r.attempts.length }; })();
    writeFileSync(testInfo.outputPath('landing-reload-receipt.json'), JSON.stringify(receipt, null, 1));
    await testInfo.attach('landing-reload-receipt', { contentType: 'application/json', body: JSON.stringify(receipt) });
    await context.close();
    await fixture?.dispose();
  }
});
