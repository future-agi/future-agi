import { request } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/licensed-page-sign-in';
import type { TestActor } from '../../lib/provisioning';
import { sendTrace } from '../../lib/otlp';
import { E2E } from '../../lib/env';
import { POLL } from '../../lib/state-probe';
import type { StateProbe } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';

// The E2E frontend runs with VITE_INSIGHTS_HUB=on (README "The Insights hub UI flag"), so the
// hub and its sidebar item exist. lib/licensed-page-sign-in.ts: the browser starts signed out and
// the actor, whose email starts with e2e-licensed-, signs in through the page; the test image
// allows Instant eval for its org (e2e/stack/backend/settings_e2e.py E2E_LICENSED_FEATURES), so
// the hub's Ask tab opens the composer itself rather than its upgrade page
// (flows/insights-hub/hub.spec.ts).

// README's browser first-paint ceiling, not the default 10-second expect budget.
const UI_READY = 60_000;
const ui = expect.configure({ timeout: UI_READY });

// frontend/src/routes/paths.js insightsHub and routes/sections/dashboard.jsx.
const HUB = '/dashboard/insights';
// layouts/dashboard/config-navigation.jsx: the sidebar's hub item ("Insights", path
// insightsHub.root), shown with VITE_INSIGHTS_HUB on. Locator as flows/insights-hub/hub.spec.ts
// openHubFromNav.
const NAV_ITEM = /^Insights/;
// insights-hub/PickProject.jsx: EmptyState's h2 on a pick page, shown only once the project
// list has loaded with at least one project.
const PICK_TITLE = 'Pick a project';
// insights-hub/HubFrame.jsx ProjectPicker: the select's aria-label; each option is a project's
// name (api/errorFeed/error-feed.js useObserveProjectList), and the select shows the open
// project's name. Locator as hub.spec.ts pickProject.
const PICKER = 'Project';
// INSTANT_EVAL_CONFIRM_ROWS=3 on the test backend (e2e/stack/docker-compose.e2e.yml):
// four traces are one past the confirm size. A fifth lands while the confirm is open,
// so the server's count at the start is past what was confirmed.
const TRACES = 4;
const CONFIRM_ROWS = 3;
// useInstantEval.js estimateAsk / startAskRun (tracer/views/instant_eval_scale.py).
const ESTIMATE = '/tracer/instant-eval/estimate/';
const START = '/tracer/instant-eval/start/';
// src/utils/axios.js endpoints.develop.apiKey.status / .create, and the body
// AIProviders.jsx posts for a first TypeSafe key (as OBS-E2E-064 sends it).
const PROVIDER_STATUS = '/model-hub/develops/provider-status/';
const API_KEYS = '/model-hub/api-keys/';
const TYPESAFE_KEY_BODY = { provider: 'typesafe', key: 'e2e-decision-typesafe-key', has_key: false };
// HubFrame.jsx: the tab row; FixedTab names an allowed tab by its label alone.
const TAB_ROW = 'Insights tabs';
const ASK_TAB = 'Ask';
// AskPage.jsx Welcome: the new question about traces, with nothing run yet.
const ASK_ABOUT_TRACES = 'Ask about recent traces';
// DateRangePill.jsx DATE_OPTIONS, as observeScope.js datePresetOf sends them. The
// composer starts on the past week (askScope.js seedScope).
const PRESETS = ['Today', 'Yesterday', '7D', '30D', '3M', '6M', '12M'];
const ROLLING = ['7D', '30D', '3M', '6M', '12M'];
const DATE_PILL = 'Past 7D';
// page/AskComposer.jsx ConfirmDrawer: the hub's confirm. It offers a sample in place of
// every row only when that sample gives the same shares within a few points
// (MIN_DRAWER_SAMPLE, 100 rows, as the design's drawer offers a sample of 1,000), so a
// confirm size of 3 offers none: the drawer has Close and Read all only.
const SAMPLE_OFFER = /A random sample of/;
const READ_SAMPLE = /^Read a sample/;

