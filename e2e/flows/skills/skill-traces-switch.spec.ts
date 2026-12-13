import type { Page, Request } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { createTraceScenario } from '../../lib/skill-trace-scenario';
import { backendRequestContext } from '../../lib/backend-transport';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { POLL } from '../../lib/state-probe';
import { PAGER_VIEWPORT, UI_READY, pagerButton, readPager, selectPageSize, waitForCurrentPage } from '../../lib/pager';
import { SPAN_LIST_PATH, TRACE_LIST_PATH, hasSkillItem, traceListFilters } from '../../lib/skill-cohort-request';
import { seedAgentSkillsScenario } from '../../lib/simulate-seed';
import { flagsState, lastFlagsRequest, resetFlags, setFlags, waitForFlags } from '../../lib/posthog-flags';

// Switching skill traces off and back on through the PostHog flag, against the real stack.
//
// Where the switch comes from. The app reads `skillTraces` in this order
// (frontend/src/sections/skills/runtime/skillTracesFlag.js): a local override; PostHog answering
// false, which is the off switch and wins even when the container ships skill traces on; the
// container's VITE_SKILL_TRACES; then PostHog answering true. The Skills job starts the frontend with
// VITE_SKILL_TRACES=on, so on this stack skill traces are on until PostHog answers false.
//
// These flows run in the campaign-installation-only Skills cohort, the one whose frontend talks to
// the PostHog flags mock (e2e/stack/posthog-flags, lib/posthog-flags.ts, and e2e/README.md "PostHog
// feature flags"). The test process sets the flags for the worker's own organization on the mock,
// notes the mock's latest answer, takes the step that makes the page ask (signing in, or a reload),
// waits until the mock has answered that organization again, and only then asserts on the page.
// Until that answer arrives, posthog-js serves the flags it stored last, so a reloaded page can read
// as on for a moment after the flag turned false. The off assertions therefore wait for the paused
// screens, and the checks that nothing reads skill traces start once those screens show.
//
// The browser signs in through the sign-in page and reaches every screen by clicking, as a customer
// does. The skill loads (sent by the real SDK), the code agent and its tracing project are seeded
// before that, outside the browser.
//
// Not covered: the switch reaching a page that stays open without a reload (posthog-js asks again
// only on a page load, a sign-in or organization change, and every five minutes), and the switch
// landing while a list request is still in flight, which a flow cannot time without holding the
// app's own requests.

// Live skill loads with a verified version, after collapsing revisions (as skill-traces.spec.ts reads them).
const verifiedLoads = `(SELECT project_id, trace_id,
    argMax(attrs_string['fi.skill.id'], _version) AS skill_id,
    argMax(attrs_string['fi.skill.version_id'], _version) AS skill_version_id,
    argMax(if(attrs_string['gen_ai.agent.name'] != '', attrs_string['gen_ai.agent.name'],
              attrs_string['fi.context.name']), _version) AS agent_name
  FROM spans GROUP BY project_id, trace_id, id
  HAVING argMax(is_deleted, _version) = 0 AND argMax(name, _version) = 'skill.load'
     AND argMax(attrs_string['fi.skill.version_id'], _version) != '')`;

// Longer than SKILL_TRACES_FLAG_WAIT_MS (4 s, skillTracesFlag.js), the one timer the flag starts on a page.
const OFF_QUIET_MS = 6_000;

// What a skill-filtered Observe list shows in place of its grid while skill traces are off
// (frontend/src/sections/projects/LLMTracing/SkillFilterPausedState.jsx SKILL_FILTER_PAUSED).
const PAUSED_TITLE = 'Skill filters are unavailable';
const PAUSED_TEXT = 'This list has a skill filter. Remove it to see results.';
// The agent's Activation card and its copy while skill traces are off
// (frontend/src/sections/agent-playground/connected/detail/AgentSkillsTab.tsx ActivationObservedCard).
const ACTIVATION_TITLE = 'Activation · Observed';
const ACTIVATION_OFF = 'Skill traces are off, so observed status is not shown.';
const CARD_STATUS = /^(Observed|Checking traces…|Unknown)$/;
const ROW_STATUS = /^(Observed( · v\d+)?|Checking…|Unknown)$/;

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);

