import { expect, test, type Page, type Response } from '@playwright/test';
import { OBSERVATION_TYPE, stepObservationLine } from './skill-cohort-request';

// Waiting on the Skills reads a page actually makes, instead of on fixed timings.
//
// The Skills runtime surfaces render from one backend read each, and those reads
// run without a client retry (frontend/src/api/skills/runtime.js, retry: false).
// On the loaded CI stack a read can take longer than expect's 10 s default, and a
// bare expect after page.goto then times out on a spinner. So a flow registers a
// wait for the page's own read before it navigates, awaits that response under
// one first-paint budget, and fails naming the read's status when the read itself
// failed (a runtime read-budget refusal is a product finding, never retried here).
// Only then does it assert what the page renders from that read.

// One navigation's first paint on the CI stack (e2e/README.md "UI_READY").
export const UI_READY = 60_000;

const observe = (step: string, elapsedMs: number) =>
  test.info().annotations.push({ type: OBSERVATION_TYPE, description: stepObservationLine(step, elapsedMs) });

/** The Runtime tab's read: useSkillRuntime / useContextRuntime send GET /model-hub/skills/usage/
 *  with the resource id, one window and no cursor; the per-version file breakdown also sends
 *  version_ids, so it is not this read. */
export function isRuntimeRead(resourceId: string) {
  return (response: Response): boolean => {
    if (response.request().method() !== 'GET') return false;
    const url = new URL(response.url());
    return url.pathname.endsWith('/model-hub/skills/usage/')
      && url.searchParams.get('resource_id') === resourceId
      && !url.searchParams.get('cursor') && !url.searchParams.get('version_ids');
  };
}

/** The production-move and context-release cards' read: GET /model-hub/skills/comparison/ for one
 *  move. The Runtime tab names the move, so a card sends this only after the tab's own read came
 *  back: its first paint is two reads, one after the other. The header chip reads the latest move
 *  without an event id, so it is not this read. */
export function isMoveRead(resourceId: string) {
  return (response: Response): boolean => {
    if (response.request().method() !== 'GET') return false;
    const url = new URL(response.url());
    return url.pathname.endsWith('/model-hub/skills/comparison/')
      && url.searchParams.get('resource_id') === resourceId
      && Boolean(url.searchParams.get('event_id')) && !url.searchParams.get('cursor');
  };
}

/** The Activity tab's read: GET /model-hub/skills/{id}/usage/ (frontend/src/api/skills/endpoints.js usage). */
export function isActivityRead(resourceId: string) {
  return (response: Response): boolean => response.request().method() === 'GET'
    && new URL(response.url()).pathname.endsWith(`/${resourceId}/usage/`);
}

/** The library's list: SkillsLibraryView sends POST /model-hub/skills/search/ (frontend/src/api/skills/endpoints.js). */
export function isLibraryRead(response: Response): boolean {
  return response.request().method() === 'POST'
    && new URL(response.url()).pathname.endsWith('/model-hub/skills/search/');
}

/** The Archived skills page's list: GET /model-hub/skills/archived/. */
export function isArchivedRead(response: Response): boolean {
  return response.request().method() === 'GET'
    && new URL(response.url()).pathname.endsWith('/model-hub/skills/archived/');
}

async function errorCode(response: Response): Promise<string> {
  try {
    const body = await response.json() as { code?: unknown; result?: { code?: unknown }; detail?: { code?: unknown } };
    const code = body?.code ?? body?.result?.code ?? body?.detail?.code;
    return typeof code === 'string' ? code : 'none';
  } catch {
    return 'unreadable';
  }
}

/**
 * Runs `action` (a navigation, a reload or a click) and waits, within UI_READY, for the page's own
 * read that `match` names. Throws with the read's status and error code when it was not a success, or
 * not the one refusal `refusal` that the flow is about (403 on a page the actor may not see).
 * `step` names the observation line (lower case, digits, dot, dash) printed in the CI summary.
 */
export async function awaitPageRead(page: Page, match: (response: Response) => boolean, step: string,
  action: () => Promise<unknown>, refusal?: number): Promise<void> {
  const started = Date.now();
  const read = page.waitForResponse(match, { timeout: UI_READY });
  await action();
  const response = await read;
  observe(`${step}-${response.status()}`, Date.now() - started);
  if (refusal === undefined ? !response.ok() : response.status() !== refusal) {
    throw new Error(`${step}: the page's read ${new URL(response.url()).pathname} returned `
      + `${response.status()} (${await errorCode(response)})`);
  }
}

/** The Runtime tab's read as the browser sends it (seven-day window, grouped by version). */
export function runtimeQuery(resourceId: string): string {
  const to = new Date();
  const from = new Date(to.getTime() - 7 * 24 * 3600 * 1000);
  return `usage/?${new URLSearchParams({ from: from.toISOString(), to: to.toISOString(),
    resource_id: resourceId, group_by: 'version' })}`;
}

type RuntimeRow = { evals?: { config_id?: unknown; mean?: unknown; coverage?: unknown }[] };
export type RuntimeRead = { rows?: RuntimeRow[]; failed_loads?: unknown };

/** Polls the Runtime tab's read through the API until `ready` holds, under a bounded deadline,
 *  so the page is opened only once the backend serves what the flow then checks on it. */
export async function pollRuntime(call: (method: string, path: string) => Promise<RuntimeRead>,
  resourceId: string, ready: (read: RuntimeRead) => boolean, message: string): Promise<void> {
  await expect.poll(async () => ready(await call('GET', runtimeQuery(resourceId))), {
    message, timeout: 90_000, intervals: [500, 1000, 2000],
  }).toBe(true);
}
