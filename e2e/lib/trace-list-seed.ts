import { expect } from '@playwright/test';
import type { APIRequestContext, Request, Response } from '@playwright/test';
import { E2E } from './env';
import { sendTrace } from './otlp';
import type { TestActor } from './provisioning';
import type { StateProbe } from './state-probe';

// Shared by the list-pagination specs: the trace list request the Observe
// trace table issues, and the seed every one of them starts from.

// Pinned off the running app (frontend TraceGrid.jsx `loadTraceObservePage` ->
// endpoints.project.getTracesForObserveProject).
export const TRACE_LIST_PATH = '/tracer/trace/list_traces_of_session/';

// readQuery sends list parameters in a JSON POST body, not the URL.
export function traceListParams(request: Request): Record<string, unknown> {
  return request.postDataJSON();
}

export function isTraceListResponse(
  response: Response, expected: Record<string, string | number>,
): boolean {
  if (new URL(response.url()).pathname !== TRACE_LIST_PATH
    || response.request().method() !== 'POST' || !response.ok()) return false;
  const params = traceListParams(response.request());
  return Object.entries(expected).every(([key, value]) => params[key] === value);
}

// The same match without the ok() check: a step that waits on the request still
// sees a non-2xx answer, and can report its status instead of timing out.
export function isTraceListRequest(
  req: Request, expected: Record<string, string | number>,
): boolean {
  if (new URL(req.url()).pathname !== TRACE_LIST_PATH || req.method() !== 'POST') return false;
  const params = traceListParams(req);
  return Object.entries(expected).every(([key, value]) => params[key] === value);
}

// Same budgets as the polls this seed always had (15 s for the first trace,
// 45 s for the whole set: 45 traces / 90 spans across parallel batches, wider
// than POLL.SPAN_VISIBLE, which is sized for a single 2-span trace). Only the
// check interval is finer: the old [500, 1000, 2000] and [1000, 2000, 3000]
// ladders sampled at 0 / 0.5 / 1.5 / 3.5 s and 0 / 1 / 3 / 6 s, so a seed that
// landed just after a sample waited for the next, up to 3 s later. The last
// interval repeats; each check is one cheap point query.
const PROJECT_ROW = { timeout: 15_000, intervals: [100, 250, 250, 500] };
const FIRST_TRACE_VISIBLE = { timeout: 15_000, intervals: [250, 250, 500, 500, 1000] };
const ALL_TRACES_VISIBLE = { timeout: 45_000, intervals: [250, 250, 500, 500, 1000] };

// At most this many OTLP sends in flight, as the old batches of ten.
const SEND_CONCURRENCY = 10;

/**
 * Seeds `count` traces into one fresh project and waits for all of them to
 * land in TrajectDB before returning the project id.
 *
 * The first trace goes alone so the collector's project auto-create settles
 * before the rest arrive in parallel: the remaining sends then target an
 * already-known project row instead of racing its creation. The collector
 * inserts that row while it handles the request (fi-collector PGResolver
 * GetOrCreateProject), so the real condition to wait on is the `tracer_project`
 * row, not the trace's later appearance in TrajectDB. The sends then keep a
 * sliding window of ten in flight, and the first-trace and whole-set storage waits
 * run side by side.
 */
export async function seedTraceProject(
  req: APIRequestContext, probe: StateProbe, actor: TestActor, count: number, label: string,
): Promise<string> {
  const suffix = `${label}-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 6)}`;
  const projectName = `e2e-${suffix}`;
  const cfg = { collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey, secretKey: actor.secretKey, projectName };
  const projectRows = () => probe.pg<{ id: string }>(
    'SELECT id FROM tracer_project WHERE name = $1 AND organization_id = $2',
    [projectName, actor.organizationId]);

  const first = await sendTrace(req, { ...cfg, rootName: `e2e.${suffix}-0` });
  await expect.poll(async () => (await projectRows()).length, PROJECT_ROW).toBeGreaterThan(0);

  const remaining = Array.from({ length: count - 1 }, (_, i) => `e2e.${suffix}-${i + 1}`);
  let next = 0;
  await Promise.all(Array.from({ length: Math.min(SEND_CONCURRENCY, remaining.length) }, async () => {
    while (next < remaining.length) {
      const rootName = remaining[next];
      next += 1;
      // eslint-disable-next-line no-await-in-loop
      await sendTrace(req, { ...cfg, rootName });
    }
  }));

  const projects = await projectRows();
  expect(projects).toHaveLength(1);
  const projectId = projects[0].id;

  await Promise.all([
    expect.poll(async () => {
      const rows = await probe.tdb<{ n: string }>(
        'SELECT count() AS n FROM spans FINAL WHERE project_id = {p:UUID} AND trace_id = {t:String}',
        { p: projectId, t: first.traceId });
      return Number(rows[0].n);
    }, FIRST_TRACE_VISIBLE).toBe(first.spanIds.length),
    expect.poll(async () => {
      const rows = await probe.tdb<{ n: string }>(
        'SELECT count(DISTINCT trace_id) AS n FROM spans FINAL WHERE project_id = {p:UUID}', { p: projectId });
      return Number(rows[0].n);
    }, ALL_TRACES_VISIBLE).toBe(count),
  ]);

  return projectId;
}
