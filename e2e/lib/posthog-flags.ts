// PostHog feature flags for E2E flows, served by the posthog-flags mock
// (e2e/stack/posthog-flags/server.mjs) to the real posthog-js in the app.
//
// PostHog stays off on every page a flow has not opted in: the stack sets no
// PostHog key. usePostHogFlags(context) turns it on for one browser context
// by adding a test key and the mock's address to the app's /config.js, which
// src/config-global.js reads before the build's values. See e2e/README.md,
// "PostHog feature flags".
import type { BrowserContext, Page, Request } from '@playwright/test';
import { E2E } from './env';

/** The project key opted-in pages initialise posthog-js with. Not a PostHog key. */
export const POSTHOG_FLAGS_KEY = 'phc_e2e_flags_mock';

/** true or false, or a variant name for a multivariate flag. */
export type FlagValue = boolean | string;

/**
 * Who a flag value is for:
 * - `'default'`: every identity, including the anonymous one a page has
 *   before sign-in. Shared by every flow running on the stack at the time.
 * - a distinct id string: the signed-in user's id (what the app passes to
 *   posthog.identify) or an anonymous id.
 * - `{ organization }`: the `organization` group the app sets at sign-in.
 *   Each worker's actor has its own organization, so this is the isolated
 *   choice for most flows.
 * A distinct id's value wins over its organization's, which wins over the default.
 */
export type FlagTarget = 'default' | string | { organization: string };

/**
 * Runtime settings the app checks before the PostHog flag of the same name
 * (insightsHubFlag.js, skillTracesFlag.js). A leg that sets one on shows the
 * feature whatever PostHog says; listing it here sets it to "off" on the
 * opted-in pages, so the PostHog flag decides there.
 */
export type FlagGate = 'VITE_INSIGHTS_HUB' | 'VITE_SKILL_TRACES';

/** One flag answer the page received, as the SDK reads it. */
export interface FlagsAnswer {
  distinctId: string | null;
  organization: string | null;
  flags: Record<string, FlagValue>;
}

const mockOrigin = () => E2E.posthogFlagsUrl.replace(/\/+$/, '');

function wireTarget(target: FlagTarget): 'default' | { distinctId: string } | { organization: string } {
  if (target === 'default') return 'default';
  if (typeof target === 'string') return { distinctId: target };
  return { organization: target.organization };
}

async function call<T>(path: string, method: 'GET' | 'POST', body?: unknown): Promise<T> {
  let response: Response;
  try {
    response = await fetch(mockOrigin() + path, {
      method,
      headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: AbortSignal.timeout(10_000),
    });
  } catch (error) {
    throw new Error(`PostHog flags mock unreachable at ${mockOrigin()} ` +
      `(bin/e2e up starts the posthog-flags service): ${String(error)}`);
  }
  if (!response.ok) throw new Error(`PostHog flags mock ${method} ${path}: ${response.status} ${await response.text()}`);
  return await response.json() as T;
}

/** Replaces `target`'s flags. An empty object removes them. Pages see the new
 * values on their next flag request: set them before the page loads, or
 * reload it after (see waitForFlags). */
export async function setFlags(target: FlagTarget, flags: Record<string, FlagValue>): Promise<void> {
  await call('/__e2e/flags', 'POST', { target: wireTarget(target), flags });
}

/** Removes `target`'s flags; with no target, every flag the mock holds
 * (including other flows' ones: only for a flow running alone). */
export async function resetFlags(target?: FlagTarget): Promise<void> {
  await call('/__e2e/reset', 'POST', target === undefined ? {} : { target: wireTarget(target) });
}

/** What the mock holds and the last flag requests it answered (identity and
 * values only), for a test attachment when a flag assertion fails. */
export async function flagsState(): Promise<unknown> {
  return await call('/__e2e/state', 'GET');
}

/**
 * Turns posthog-js on, pointed at the mock, for every page `context` opens
 * from now on. Call it before the first navigation.
 */
