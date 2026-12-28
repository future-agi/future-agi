import { test, expect as expectNow } from '../../lib/scope-actors';
import type { Page } from '@playwright/test';
import { newBackendRequest } from '../../lib/backend-request';
import { flowAnnotation } from '../../lib/flow-meta';
import { E2E } from '../../lib/env';
import { sendTrace } from '../../lib/otlp';
import { TRACE_LIST_PATH, UI_READY } from '../../lib/saved-view-dates';
import { POLL } from '../../lib/state-probe';

// What the page shows waits on reads of the store, on a busy stack for longer
// than the 10 seconds an expectation has by itself.
const expect = expectNow.configure({ timeout: UI_READY });

// The Annotation scores tab (frontend/src/sections/projects/ScoreAnalytics):
// every score of the project at once, one score in full, and the traces behind
// each of its numbers.
const LABELS = '/model-hub/annotations-labels/';
const SCORES = '/model-hub/scores/';
const OVERVIEW = '/tracer/score-analytics/overview/';
const ONE = '/tracer/score-analytics/';
const WHERE = '/tracer/score-analytics/where/';

// What the owner and a colleague say of each trace. They differ on the third.
const SAID: ['up' | 'down', 'up' | 'down'][] = [
  ['up', 'up'],
  ['up', 'up'],
  ['up', 'down'],
  ['down', 'down'],
  ['down', 'down'],
  ['down', 'down'],
];

const rowIds = (page: Page) =>
  page
    .locator('.clean-data-table:visible .ag-center-cols-container .ag-row[row-id]')
    .evaluateAll((rows) => rows.map((row) => row.getAttribute('row-id') ?? '').sort());

