import type { BrowserContext, Page, Request, Route } from '@playwright/test';
import { test, expect } from '../../lib/skill-trace-scenario';
import { flowAnnotation } from '../../lib/flow-meta';
import { POLL } from '../../lib/state-probe';
import { PAGER_VIEWPORT, UI_READY, collectGridRowIds, pagerButton, readPager, waitForCurrentPage } from '../../lib/pager';
import { SPAN_LIST_PATH, TRACE_LIST_PATH, hasSkillItem, traceListFilters } from '../../lib/skill-cohort-request';
import { seedAgentSkillsScenario } from '../../lib/simulate-seed';

// Switching skill traces off while their screens are open, against the real stack.
//
// Where the switch comes from. The app reads `skillTraces` from, in order: a test override, a
// PostHog false, the runtime config the container writes (/config.js, VITE_SKILL_TRACES, from
// frontend/docker-entrypoint.sh), then a PostHog true (frontend/src/sections/skills/runtime/
// skillTracesFlag.js). This stack cannot answer as PostHog: the frontend reads its PostHog key and
// host only at build time (src/config-global.js), the E2E image is built without them and
// docker-entrypoint.sh has no runtime entry for them, so the SDK never loads, never asks for
// flags, and nothing under e2e/ serves a flags endpoint. These flows therefore switch traces the
// one real way this stack has: /config.js is served as the container writes it with
// VITE_SKILL_TRACES=off, and each open page is reloaded, since the app reads that file once per
// page load. The app's test override is never used.
//
// Not covered here, for that reason: a PostHog false overriding an enabled build, and the switch
// landing on a page that stays mounted (the flag listeners re-rendering the tab, the agent card and
// the lists, and the list's request-time check against a cursor AG Grid continues). Those need a
// PostHog key in the E2E image and a flags endpoint the SDK can reach.

test.describe.configure({ timeout: 300_000 });

const item = (field: string, value: string, group = 0) => ({ column_id: `skill.${field}`, group,
  filter_config: { col_type: 'SKILL', filter_type: 'text', filter_op: 'equals', filter_value: value } });

const observeList = (project: string, filters: ReturnType<typeof item>[], selectedTab: 'trace' | 'spans') =>
  `/dashboard/observe/${project}/llm-tracing?tab=traces&selectedTab=${selectedTab}`
  + `&observeLinkFilter=${encodeURIComponent(JSON.stringify(filters))}`;

// Live skill loads with a verified version, after collapsing revisions (as skill-traces.spec.ts reads them).
const verifiedLoads = `(SELECT project_id, trace_id,
    argMax(attrs_string['fi.skill.id'], _version) AS skill_id,
    argMax(attrs_string['fi.skill.version_id'], _version) AS skill_version_id,
    argMax(if(attrs_string['gen_ai.agent.name'] != '', attrs_string['gen_ai.agent.name'],
              attrs_string['fi.context.name']), _version) AS agent_name
  FROM spans GROUP BY project_id, trace_id, id
  HAVING argMax(is_deleted, _version) = 0 AND argMax(name, _version) = 'skill.load'
     AND argMax(attrs_string['fi.skill.version_id'], _version) != '')`;

// A landing read is answered well inside the 5 s the app keeps a read fresh (src/app.jsx), so a
// second endpoint-1 read inside this window is a second request, not a stale refetch.
const LANDING_QUIET_MS = 3_000;
// Longer than SKILL_TRACES_FLAG_WAIT_MS (4 s), the one timer the flag starts on a page.
const OFF_QUIET_MS = 6_000;

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);

// ---------------------------------------------------------------------------
// The runtime config, as the container serves it or as it would with VITE_SKILL_TRACES=off.

// The entry exactly as docker-entrypoint.sh writes it: `  VITE_SKILL_TRACES: "value",`.
const TRACES_ENTRY = /^(\s*VITE_SKILL_TRACES:\s*)"[^"\\]*"/m;

