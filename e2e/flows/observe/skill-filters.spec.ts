import type { Page, Request, Response } from '@playwright/test';
import { test, expect } from '../../lib/skill-trace-scenario';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';
import {
  OBSERVATION_TYPE, SPAN_LIST_PATH, TRACE_LIST_PATH, cohortObservationLine, hasSkillItem, isSkillCohortRequest, listObservationLine,
  stepObservationLine, traceListFilters, type ListOutcome,
} from '../../lib/skill-cohort-request';

const item = (field:string, value:string, group = 0) => ({ column_id:`skill.${field}`, group,
  filter_config:{ col_type:'SKILL', filter_type:'text', filter_op:'equals', filter_value:value } });

const observe = (description: string) => test.info().annotations.push({type: OBSERVATION_TYPE, description});

/** Record how long each step took, so a slow step shows in the CI summary even on a timeout. */
function stepTimer() {
  let mark = Date.now();
  return (step: string) => { const now = Date.now(); observe(stepObservationLine(step, now - mark)); mark = now; };
}

/** The page sent its trace list without the link's SKILL scope, so the filtered list will never come. */
class ListWithoutSkillFilterError extends Error {
  constructor() {
    super('A trace-list request for this navigation completed without a SKILL filter: the link scope was not applied to it');
    this.name = 'ListWithoutSkillFilterError';
  }
}

const isTraceList = (request: Request) => {
  try {
    return request.method() !== 'OPTIONS' && new URL(request.url()).pathname.endsWith(TRACE_LIST_PATH);
  } catch {
    return false;
  }
};
const filtersOf = (request: Request) => traceListFilters(request.method(), request.url(), () => request.postDataJSON());
const carries = (items: unknown[] | null, filters: ReturnType<typeof item>[]) => Array.isArray(items)
  && filters.every(f => items.some(i => typeof i === 'object' && i !== null
    && (i as {column_id?: unknown}).column_id === f.column_id
    && (i as {filter_config?: {filter_value?: unknown}}).filter_config?.filter_value === f.filter_config.filter_value));

/** Wait for the actual filtered response, not an empty grid during navigation. */
async function list(page: Page, project:string, filters: ReturnType<typeof item>[]) {
  // Every trace-list request this navigation sends, logged once it settles (or, at the end, with
  // its status if its response arrived, else as pending). elapsed_ms is when it was sent, so the
  // lines show the send order even though they are written in completion order.
  let started: number | null = null;
  const expectsSkill = hasSkillItem(filters);
  const seen = new Map<Request, {method: string; items: unknown[] | null; matched: boolean; sentMs: number; status?: number}>();
  let failUnfiltered: (error: Error) => void = () => {};
  const unfiltered = new Promise<never>((_, reject) => { failUnfiltered = reject; });
  unfiltered.catch(() => {});
  const settle = (request: Request, outcome: ListOutcome) => {
    const entry = seen.get(request);
    if (!entry) return;
    seen.delete(request);
    observe(listObservationLine(entry.method, entry.items, entry.matched, outcome, entry.sentMs));
    // The filters are expected on every list of this page, so a completed one whose readable
    // filters lack them means the page listed unscoped and the matching response below would only
    // time out. Unreadable filters are logged, not judged.
    if (expectsSkill && outcome && 'status' in outcome && Array.isArray(entry.items) && !hasSkillItem(entry.items)) {
      failUnfiltered(new ListWithoutSkillFilterError());
    }
  };
  const onRequest = (request: Request) => {
    if (started === null || !isTraceList(request)) return;
    const items = filtersOf(request);
    seen.set(request, {method: request.method(), items, matched: carries(items, filters), sentMs: Date.now() - started});
  };
  // The status is recorded as the response arrives, so finishing (or the end of the wait) can log
  // it without another round trip to the browser.
  const onResponse = (response: Response) => {
    try {
      const entry = seen.get(response.request());
      if (entry) entry.status = response.status();
    } catch { /* logged without a status */ }
  };
  const onFinished = (request: Request) => {
    const entry = seen.get(request);
    if (!entry) return;
    if (entry.status !== undefined) {
      settle(request, {status: entry.status});
      return;
    }
    void request.response().then((response) => settle(request, response ? {status: response.status()} : {failure: 'no_response'}),
      () => settle(request, {failure: 'no_response'}));
  };
  const onFailed = (request: Request) => {
    if (!seen.has(request)) return;
    let failure = 'unknown';
    try { failure = request.failure()?.errorText || 'unknown'; } catch { /* keep unknown */ }
    settle(request, {failure});
  };
  page.on('request', onRequest);
  page.on('response', onResponse);
  page.on('requestfinished', onFinished);
  page.on('requestfailed', onFailed);
  try {
    // A named wait: a list that never answers fails here, not as an unexplained test timeout.
    // The predicate never throws: one that throws ends the wait.
    const pending = page.waitForResponse(r => {
      try {
        return isTraceList(r.request()) && carries(filtersOf(r.request()), filters);
      } catch {
        return false;
      }
    }, {timeout: 60_000});
    pending.catch(() => {});
    started = Date.now();
    await page.goto(`/dashboard/observe/${project}/llm-tracing?tab=traces&observeLinkFilter=${encodeURIComponent(JSON.stringify(filters))}`);
    const res = await Promise.race([pending, unfiltered]);
    expect(res.status()).toBe(200);
    return (await res.json()).result.table.map((row: { trace_id: string }) => row.trace_id);
  } finally {
    page.off('request', onRequest);
    page.off('response', onResponse);
    page.off('requestfinished', onFinished);
    page.off('requestfailed', onFailed);
    for (const [request, entry] of [...seen]) settle(request, entry.status !== undefined ? {status: entry.status} : null);
  }
}

