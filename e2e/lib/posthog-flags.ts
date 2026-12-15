// PostHog feature flags for E2E flows, served by the posthog-flags mock
// (e2e/stack/posthog-flags/server.mjs) to the real posthog-js in the app.
//
// PostHog is on in one Skills cohort only, campaign-installation-only, and the
// stack turns it on, not the flow: that cohort's frontend gets a test key and
// a same-origin /ingest/ route to the mock (e2e/stack/docker-compose.posthog-e2e.yml).
// A flow signs in through the sign-in page and clicks through as a customer
// does; these helpers only talk to the mock's control API from the test
// process, never to the browser. See e2e/README.md, "PostHog feature flags".
import { setTimeout as sleep } from 'node:timers/promises';
import { E2E } from './env';

/** The project key the PostHog cohort's frontend initialises posthog-js with.
 * Not a PostHog key; docker-compose.posthog-e2e.yml sets the same value. */
export const POSTHOG_FLAGS_KEY = 'phc_e2e_flags_mock';

/** true or false, or a variant name for a multivariate flag. */
export type FlagValue = boolean | string;

/**
 * Whose flags:
 * - `{ organization }`: the `organization` group the app sets at sign-in. Each
 *   worker's actor has its own organization, so this is the isolated choice.
 * - `'default'`: every identity on the stack, the anonymous one on the sign-in
 *   page included. Shared by every flow running at the time.
 * An organization's values win over the default.
 */
export type FlagTarget = 'default' | { organization: string };

/** One flag request the mock answered, as its control API logs it. */
export interface FlagsAnswer {
  /** Its place in the mock's log: later requests have larger numbers. */
  seq: number;
  /** The user's id once signed in (what the app passes to posthog.identify). */
  distinctId: string | null;
  organization: string;
  /** The values the mock sent, which the page's posthog-js now holds. */
  flags: Record<string, FlagValue>;
}

/** What the mock holds and the flag requests it answered (newest last, at
 * most 200; identity and values only, never person properties). */
export interface FlagsState {
  defaults: Record<string, FlagValue>;
  organizations: Record<string, Record<string, FlagValue>>;
  distinctIds: Record<string, Record<string, FlagValue>>;
  requests: Array<{
    seq: number;
    at: string;
    endpoint: string;
    decoded: boolean;
    distinctId: string | null;
    groups: Record<string, string>;
    matched: string[];
    flags: Record<string, FlagValue>;
  }>;
}

const mockOrigin = () => E2E.posthogFlagsUrl.replace(/\/+$/, '');

function wireTarget(target: FlagTarget): 'default' | { organization: string } {
  return target === 'default' ? 'default' : { organization: target.organization };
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
    throw new Error(`PostHog flags mock unreachable at ${mockOrigin()}: only the PostHog cohort's stack ` +
      `starts it (SKILLS_COHORT=campaign-installation-only bin/e2e up): ${String(error)}`);
  }
  if (!response.ok) throw new Error(`PostHog flags mock ${method} ${path}: ${response.status} ${await response.text()}`);
  return await response.json() as T;
}

/** Replaces `target`'s flags; an empty object removes them. A page sees the
 * new values on its next flag request: set them before the step that loads
 * the page (sign-in, a click that opens it, a reload), then waitForFlags. */
export async function setFlags(target: FlagTarget, flags: Record<string, FlagValue>): Promise<void> {
  await call('/__e2e/flags', 'POST', { target: wireTarget(target), flags });
}

/** Removes `target`'s flags; with no target, every flag the mock holds and its
 * request log (other flows' flags included: only for a flow running alone). */
export async function resetFlags(target?: FlagTarget): Promise<void> {
  await call('/__e2e/reset', 'POST', target === undefined ? {} : { target: wireTarget(target) });
}

/** The mock's state, for a test attachment when a flag assertion fails. */
export async function flagsState(): Promise<FlagsState> {
  return await call<FlagsState>('/__e2e/state', 'GET');
}

/** The newest flag request the mock has answered (0 before the first). Read
 * it after setFlags and before the step that makes the page ask, and pass it
 * to waitForFlags as `after`: the worker's organization outlives one test, so
 * an earlier answer for it must not count. */
export async function lastFlagsRequest(): Promise<number> {
  const { requests } = await flagsState();
  return requests.at(-1)?.seq ?? 0;
}

/**
 * Polls the mock's control API until it has answered a flag request for
 * `target`'s organization newer than `after`, and returns that answer. The
 * SDK applies an answer when its response arrives, which can be just after
 * this returns; assert on what the page shows with a waiting locator.
 */
export async function waitForFlags(target: { organization: string },
  options: { after?: number; timeout?: number } = {}): Promise<FlagsAnswer> {
  const after = options.after ?? 0;
  const timeout = options.timeout ?? 15_000;
  const deadline = Date.now() + timeout;
  for (;;) {
    const { requests } = await flagsState();
    const answer = requests.find((row) => row.seq > after && row.groups?.organization === target.organization);
    if (answer) {
      return { seq: answer.seq, distinctId: answer.distinctId, organization: target.organization, flags: answer.flags };
    }
    if (Date.now() >= deadline) {
      throw new Error(`No flag request for organization ${target.organization} after #${after} within ${timeout} ms. ` +
        'PostHog is on only in the campaign-installation-only cohort, and a page sends the organization only once signed in.');
    }
    await sleep(250);
  }
}