async function runtimeConfig(context: BrowserContext) {
  let off = false;
  const served = { deployed: 0, off: 0, unmatched: 0 };
  // journey: the one skill-traces switch this stack has; serves the container's own /config.js with VITE_SKILL_TRACES=off and never answers for the API (see the header: no PostHog flags endpoint)
  await context.route((url) => url.pathname === '/config.js', async (route) => {
    if (!off) {
      served.deployed += 1;
      await route.continue().catch(() => {});
      return;
    }
    try {
      const response = await route.fetch();
      const body = await response.text();
      if (TRACES_ENTRY.test(body)) served.off += 1;
      else served.unmatched += 1;
      await route.fulfill({ status: response.status(), contentType: 'application/javascript',
        body: body.replace(TRACES_ENTRY, '$1"off"') });
    } catch {
      // The page navigated away while its config was in flight.
      await route.abort().catch(() => {});
    }
  });
  return { served, switchOff: () => { off = true; }, restore: () => { off = false; } };
}

// journey: read-only, in an assertion: which runtime config the page loaded
const runtimeSetting = (page: Page) => page.evaluate(() =>
  (window as Window & { __FUTURE_AGI_CONFIG__?: Record<string, unknown> }).__FUTURE_AGI_CONFIG__?.VITE_SKILL_TRACES);

// ---------------------------------------------------------------------------
// Every skill-trace read a page sends, and every trace or span list request.

type Phase = 'on' | 'off' | 'resume';
type Kind = 'usage' | 'runtime' | 'traces' | 'spans';
type Read = { kind: Kind; phase: Phase; params: Record<string, unknown>; filters: unknown[] | null };

// src/api/skills/endpoints.js RUNTIME_ROUTES besides usage, and the Observe skill projection behind
// the Skills column and the cohort strip (src/utils/axios.js traceSkillsEndpoint).
const RUNTIME_PATHS = ['/model-hub/skills/comparison/', '/model-hub/skills/filter-values/', '/model-hub/skills/loads/',
  '/tracer/trace/skill-projection/'];

function kindOf(request: Request): Kind | null {
  if (request.method() === 'OPTIONS') return null;
  let path = '';
  try {
    path = new URL(request.url()).pathname;
  } catch {
    return null;
  }
  if (path.endsWith('/model-hub/skills/usage/')) return 'usage';
  if (RUNTIME_PATHS.some((runtimePath) => path.endsWith(runtimePath))) return 'runtime';
  if (path.endsWith(TRACE_LIST_PATH)) return 'traces';
  if (path.endsWith(SPAN_LIST_PATH)) return 'spans';
  return null;
}

/** The query of a GET, or the JSON body of a list POST. Never throws. */
function paramsOf(request: Request): Record<string, unknown> {
  try {
    if (request.method() === 'GET') return Object.fromEntries(new URL(request.url()).searchParams);
    const body: unknown = request.postDataJSON();
    return isRecord(body) ? body : {};
  } catch {
    return {};
  }
}

const filtersOf = (request: Request) => traceListFilters(request.method(), request.url(), () => request.postDataJSON());

/** One open page and the reads it sends, each counted against the phase of the document that sent it. */
function surface(page: Page) {
  const reads: Read[] = [];
  let phase: Phase = 'on';
  let next: Phase = 'on';
  // The phase changes when a navigation commits, so a late request from the document being left
  // still counts against the phase it was sent in.
  page.on('framenavigated', (frame) => {
    if (frame === page.mainFrame()) phase = next;
  });
  page.on('request', (request) => {
    const kind = kindOf(request);
    if (!kind) return;
    reads.push({ kind, phase, params: paramsOf(request),
      filters: kind === 'traces' || kind === 'spans' ? filtersOf(request) : null });
  });
  return {
    page,
    reads: (at: Phase, ...kinds: Kind[]) => reads.filter((read) => read.phase === at && kinds.includes(read.kind)),
    open: async (url: string, at: Phase) => {
      next = at;
      // journey: four skill-trace surfaces stay open at once in one context, each reloaded on the switch; opened by URL as in skill-traces.spec.ts
      await page.goto(url, { waitUntil: 'domcontentloaded' });
    },
    reload: async (at: Phase) => {
      next = at;
      await page.reload({ waitUntil: 'domcontentloaded' });
    },
  };
}
type Surface = ReturnType<typeof surface>;

