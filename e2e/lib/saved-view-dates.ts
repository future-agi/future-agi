import type { APIRequestContext, Page, Request, TestInfo } from '@playwright/test';
import { expect } from './fixtures';
import { sendTrace, type SeededTrace } from './otlp';
import { POLL, type StateProbe } from './state-probe';
import { E2E } from './env';
import type { TestActor } from './provisioning';

// Shared by the saved-view-preset-dates*.spec.ts files (OBS-E2E-038..051),
// split so each file runs in about two minutes and the shards can spread them.

// Saved-view create endpoint (tracer/urls.py `saved-views`). Wire body pinned
// from a request captured from the Save view dialog on dev:
// { project_id, name, tab_type, config: { display: { …, dateFilter }, filters,
//   extra_filters, compare_filters?, compare_date_filter? } }.
const SAVED_VIEWS_PATH = '/tracer/saved-views/';
// The list endpoints the trace and span grids post to (frontend/src/utils/axios.js
// getTracesForObserveProject / getSpansForObserveProject). Body pinned from
// TraceGrid.jsx / SpanGrid.jsx buildParams:
// { project_id, page_size, filters: JSON.stringify([...filters, created_at]) }.
export const TRACE_LIST_PATH = '/tracer/trace/list_traces_of_session/';
export const SPAN_LIST_PATH = '/tracer/observation-span/list_spans_observe/';
// The Sessions and Users lists (axios.js projectSessionList / getUsersList).
// Read aliases: POST with the same fields as the GET query when the contract
// allows it, so both shapes are read below.
export const SESSION_LIST_PATH = '/tracer/trace-session/list_sessions/';
export const USER_LIST_PATH = '/tracer/users/';
// The trace graph endpoint (axios.js getTraceGraphData); the compare graph is
// the one place the compare date is sent. Body captured with page.on('request'):
// { project_id, interval, property, req_data_config, filters: [...] }.
export const TRACE_GRAPH_PATH = '/tracer/trace/get_graph_methods/';
// Browser-side waits — sized like the sibling observe specs.
export const UI_READY = 60_000;
// The Observe date dropdown's presets (LLMTracing/ObserveToolbar.jsx DATE_OPTIONS).
const PRESETS = ['Today', 'Yesterday', '7D', '30D', '3M', '6M', '12M'] as const;
export type Preset = (typeof PRESETS)[number];
export type Option = Preset | 'Custom';
const OPTIONS: Option[] = [...PRESETS, 'Custom'];
// A bookmark costs a full page load (5-14 s on CI), a saved-view tab click 2-3 s.
// Every surface resolves a linked or saved date through one hook
// (useLLMTracingFilters -> resolvePresetDateFilter), and timeWindowPresets.test.js
// pins each preset's window. So the trace list (OBS-E2E-043) loads a bookmark
// for every option, and each other surface loads one day preset, one rolling
// preset and Custom. Both rotate across surfaces, and every saved-view tab
// loop still opens all eight options.
type Spot = { day: 'Today' | 'Yesterday'; rolling: Preset } | null;
export const bookmarkOptions = (spot: Spot): Option[] =>
  spot === null ? OPTIONS : [spot.day, spot.rolling, 'Custom'];
// Annotation wording for which presets a surface's bookmarks load.
export const bookmarkedPresets = (spot: Spot) =>
  spot === null ? 'each preset and Custom' : `${spot.day}, ${spot.rolling} and Custom`;
type DateFilter = { dateFilter: string[]; dateOption: string };
export type Window = { local: string[]; iso: string[] };
export type View = { option: Option; name: string; id: string };