// ---------------------------------------------------------------------------
// Screens. Every locator names the product file it was pinned from.

/** The app sidebar's link (layouts/dashboard/config-navigation.jsx; the sidebar is the "Main" nav,
 * components/nav-section/vertical/nav-section-vertical.jsx). Skill pages also carry a "Breadcrumb"
 * nav with its own Skills link, so the sidebar is named. */
const sidebarLink = (page: Page, name: string) =>
  page.getByRole('navigation', { name: 'Main', exact: true }).getByRole('link', { name, exact: true });
/** A skill's detail tab (sections/skills/detail/SkillDetailView.jsx TAB_LABELS). */
const tab = (page: Page, name: string) => page.getByRole('tab', { name, exact: true });
/** The Runtime tab's Loaded by table (sections/skills/runtime/LoadedByTable.jsx, runtimeCopy.js LOADED_BY). */
const loadedBy = (page: Page) => page.getByRole('table', { name: 'Loaded by', exact: true });
/** A version row's trace count, a link to exactly the traces it counted (LoadedByTable.jsx MetricCell
 * "traces", RuntimeParts.jsx TraceNumber: "<version> traces: open traces"). */
const versionTraces = (page: Page, version: number) =>
  loadedBy(page).getByRole('link', { name: `v${version} traces: open traces`, exact: true });
/** The agent's Activation card: bits.jsx Card puts the title in the header row, the header row in the card. */
const activationCard = (page: Page) => page.getByText(ACTIVATION_TITLE, { exact: true }).locator('xpath=../..');
/** An attached library skill on the agent's Skills tab: its link, and the row holding its pill and status. */
const attachedSkill = (page: Page, name: string) => page.getByRole('link', { name, exact: true }).first();
const attachedRow = (page: Page, name: string) => attachedSkill(page, name).locator('xpath=..');
/** Observe's Trace / Spans switch (sections/projects/LLMTracing/ObserveToolbar.jsx "Group traces by"). */
const groupBy = (page: Page, name: 'Trace' | 'Spans') =>
  page.getByRole('group', { name: 'Group traces by', exact: true }).getByRole('button', { name, exact: true });
/** The paused list (SkillFilterPausedState.jsx, role status). Hidden lists are not in the role tree. */
const paused = (page: Page) => page.getByRole('status').filter({ hasText: PAUSED_TITLE });
/** Rows of the list on screen (TraceGrid.jsx and SpanGrid.jsx "clean-data-table"; a trace row's id is
 * its trace id, traceGridRowId.js). */
const gridRows = (page: Page) => page.locator('.clean-data-table:visible .ag-center-cols-container .ag-row[row-id]');
const gridRow = (page: Page, id: string) =>
  page.locator(`.clean-data-table:visible .ag-center-cols-container .ag-row[row-id="${id}"]`);
/** The pager's "91–100" / "1–25 of 132" (sections/projects/LLMTracing/CursorGridPagination.jsx). */
const pagerRange = (page: Page) => page.getByTestId('pager-range').filter({ visible: true });

/** Skills in the sidebar, the library searched for the skill's minted name
 * (sections/skills/library/SkillsLibraryView.jsx "Search skills"), then the skill's name. */
async function openSkill(page: Page, name: string) {
  await sidebarLink(page, 'Skills').click();
  await page.getByPlaceholder('Search skills').fill(name);
  await page.getByRole('link', { name, exact: true }).click({ timeout: UI_READY });
}

/** The row ids the list on screen shows now, read from the rows' own attributes. Never throws, so it
 * can sit in expect.poll: a grid that is re-rendering reads as what it had, or as nothing. */
async function shownRowIds(page: Page): Promise<string[]> {
  try {
    const rows = gridRows(page);
    const count = await rows.count();
    const ids: string[] = [];
    for (let i = 0; i < count; i += 1) ids.push(await rows.nth(i).getAttribute('row-id', { timeout: 2_000 }) ?? '');
    return ids;
  } catch {
    return [];
  }
}

/** Waits until page `n` of the list is current and painted with `rows` rows, none of them shown on an
 * earlier page, and returns their trace ids. The range beside the pager is the customer's own reading
 * of where they are in the list. */