/** The skill Runtime tab's endpoint-1 read (useSkillRuntime): the read that picks the landing tab. */
const landingReads = (open: Surface, at: Phase, skillId: string) => open.reads(at, 'usage')
  .filter((read) => read.params.resource_id === skillId && read.params.projection === undefined);

const widened = (opens: Surface[], at: Phase) => opens.flatMap((open) => open.reads(at, 'traces', 'spans'))
  .filter((read) => !hasSkillItem(read.filters));

/** What a list request asked for. The created_at window is re-resolved from "now" on every page
 * load (useLLMTracingFilters), so only its shape is compared. */
function scopeOf(params: Record<string, unknown>, filters: unknown[] | null) {
  return {
    project_id: params.project_id,
    page_size: params.page_size,
    include_skill_links: params.include_skill_links ?? null,
    cursor: params.cursor ?? null,
    filters: (filters ?? []).map((entry) => (isRecord(entry) && entry.column_id === 'created_at'
      && isRecord(entry.filter_config) && Array.isArray(entry.filter_config.filter_value)
      ? { ...entry, filter_config: { ...entry.filter_config, filter_value: 'window' } } : entry)),
  };
}

/** The first list response that carries a SKILL filter after `navigate`, with its request's scope. */
async function scopedList(page: Page, path: string, navigate: () => Promise<unknown>) {
  // The predicate never throws: one that throws ends the wait.
  const pending = page.waitForResponse((response) => {
    try {
      const request = response.request();
      return request.method() !== 'OPTIONS' && new URL(response.url()).pathname.endsWith(path)
        && hasSkillItem(filtersOf(request));
    } catch {
      return false;
    }
  }, { timeout: UI_READY });
  pending.catch(() => {});
  await navigate();
  const response = await pending;
  expect(response.status()).toBe(200);
  const request = response.request();
  const rows = (await response.json()).result.table as Record<string, unknown>[];
  return { scope: scopeOf(paramsOf(request), filtersOf(request)), rows };
}

const idsOf = (rows: Record<string, unknown>[], key: string) => rows.map((row) => String(row[key])).sort();

// ---------------------------------------------------------------------------
// Screens.

const tab = (page: Page, name: string) => page.getByRole('tab', { name, exact: true });
// bits.jsx Card: the title sits in the header row, the header row in the card.
const activationCard = (page: Page) => page.getByText('Activation · Observed', { exact: true }).locator('xpath=../..');
const STATUS_LABELS = /^(Observed|Checking traces…|Unknown)$/;
const paused = (page: Page) => page.getByRole('status').filter({ hasText: 'Skill filters are unavailable' }).first();