test('OBS-E2E-082: annotation scores answer for every score at once and each number opens its traces', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'OBS-E2E-082',
    area: 'observe',
    userGoal:
      'A person who runs an agent sees what people said about its traces, score by score, opens the traces behind any number, and sees where two reviewers differ',
    steps: [
      'open Annotation scores in a project nobody has scored and read what scores are and how to begin',
      'two people of one organisation give thumbs to the same six traces and differ on one',
      'open Annotation scores and read a row for each score, and the name of the score nobody gave',
      'open the score and read the answer, the bars, who scored and whether the two agree',
      'press the thumbs down bar and see exactly the traces that were thumbed down in the Trace list',
      'open the score given to sessions, press its thumbs down bar and see exactly those sessions in the Sessions list',
      'open the session on which the two people differ beside the page, and the page of its own its link leads to',
      'open the trace on which they differ beside the page, read what each said and close it again',
      'pick one of the two people by name, then ask for the scores of end users, of which there are none, and return to everyone',
      'open a range without scores and take the offered range that has them',
      'read the scores as a viewer, and ask for them from another organisation',
      'go through the one difference, give another answer in one press and see that the two now agree',
    ],
    backendChecks: [
      'one GET /tracer/score-analytics/overview/ serves the list of scores and no request is made per score',
      'POST /tracer/trace/list_traces_of_session/ carries one ANNOTATION filter of type score and returns the four traces the thumbs down bar counts',
      'the sessions list of the same project returns the two sessions the thumbs down bar of the session score counts',
      'model_hub_score holds the sixteen scores in Postgres and in ClickHouse',
      'a viewer of the workspace reads the overview, one score and where it differs; another organisation gets 403 or 404 from each',
      'the answer given in one press replaces the earlier one: eight thumbs down in Postgres',
    ],
    browserChecks: [
      'the row reads 42% thumbs up of 12 answers and the page is titled with the score and 42% thumbs up',
      'the Trace list shows a chip with the score and how many were counted, and exactly the four traces; the Sessions list exactly the two sessions',
      'Reload of the header reads the page again',
      'the one listed difference shows both answers, opens beside the page on its conversation with the focus on it, and leaves the page and the focus where they were',
      'a range without scores names the day of the last score and its button brings the row back',
    ],
  }),
}, async ({ browser, scopeActors: scopes, scopeProbe: probe }, testInfo) => {
  test.setTimeout(8 * 60_000);
  const owner = scopes.ownerA;
  const keys = scopes.owners[0];
  const suffix = `obs082-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const projectName = `e2e-scores-${suffix}`;
  const context = await scopes.openContext(browser, owner);
  const page = await context.newPage();
  page.setDefaultTimeout(UI_READY);

  const traces = await test.step('send six traces to one project', async () => {
    const req = await newBackendRequest();
    const sent: string[] = [];
    for (let i = 0; i < SAID.length; i += 1) {
      const trace = await sendTrace(req, {
        collectorUrl: E2E.collectorUrl, apiKey: keys.apiKey, secretKey: keys.secretKey,
        projectName, rootName: `answer-${i + 1}`,
        rootAttributes: { 'input.value': `Question ${i + 1}?`, 'session.id': `${suffix}-${i + 1}` },
        childAttributes: { 'fi.span.kind': 'llm', 'session.id': `${suffix}-${i + 1}` },
        resourceAttributes: { project_type: 'observe' },
      });
      sent.push(trace.traceId);
    }
    await req.dispose();
    return sent;
  });
  let projects: { id: string }[] = [];
  await expect.poll(async () => (projects = await probe.pg<{ id: string }>(
    'SELECT id FROM tracer_project WHERE name = $1 AND organization_id = $2',
    [projectName, owner.organizationId])), POLL.SPAN_VISIBLE).toHaveLength(1);
  const pid = projects[0].id;
  const scoresPage = `/dashboard/observe/${pid}/score-analytics`;
  // Each trace is the one of its session, in the order they were sent.
  let sessions: string[] = [];
  await expect.poll(async () => {
    const rows = await probe.ch<{ trace: string; session: string }>(
      `SELECT DISTINCT toString(trace_id) AS trace, toString(trace_session_id) AS session
       FROM spans FINAL WHERE project_id = {p:UUID} AND isNotNull(trace_session_id)`, { p: pid });
    const of = new Map(rows.map((found) => [found.trace, found.session]));
    sessions = traces.map((id) => of.get(id) ?? '').filter(Boolean);
    return sessions.length;
  }, POLL.SPAN_VISIBLE).toBe(SAID.length);

  await test.step('nobody has scored: what scores are and how to begin', async () => {
    await page.goto(scoresPage, { waitUntil: 'domcontentloaded' });
    // The first check after each page load waits UI_READY: a full load on a busy
    // runner can take longer than the 10 s an expect gets by default.
    await expect(page.getByText('No scores in this project yet')).toBeVisible({ timeout: UI_READY });
    await expect(page.getByText(/A score is what a person, an end user or your own code says/)).toBeVisible();
    // No label belongs to this project yet: one is made first, and nothing else
    // is offered. The example names a trace of the project.
    await expect(page.getByRole('link', { name: 'Make a label' })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Annotate the newest trace' })).toHaveCount(0);
    await expect(page.getByText(/\/model-hub\/scores\//)).toBeVisible();
    await expect(page.getByText(new RegExp(`"source_id": "(${traces.join('|')})"`))).toBeVisible();
  });

  const [helpful, solved, quality] = await test.step('two people give thumbs to the same traces, one to three sessions', async () => {
    const create = async (name: string, type: string, settings: object) =>
      (await owner.api.post<{ result: { id: string } }>(LABELS, {
        name, type, project: pid, settings, allow_notes: false,
      })).result.id;
    const ids = [
      await create(`Helpful ${suffix}`, 'thumbs_up_down', {}),
      await create(`Solved ${suffix}`, 'thumbs_up_down', {}),
      await create(`Quality ${suffix}`, 'star', { no_of_stars: 5 }),
    ];
    const give = async (who: typeof owner, label: string, sourceType: string, id: string, value: string) => {
      const response = await scopes.send(who, 'POST', SCORES, {
        source_type: sourceType, source_id: id, label_id: label, value: { value },
      });
      expect(response.status).toBeLessThan(300);
    };
    for (const [index, answers] of SAID.entries()) {
      await give(owner, ids[0], 'trace', traces[index], answers[0]);
      await give(scopes.member, ids[0], 'trace', traces[index], answers[1]);
    }
    for (const [index, value] of ['up', 'down', 'down'].entries()) {
      await give(owner, ids[1], 'trace_session', sessions[index], value);
    }
    await give(scopes.member, ids[1], 'trace_session', sessions[1], 'up');
    const [{ n }] = await probe.pg<{ n: string }>(
      'SELECT count(*) AS n FROM model_hub_score WHERE tracer_project_id = $1 AND deleted = false', [pid]);
    expect(Number(n)).toBe(16);
    // The lists read the mirrored scores.
    await expect.poll(async () => Number((await probe.ch<{ n: string }>(
      'SELECT count() AS n FROM model_hub_score FINAL WHERE tracer_project_id = {p:UUID} AND deleted = false',
      { p: pid }))[0].n), POLL.CDC_VISIBLE).toBe(16);
    return ids;
  });

  const rows = page.getByTestId('score-row');
  const row = rows.filter({ hasText: `Helpful ${suffix}` });
  await test.step('all scores: one row each, one request for all', async () => {
    const asked: string[] = [];
    page.on('request', (request) => {
      const { pathname } = new URL(request.url());
      if (request.method() === 'GET' && pathname.startsWith(ONE)) asked.push(pathname);
    });
    await page.goto(scoresPage, { waitUntil: 'domcontentloaded' });
    await expect(rows).toHaveCount(2, { timeout: UI_READY });
    await expect(row).toContainText('42% thumbs up');
    await expect(row).toContainText('2 people');
    await expect(rows.filter({ hasText: `Solved ${suffix}` })).toContainText('50% thumbs up');
    await expect(page.getByText(/2 scores, 16 answers on 6 traces and 3 sessions, given by 2 people/)).toBeVisible();
    for (const name of ['Helpful', 'Solved']) {
      await expect(page.getByRole('link', {
        name: `${name} ${suffix}: reviewers differ on 1, 1 of them open. Show them`,
      })).toHaveAttribute('href', /#agreement$/);
    }
    await expect(page.getByRole('link', { name: `Quality ${suffix}` })).toBeVisible();
    expect(new Set(asked)).toEqual(new Set([OVERVIEW]));
    // The header's Reload reads this page again.
    const again = page.waitForRequest((request) => new URL(request.url()).pathname === OVERVIEW);
    await page.getByRole('button', { name: 'Reload data' }).click();
    await again;
  });

  await test.step('one score: the answer first, then who and whether they agree', async () => {
    await row.click();
    await expect(page).toHaveURL(new RegExp(`score=${helpful}`));
    await expect(page.getByRole('heading', { level: 1 })).toHaveText(`Helpful ${suffix}: 42% thumbs up`);
    await expect(page.getByText(/From 12 answers on 6 traces\./)).toBeVisible();
    await expect(page.getByTestId('score-bar')).toHaveCount(2);
    await expect(page.getByTestId('score-giver')).toHaveCount(2);
    await expect(page.getByText(/They agree on 5 of 6 traces/)).toBeVisible();
    await expect(page.getByTestId('score-difference')).toHaveCount(1);
  });
  const oneScore = page.url();

  await test.step('the thumbs down bar opens exactly its traces', async () => {
    const down = page.getByRole('link', { name: 'Thumbs down: 7 answers. Opens 4 traces' });
    const listed = page.waitForRequest((request) =>
      new URL(request.url()).pathname === TRACE_LIST_PATH
      && (request.postData() ?? request.url()).includes('scored_from'));
    await down.click();
    const request = await listed;
    const raw = (request.postDataJSON() as { filters: unknown }).filters;
    const filters = (typeof raw === 'string' ? JSON.parse(raw) : raw) as {
      column_id: string; filter_config: { col_type?: string; filter_type: string; filter_value: object };
    }[];
    const scored = filters.filter((filter) => filter.filter_config.col_type === 'ANNOTATION');
    expect(scored).toHaveLength(1);
    expect(scored[0]).toMatchObject({
      column_id: helpful,
      filter_config: {
        filter_type: 'score',
        filter_value: {
          source_type: 'trace',
          answer: [{ filter_type: 'thumbs', filter_op: 'equals', filter_value: 'down' }],
        },
      },
    });
    await expect(page).toHaveURL(new RegExp(`/dashboard/observe/${pid}/llm-tracing`));
    await expect.poll(() => rowIds(page), { timeout: UI_READY }).toEqual(traces.slice(2).sort());
    // The list says what narrows it, and how many the bar counted.
    await expect(page.getByText(`4 traces with Helpful ${suffix}`).first()).toBeVisible();
  });

  await test.step('the thumbs down bar of the session score opens exactly its sessions', async () => {
    await page.goto(`${scoresPage}?score=${solved}`, { waitUntil: 'domcontentloaded' });
    await page.getByRole('link', { name: 'Thumbs down: 2 answers. Opens 2 sessions' }).click();
    await expect(page).toHaveURL(new RegExp(`/dashboard/observe/${pid}/sessions`));
    await expect.poll(() => rowIds(page), { timeout: UI_READY }).toEqual(sessions.slice(1, 3).sort());
    await expect(page.getByText(`2 sessions with Solved ${suffix}`).first()).toBeVisible();
  });

  await test.step('the session on which the two differ, beside the page and as a page of its own', async () => {
    await page.goto(`${scoresPage}?score=${solved}`, { waitUntil: 'domcontentloaded' });
    const difference = page.getByTestId('score-difference');
    await expect(difference).toHaveCount(1, { timeout: UI_READY });
    await difference.click();
    await expect(page.getByTestId('score-said')).toContainText('Thumbs down');
    await expect(page.getByRole('dialog').getByText('Question 2?').first()).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(page.getByTestId('score-said')).toHaveCount(0);
    // Opened as a link, it is the session at its own address.
    await expect(difference).toHaveAttribute('href', `/dashboard/observe/${pid}/session/${sessions[1]}`);
    await page.goto((await difference.getAttribute('href'))!, { waitUntil: 'domcontentloaded' });
    await expect(page.getByTestId('session-screen').getByText('Question 2?').first()).toBeVisible({ timeout: UI_READY });
  });

  await test.step('the trace on which the two differ, with what each said', async () => {
    await page.goto(oneScore, { waitUntil: 'domcontentloaded' });
    const difference = page.getByTestId('score-difference');
    await expect(difference).toContainText('Question 3?', { timeout: UI_READY });
    await expect(difference).toContainText('Thumbs up');
    await expect(difference).toContainText('Thumbs down');
    await expect(difference).toHaveAttribute('href', `/dashboard/observe/${pid}/trace/${traces[2]}`);
    await difference.click();
    const said = page.getByTestId('score-said');
    await expect(said).toContainText('Thumbs up');
    await expect(said).toContainText('Thumbs down');
    await expect(said.getByRole('button', { name: 'Thumbs up' })).toHaveAttribute('aria-pressed', 'true');
    // The keys go on in the drawer, and what was scored is what one sees.
    await expect(said).toBeFocused();
    await expect(page.getByRole('region', { name: 'What was scored' })).toContainText('Question 3?');
    // The page is where it was, and so is the focus.
    await page.keyboard.press('Escape');
    await expect(said).toHaveCount(0);
    await expect(difference).toBeFocused();
  });

  await test.step('end users gave none and are no choice, and everyone is one press away', async () => {
    await page.goto(oneScore, { waitUntil: 'domcontentloaded' });
    await page.getByRole('combobox', { name: /^Given by/ }).click();
    // Everyone, the people together, and the two by name.
    await expect(page.getByRole('option')).toHaveCount(4);
    await page.getByRole('option').last().click();
    await expect(page).toHaveURL(/person=/);
    await expect(page.getByText(/From 6 answers on 6 traces\./)).toBeVisible();
    await page.goto(`${oneScore}&source=end_user`, { waitUntil: 'domcontentloaded' });
    await expect(page.getByText(`No Helpful ${suffix} answers from end users in this range`)).toBeVisible({ timeout: UI_READY });
    await page.getByRole('button', { name: 'Show scores from everyone' }).click();
    await expect(page.getByRole('heading', { level: 1 })).toHaveText(`Helpful ${suffix}: 42% thumbs up`);
  });

  await test.step('a range without scores offers the one that has them', async () => {
    const dates = { dateFilter: ['2025-01-01 00:00:00', '2025-02-01 00:00:00'], dateOption: 'Custom' };
    await page.goto(`${scoresPage}?scoreDateFilter=${encodeURIComponent(JSON.stringify(dates))}`, {
      waitUntil: 'domcontentloaded',
    });
    await expect(page.getByText('No scores in this range')).toBeVisible({ timeout: UI_READY });
    await expect(page.getByText(/The last one was given on/)).toBeVisible();
    await page.getByRole('button', { name: /^Show / }).click();
    await expect(row).toHaveCount(1);
    await expect(row).toContainText('42% thumbs up');
  });

  await test.step('a viewer reads them; another organisation does not', async () => {
    for (const [path, params] of [
      [OVERVIEW, { project_id: pid }],
      [ONE, { project_id: pid, label_id: helpful }],
      [ONE, { project_id: pid, label_id: quality }],
      [WHERE, { project_id: pid, label_id: helpful }],
    ] as const) {
      expect((await scopes.send(scopes.viewer, 'GET', path, undefined, params)).status).toBe(200);
      expect([403, 404]).toContain((await scopes.send(scopes.ownerB, 'GET', path, undefined, params)).status);
    }
  });

  await test.step('the owner answers again and the two agree on every trace', async () => {
    await page.goto(oneScore, { waitUntil: 'domcontentloaded' });
    // Open, and the owner is one of the two: nothing waits for them.
    await expect(page.getByTestId('score-differ')).toHaveText('The reviewers differ on 1, and it is open: no answer has more than half. You have answered it.', { timeout: UI_READY });
    await page.getByRole('button', { name: 'Look at it' }).click();
    const said = page.getByTestId('score-said');
    const saved = page.waitForResponse((response) =>
      response.request().method() === 'POST' && new URL(response.url()).pathname === SCORES);
    await expect(said).toBeFocused();
    // The tabs above have the same keys: here one is an answer and none leaves.
    await page.keyboard.press('3');
    await page.keyboard.press('2');
    expect((await saved).status()).toBeLessThan(300);
    expect(new URL(page.url()).pathname).toMatch(/\/score-analytics$/);
    await expect(said.getByRole('button', { name: 'Thumbs down' })).toHaveAttribute('aria-pressed', 'true');
    await page.keyboard.press('Escape');
    await expect(page.getByText('They agree on all 6 traces.')).toBeVisible();
    await expect(page.getByTestId('score-difference')).toHaveCount(0);
    const [{ n }] = await probe.pg<{ n: string }>(
      `SELECT count(*) AS n FROM model_hub_score
       WHERE tracer_project_id = $1 AND label_id = $2 AND deleted = false AND value->>'value' = 'down'`,
      [pid, helpful]);
    expect(Number(n)).toBe(8);
  });
});