async function showsPage(page: Page, n: number, size: number, rows: number, earlier: Set<string>) {
  await waitForCurrentPage(page, n);
  await readPager(page);
  const first = (n - 1) * size + 1;
  await expect(pagerRange(page)).toHaveText(new RegExp(`^${first}–${first + rows - 1}( of [\\d,]+\\+?)?$`),
    { timeout: UI_READY });
  let ids: string[] = [];
  await expect.poll(async () => {
    ids = await shownRowIds(page);
    return ids.length === rows && new Set(ids).size === rows && ids.every((id) => !earlier.has(id));
  }, { message: `page ${n} shows ${rows} rows, none of them from an earlier page`, timeout: UI_READY }).toBe(true);
  return ids;
}

// ---------------------------------------------------------------------------
// What the page sends: skill-trace reads and trace or span list requests, observed, never changed.

type Kind = 'usage' | 'runtime' | 'traces' | 'spans';
type Read = { kind: Kind; params: Record<string, unknown>; filters: unknown[] | null };

// src/api/skills/endpoints.js RUNTIME_ROUTES besides usage, and the Observe skill projection behind
// the Skills column and the cohort strip (src/utils/axios.js traceSkillsEndpoint).
const RUNTIME_PATHS = ['/model-hub/skills/comparison/', '/model-hub/skills/filter-values/', '/model-hub/skills/loads/',
  '/tracer/trace/skill-projection/'];