const isSpanList = (request: Request) => {
  try {
    return request.method() !== 'OPTIONS' && new URL(request.url()).pathname.endsWith(SPAN_LIST_PATH);
  } catch {
    return false;
  }
};

/**
 * Log every span-list request sent from now on, as list() does for trace lists, so a failed wait
 * says whether the browser aborted the request, the server answered an error, or no request
 * carried the filter. Call the returned function once the wait is over: it logs what is left.
 */
function observeSpanLists(page: Page, filters: ReturnType<typeof item>[]) {
  const started = Date.now();
  const seen = new Map<Request, {method: string; items: unknown[] | null; matched: boolean; sentMs: number; status?: number}>();
  const settle = (request: Request, outcome: ListOutcome) => {
    const entry = seen.get(request);
    if (!entry) return;
    seen.delete(request);
    observe(listObservationLine(entry.method, entry.items, entry.matched, outcome, entry.sentMs, 'spans'));
  };
  const onRequest = (request: Request) => {
    if (!isSpanList(request)) return;
    const items = filtersOf(request);
    seen.set(request, {method: request.method(), items, matched: carries(items, filters), sentMs: Date.now() - started});
  };
  const onResponse = (response: Response) => {
    try {
      const entry = seen.get(response.request());
      if (entry) entry.status = response.status();
    } catch { /* logged without a status */ }
  };
  const onFinished = (request: Request) => {
    const entry = seen.get(request);
    if (!entry) return;
    if (entry.status !== undefined) {
      settle(request, {status: entry.status});
      return;
    }
    void request.response().then((response) => settle(request, response ? {status: response.status()} : {failure: 'no_response'}),
      () => settle(request, {failure: 'no_response'}));
  };
  const onFailed = (request: Request) => {
    if (!seen.has(request)) return;
    let failure = 'unknown';
    try { failure = request.failure()?.errorText || 'unknown'; } catch { /* keep unknown */ }
    settle(request, {failure});
  };
  page.on('request', onRequest);
  page.on('response', onResponse);
  page.on('requestfinished', onFinished);
  page.on('requestfailed', onFailed);
  return () => {
    page.off('request', onRequest);
    page.off('response', onResponse);
    page.off('requestfinished', onFinished);
    page.off('requestfailed', onFailed);
    for (const [request, entry] of [...seen]) settle(request, entry.status !== undefined ? {status: entry.status} : null);
  };
}