interface Estimate { result: { population: number; rows_to_read: number; needs_confirm: boolean; confirm_rows: number } }
interface Started { result: { task_id: string; rows_requested: number; population: number; is_sample: boolean } }
interface ProviderStatus { result: { providers: { provider: string; has_key: boolean }[] } }
interface EstimateFilter { column_id: string; filter_config: { filter_op: string; filter_value: string[] } }
interface EstimateBody { date_preset?: string; unit?: string; filters?: EstimateFilter[] }

/** Saves the org's TypeSafe key the way AI Providers does, unless a flow
 * earlier in this worker already saved it (the licensed actor is shared). */
async function ensureTypesafeKey(actor: TestActor): Promise<void> {
  const typesafe = async () => (await actor.api.get<ProviderStatus>(PROVIDER_STATUS))
    .result.providers.filter(p => p.provider === TYPESAFE_KEY_BODY.provider);
  if (!(await typesafe())[0]?.has_key) await actor.api.post(API_KEYS, TYPESAFE_KEY_BODY);
  expect(await typesafe()).toEqual([expect.objectContaining({ has_key: true })]);
}

/** The created_at windows an estimate request counts over, as epoch milliseconds. */
function windowsOf(body: EstimateBody): number[][] {
  return (body.filters ?? []).filter(f => f.column_id === 'created_at' && f.filter_config.filter_op === 'between')
    .map(f => f.filter_config.filter_value.map(value => Date.parse(value)));
}

/** Sends `count` traces to the project, numbered from `from`. */
async function sendTraces(actor: TestActor, projectName: string, tag: string,
  from: number, count: number): Promise<string[]> {
  const req = await request.newContext();
  const traceIds: string[] = [];
  try {
    for (let i = from; i < from + count; i++) {
      const seeded = await sendTrace(req, { collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey,
        secretKey: actor.secretKey, projectName, resourceAttributes: { project_type: 'observe' },
        rootAttributes: { 'input.value': `${tag}-in-${i}`, 'output.value': `${tag}-out-${i}` } });
      traceIds.push(seeded.traceId);
    }
  } finally {
    await req.dispose();
  }
  return traceIds;
}

/** Each project the traces landed in, with how many of them it holds. */
function tracesByProject(probe: StateProbe, traceIds: string[]) {
  return probe.tdb<{ project_id: string; traces: string }>(
    `SELECT toString(project_id) AS project_id, toString(uniqExact(trace_id)) AS traces FROM spans FINAL
      WHERE trace_id IN (SELECT arrayJoin(JSONExtract({ids:String}, 'Array(String)'))) GROUP BY project_id`,
    { ids: JSON.stringify(traceIds) });
}