// journey: on the skill-trace scenario fixture's session like the other skill-trace flows; the switch needs four surfaces open in one context and a /config.js the stack cannot change mid-run
test('SKILLS-E2E-152: switch skill traces off and back on with Runtime, an agent and skill-filtered lists open', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SKILLS-E2E-152', area: 'skills',
    userGoal: 'Switch skill traces off while their screens are open, then get them back on the same scope',
    steps: [
      'On an enabled build, open a skill with loads and a skill without loads, naming no tab',
      'Open the skill with loads on Runtime, a code agent it is attached to, and trace and span lists filtered by it',
      'Switch skill traces off through the runtime config the container serves and reload each open page',
      'Switch them back on and reload each page',
    ],
    backendChecks: [
      'Each landing makes exactly one skill usage read: the skill with loads lands on Runtime, the other on Files',
      'While off: no skill usage, comparison, load or projection read and no trace or span list request, widened or scoped',
      'Back on: both lists send the same filters and return the same traces and spans; no list request ever drops the skill filter',
    ],
  }),
}, async ({ scenario: s, page, probe, actor }, info) => {
  const config = await runtimeConfig(page.context());
  // Three requests load the skill; two decoy requests in the same project load another skill, so a
  // list that dropped the skill filter would show them.
  s.emit('python', [s.agent('support', [s.refund], false)], { requests: 3 });
  s.emit('python', [s.agent('writer', [s.tone], false)], { requests: 2 });
  await s.waitForTraces(3);
  const [project] = await probe.pg<{ id: string }>('SELECT id FROM tracer_project WHERE organization_id=$1 AND name=$2',
    [actor.organizationId, s.project]);
  const loadsOf = async (skillId: string) => (await probe.ch<{ trace_id: string }>(
    `SELECT DISTINCT trace_id FROM ${verifiedLoads} WHERE project_id={p:UUID} AND skill_id={skill:String}`,
    { p: project.id, skill: skillId })).map((row) => row.trace_id).sort();
  await expect.poll(async () => (await loadsOf(s.tone.id)).length, POLL.SPAN_VISIBLE).toBe(2);
  const skillTraces = await loadsOf(s.refund.id);
  expect(skillTraces).toHaveLength(3);

  // A code agent with the skill attached at production, linked to the project the loads went to.
  const seeded = seedAgentSkillsScenario({ organizationId: actor.organizationId, workspaceId: actor.workspaceId });
  await actor.api.put(`/simulate/agent-definitions/${seeded.codeAgentId}/edit/`, { production_project_id: project.id });
  const attached = await actor.api.request('post', `/simulate/agent-definitions/${seeded.codeAgentId}/versions/change/`,
    { data: { kind: 'skills', attach: [{ skill_id: s.refund.id, selector: { label: 'production' } }] } });
  expect(attached.status, JSON.stringify(attached.body)).toBe(202);
  await info.attach('seeded-skill-traces-switch', { contentType: 'application/json', body: JSON.stringify({
    project: project.id, loadedSkill: s.refund.id, emptySkill: s.unread.id, decoySkill: s.tone.id,
    agent: seeded.codeAgentId, skillTraces, decoyTraces: await loadsOf(s.tone.id) }) });

  const context = page.context();
  const [agentPage, tracesPage, spansPage] = await Promise.all([context.newPage(), context.newPage(), context.newPage()]);
  for (const open of [page, agentPage, tracesPage, spansPage]) open.setDefaultTimeout(30_000);
  const skill = surface(page);
  const agent = surface(agentPage);
  const traces = surface(tracesPage);
  const spans = surface(spansPage);
  const all = [skill, agent, traces, spans];
  const traceFilter = [item('version_id', s.refund.version.id)];
  const spanFilter = [item('in_scope', s.refund.version.id)];

  await test.step('an enabled build lands on Runtime for a skill with loads and on Files for one without', async () => {
    await skill.open(`/dashboard/skills/${s.unread.id}`, 'on');
    await expect(tab(page, 'Files')).toHaveAttribute('aria-selected', 'true', { timeout: UI_READY });
    await expect(tab(page, 'Runtime'), 'the build ships skill traces on').toBeVisible();
    await skill.open(`/dashboard/skills/${s.refund.id}`, 'on');
    await expect(tab(page, 'Runtime')).toHaveAttribute('aria-selected', 'true', { timeout: UI_READY });
    await expect(page.getByRole('table', { name: 'Loaded by' })).toBeVisible();
    expect(new URL(page.url()).searchParams.has('tab'), 'the landing choice does not write the URL').toBe(false);
    await page.waitForTimeout(LANDING_QUIET_MS);
    expect(landingReads(skill, 'on', s.unread.id), 'one usage read picks Files').toHaveLength(1);
    expect(landingReads(skill, 'on', s.refund.id), 'one usage read picks and fills Runtime').toHaveLength(1);
  });

  const opened = await test.step('open the agent and the skill-filtered trace and span lists', async () => {
    await agent.open(`/dashboard/agents/connected/${seeded.codeAgentId}/skills`, 'on');
    const card = activationCard(agentPage);
    await expect(card.getByText('Observed', { exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(card).toContainText(`Reading traces from ${s.project}.`);
    await expect(agentPage.getByRole('link', { name: s.refund.name, exact: true }).first().locator('xpath=..')
      .getByText(/^Observed( · v\d+)?$/)).toBeVisible();
    expect(agent.reads('on', 'usage').filter((read) => read.params.project_id === project.id
      && String(read.params.skill_ids).includes(s.refund.id)).length, 'the card reads the linked project').toBeGreaterThan(0);
    const traceList = await scopedList(tracesPage, TRACE_LIST_PATH,
      () => traces.open(observeList(project.id, traceFilter, 'trace'), 'on'));
    expect(idsOf(traceList.rows, 'trace_id')).toEqual(skillTraces);
    const spanList = await scopedList(spansPage, SPAN_LIST_PATH,
      () => spans.open(observeList(project.id, spanFilter, 'spans'), 'on'));
    expect(spanList.rows.length).toBeGreaterThan(0);
    expect(spanList.rows.filter((row) => !skillTraces.includes(String(row.trace_id))), 'spans outside the skill traces')
      .toEqual([]);
    return { traceList, spanList };
  });

  await test.step('switch skill traces off and reload every open page', async () => {
    config.switchOff();
    for (const open of all) await open.reload('off');

    // A Runtime reached by landing, with no tab in the URL, falls back to Files.
    await expect(tab(page, 'Files')).toHaveAttribute('aria-selected', 'true', { timeout: UI_READY });
    await expect(tab(page, 'Runtime')).toHaveCount(0);

    // The Activation card stays, says why it shows no status, shows none and reads nothing.
    const card = activationCard(agentPage);
    await expect(card).toContainText('Skill traces are off, so observed status is not shown.', { timeout: UI_READY });
    await expect(card).toContainText(`Linked tracing project: ${s.project}.`);
    await expect(card.getByText(STATUS_LABELS)).toHaveCount(0);
    // The attached skill's row (link, selector pill, and while on, a status) keeps no status either.
    const attachedRow = agentPage.getByRole('link', { name: s.refund.name, exact: true }).first().locator('xpath=..');
    await expect(attachedRow).toBeVisible();
    await expect(attachedRow.getByText(/^(Observed( · v\d+)?|Checking…|Unknown)$/)).toHaveCount(0);

    // Both skill-filtered lists pause in place of their rows.
    for (const list of [tracesPage, spansPage]) {
      await expect(paused(list)).toBeVisible({ timeout: UI_READY });
      await expect(list.locator('.ag-row')).toHaveCount(0);
    }

    // A URL that names the Runtime tab opens Files too.
    await skill.open(`/dashboard/skills/${s.refund.id}?tab=runtime`, 'off');
    await expect(tab(page, 'Files')).toHaveAttribute('aria-selected', 'true', { timeout: UI_READY });
    await expect(tab(page, 'Runtime')).toHaveCount(0);

    for (const [name, shown] of [['skill', page], ['agent', agentPage], ['traces', tracesPage], ['spans', spansPage]] as const) {
      await info.attach(`skill-traces-off--${name}`, { body: await shown.screenshot(), contentType: 'image/png' });
    }
    await page.waitForTimeout(OFF_QUIET_MS);
    expect(config.served.unmatched, 'the served config.js carries a VITE_SKILL_TRACES entry').toBe(0);
    expect(config.served.off).toBeGreaterThanOrEqual(all.length);
    for (const shown of [page, agentPage, tracesPage, spansPage]) expect(await runtimeSetting(shown)).toBe('off');
    expect(all.flatMap((open) => open.reads('off', 'usage', 'runtime')), 'skill-trace reads while off').toEqual([]);
    expect(widened(all, 'off'), 'list requests without the skill filter while off').toEqual([]);
    expect(all.flatMap((open) => open.reads('off', 'traces', 'spans')), 'list requests from a paused list').toEqual([]);
  });

  await test.step('switch them back on: the same filters return the same rows', async () => {
    config.restore();
    await skill.open(`/dashboard/skills/${s.refund.id}`, 'resume');
    await expect(tab(page, 'Runtime')).toHaveAttribute('aria-selected', 'true', { timeout: UI_READY });
    await page.waitForTimeout(LANDING_QUIET_MS);
    expect(landingReads(skill, 'resume', s.refund.id)).toHaveLength(1);

    await agent.reload('resume');
    await expect(activationCard(agentPage).getByText('Observed', { exact: true })).toBeVisible({ timeout: UI_READY });

    const traceList = await scopedList(tracesPage, TRACE_LIST_PATH, () => traces.reload('resume'));
    expect(traceList.scope, 'the trace list resumes with the filters it had').toEqual(opened.traceList.scope);
    expect(idsOf(traceList.rows, 'trace_id')).toEqual(skillTraces);
    const spanList = await scopedList(spansPage, SPAN_LIST_PATH, () => spans.reload('resume'));
    expect(spanList.scope, 'the span list resumes with the filters it had').toEqual(opened.spanList.scope);
    expect(idsOf(spanList.rows, 'span_id')).toEqual(idsOf(opened.spanList.rows, 'span_id'));

    for (const at of ['on', 'resume'] as const) {
      expect(widened(all, at), `list requests without the skill filter (${at})`).toEqual([]);
    }
  });
});

// ---------------------------------------------------------------------------
// The scaled variant: the production-move fixture of SKILLS-E2E-111, at many pages.

// The Observe list's shipping page size (frontend/src/config/runtime_limits.js
// OBSERVE_LIST_DEFAULT_PAGE_SIZE); the flow checks the request carries it.
const PAGE_SIZE = 25;
// Four agent/version cohorts of one skill: 264 traces, ten full pages and a short eleventh.
const PER_COHORT = 66;
const SKILL_TRACES = PER_COHORT * 4;
const LAST_PAGE = Math.ceil(SKILL_TRACES / PAGE_SIZE);
const LAST_PAGE_ROWS = SKILL_TRACES - PAGE_SIZE * (LAST_PAGE - 1);
const DECOYS = 30;
// 294 requests across five SDK runs land in ClickHouse well after the last run exits.
const FIXTURE_VISIBLE = { timeout: 120_000, intervals: [1000, 2000, 5000] };

/** Holds the next trace-list continuation (a request with a cursor) until released. */
function holdContinuation(page: Page) {
  let release: () => void = () => {};
  const released = new Promise<void>((resolve) => { release = resolve; });
  type Held = { params: Record<string, unknown>; filters: unknown[] | null };
  let arrive: (held: Held) => void = () => {};
  const arrived = new Promise<Held>((resolve) => { arrive = resolve; });
  let holding = false;
  const matches = (url: URL) => url.pathname.endsWith(TRACE_LIST_PATH);
  const handler = async (route: Route) => {
    const request = route.request();
    const params = paramsOf(request);
    if (holding || request.method() === 'OPTIONS' || typeof params.cursor !== 'string') {
      await route.continue().catch(() => {});
      return;
    }
    holding = true;
    arrive({ params, filters: filtersOf(request) });
    await released;
    // By now the page has reloaded and the browser has cancelled this request.
    await route.continue().catch(() => {});
  };
  return {
    // journey: delays one real list request until the switch, then lets it through; never answers for it
    install: () => page.route(matches, handler),
    // A named failure, not a test timeout: a page served from a block AG Grid prefetched sends no request.
    arrived: async (ms: number) => {
      let timer: ReturnType<typeof setTimeout> | undefined;
      const late = new Promise<never>((_, reject) => {
        timer = setTimeout(() => reject(new Error(`No trace-list continuation was sent within ${ms} ms of Next`)), ms);
      });
      try {
        return await Promise.race([arrived, late]);
      } finally {
        clearTimeout(timer);
      }
    },
    release: async () => {
      release();
      // journey: removes the delay installed above
      await page.unroute(matches, handler);
    },
  };
}

// journey: on the skill-trace scenario fixture's session like the other skill-trace flows; no in-app link filters traces by a skill across its versions, so the list is opened by URL
test('SKILLS-E2E-153: switch skill traces off with a trace-list cursor in flight, ten pages into a large cohort', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SKILLS-E2E-153', area: 'skills',
    userGoal: 'Page deep into a large skill cohort, lose skill traces mid-page, and resume on the same scope',
    steps: [
      'Serve a production move at scale: one skill loaded by four agent and version cohorts, beside decoy requests that load another skill',
      'Filter Observe traces by the skill and page through ten pages',
      'Switch skill traces off while the eleventh page request is in flight',
      'Switch them back on and page through every page again',
    ],
    backendChecks: [
      'ClickHouse holds the four agent/version cohorts of the skill and the decoys in one project',
      'While off: no trace list, skill usage or skill projection request, and no rows on screen',
      'Back on: the list restarts at page 1 without a cursor, with the same filters, and its pages hold exactly the skill traces',
    ],
  }),
}, async ({ scenario: s, page, probe, actor }, info) => {
  test.setTimeout(600_000);
  page.setDefaultTimeout(30_000);
  await page.setViewportSize(PAGER_VIEWPORT);
  const config = await runtimeConfig(page.context());
  const traces = surface(page);

  // An agent follows production across a v1 -> v2 move, one stays pinned to v1, a second production
  // follower starts after the move, and a decoy agent loads another skill in the same project.
  const support = s.agent('support', [s.refund], false);
  support.skills[0].selector = { label: 'production' };
  const triage = s.agent('triage', [s.refund], false);
  triage.skills[0].selector = { label: 'production' };
  s.emit('python', [support], { requests: PER_COHORT });
  s.emit('python', [s.agent('billing', [s.refund], false)], { requests: PER_COHORT });
  s.emit('python', [s.agent('writer', [s.tone], false)], { requests: DECOYS });
  const v2 = await s.publishV2();
  const detail = await s.call('GET', `${s.refund.id}/`);
  await s.call('PUT', `${s.refund.id}/labels/production/`, { version: 2, expected_version: 1,
    expected_release_revision: detail.release_revision, note: 'Promote v2 for the paging fixture' });
  s.emit('python', [support], { requests: PER_COHORT });
  s.emit('python', [triage], { requests: PER_COHORT });

  const projectRows = () => probe.pg<{ id: string }>('SELECT id FROM tracer_project WHERE organization_id=$1 AND name=$2',
    [actor.organizationId, s.project]);
  await expect.poll(async () => (await projectRows()).length, POLL.SPAN_VISIBLE).toBe(1);
  const [project] = await projectRows();
  const versionName = (id: string) => (id === s.refund.version.id ? 'v1' : id === v2.id ? 'v2' : 'other');
  const cohorts = async () => (await probe.ch<{ agent_name: string; skill_version_id: string; traces: string }>(
    `SELECT agent_name, skill_version_id, toString(uniqExact(trace_id)) AS traces FROM ${verifiedLoads}
      WHERE project_id={p:UUID} AND skill_id={skill:String} GROUP BY agent_name, skill_version_id`,
    { p: project.id, skill: s.refund.id })).map((row) => `${row.agent_name} ${versionName(row.skill_version_id)} ${row.traces}`).sort();
  await expect.poll(cohorts, FIXTURE_VISIBLE).toEqual(
    [`billing v1 ${PER_COHORT}`, `support v1 ${PER_COHORT}`, `support v2 ${PER_COHORT}`, `triage v2 ${PER_COHORT}`]);
  const loadsOf = async (skillId: string) => (await probe.ch<{ trace_id: string }>(
    `SELECT DISTINCT trace_id FROM ${verifiedLoads} WHERE project_id={p:UUID} AND skill_id={skill:String}`,
    { p: project.id, skill: skillId })).map((row) => row.trace_id).sort();
  await expect.poll(async () => (await loadsOf(s.tone.id)).length, FIXTURE_VISIBLE).toBe(DECOYS);
  const expected = await loadsOf(s.refund.id);
  expect(expected).toHaveLength(SKILL_TRACES);
  const inScope = new Set(expected);
  await info.attach('seeded-skill-traces-paging', { contentType: 'application/json', body: JSON.stringify({
    project: project.id, skill: s.refund.id, v1: s.refund.version.id, v2: v2.id, decoySkill: s.tone.id, traces: expected.length }) });

  /** The trace ids on page `n` once it is painted; every one must be one of the skill's traces. */
  const shownPage = async (n: number, rows: number) => {
    await waitForCurrentPage(page, n);
    await readPager(page);
    let ids: string[] = [];
    await expect.poll(async () => {
      ids = await collectGridRowIds(page);
      return ids.length;
    }, { timeout: UI_READY }).toBe(rows);
    expect(ids.filter((id) => !inScope.has(id)), `page ${n}: rows that are not the skill's traces`).toEqual([]);
    return ids;
  };

  const opened = await test.step('page through ten pages of the skill-filtered trace list', async () => {
    const first = await scopedList(page, TRACE_LIST_PATH,
      () => traces.open(observeList(project.id, [item('id', s.refund.id)], 'trace'), 'on'));
    expect(first.scope.cursor).toBeNull();
    expect(first.scope.page_size, 'the shipping default page size').toBe(PAGE_SIZE);
    const seen: string[] = [];
    for (let n = 1; n < LAST_PAGE; n += 1) {
      if (n > 1) await pagerButton(page, 'Next page').click();
      seen.push(...await shownPage(n, PAGE_SIZE));
    }
    expect(seen).toHaveLength(PAGE_SIZE * (LAST_PAGE - 1));
    expect(new Set(seen).size, 'no trace on two pages').toBe(seen.length);
    return first;
  });

  await test.step('switch skill traces off with the next page in flight', async () => {
    const hold = holdContinuation(page);
    await hold.install();
    await pagerButton(page, 'Next page').click();
    const held = await hold.arrived(UI_READY);
    expect(typeof held.params.cursor, 'the in-flight request continues a cursor').toBe('string');
    expect(held.params.project_id).toBe(project.id);
    expect(hasSkillItem(held.filters), 'the in-flight continuation is skill-scoped').toBe(true);

    config.switchOff();
    await traces.reload('off');
    await hold.release();

    await expect(paused(page)).toBeVisible({ timeout: UI_READY });
    await expect(page.locator('.ag-row')).toHaveCount(0);
    await page.waitForTimeout(OFF_QUIET_MS);
    await expect(page.locator('.ag-row'), 'no rows from earlier pages or the cancelled one').toHaveCount(0);
    expect(config.served.unmatched, 'the served config.js carries a VITE_SKILL_TRACES entry').toBe(0);
    expect(await runtimeSetting(page)).toBe('off');
    expect(traces.reads('off', 'traces', 'spans', 'usage', 'runtime'), 'reads while off').toEqual([]);
  });

  await test.step('switch them back on: page 1, the same filters, exactly the skill traces', async () => {
    config.restore();
    const resumed = await scopedList(page, TRACE_LIST_PATH, () => traces.reload('resume'));
    expect(resumed.scope, 'the list restarts at page 1 with the filters it had').toEqual(opened.scope);
    const seen: string[] = [];
    for (let n = 1; n <= LAST_PAGE; n += 1) {
      if (n > 1) await pagerButton(page, 'Next page').click();
      seen.push(...await shownPage(n, n === LAST_PAGE ? LAST_PAGE_ROWS : PAGE_SIZE));
    }
    expect((await readPager(page)).nextDisabled, 'the last page ends the cohort').toBe(true);
    expect(new Set(seen).size, 'no trace on two pages').toBe(seen.length);
    expect([...seen].sort()).toEqual(expected);
    for (const at of ['on', 'resume'] as const) {
      expect(widened([traces], at), `list requests without the skill filter (${at})`).toEqual([]);
    }
  });
});