function kindOf(sent: Request): Kind | null {
  if (sent.method() === 'OPTIONS') return null;
  let path = '';
  try {
    path = new URL(sent.url()).pathname;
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
function paramsOf(sent: Request): Record<string, unknown> {
  try {
    if (sent.method() === 'GET') return Object.fromEntries(new URL(sent.url()).searchParams);
    const body: unknown = sent.postDataJSON();
    return isRecord(body) ? body : {};
  } catch {
    return {};
  }
}

const filtersOf = (sent: Request) => traceListFilters(sent.method(), sent.url(), () => sent.postDataJSON());

/** Every skill-trace read and list request the page sends, in the order it sends them. */
function watchReads(page: Page) {
  const log: Read[] = [];
  page.on('request', (sent) => {
    const kind = kindOf(sent);
    if (!kind) return;
    log.push({ kind, params: paramsOf(sent), filters: kind === 'traces' || kind === 'spans' ? filtersOf(sent) : null });
  });
  return {
    /** A place in the log; `since` returns what the page sent after it. */
    mark: () => log.length,
    since: (at: number, ...kinds: Kind[]) => log.slice(at).filter((read) => kinds.includes(read.kind)),
    /** List requests that dropped the skill filter, at any time. */
    widened: () => log.filter((read) => (read.kind === 'traces' || read.kind === 'spans') && !hasSkillItem(read.filters)),
  };
}

/** What a list request asked for. The created_at window is re-resolved whenever Runtime builds the
 * link, so only its shape is compared. */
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

/** The next list response whose request carries a SKILL filter, with that request's scope and the
 * rows it returned. Set it up before the click or reload that makes the list read; await it after. */
function nextScopedList(page: Page, path: string) {
  const pending = page.waitForResponse((response) => {
    // Never throws: a predicate that throws ends the wait.
    try {
      const sent = response.request();
      return sent.method() !== 'OPTIONS' && new URL(response.url()).pathname.endsWith(path)
        && hasSkillItem(filtersOf(sent));
    } catch {
      return false;
    }
  }, { timeout: UI_READY }).then(async (response) => {
    expect(response.status(), `${path} answered`).toBe(200);
    const sent = response.request();
    const rows = (await response.json()).result.table as Record<string, unknown>[];
    return { scope: scopeOf(paramsOf(sent), filtersOf(sent)), rows };
  });
  pending.catch(() => {});
  return pending;
}

const idsOf = (rows: Record<string, unknown>[], key: string) => rows.map((row) => String(row[key])).sort();

// ---------------------------------------------------------------------------

test('SKILLS-E2E-152: switch skill traces off and back on across Runtime, an agent and skill-filtered lists', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SKILLS-E2E-152', area: 'skills',
    userGoal: 'Switch skill traces off with the PostHog flag, then get the same screens and the same traces back when it is on again',
    steps: [
      'Sign in through the sign-in page while the organization has no skillTraces flag; the container ships skill traces on',
      'Open Skills, a skill without loads, then the skill with loads',
      'Open the skill\'s Agents tab and the code agent it is attached to, then the skill again from the agent',
      'Open the v1 traces number on Runtime, then switch the list to Spans',
      'Set skillTraces to false for the organization and reload the span list, then switch it to Trace',
      'Open the skill from Skills, then its Agents tab and the agent',
      'Set skillTraces to true and reload the agent page, then open the skill, its v1 traces and Spans again',
    ],
    backendChecks: [
      'The trace list opened from v1 traces returns exactly the three traces that loaded the skill, and the span list only spans of those traces',
      'Once the paused list shows: no skill usage, comparison, filter-value, load or projection read and no trace or span list request',
      'Back on: both lists send the filters they sent before and return the same traces and spans; no list request ever drops the skill filter',
    ],
    browserChecks: [
      'No flag: the skill without loads opens on Files, the skill with loads on Runtime, and the agent card shows Observed for its project',
      'skillTraces false: both lists show Skill filters are unavailable with no rows; the skill opens on Files with no Runtime tab; the agent card says skill traces are off and shows no status',
      'skillTraces true: the agent card shows Observed again and the skill opens on Runtime',
    ],
  }),
}, async ({ page, actor, probe, request }, info) => {
  test.setTimeout(300_000);
  page.setDefaultTimeout(30_000);
  await page.setViewportSize(PAGER_VIEWPORT);
  const org = { organization: actor.organizationId };
  const s = await createTraceScenario(actor, backendRequestContext(request, E2E.apiUrl));
  try {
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
    const decoyTraces = await loadsOf(s.tone.id);

    // A code agent with the skill attached at production, linked to the project the loads went to.
    const seeded = seedAgentSkillsScenario({ organizationId: actor.organizationId, workspaceId: actor.workspaceId });
    await actor.api.put(`/simulate/agent-definitions/${seeded.codeAgentId}/edit/`, { production_project_id: project.id });
    const attached = await actor.api.request('post', `/simulate/agent-definitions/${seeded.codeAgentId}/versions/change/`,
      { data: { kind: 'skills', attach: [{ skill_id: s.refund.id, selector: { label: 'production' } }] } });
    expect(attached.status, JSON.stringify(attached.body)).toBe(202);
    await info.attach('seeded-skill-traces-switch', { contentType: 'application/json', body: JSON.stringify({
      organization: actor.organizationId, project: project.id, loadedSkill: s.refund.id, emptySkill: s.unread.id,
      decoySkill: s.tone.id, agent: seeded.codeAgentId, skillTraces, decoyTraces }) });

    const reads = watchReads(page);

    await test.step('sign in while the organization has no skillTraces flag', async () => {
      await setFlags(org, {});
      const seen = await lastFlagsRequest();
      await signInThroughPage(page, actor, { timeout: UI_READY });
      const answer = await waitForFlags(org, { after: seen, timeout: UI_READY });
      expect(answer.flags.skillTraces, 'PostHog has no skillTraces answer, so the container setting decides').toBeUndefined();
    });

    await test.step('skill traces on: a skill without loads opens on Files, the skill with loads on Runtime', async () => {
      await openSkill(page, s.unread.name);
      await expect(tab(page, 'Files')).toHaveAttribute('aria-selected', 'true', { timeout: UI_READY });
      await expect(tab(page, 'Runtime'), 'the container ships skill traces on').toBeVisible();
      await openSkill(page, s.refund.name);
      await expect(tab(page, 'Runtime')).toHaveAttribute('aria-selected', 'true', { timeout: UI_READY });
      await expect(versionTraces(page, 1)).toHaveText(String(skillTraces.length), { timeout: UI_READY });
      expect(new URL(page.url()).searchParams.has('tab'), 'the landing choice does not write the URL').toBe(false);
    });

    await test.step('skill traces on: the agent the skill is attached to reads its linked project', async () => {
      await tab(page, 'Agents').click();
      await page.getByRole('link', { name: seeded.codeAgentName, exact: true }).click({ timeout: UI_READY });
      const card = activationCard(page);
      await expect(card.getByText('Observed', { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(card).toContainText(`Reading traces from ${s.project}.`);
      await expect(attachedRow(page, s.refund.name).getByText(/^Observed( · v\d+)?$/)).toBeVisible();
    });

    const opened = await test.step('skill traces on: the v1 traces, then their spans', async () => {
      await attachedSkill(page, s.refund.name).click();
      await expect(tab(page, 'Runtime')).toHaveAttribute('aria-selected', 'true', { timeout: UI_READY });
      const traceList = nextScopedList(page, TRACE_LIST_PATH);
      await versionTraces(page, 1).click();
      const traces = await traceList;
      expect(idsOf(traces.rows, 'trace_id'), 'the list holds exactly the traces that loaded the skill').toEqual(skillTraces);
      await expect(gridRows(page)).toHaveCount(skillTraces.length, { timeout: UI_READY });
      for (const id of skillTraces) await expect(gridRow(page, id)).toBeVisible();
      for (const id of decoyTraces) await expect(gridRow(page, id), 'a decoy trace').toHaveCount(0);

      const spanList = nextScopedList(page, SPAN_LIST_PATH);
      await groupBy(page, 'Spans').click();
      const spans = await spanList;
      expect(spans.rows.length).toBeGreaterThan(0);
      expect(spans.rows.filter((row) => !skillTraces.includes(String(row.trace_id))), 'spans outside the skill traces')
        .toEqual([]);
      await expect(gridRows(page)).toHaveCount(spans.rows.length, { timeout: UI_READY });
      return { traces, spans };
    });

    const quiet = await test.step('skillTraces false: reload, and both lists pause', async () => {
      await setFlags(org, { skillTraces: false });
      const seen = await lastFlagsRequest();
      await page.reload();
      const answer = await waitForFlags(org, { after: seen, timeout: UI_READY });
      expect(answer.flags.skillTraces, 'PostHog answers false for the organization').toBe(false);
      await expect(paused(page)).toBeVisible({ timeout: UI_READY });
      await expect(paused(page)).toContainText(PAUSED_TEXT);
      await expect(gridRows(page)).toHaveCount(0);
      // The page now holds PostHog's false: from here on it may read no skill traces at all.
      const at = reads.mark();
      await info.attach('skill-traces-off--spans', { body: await page.screenshot(), contentType: 'image/png' });

      await groupBy(page, 'Trace').click();
      await expect(groupBy(page, 'Trace')).toHaveAttribute('aria-pressed', 'true');
      await expect(paused(page)).toBeVisible({ timeout: UI_READY });
      await expect(paused(page)).toContainText(PAUSED_TEXT);
      await expect(gridRows(page)).toHaveCount(0);
      await info.attach('skill-traces-off--traces', { body: await page.screenshot(), contentType: 'image/png' });
      return at;
    });

    await test.step('skillTraces false: the skill opens on Files and has no Runtime tab', async () => {
      await openSkill(page, s.refund.name);
      await expect(tab(page, 'Files')).toHaveAttribute('aria-selected', 'true', { timeout: UI_READY });
      await expect(tab(page, 'Runtime')).toHaveCount(0);
      await info.attach('skill-traces-off--skill', { body: await page.screenshot(), contentType: 'image/png' });
    });

    await test.step('skillTraces false: the agent card says why it shows no status, and nothing reads skill traces', async () => {
      await tab(page, 'Agents').click();
      await page.getByRole('link', { name: seeded.codeAgentName, exact: true }).click({ timeout: UI_READY });
      const card = activationCard(page);
      await expect(card).toContainText(ACTIVATION_OFF, { timeout: UI_READY });
      await expect(card).toContainText(`Linked tracing project: ${s.project}.`);
      await expect(card.getByText(CARD_STATUS)).toHaveCount(0);
      // The attached skill's row (link, selector pill, and while on, a status) keeps no status either.
      const row = attachedRow(page, s.refund.name);
      await expect(row).toBeVisible();
      await expect(row.getByText(ROW_STATUS)).toHaveCount(0);
      await info.attach('skill-traces-off--agent', { body: await page.screenshot(), contentType: 'image/png' });

      await page.waitForTimeout(OFF_QUIET_MS);
      expect(reads.since(quiet, 'usage', 'runtime'), 'skill-trace reads while off').toEqual([]);
      expect(reads.since(quiet, 'traces', 'spans'), 'list requests while off').toEqual([]);
    });

    await test.step('skillTraces true: reload, and the agent reads its linked project again', async () => {
      await setFlags(org, { skillTraces: true });
      const seen = await lastFlagsRequest();
      await page.reload();
      const answer = await waitForFlags(org, { after: seen, timeout: UI_READY });
      expect(answer.flags.skillTraces, 'PostHog answers true for the organization').toBe(true);
      const card = activationCard(page);
      await expect(card.getByText('Observed', { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(card).toContainText(`Reading traces from ${s.project}.`);
      await expect(attachedRow(page, s.refund.name).getByText(/^Observed( · v\d+)?$/)).toBeVisible();
    });

    await test.step('back on: the same filters return the same traces and spans', async () => {
      await attachedSkill(page, s.refund.name).click();
      await expect(tab(page, 'Runtime')).toHaveAttribute('aria-selected', 'true', { timeout: UI_READY });
      const traceList = nextScopedList(page, TRACE_LIST_PATH);
      await versionTraces(page, 1).click();
      const traces = await traceList;
      expect(traces.scope, 'the trace list sends the filters it sent before').toEqual(opened.traces.scope);
      expect(idsOf(traces.rows, 'trace_id')).toEqual(skillTraces);
      await expect(gridRows(page)).toHaveCount(skillTraces.length, { timeout: UI_READY });
      for (const id of skillTraces) await expect(gridRow(page, id)).toBeVisible();

      const spanList = nextScopedList(page, SPAN_LIST_PATH);
      await groupBy(page, 'Spans').click();
      const spans = await spanList;
      expect(spans.scope, 'the span list sends the filters it sent before').toEqual(opened.spans.scope);
      expect(idsOf(spans.rows, 'span_id')).toEqual(idsOf(opened.spans.rows, 'span_id'));
      await expect(gridRows(page)).toHaveCount(spans.rows.length, { timeout: UI_READY });

      expect(reads.widened(), 'list requests without the skill filter').toEqual([]);
    });
  } catch (error) {
    await info.attach('posthog-flags-state', { contentType: 'application/json',
      body: JSON.stringify(await flagsState().catch((failure: unknown) => String(failure))) });
    throw error;
  } finally {
    try {
      await resetFlags(org);
    } finally {
      await s.revoke();
    }
  }
});

// ---------------------------------------------------------------------------
// The scaled variant: the production-move fixture of SKILLS-E2E-111, paged deep.

// The Observe list's shipping page size (frontend/src/config/runtime_limits.js
// OBSERVE_LIST_DEFAULT_PAGE_SIZE). The list keeps a page size the customer picks in component state
// only (LLMTracing/useCursorGridPagination.js), so every page load starts at this size again.
const PAGE_SIZE = 25;
// The smallest Rows per page choice (runtime_limits.js OBSERVE_LIST_PAGE_SIZE_OPTIONS), which takes
// ten pages of Next deep into the cohort.
const SMALL_PAGE_SIZE = 10;
const DEEP_PAGE = 10;
// Four agent/version cohorts of one skill. Runtime opens traces per version, and v1 holds two of the
// cohorts: 132 traces, fourteen pages of 10, or five pages of 25 and a sixth of 7.
const PER_COHORT = 66;
const V1_TRACES = PER_COHORT * 2;
const LAST_PAGE = Math.ceil(V1_TRACES / PAGE_SIZE);
const LAST_PAGE_ROWS = V1_TRACES - PAGE_SIZE * (LAST_PAGE - 1);
const DECOYS = 30;
// 294 requests across five SDK runs land in ClickHouse well after the last run exits.
const FIXTURE_VISIBLE = { timeout: 120_000, intervals: [1000, 2000, 5000] };

test('SKILLS-E2E-153: switch skill traces off ten pages into a large skill cohort, then back on', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SKILLS-E2E-153', area: 'skills',
    userGoal: 'Page deep into a large skill cohort, lose skill traces, and get the same cohort back when they are on again',
    steps: [
      'Serve a production move at scale: one skill loaded by four agent and version cohorts, beside decoy requests that load another skill',
      'Sign in through the sign-in page with skillTraces true, open the skill from Skills and the v1 traces number on Runtime',
      'Show 10 rows per page and click Next to page 10',
      'Set skillTraces to false for the organization and reload the list',
      'Set skillTraces to true and reload the list, then click Next to its last page',
    ],
    backendChecks: [
      'ClickHouse holds the four agent/version cohorts of the skill and the decoys in one project',
      'Every page the list shows holds only traces that loaded v1, none of them twice',
      'Once the paused list shows: no trace or span list request and no skill usage, comparison, filter-value, load or projection read',
      'Back on: the list reads page 1 without a cursor, at the default 25 rows, with the filters it sent before, and its pages hold exactly the traces that loaded v1',
    ],
    browserChecks: [
      'skillTraces false: Skill filters are unavailable in place of the grid, with no rows and no pager left from page 10',
      'skillTraces true: page 1 of 25 rows with Back disabled, and Next ends on the last page of the cohort',
    ],
  }),
}, async ({ page, actor, probe, request }, info) => {
  test.setTimeout(600_000);
  page.setDefaultTimeout(30_000);
  await page.setViewportSize(PAGER_VIEWPORT);
  const org = { organization: actor.organizationId };
  const s = await createTraceScenario(actor, backendRequestContext(request, E2E.apiUrl));
  try {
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
    const loadsOf = async (column: 'skill_id' | 'skill_version_id', value: string) => (await probe.ch<{ trace_id: string }>(
      `SELECT DISTINCT trace_id FROM ${verifiedLoads} WHERE project_id={p:UUID} AND ${column}={value:String}`,
      { p: project.id, value })).map((row) => row.trace_id).sort();
    await expect.poll(async () => (await loadsOf('skill_id', s.tone.id)).length, FIXTURE_VISIBLE).toBe(DECOYS);
    const v1Traces = await loadsOf('skill_version_id', s.refund.version.id);
    expect(v1Traces).toHaveLength(V1_TRACES);
    const inScope = new Set(v1Traces);
    await info.attach('seeded-skill-traces-paging', { contentType: 'application/json', body: JSON.stringify({
      organization: actor.organizationId, project: project.id, skill: s.refund.id, v1: s.refund.version.id, v2: v2.id,
      decoySkill: s.tone.id, v1Traces: v1Traces.length }) });

    const reads = watchReads(page);

    await test.step('sign in with skillTraces true', async () => {
      await setFlags(org, { skillTraces: true });
      const seen = await lastFlagsRequest();
      await signInThroughPage(page, actor, { timeout: UI_READY });
      const answer = await waitForFlags(org, { after: seen, timeout: UI_READY });
      expect(answer.flags.skillTraces, 'PostHog answers true for the organization').toBe(true);
    });

    const opened = await test.step('open the v1 traces number on the skill\'s Runtime tab', async () => {
      await openSkill(page, s.refund.name);
      await expect(tab(page, 'Runtime')).toHaveAttribute('aria-selected', 'true', { timeout: UI_READY });
      await expect(versionTraces(page, 1)).toHaveText(String(V1_TRACES), { timeout: UI_READY });
      const firstPage = nextScopedList(page, TRACE_LIST_PATH);
      await versionTraces(page, 1).click();
      const first = await firstPage;
      expect(first.scope.cursor).toBeNull();
      expect(Number(first.scope.page_size), 'the shipping default page size').toBe(PAGE_SIZE);
      expect(first.rows.filter((row) => !inScope.has(String(row.trace_id))), 'rows that did not load v1').toEqual([]);
      await showsPage(page, 1, PAGE_SIZE, PAGE_SIZE, new Set());
      return first;
    });

    await test.step('show 10 rows per page and click Next to page 10', async () => {
      await selectPageSize(page, SMALL_PAGE_SIZE);
      const seen = new Set<string>();
      for (let n = 1; n <= DEEP_PAGE; n += 1) {
        if (n > 1) await pagerButton(page, 'Next page').click();
        const ids = await showsPage(page, n, SMALL_PAGE_SIZE, SMALL_PAGE_SIZE, seen);
        expect(ids.filter((id) => !inScope.has(id)), `page ${n}: rows that did not load v1`).toEqual([]);
        ids.forEach((id) => seen.add(id));
      }
      expect(seen.size).toBe(SMALL_PAGE_SIZE * DEEP_PAGE);
    });

    await test.step('skillTraces false: reload page 10, and the list pauses with nothing from before', async () => {
      await setFlags(org, { skillTraces: false });
      const seen = await lastFlagsRequest();
      await page.reload();
      const answer = await waitForFlags(org, { after: seen, timeout: UI_READY });
      expect(answer.flags.skillTraces, 'PostHog answers false for the organization').toBe(false);
      await expect(paused(page)).toBeVisible({ timeout: UI_READY });
      await expect(paused(page)).toContainText(PAUSED_TEXT);
      // The page now holds PostHog's false: from here on it may read no skill traces at all.
      const at = reads.mark();
      await page.waitForTimeout(OFF_QUIET_MS);
      await expect(paused(page)).toBeVisible();
      await expect(gridRows(page), 'no rows from the pages read before the reload').toHaveCount(0);
      await expect(pagerButton(page, /^Go to page \d+$/), 'no page number left from before the reload').toHaveCount(0);
      await expect(pagerButton(page, 'Next page')).toHaveCount(0);
      await expect(pagerRange(page)).toHaveCount(0);
      expect(reads.since(at, 'traces', 'spans', 'usage', 'runtime'), 'reads while off').toEqual([]);
      await info.attach('skill-traces-off--deep-list', { body: await page.screenshot(), contentType: 'image/png' });
    });

    await test.step('skillTraces true: reload, and the list starts again at page 1 with every v1 trace', async () => {
      await setFlags(org, { skillTraces: true });
      const seen = await lastFlagsRequest();
      // Whichever answer the reloaded page starts on (the false it stored, which keeps the list paused
      // until the new answer arrives, or none yet, which reads as the container's on), the first
      // skill-filtered read it sends is the reloaded list's own first page.
      const resumed = nextScopedList(page, TRACE_LIST_PATH);
      await page.reload();
      const answer = await waitForFlags(org, { after: seen, timeout: UI_READY });
      expect(answer.flags.skillTraces, 'PostHog answers true for the organization').toBe(true);
      const { scope, rows } = await resumed;
      expect(scope, 'page 1 again: no cursor, the default page size and the filters it sent before').toEqual(opened.scope);
      expect(rows.filter((row) => !inScope.has(String(row.trace_id))), 'rows that did not load v1').toEqual([]);
      await expect(paused(page)).toHaveCount(0);
      await expect(page.locator('[aria-label="Rows per page"]:visible'), 'the 10-row choice is not kept')
        .toHaveText(String(PAGE_SIZE), { timeout: UI_READY });

      const shown = new Set<string>();
      for (let n = 1; n <= LAST_PAGE; n += 1) {
        if (n > 1) await pagerButton(page, 'Next page').click();
        const ids = await showsPage(page, n, PAGE_SIZE, n === LAST_PAGE ? LAST_PAGE_ROWS : PAGE_SIZE, shown);
        if (n === 1) expect((await readPager(page)).prevDisabled, 'Back is disabled on page 1').toBe(true);
        ids.forEach((id) => shown.add(id));
      }
      expect((await readPager(page)).nextDisabled, 'the last page ends the cohort').toBe(true);
      expect([...shown].sort(), 'the pages hold exactly the traces that loaded v1').toEqual(v1Traces);
      expect(reads.widened(), 'list requests without the skill filter').toEqual([]);
    });
  } catch (error) {
    await info.attach('posthog-flags-state', { contentType: 'application/json',
      body: JSON.stringify(await flagsState().catch((failure: unknown) => String(failure))) });
    throw error;
  } finally {
    try {
      await resetFlags(org);
    } finally {
      await s.revoke();
    }
  }
});