const pad = (n: number) => String(n).padStart(2, '0');
// frontend/src/utils/report-utils.js formatDate: "yyyy-MM-dd HH:mm:ss", local time.
const formatLocal = (d: Date) =>
  `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ` +
  `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;

// A one-day range `daysAgo` days back. Past ~366 days it is outside even the
// 12M window, so a view still querying it lists none of today's or
// yesterday's rows. The harness has no clock control, so aged views are
// planted on the wire instead of waited out.
export const staleRange = (daysAgo: number) => {
  const start = new Date();
  start.setHours(0, 0, 0, 0);
  start.setDate(start.getDate() - daysAgo);
  const end = new Date(start);
  end.setDate(end.getDate() + 1);
  return [formatLocal(start), formatLocal(end)];
};
export const toIso = (range: string[]) => range.map((d) => new Date(d).toISOString());

// The window each preset resolves to right now, computed in the browser so it
// shares the app's timezone. Mirrors timeWindowPresets.js presetToRange +
// observePresetDateFilter: day presets on local midnights; rolling presets end
// at the next local midnight and start `duration` back, floored to the UTC
// hour; months subtract like date-fns (day clamped to the target month).
export async function presetWindows(page: Page): Promise<Record<Preset, Window>> {
  return page.evaluate(() => {
    const p2 = (n: number) => String(n).padStart(2, '0');
    const fmt = (d: Date) =>
      `${d.getFullYear()}-${p2(d.getMonth() + 1)}-${p2(d.getDate())} ` +
      `${p2(d.getHours())}:${p2(d.getMinutes())}:${p2(d.getSeconds())}`;
    const addDays = (d: Date, n: number) => {
      const r = new Date(d);
      r.setDate(r.getDate() + n);
      return r;
    };
    const subMonths = (d: Date, n: number) => {
      const r = new Date(d);
      const day = r.getDate();
      r.setDate(1);
      r.setMonth(r.getMonth() - n);
      const last = new Date(r.getFullYear(), r.getMonth() + 1, 0).getDate();
      r.setDate(Math.min(day, last));
      return r;
    };
    const floorHour = (d: Date) =>
      new Date(Math.floor(d.getTime() / 3_600_000) * 3_600_000);
    const now = new Date();
    const dayStart = new Date(now.getFullYear(), now.getMonth(), now.getDate());
    const tomorrow = addDays(dayStart, 1);
    const ranges: Record<string, Date[]> = {
      Today: [dayStart, tomorrow],
      Yesterday: [addDays(dayStart, -1), dayStart],
      '7D': [floorHour(addDays(now, -7)), tomorrow],
      '30D': [floorHour(addDays(now, -30)), tomorrow],
      '3M': [floorHour(subMonths(now, 3)), tomorrow],
      '6M': [floorHour(subMonths(now, 6)), tomorrow],
      '12M': [floorHour(subMonths(now, 12)), tomorrow],
    };
    return Object.fromEntries(
      Object.entries(ranges).map(([k, [s, e]]) => [
        k,
        { local: [fmt(s), fmt(e)], iso: [s.toISOString(), e.toISOString()] },
      ]),
    );
  }) as Promise<Record<Preset, Window>>;
}

// A read request's fields, from the POST body or the GET query.
const wire = (r: Request): Record<string, unknown> =>
  r.method() === 'POST'
    ? ((r.postDataJSON() as Record<string, unknown> | null) ?? {})
    : Object.fromEntries(new URL(r.url()).searchParams);

// The created_at window a list or graph request carries. List requests send
// filters as a JSON string, graph bodies as an array.
export const requestWindow = (r: Request): string[] | null => {
  const raw = wire(r).filters ?? [];
  const filters = (typeof raw === 'string' ? JSON.parse(raw) : raw) as Array<{
    column_id: string;
    filter_config: { filter_value: string[] };
  }>;
  return filters.find((f) => f.column_id === 'created_at')?.filter_config.filter_value ?? null;
};

// Collects every read of `path` for one project, so a step can require that
// none of them went out with the stored window. A null project matches the
// workspace-wide reads (/dashboard/users and a user's detail page), which
// send no project_id.
export const captureRequests = (page: Page, path: string, projectId: string | null) => {
  const captured: Request[] = [];
  page.on('request', (r) => {
    const project = wire(r).project_id;
    if ((r.method() === 'POST' || r.method() === 'GET')
        && new URL(r.url()).pathname === path
        && (projectId === null ? project == null : project === projectId)) {
      captured.push(r);
    }
  });
  return captured;
};

// A saved-view tab's <button> is labelled by its tooltip title, "<name>" or
// "<name> · Press <n>" while inactive with a shortcut
// (components/observe-tabs/CustomViewTab.jsx); its draggable wrapper
// (role=button, aria-roledescription=sortable) shares the text, not the label.
export const viewTab = (page: Page, name: string) => page.getByLabel(new RegExp(`^${name}( ·|$)`));

export const urlDateFilter = (page: Page, key: string): DateFilter | null => {
  const raw = new URL(page.url()).searchParams.get(key);
  return raw === null ? null : (JSON.parse(raw) as DateFilter);
};

// Real rows carry row-id; AG Grid's hidden loading stub (.ag-row-loading,
// text "ERR") does not. Sorted, so rows sharing a timestamp compare as a set.
// With no column, the rows are read by their row-id.
const gridRows = (page: Page, colId: string | null) =>
  colId === null
    ? page.locator('.clean-data-table:visible .ag-row[row-id]')
      .evaluateAll((rows) => rows.map((r) => r.getAttribute('row-id') ?? '').sort())
    : page.locator(`.clean-data-table:visible .ag-row[row-id] [col-id="${colId}"]`)
      .evaluateAll((cells) => cells.map((c) => (c.textContent ?? '').trim()).sort());

// A long window over a busy stack can stop at the backend's scan budget
// (`scan_budget_exceeded`); the cursor pager then shows "Preparing exact
// results" with a Continue search button instead of rows
// (LLMTracing/ListCursorContinuationNotice.jsx, and the Users grid's own).
// Press it as a user would, a bounded number of times per step, so the row
// check reads the finished result rather than the paused one.
const MAX_CONTINUE_CLICKS = 10;
type UserViewportFrame = {
  top: number; height: number; full: number;
  rows: { user: string; rowId: string | null | undefined; rowIndex: number }[];
};
export type UserViewportWalk = { dateOption: string | undefined; apiIds: string[]; renderedIds: string[]; frames: UserViewportFrame[] };
export const userViewportWitness = new WeakMap<Page, { latest: Promise<string[]>; walks: UserViewportWalk[] }>();
export const readRows = async (
  page: Page, colId: string | null, keep: (row: string) => boolean, state: { clicks: number },
) => {
  const resume = page.getByRole('button', { name: 'Continue search', exact: true })
    .filter({ visible: true });
  if (state.clicks < MAX_CONTINUE_CLICKS && (await resume.count()) > 0) {
    state.clicks += 1;
    await resume.first().click();
  }
  const witness = userViewportWitness.get(page);
  if (colId === 'user_id' && witness) {
    const apiIds = (await witness.latest).slice().sort();
    if (apiIds.length === 0) {
      // UsersView hides the grid after a confirmed empty first page; the
      // UsersEmptyScreen is the UI witness, not a viewport we can wheel-scroll.
      await expect(page.getByText('Set up telemetry', { exact: true }))
        .toBeVisible({ timeout: UI_READY });
      await expect(page.getByText("Configure your application to send user ID's to Future AGI", { exact: true }))
        .toBeVisible({ timeout: UI_READY });
      await expect(page.locator('.clean-data-table:visible'))
        .toHaveCount(0, { timeout: UI_READY });
      const rendered = await gridRows(page, colId);
      expect(rendered, 'confirmed empty Users UI must equal actual API page').toEqual(apiIds);
      witness.walks.push({
        dateOption: urlDateFilter(page, 'userDateFilter')?.dateOption,
        apiIds, renderedIds: rendered, frames: [],
      });
      return rendered.filter(keep);
    }
    const viewport = page.locator('.clean-data-table:visible .ag-body-viewport');
    await viewport.hover(); await page.mouse.wheel(0, -10000);
    await expect.poll(() => viewport.evaluate(el => el.scrollTop), {timeout:UI_READY}).toBe(0);
    const seen = new Set<string>(); const frames: UserViewportFrame[] = [];
    for (let step=0;step<20;step++) {
      // Two animation frames let AG Grid render the wheel-driven viewport;
      // no API rows are inserted into the DOM and no expected set is reduced.
      await page.evaluate(() => new Promise<void>(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>resolve()))));
      const rows=await page.locator('.clean-data-table:visible .ag-center-cols-container .ag-row[row-id] [col-id="user_id"]').evaluateAll(cells=>cells.map(c=>({user:(c.textContent??'').trim(),rowId:c.closest('.ag-row')?.getAttribute('row-id'),rowIndex:Number(c.closest('.ag-row')?.getAttribute('row-index'))})));
      rows.forEach(r=>seen.add(r.user));
      const pos=await viewport.evaluate(el=>({top:el.scrollTop,height:el.clientHeight,full:el.scrollHeight}));
      frames.push({...pos,rows});
      if(pos.top+pos.height>=pos.full-1)break;
      await viewport.hover();await page.mouse.wheel(0,Math.max(120,pos.height*0.8));
      await expect.poll(()=>viewport.evaluate(el=>el.scrollTop),{timeout:UI_READY}).toBeGreaterThan(pos.top);
    }
    const rendered=[...seen].sort();
    expect(rendered,'wheel-walked complete rendered IDs must equal actual API page').toEqual(apiIds);
    const item={dateOption:urlDateFilter(page,'userDateFilter')?.dateOption,apiIds,renderedIds:rendered,frames};witness.walks.push(item);
    return rendered.filter(keep);
  }
  return (await gridRows(page, colId)).filter(keep);
};

export type Seeded = {
  projectId: string; today: SeededTrace; yesterday: SeededTrace;
  // The curated session ids, which the Sessions grid uses as row-id; the
  // session cell's text can still show the id before the name resolves.
  sessionIds: { today: string; yesterday: string };
  names: {
    todayRoot: string; todayChild: string; yesterdayRoot: string; yesterdayChild: string;
    todaySession: string; yesterdaySession: string; todayUser: string; yesterdayUser: string;
  };
};

// One trace now and one yesterday at local noon, in a project of its own, each
// in its own session and from its own user, so Today, Yesterday and the
// rolling presets each select a distinct set of traces, spans, sessions and users.
// Session and user identity, set the way catalog-user-parity.spec.ts does: on
// both spans, with the observe project type the converter reads users under.
export const identity = (session: string, user: string) => {
  const attributes = { 'session.id': session, 'user.id': user };
  return {
    resourceAttributes: { project_type: 'observe' },
    rootAttributes: attributes,
    childAttributes: { ...attributes, 'fi.span.kind': 'llm' },
  };
};

export async function seedTwoDays(
  actor: TestActor, probe: StateProbe, req: APIRequestContext, suffix: string,
  // One user behind both traces, so that user's detail page has a row on
  // each day.
  { oneUser = false }: { oneUser?: boolean } = {},
): Promise<Seeded> {
  const projectName = `e2e-svdates-${suffix}`;
  const names = {
    todayRoot: `e2e.svd-today-${suffix}`, todayChild: `e2e.svd-today-llm-${suffix}`,
    yesterdayRoot: `e2e.svd-yesterday-${suffix}`, yesterdayChild: `e2e.svd-yesterday-llm-${suffix}`,
    todaySession: `e2e-svd-session-today-${suffix}`, yesterdaySession: `e2e-svd-session-yesterday-${suffix}`,
    todayUser: `e2e-svd-user-today-${suffix}`, yesterdayUser: `e2e-svd-user-yesterday-${suffix}`,
  };
  const yesterdayNoon = new Date();
  yesterdayNoon.setDate(yesterdayNoon.getDate() - 1);
  yesterdayNoon.setHours(12, 0, 0, 0);
  const yesterdayNs = BigInt(yesterdayNoon.getTime()) * 1_000_000n;

  const today = await sendTrace(req, {
    collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey, secretKey: actor.secretKey,
    projectName, rootName: names.todayRoot, childName: names.todayChild,
    ...identity(names.todaySession, names.todayUser),
  });
  const yesterday = await sendTrace(req, {
    collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey, secretKey: actor.secretKey,
    projectName, rootName: names.yesterdayRoot, childName: names.yesterdayChild,
    ...identity(names.yesterdaySession, oneUser ? names.todayUser : names.yesterdayUser),
    startTimeUnixNano: yesterdayNs, endTimeUnixNano: yesterdayNs + 50_000_000n,
  });
  // The collector creates the project row while it handles the send, so the
  // id is known before the spans land. project_id leads the spans sorting key:
  // with it the FINAL probes below read this project only, not every project.
  let projects: { id: string }[] = [];
  await expect.poll(async () => (projects = await probe.pg<{ id: string }>(
    'SELECT id FROM tracer_project WHERE name = $1 AND organization_id = $2',
    [projectName, actor.organizationId])), POLL.SPAN_VISIBLE).toHaveLength(1);
  const projectId = projects[0].id;
  // The two traces are independent, so their ClickHouse waits run together.
  await Promise.all([today, yesterday].map((t) => expect.poll(async () => {
    const rows = await probe.ch<{ n: string }>(
      'SELECT count() AS n FROM spans FINAL WHERE project_id = {p:UUID} AND trace_id = {t:String}',
      { p: projectId, t: t.traceId });
    return Number(rows[0].n);
  }, POLL.SPAN_VISIBLE).toBe(t.spanIds.length)));
  const sessionOf = async (t: SeededTrace) => {
    const rows = await probe.ch<{ s: string }>(
      'SELECT DISTINCT toString(trace_session_id) AS s FROM spans FINAL WHERE project_id = {p:UUID} AND trace_id = {t:String} AND trace_session_id IS NOT NULL',
      { p: projectId, t: t.traceId });
    return rows.map((r) => r.s);
  };
  const [todaySession, yesterdaySession] = await Promise.all([today, yesterday].map(async (t) => {
    let found: string[] = [];
    await expect.poll(async () => (found = await sessionOf(t)), POLL.SPAN_VISIBLE).toHaveLength(1);
    return found[0];
  }));
  const sessionIds = { today: todaySession, yesterday: yesterdaySession };
  return { projectId, today, yesterday, names, sessionIds };
}

// A null project creates a workspace view: the /dashboard/users tabs
// (tab_type users) and the user detail tabs (tab_type user_detail).
export async function createViews(
  actor: TestActor, projectId: string | null,
  tabType: 'traces' | 'spans' | 'sessions' | 'users' | 'user_detail', label: string,
  suffix: string, config: (option: Option) => Record<string, unknown>,
): Promise<View[]> {
  const views: View[] = [];
  for (const option of OPTIONS) {
    const name = `e2e-svd-${label}-${option}-${suffix}`;
    const created = await actor.api.post<{ result: { id: string } }>(SAVED_VIEWS_PATH, {
      ...(projectId === null ? {} : { project_id: projectId }),
      name, tab_type: tabType, config: config(option),
    });
    views.push({ option, name, id: created.result.id });
  }
  return views;
}

// Opening a view must not save it back: every row still holds what was stored.
export async function expectStoredUnchanged(
  probe: StateProbe, views: View[], jsonPath: string, expected: (v: View) => DateFilter,
) {
  const rows = await probe.pg<{ id: string; date_filter: DateFilter }>(
    `SELECT id::text AS id, config${jsonPath} AS date_filter FROM tracer_saved_view WHERE id = ANY($1::uuid[])`,
    [views.map((v) => v.id)]);
  expect(rows).toHaveLength(views.length);
  for (const row of rows) {
    const view = views.find((v) => v.id === row.id) as View;
    expect(row.date_filter, `stored date of ${view.option}`).toEqual(expected(view));
  }
}

// Opens a list on its default tab and waits for its first load, so that load
// cannot land after a saved view's tab is clicked and be mistaken for it.
export async function openDefaultList(page: Page, url: string, listPath: string, firstView: string) {
  const firstLoad = page.waitForResponse((r) =>
    new URL(r.url()).pathname === listPath && r.request().method() !== 'OPTIONS',
    { timeout: UI_READY });
  await page.goto(url, { waitUntil: 'domcontentloaded' });
  await firstLoad;
  await expect(viewTab(page, firstView)).toBeVisible({ timeout: UI_READY });
}

// One preset or Custom view opened from the tab bar: the URL date param and
// every list request carry the preset as of now (or the stored Custom range),
// and the grid lists exactly the rows that window selects.
export async function openListView(page: Page, opts: {
  view: View; dateKey: string; stored: string[]; requests: Request[];
  listPath: string; colId: string | null; rows: Record<Option, string[]>;
  // Workspace-wide lists also hold other flows' rows from the same worker
  // org; `keep` narrows the exact-set check to this flow's own rows.
  keep?: (row: string) => boolean;
}) {
  const { view, dateKey, stored, requests, listPath, colId, rows, keep = () => true } = opts;
  // A UTC-hour or midnight boundary can pass between computing the
  // expectation and the app resolving the preset; accept either side.
  const before = await presetWindows(page);
  requests.length = 0;
  const response = page.waitForResponse((r) =>
    new URL(r.url()).pathname === listPath && r.request().method() !== 'OPTIONS',
    { timeout: UI_READY });
  await viewTab(page, view.name).click();
  await response;
  const after = await presetWindows(page);

  // The tab switch seeds the URL with this view's stored filter; the list
  // response above lands after the hook has rewritten it.
  await expect.poll(() => urlDateFilter(page, dateKey)?.dateOption, { timeout: UI_READY })
    .toBe(view.option);
  if (view.option === 'Custom') {
    expect(urlDateFilter(page, dateKey)).toEqual({ dateFilter: stored, dateOption: 'Custom' });
    expect(requests.length).toBeGreaterThan(0);
    for (const r of requests) expect(requestWindow(r)).toEqual(toIso(stored));
  } else {
    const candidates = [before[view.option], after[view.option]];
    expect(candidates.map((w) => ({ dateFilter: w.local, dateOption: view.option })),
      `URL date filter for ${view.option}`).toContainEqual(urlDateFilter(page, dateKey));
    expect(requests.length).toBeGreaterThan(0);
    for (const r of requests) {
      expect(candidates.map((w) => w.iso), `request window for ${view.option}`)
        .toContainEqual(requestWindow(r));
    }
  }
  const resumes = { clicks: 0 };
  await expect.poll(() => readRows(page, colId, keep, resumes), { timeout: UI_READY })
    .toEqual([...rows[view.option]].sort());
}

// One preset or Custom bookmark opened by a full page load: every list
// request since navigation began carries the preset as of now (or the
// stored Custom range), the URL date param is rewritten (or kept), and the
// grid lists exactly the rows that window selects.
export async function openBookmark(page: Page, opts: {
  option: Option; url: string; dateKey: string; stored: string[]; requests: Request[];
  listPath: string; colId: string | null; rows: Record<Option, string[]>;
  keep?: (row: string) => boolean;
}) {
  const { option, url, dateKey, stored, requests, listPath, colId, rows, keep = () => true } = opts;
  const before = await presetWindows(page);
  requests.length = 0;
  const firstLoad = page.waitForResponse((r) =>
    new URL(r.url()).pathname === listPath && r.request().method() !== 'OPTIONS',
    { timeout: UI_READY });
  await page.goto(url, { waitUntil: 'domcontentloaded' });
  await firstLoad;
  if (option === 'Custom') {
    expect(urlDateFilter(page, dateKey)).toEqual({ dateFilter: stored, dateOption: 'Custom' });
    expect(requests.length).toBeGreaterThan(0);
    for (const r of requests) expect(requestWindow(r)).toEqual(toIso(stored));
  } else {
    await expect.poll(() => urlDateFilter(page, dateKey), { timeout: UI_READY })
      .not.toEqual({ dateFilter: stored, dateOption: option });
    const after = await presetWindows(page);
    const candidates = [before[option], after[option]];
    expect(candidates.map((w) => ({ dateFilter: w.local, dateOption: option })),
      `URL date filter for ${option}`).toContainEqual(urlDateFilter(page, dateKey));
    expect(requests.length).toBeGreaterThan(0);
    for (const r of requests) {
      expect(candidates.map((c) => c.iso), `request window for ${option}`)
        .toContainEqual(requestWindow(r));
    }
  }
  const resumes = { clicks: 0 };
  await expect.poll(() => readRows(page, colId, keep, resumes), { timeout: UI_READY })
    .toEqual([...rows[option]].sort());
}

// Bookmarks: the same date params, arriving in a link instead of a saved view.
// A bookmark of a preset carries the dates it resolved to when it was made;
// a full page load of it must query and show the preset as of now.
export const bookmark = (base: string, params: Record<string, unknown>) => {
  const search = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    search.set(k, typeof v === 'string' ? v : JSON.stringify(v));
  }
  return `${base}${base.includes('?') ? '&' : '?'}${search.toString()}`;
};

export async function attachSeeded(testInfo: TestInfo, body: Record<string, unknown>) {
  await testInfo.attach('seeded', {
    body: JSON.stringify(body, (_, v) => (typeof v === 'bigint' ? v.toString() : v), 2),
    contentType: 'application/json',
  });
}