export async function usePostHogFlags(context: BrowserContext, options: { gates?: FlagGate[] } = {}): Promise<void> {
  const remoteConfig = await call<Record<string, unknown>>(`/array/${POSTHOG_FLAGS_KEY}/config`, 'GET');
  const runtime: Record<string, string> = { VITE_POSTHOG_KEY: POSTHOG_FLAGS_KEY, VITE_POSTHOG_HOST: mockOrigin() };
  for (const gate of options.gates ?? []) runtime[gate] = 'off';

  // posthog-js fetches its remote config, and the web-vitals code the app
  // enables, as <script>s from its host. The app's CSP refuses scripts from
  // the mock's origin and the refusal is a console error, so both are
  // provided here first; the SDK then fetches neither (remote-config.js
  // preloaded config, web-vitals/index.js "already loaded").
  await context.addInitScript(({ key, config }) => {
    const page = window as unknown as {
      _POSTHOG_REMOTE_CONFIG?: Record<string, unknown>;
      __PosthogExtensions__?: Record<string, unknown>;
    };
    page._POSTHOG_REMOTE_CONFIG = { ...(page._POSTHOG_REMOTE_CONFIG ?? {}), [key]: { config, siteApps: [] } };
    const extensions = page.__PosthogExtensions__ ?? (page.__PosthogExtensions__ = {});
    const ignore = () => undefined;
    extensions.postHogWebVitalsCallbacks = { onLCP: ignore, onCLS: ignore, onFCP: ignore, onINP: ignore };
  }, { key: POSTHOG_FLAGS_KEY, config: remoteConfig });

  // The app reads /config.js before its bundle; these settings are added after
  // the container's own, so they win.
  const app = new URL(E2E.appUrl).origin;
  const added = `\nwindow.__FUTURE_AGI_CONFIG__ = Object.assign(window.__FUTURE_AGI_CONFIG__ || {}, ${JSON.stringify(runtime)});\n`;
  await context.route((url) => url.origin === app && url.pathname === '/config.js', async (route) => {
    const response = await route.fetch();
    const original = response.ok() ? await response.text() : 'window.__FUTURE_AGI_CONFIG__ = window.__FUTURE_AGI_CONFIG__ || {};';
    const headers = { ...response.headers() };
    for (const name of ['content-length', 'content-encoding', 'transfer-encoding']) delete headers[name];
    await route.fulfill({ status: 200, headers: { ...headers, 'content-type': 'application/javascript' }, body: original + added });
  });
}

function flagsIdentity(request: Request): { distinctId: string | null; organization: string | null } {
  try {
    const text = (request.postData() ?? '').trim();
    const data = text.startsWith('{') ? text : new URLSearchParams(text).get('data') ?? '';
    const json = data.trim().startsWith('{') ? data : Buffer.from(data.replace(/ /g, '+'), 'base64').toString('utf8');
    const body = JSON.parse(json) as { distinct_id?: unknown; groups?: { organization?: unknown } | null };
    return {
      distinctId: typeof body.distinct_id === 'string' ? body.distinct_id : null,
      organization: typeof body.groups?.organization === 'string' ? body.groups.organization : null,
    };
  } catch {
    return { distinctId: null, organization: null };
  }
}

/**
 * Resolves with the next flag answer `page` receives from the mock, or the
 * next one for `match`. Start it before the navigation or reload that sends
 * the request. A page load can send two: one as the anonymous visitor, then
 * one as the signed-in user with the organization; match on the
 * organization to wait for the second.
 */
export async function waitForFlags(page: Page, match: { distinctId?: string; organization?: string } = {},
  timeout = 15_000): Promise<FlagsAnswer> {
  const flagsUrl = `${mockOrigin()}/flags/`;
  const response = await page.waitForResponse((candidate) => {
    const request = candidate.request();
    if (request.method() !== 'POST' || !candidate.url().startsWith(flagsUrl)) return false;
    const who = flagsIdentity(request);
    return (match.distinctId === undefined || who.distinctId === match.distinctId) &&
      (match.organization === undefined || who.organization === match.organization);
  }, { timeout });
  const answer = await response.json() as { flags?: Record<string, { enabled: boolean; variant?: string }> };
  const flags: Record<string, FlagValue> = {};
  // posthog-featureflags.js normalizeFlagsResponse: variant ?? enabled.
  for (const [key, detail] of Object.entries(answer.flags ?? {})) flags[key] = detail.variant ?? detail.enabled;
  return { ...flagsIdentity(response.request()), flags };
}