test('INSIGHTSHUB-E2E-002: ask about a project\'s traces in the Insights hub, with each date preset counted and a run past the confirm size confirmed in a drawer, and confirmed again at the server\'s count', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'INSIGHTSHUB-E2E-002', area: 'insights-hub',
    userGoal: 'In the Insights hub, ask Jev a question about a project\'s traces: see how many traces each date preset holds, confirm a read past the confirm size in a side drawer, and confirm the new count when the server counts more traces at the start than were confirmed',
    steps: [
      'send 4 traces to a new Observe project',
      'save the org TypeSafe key through the endpoint AI Providers uses',
      'sign in through the sign-in page',
      'open Insights from the sidebar and pick the project in the header\'s project picker',
      'open the Ask tab from the tab row and choose Ask about recent traces',
      'open the date menu, read each preset\'s count, and close the menu with Escape',
      'type a question and click Ask',
      'send a fifth trace to the project while the confirm drawer is open',
      'click Read all 4 in the drawer',
      'click Read all 5 in the drawer the server\'s count opens',
    ],
    backendChecks: [
      'POST /tracer/instant-eval/estimate/ answers population 4, rows_to_read 4, needs_confirm true and confirm_rows 3 for the project\'s past week',
      'no POST /tracer/instant-eval/estimate/ is sent for another date preset before the date menu opens, and one is sent for each of the seven presets, with its date_preset and its own created_at window, once it opens',
      'POST /tracer/instant-eval/start/ sent confirmed for 4 rows answers 409 INSTANT_EVAL_CONFIRM with rows_to_read 5',
      'POST /tracer/instant-eval/start/ sent confirmed for 5 rows, with no sample, returns a task_id for all 5 rows, not as a sample',
      'PG holds exactly one tracer_instant_eval_run for the project in the actor org, that task\'s, with rows_requested 5, no sample_size and population 5, and its tracer_eval_task has spans_limit 5',
    ],
    browserChecks: [
      'the sidebar\'s Insights links to /dashboard/insights and opens the hub\'s "Pick a project" page; picking the project opens it at /dashboard/insights/:id/, and the tab row\'s Ask, not marked Enterprise, opens the composer at /dashboard/insights/:id/ask',
      'the date menu shows each of Past 7D to Past 12M with 4, Today and Yesterday each with a count, and Custom range with none',
      'Ask opens a side drawer "Read all 4 traces?" with Close and Read all 4 only, no sample offered (a sample of 3 would not stand for the rest), no inline Start, and no start request sent',
      'the server\'s count opens the drawer again as "Read all 5 traces?", with Close and Read all 5 only',
      'Read all 5 opens the run in the hub, at /dashboard/insights/:id/ask?run=<task_id>',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // Two SPAN_VISIBLE waits 30 + twelve UI_READY browser stages 720 (sign-in counted twice, the
  // sidebar to the pick page, the project pick, the Ask tab, then the seven composer stages)
  // + API/PG and headroom 30.
  test.setTimeout(780_000);
  page.setDefaultTimeout(UI_READY);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const projectName = `e2e-hub-ask-${suffix}`;
  const tag = `e2e-hub-ask-${suffix}`;
  const question = `Did the agent answer ${tag}?`;

  const { projectId, traceIds } = await test.step('seed: 4 traces in a new project', async () => {
    const traceIds = await sendTraces(actor, projectName, tag, 0, TRACES);
    let rows: { project_id: string; traces: string }[] = [];
    await expect.poll(async () => {
      rows = await tracesByProject(probe, traceIds);
      return rows.map(row => Number(row.traces));
    }, POLL.SPAN_VISIBLE).toEqual([TRACES]);
    const projectId = rows[0].project_id;
    await testInfo.attach('seeded', { contentType: 'application/json',
      body: JSON.stringify({ projectId, projectName, traceIds, organizationId: actor.organizationId }) });
    return { projectId, traceIds };
  });

  await test.step('seed: the org TypeSafe key', () => ensureTypesafeKey(actor));

  // Every count the page asks for, in order, and every start.
  const estimates: EstimateBody[] = [];
  const starts: unknown[] = [];
  page.on('request', r => {
    if (r.method() !== 'POST') return;
    const { pathname } = new URL(r.url());
    if (pathname === ESTIMATE) estimates.push(r.postDataJSON() as EstimateBody);
    if (pathname === START) starts.push(r.postDataJSON());
  });

  await test.step('UI: sign in through the sign-in page', async () => {
    await signInThroughPage(page, actor);
    // Where sign-in lands, as harness/licensed-page-sign-in.spec.ts waits for it.
    await ui(page).toHaveURL(/\/dashboard\//);
  }, { timeout: 2 * UI_READY });

  await test.step('UI: the sidebar\'s Insights opens the hub\'s pick page', async () => {
    // Scoped to the nav landmarks, so a link in page content that starts with "Insights" cannot match.
    const item = page.getByRole('navigation').getByRole('link', { name: NAV_ITEM });
    await ui(item).toHaveAttribute('href', HUB);
    await item.click();
    // The heading, not the landing URL: which tab's pick page the hub opens depends on its flags.
    await ui(page.getByRole('heading', { name: PICK_TITLE, exact: true })).toBeVisible();
  }, { timeout: UI_READY });

  await test.step('UI: the header\'s project picker opens the project in the hub', async () => {
    await page.getByRole('combobox', { name: PICKER }).click();
    await page.getByRole('option', { name: projectName, exact: true }).click();
    // Any tab: the project opens on the tab the pick page was for.
    await ui(page).toHaveURL(new RegExp(`${HUB}/${projectId}/[a-z]+(\\?|$)`));
    // The project's own frame (InsightsHubPage.jsx) is up before its tab row is clicked: only there
    // does the picker show the project's name; the pick page's frame has no project
    // (PickProject.jsx). The picker is an autocomplete input, so the name is its value.
    await ui(page.getByRole('combobox', { name: PICKER })).toHaveValue(projectName);
  }, { timeout: UI_READY });

  await test.step('UI: the tab row\'s Ask opens Ask for the project', async () => {
    await page.getByRole('navigation', { name: TAB_ROW })
      .getByRole('button', { name: ASK_TAB, exact: true }).click();
    await ui(page).toHaveURL(new RegExp(`${HUB}/${projectId}/ask$`));
  }, { timeout: UI_READY });

  await test.step('UI + API: the hub\'s Ask tab opens a new question about the project\'s traces', async () => {
    await ui(page.getByRole('navigation', { name: TAB_ROW })
      .getByRole('button', { name: ASK_TAB, exact: true })).toBeVisible();
    // The traces composer's own estimate: a read of the page's default unit
    // (sessions) can land after the click, before the URL names traces.
    const estimated = page.waitForResponse(r => new URL(r.url()).pathname === ESTIMATE
      && r.request().method() === 'POST'
      && (r.request().postDataJSON() as EstimateBody | null)?.unit === 'traces', { timeout: UI_READY });
    await page.getByRole('button', { name: ASK_ABOUT_TRACES, exact: true }).click();
    await ui(page).toHaveURL(new RegExp(`${HUB}/${projectId}/ask\\?new=1&unit=traces(&|$)`));
    const response = await estimated;
    expect(response.request().postDataJSON()).toMatchObject({ project_id: projectId, unit: 'traces', date_preset: '7D' });
    const estimate = (await response.json() as Estimate).result;
    await testInfo.attach('estimate', { contentType: 'application/json', body: JSON.stringify(estimate) });
    expect(estimate).toMatchObject({ population: TRACES, rows_to_read: TRACES, needs_confirm: true,
      confirm_rows: CONFIRM_ROWS });
    await ui(page.getByRole('radiogroup', { name: 'How many to read' })).toBeVisible();
  });

  await test.step('UI + API: the date menu counts each preset once it opens', async () => {
    // Before the menu opens, only the past week (the scope's own) is counted.
    expect(estimates.filter(body => body.date_preset !== '7D')).toEqual([]);
    const before = estimates.length;
    // How each preset's count ended: its status, or why the request failed.
    const outcomes: { preset?: string; status?: number; failure?: string }[] = [];
    const presetOf = (r: { postDataJSON(): unknown }) =>
      (r.postDataJSON() as EstimateBody | null)?.date_preset;
    page.on('response', r => {
      if (new URL(r.url()).pathname === ESTIMATE && r.request().method() === 'POST')
        outcomes.push({ preset: presetOf(r.request()), status: r.status() });
    });
    page.on('requestfailed', r => {
      if (new URL(r.url()).pathname === ESTIMATE && r.method() === 'POST')
        outcomes.push({ preset: presetOf(r), failure: r.failure()?.errorText });
    });
    await page.getByRole('button', { name: DATE_PILL, exact: true }).click();
    try {
      await expect.poll(() => outcomes.length, { timeout: UI_READY }).toBeGreaterThanOrEqual(PRESETS.length);
    } finally {
      await testInfo.attach('preset-outcomes', { contentType: 'application/json', body: JSON.stringify(outcomes) });
    }
    expect(outcomes.filter(outcome => outcome.status !== 200), JSON.stringify(outcomes)).toEqual([]);
    for (const key of ROLLING) {
      await ui(page.getByRole('menuitem', { name: `Past ${key}, ${TRACES}`, exact: true })).toBeVisible();
    }
    await ui(page.getByRole('menuitem', { name: /^Today, \d+$/ })).toBeVisible();
    await ui(page.getByRole('menuitem', { name: /^Yesterday, \d+$/ })).toBeVisible();
    await ui(page.getByRole('menuitem', { name: 'Custom range', exact: true })).toBeVisible();
    const presets = estimates.slice(before).map(body => body.date_preset);
    await testInfo.attach('preset-counts', { contentType: 'application/json', body: JSON.stringify(presets) });
    expect([...presets].sort()).toEqual([...PRESETS].sort());
    // Each preset is counted over its own created_at window: Yesterday ends where Today
    // starts, and the rolling presets end with Today (the next local midnight) and start
    // further back in turn.
    const windows = Object.fromEntries(estimates.slice(before).map(body => [String(body.date_preset), windowsOf(body)]));
    await testInfo.attach('preset-windows', { contentType: 'application/json', body: JSON.stringify(windows) });
    for (const key of PRESETS) expect(windows[key], key).toHaveLength(1);
    const [today, yesterday] = [windows.Today[0], windows.Yesterday[0]];
    expect(yesterday[1]).toBe(today[0]);
    const rolling = ROLLING.map(key => windows[key][0]);
    expect(rolling.map(([, end]) => end)).toEqual(ROLLING.map(() => today[1]));
    const rollingStarts = rolling.map(([start]) => start);
    expect(rollingStarts).toEqual([...rollingStarts].sort((a, b) => b - a));
    expect(new Set(rollingStarts).size).toBe(ROLLING.length);
    await testInfo.attach('date-menu', { body: await page.screenshot(), contentType: 'image/png' });
    await page.keyboard.press('Escape');
    await ui(page.getByRole('menuitem')).toHaveCount(0);
  });

  const actions = page.getByTestId('ask-actions');
  // In the hub the button reads Ask; what it reads and costs is its tooltip.
  const askJev = actions.getByRole('button', { name: 'Ask', exact: true });
  const drawer = page.getByTestId('ask-confirm-drawer');

  /** The drawer offers Close and Read all `rows`, and no sample in their place. */
  async function expectReadAllOnly(rows: number) {
    for (const name of ['Close', `Read all ${rows}`]) {
      await ui(drawer.getByRole('button', { name, exact: true })).toBeEnabled();
    }
    await expect(drawer.getByRole('button')).toHaveCount(2);
    await expect(drawer.getByRole('button', { name: READ_SAMPLE })).toHaveCount(0);
    await expect(drawer.getByText(SAMPLE_OFFER)).toHaveCount(0);
  }

  await test.step('UI: Ask opens the confirm drawer, with no sample of 3 offered', async () => {
    await page.getByRole('textbox', { name: 'Question 1' }).fill(question);
    await ui(askJev).toBeEnabled();
    await askJev.click();
    await ui(drawer.getByRole('heading', { name: `Read all ${TRACES} traces?`, exact: true })).toBeVisible();
    await expectReadAllOnly(TRACES);
    // The drawer replaces the inline confirm Observe shows. The modal drawer hides
    // the page from the accessibility tree, so hidden buttons are counted too.
    await ui(actions.getByRole('button', { name: 'Start', exact: true, includeHidden: true })).toHaveCount(0);
    await ui(actions.getByRole('button', { name: 'Back', exact: true, includeHidden: true })).toHaveCount(0);
    await testInfo.attach('confirm-drawer', { body: await page.screenshot(), contentType: 'image/png' });
    expect(starts).toEqual([]);
  });

  // The fifth trace is sent by the customer's instrumented app through the collector, a separate
  // sender, not the signed-in user: no page writes a trace, and it has to land while the drawer is open.
  const allIds = await test.step('seed: a fifth trace lands while the drawer is open', async () => {
    const added = await sendTraces(actor, projectName, tag, TRACES, 1);
    const allIds = [...traceIds, ...added];
    await expect.poll(async () => (await tracesByProject(probe, allIds))
      .map(row => [row.project_id, Number(row.traces)]), POLL.SPAN_VISIBLE).toEqual([[projectId, TRACES + 1]]);
    return allIds;
  });
  await testInfo.attach('all-traces', { contentType: 'application/json', body: JSON.stringify(allIds) });

  await test.step('UI + API: Read all 4 is held by the server, which counts 5, and the drawer restates them', async () => {
    const held = page.waitForResponse(r => new URL(r.url()).pathname === START
      && r.request().method() === 'POST', { timeout: UI_READY });
    await drawer.getByRole('button', { name: `Read all ${TRACES}`, exact: true }).click();
    const response = await held;
    const body = await response.json();
    await testInfo.attach('held-start', { contentType: 'application/json',
      body: JSON.stringify({ request: response.request().postDataJSON(), status: response.status(), body }) });
    expect(response.status()).toBe(409);
    expect(response.request().postDataJSON()).toMatchObject({ project_id: projectId, unit: 'traces',
      sample_size: null, confirm: true, confirmed_rows: TRACES });
    expect(JSON.stringify(body)).toContain('"error_code":"INSTANT_EVAL_CONFIRM"');
    expect(JSON.stringify(body)).toContain(`"rows_to_read":${TRACES + 1}`);
    await ui(drawer.getByRole('heading', { name: `Read all ${TRACES + 1} traces?`, exact: true })).toBeVisible();
    await expectReadAllOnly(TRACES + 1);
    await testInfo.attach('held-drawer', { body: await page.screenshot(), contentType: 'image/png' });
  });

  const taskId = await test.step('UI + API: Read all 5 starts every one of the 5 traces, confirmed, and opens the run', async () => {
    const started = page.waitForResponse(r => new URL(r.url()).pathname === START
      && r.request().method() === 'POST', { timeout: UI_READY });
    await drawer.getByRole('button', { name: `Read all ${TRACES + 1}`, exact: true }).click();
    const response = await started;
    const body = await response.json() as Started;
    const sent = response.request().postDataJSON() as Record<string, unknown>;
    await testInfo.attach('start', { contentType: 'application/json',
      body: JSON.stringify({ request: sent, status: response.status(), body }) });
    expect(response.status()).toBe(200);
    expect(sent).toMatchObject({ project_id: projectId, unit: 'traces', sample_size: null, confirm: true,
      confirmed_rows: TRACES + 1 });
    expect(body.result).toMatchObject({ rows_requested: TRACES + 1, population: TRACES + 1, is_sample: false });
    expect(starts).toHaveLength(2);
    await ui(page).toHaveURL(new RegExp(`${HUB}/${projectId}/ask\\?run=${body.result.task_id}(&|$)`));
    await ui(drawer).toHaveCount(0);
    return body.result.task_id;
  });

  await test.step('storage: one Instant eval run, every trace\'s, in the actor org', async () => {
    const rows = await probe.pg<{ task_id: string; spans_limit: number; unit: string; rows_requested: number;
      sample_size: number | null; population: number }>(
      `SELECT r.eval_task_id::text AS task_id, t.spans_limit, r.unit, r.rows_requested, r.sample_size, r.population
         FROM tracer_instant_eval_run r JOIN tracer_eval_task t ON t.id = r.eval_task_id
        WHERE r.project_id = $1 AND r.organization_id = $2`,
      [projectId, actor.organizationId]);
    expect(rows).toEqual([{ task_id: taskId, spans_limit: TRACES + 1, unit: 'traces', rows_requested: TRACES + 1,
      sample_size: null, population: TRACES + 1 }]);
  });
});