test('OBS-E2E-069: F2 correlate the skill and agent within one load', { tag:['@flow'], annotation:flowAnnotation({
  id:'OBS-E2E-069', area:'observe', userGoal:'Find traces where the chosen agent loaded the chosen skill',
  steps:['Serve one trace with independent agent scopes A and B', 'Filter first for A, then B, then a separate also-loaded group'],
  backendChecks:['The two SDK loads belong to different agents', 'The real list response rejects a cross-agent match but accepts the separate load group'],
}) }, async ({ scenario:s, probe, page }) => {
  test.setTimeout(180000);
  const timed = stepTimer();
  timed('obs-069.setup');
  const t = s.emit('python', [s.agent('agent-a',[s.refund],false),s.agent('agent-b',[s.tone],false)])!;
  timed('obs-069.emit');
  const rows = () => probe.tdb<{ project_id:string; agent_name:string; skill_id:string }>(`
    SELECT project_id, argMax(if(attrs_string['gen_ai.agent.name'] != '',
             attrs_string['gen_ai.agent.name'], attrs_string['fi.context.name']), _version) AS agent_name,
           argMax(attrs_string['fi.skill.id'], _version) AS skill_id
    FROM spans WHERE trace_id={t:String}
    GROUP BY project_id, trace_id, id
    HAVING argMax(is_deleted, _version) = 0 AND argMax(name, _version) = 'skill.load'
       AND argMax(attrs_string['fi.skill.version_id'], _version) != ''
    ORDER BY agent_name`, {t});
  await expect.poll(async () => (await rows()).map(r => [r.agent_name,r.skill_id]), POLL.SPAN_VISIBLE).toEqual([['agent-a',s.refund.id],['agent-b',s.tone.id]]);
  timed('obs-069.spans-visible');
  const p = (await rows())[0].project_id;
  expect(await list(page,p,[item('version_id',s.refund.version.id),item('agent','agent-a')])).toEqual([t]);
  timed('obs-069.list-agent-a');
  expect(await list(page,p,[item('version_id',s.refund.version.id),item('agent','agent-b')])).toEqual([]);
  timed('obs-069.list-agent-b');
  expect(await list(page,p,[item('version_id',s.refund.version.id),item('version_id',s.tone.version.id,1)])).toEqual([t]);
  timed('obs-069.list-groups');
});

test('OBS-E2E-070: reconcile scoped spans and skill-version cohorts', { tag:['@flow'], annotation:flowAnnotation({
  id:'OBS-E2E-070',area:'observe',userGoal:'Tell which spans ran after a skill was loaded, and inspect the overlapping version cohorts',
  steps:['Run requests for two agents that load different versions', 'Open the filtered span list and compare it with storage', 'Switch to the trace cohort and split the graph by version'],
  backendChecks:['Only spans stamped with the selected version are in the scoped span list','The version trace filter, cohort strip and split graph identify the same application request'],
}) }, async ({scenario:s,page,probe}) => {
  test.setTimeout(180000); page.setDefaultTimeout(30000);
  const timed = stepTimer();
  timed('obs-070.setup');
  const t = s.emit('python',[s.agent('support',[s.refund],false)])!;
  const other = s.emit('python',[s.agent('writing',[s.tone],false)])!;
  timed('obs-070.emit');
  const [project] = await probe.pg<{id:string}>('SELECT id FROM tracer_project WHERE name=$1',[s.project]);
  const params = {p:project.id,t,v:s.refund.version.id};
  const read = () => probe.tdb<{id:string;name:string}>("SELECT id,name FROM spans FINAL WHERE project_id={p:UUID} AND trace_id={t:String} AND has(JSONExtract(attributes_extra,'fi.skills.version_ids','Array(String)'),{v:String}) ORDER BY id",params);
  await expect.poll(async () => (await read()).map(r=>r.name),POLL.SPAN_VISIBLE).toContain('prepare answer');
  timed('obs-070.spans-visible');
  const filter = [item('in_scope',s.refund.version.id)];
  const versionFilter = [item('version_id',s.refund.version.id)];
  // A named wait with its own timeout (not the page's 30 s default). The predicate never throws:
  // one that throws ends the wait.
  const pending = page.waitForResponse(r => {
    try {
      return isSpanList(r.request()) && (r.request().postData()||r.url()).includes(s.refund.version.id);
    } catch {
      return false;
    }
  }, {timeout: 60_000});
  pending.catch(() => {});
  const stopObservingSpanLists = observeSpanLists(page, filter);
  const res = await page.goto(`/dashboard/observe/${project.id}/llm-tracing?tab=traces&selectedTab=spans&observeLinkFilter=${encodeURIComponent(JSON.stringify(filter))}`)
    .then(() => pending)
    .finally(stopObservingSpanLists);
  expect(res.status()).toBe(200);
  const rows = (await res.json()).result.table as {span_id:string;trace_id:string}[];
  expect(rows.map(row=>row.span_id).sort()).toEqual((await read()).map(row=>row.id));
  expect(rows.some(row=>row.trace_id===other)).toBe(false);
  timed('obs-070.list-spans');
  type CohortObservation = | { observed: false } | { observed: true; status: number; complete: boolean; traces: number | null; code?: unknown; elapsedMs: number | null };
  const cohortObservation = page.waitForResponse((response) => {
    let pathname: string;
    let body: unknown;
    try {
      pathname = new URL(response.url()).pathname;
      body = response.request().postDataJSON();
    } catch {
      return false;
    }
    return isSkillCohortRequest(response.request().method(), pathname, body,
      {projectId: project.id, versionId: s.refund.version.id});
  }, {timeout: 0}).then(async (response): Promise<CohortObservation> => {
    const status = response.status();
    const timing = response.request().timing();
    const elapsedMs = timing.responseEnd > 0 ? timing.responseEnd : timing.responseStart > 0 ? timing.responseStart : null;
    if (status !== 200) {
      const code = await response.json().then((body: {code?: unknown}) => body?.code, () => undefined);
      return {observed: true, status, complete: false, traces: null, code, elapsedMs};
    }
    const completionError = await response.finished().catch(() => new Error('incomplete'));
    if (completionError) return {observed: true, status, complete: false, traces: null, elapsedMs};
    try {
      const payload = await response.json() as {result?: {summary?: {traces?: unknown}}};
      const value = payload?.result?.summary?.traces;
      const traces = typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? value : null;
      return {observed: true, status, complete: true, traces, elapsedMs};
    } catch {
      return {observed: true, status, complete: false, traces: null, elapsedMs};
    }
  }).catch((): CohortObservation => ({observed: false}));

  expect(await list(page,project.id,versionFilter)).toEqual([t]);
  timed('obs-070.list-traces');
  // Keep API evidence and the original UI check within one configured expect
  // deadline. The response is observed passively before navigation; it is not
  // reissued, and a slow API cannot give the locator a fresh timeout.
  const uiDeadline = Date.now() + 10_000; // playwright.config.ts expect.timeout
  const remainingMs = () => Math.max(1, uiDeadline - Date.now());
  let deadlineTimer: ReturnType<typeof setTimeout> | undefined;
  try {
    const observationByDeadline = Promise.race([cohortObservation,
      new Promise<null>((resolve) => { deadlineTimer = setTimeout(() => resolve(null), remainingMs()); })]);
    const region = page.getByRole('region',{name:'Traces matching these filters'});
    const tracesMetric = region.getByText('Traces',{exact:true}).locator('..');
    const [apiResult, uiResult] = await Promise.allSettled([observationByDeadline,
      expect(tracesMetric).toHaveText('Traces1',{timeout:remainingMs()})]);
    if (apiResult.status === 'rejected') throw new Error('OBS-E2E-070 cohort response observation failed');
    const api = apiResult.value;
    // Recorded before any assertion, so CI shows what the projection answered, pass or fail.
    observe(api?.observed
      ? cohortObservationLine(api.status, api.code, api.elapsedMs) : cohortObservationLine(null, 'not_observed', null));
    expect(api?.observed, 'OBS-E2E-070 matching cohort POST was observed').toBe(true);
    if (!api?.observed) throw new Error('OBS-E2E-070 matching cohort POST was not observed');
    expect(api.status, 'OBS-E2E-070 cohort response status').toBe(200);
    expect(api.complete, 'OBS-E2E-070 cohort response completed').toBe(true);
    expect(typeof api.traces, 'OBS-E2E-070 cohort summary count is numeric').toBe('number');
    expect(api.traces, 'OBS-E2E-070 cohort summary trace count').toBe(1);
    if (uiResult.status === 'rejected') throw uiResult.reason;
  } finally {
    if (deadlineTimer) clearTimeout(deadlineTimer);
  }
  timed('obs-070.cohort');
  const split = page.getByLabel('Split by skill version',{exact:true});
  if (!await split.isVisible()) {
    await page.getByTestId('graph-metric-picker-trigger').first().click();
    await page.getByPlaceholder('Search metrics...').fill('Latency');
    await page.getByRole('button',{name:'Latency',exact:true}).click();
  }
  await split.check();
  await expect(page.getByText('Cohorts overlap; not additive.',{exact:false})).toBeVisible({timeout:45000});
  await page.getByText('View values and sample counts',{exact:true}).click();
  await expect(page.getByRole('table',{name:/by skill version/})).toContainText(s.refund.name);
  timed('obs-070.split-graph');
});
