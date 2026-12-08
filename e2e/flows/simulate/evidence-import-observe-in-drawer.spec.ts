import { randomUUID } from 'node:crypto';
import type { Request } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { sendTrace } from '../../lib/otlp';
import { POLL } from '../../lib/state-probe';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedEnvironment } from '../../lib/environment-seed';
import { redactionSafeSuffix } from '../../lib/redaction-safe-suffix';
import { titleOf } from './evidence-import-drafts.payload';
import { stubDrafting } from './evidence-import-drafts.stubs';

// Coverage this flow does not claim, and what covers it instead:
// - Drafting needs the builder and a sandbox, which this stack does not start. draft/,
//   review/, cases/ and add/ are served from the browser (evidence-import-drafts.payload.ts);
//   the session list, the peek and the import are real.
// - Select-all with exclusions, the date presets and the not-linked panel: ObservePanel.test.tsx.
//
// Deliberate failures, one run per check; each run must fail on that check and no earlier one:
// 1. seed the third session in another project: the stored set lacks it.
// 2. search for the order token: the list holds the one order session, not the two refunds.
// 3. peek with a throwaway backend build whose peek skips redaction: the minted email shows.
// 4. tick the order session too: the import holds three sessions.
// 5. add a page.goto to the Observe project before Create: the path check fails.

// One browser action's first-paint budget (see README "UI_READY").
const UI_READY = 60_000;
// Copy, pinned from frontend/src/sections/simulate/environments/evidence/reviewCopy.ts,
// importCopy.ts and workspace/scenarios/AddScenariosDrawer.jsx.
const SEARCH = 'Search by id, name or message';
const CREATE = 'Create 2 drafts · reproduce the failure';
const READY = '2 drafts ready';
// Routes, pinned from tracer/urls.py (the Sessions grid's read) and simulate/views/harness_environment.py.
const SESSIONS = '/tracer/trace-session/list_sessions/';
const PEEK = (env: string) => `/simulate/api/harness-environments/${env}/evidence-sources/peek/`;
const imports = (env: string) => `/simulate/api/harness-environments/${env}/evidence-imports/`;

interface Peek { turns: { role: string; text: string }[] }

test(
  'SIM-E2E-055: a person finds production sessions from inside the Add scenarios drawer, peeks at one and drafts two without leaving the environment',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-055',
      area: 'simulate',
      userGoal:
        "A person adds production sessions to an environment's scenarios from inside its Add scenarios drawer: they search the agent's Observe traffic, peek at a session, pick two and draft them, and never leave the environment",
      steps: [
        'seed three sessions in a minted Observe project: two refund asks (one with a minted email) and one order ask',
        'seed a built, versioned environment whose code agent is linked to the minted project (lib/environment-seed.ts, owner)',
        "open the environment's Scenarios tab, then Add scenarios, then From production",
        'search for the refund token',
        'peek at the session with the email',
        'pick both refund sessions, continue, and create 2 drafts',
        'see drafting finish and open the review',
      ],
      backendChecks: [
        'all three seeded sessions are stored for the minted project in ClickHouse trace_sessions (FINAL)',
        'the search reaches the session list as a first_message contains filter beside the date window, and the panel then lists exactly the two refund sessions',
        'the peek route answers redacted turns: the refund ask is there and the minted email is not, and its Open in Observe link opens a new tab',
        'simulate_evidence_import has one row for the seeded environment and the minted project whose cases are exactly the two refund sessions',
        "the page stays on the environment's path at every step, no request loads another page, and the review lists the two drafts",
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // SPAN_VISIBLE 15 s + six UI_READY browser steps (tab, panel, search, peek, drafting,
    // review) + seeding.
    test.setTimeout(480_000);
    const suffix = redactionSafeSuffix(testInfo.workerIndex);
    const projectName = `e2e-sim55-${suffix}`;
    const refund = `e2e-sim55-refund-${suffix}`;
    const order = `e2e-sim55-order-${suffix}`;
    const email = `e2e-sim55-${suffix}@example.com`;
    const seeds = [
      { session: `e2e-sim55-a-${suffix}`, ask: `${refund}: my refund never arrived, write to ${email}` },
      { session: `e2e-sim55-b-${suffix}`, ask: `${refund}: the refund was for the wrong amount` },
      { session: `e2e-sim55-c-${suffix}`, ask: `${order}: where is my order` },
    ];

    // Seed: one trace per session; the root's input/output is one exchange
    // (tracer/selectors/observe_evidence.py::_session_turns).
    const cfg = { collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey, secretKey: actor.secretKey, projectName };
    for (const [index, seed] of seeds.entries()) {
      await sendTrace(page.request, {
        ...cfg,
        traceId: randomUUID(),
        resourceAttributes: { project_type: 'observe' },
        rootName: `e2e-sim55-turn-${index}`,
        childName: 'llm_call',
        rootAttributes: {
          'session.id': seed.session,
          'input.value': seed.ask,
          'output.value': `e2e-reply-${index}-${suffix}`,
        },
      });
    }
    const projects = await probe.pg<{ id: string }>(
      'SELECT id FROM tracer_project WHERE name=$1 AND organization_id=$2 AND workspace_id=$3',
      [projectName, actor.organizationId, actor.workspaceId]);
    expect(projects).toHaveLength(1);
    const projectId = projects[0].id;
    const environment = seedEnvironment({
      organizationId: actor.organizationId, workspaceId: actor.workspaceId, name: `e2e-sim55-env-${suffix}`,
      owner: { projectId },
    });
    const env = environment.environmentId;
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({ projectName, projectId, seeds, environment }) });

    // Check 1.
    let stored: { trace_session_id: string; external_session_id: string }[] = [];
    await expect.poll(async () => {
      stored = await probe.ch<{ trace_session_id: string; external_session_id: string }>(
        'SELECT toString(trace_session_id) AS trace_session_id, external_session_id FROM trace_sessions FINAL WHERE project_id={p:UUID} AND is_deleted=0',
        { p: projectId });
      return stored.map((s) => s.external_session_id).sort();
    }, POLL.SPAN_VISIBLE).toEqual(seeds.map((s) => s.session).sort());
    const uuidOf = (session: string) => stored.find((s) => s.external_session_id === session)!.trace_session_id;
    const refunds = [uuidOf(seeds[0].session), uuidOf(seeds[1].session)].sort();

    await stubDrafting(page, { environmentId: env, projectId });
    const envPath = `/dashboard/simulate/environments/${env}`;
    const stayed = () => expect(new URL(page.url()).pathname).toBe(envPath);

    await page.goto(`${envPath}?tab=scenarios`);
    // Check 5 records from here: no request may load another page.
    const sent: Request[] = [];
    page.on('request', (request) => sent.push(request));

    const panel = page.getByTestId('observe-panel');
    const rows = panel.getByTestId('observe-rows').locator('tbody > tr').filter({ has: page.getByRole('checkbox') });
    await test.step('open From production in the drawer', async () => {
      // Wait for the scenario list before the click. At the CI viewport the toolbar wraps, and the
      // Needs review count arrives with the list (lifecycle_counts, same response as the rows):
      // the badge widens that button, Add scenarios drops to a second row and Display takes its
      // place. A click aimed before that lands on Display, and Playwright leaves the mouse
      // there, so Display's tooltip stays open over Add scenarios until the test times out.
      for (const scenario of environment.scenarioNames) {
        await expect(page.getByRole('row').filter({ hasText: scenario })).toHaveCount(1, { timeout: UI_READY });
      }
      await page.getByRole('button', { name: 'Add scenarios' }).click();
      await page.getByRole('button', { name: /^From production/ }).click();
      await expect(rows).toHaveCount(3, { timeout: UI_READY });
      stayed();
    });

    await test.step('search for the refund token', async () => {
      const searched = page.waitForRequest((r) => new URL(r.url()).pathname === SESSIONS
        && String(r.postData() ?? '').includes(refund), { timeout: UI_READY });
      await panel.getByRole('textbox', { name: SEARCH }).fill(refund);
      // Check 2.
      const body = (await searched).postDataJSON() as { filters: string };
      const filters = JSON.parse(body.filters) as { column_id: string; filter_config: { filter_op: string; filter_value: unknown } }[];
      expect(filters.map((f) => `${f.column_id}:${f.filter_config.filter_op}`).sort())
        .toEqual(['created_at:between', 'first_message:contains']);
      expect(filters.find((f) => f.column_id === 'first_message')!.filter_config.filter_value).toBe(refund);
      await expect(rows).toHaveCount(2, { timeout: UI_READY });
      await expect(rows.filter({ hasText: order })).toHaveCount(0);
      stayed();
    });

    await test.step('peek at the session with the email', async () => {
      const id = uuidOf(seeds[0].session);
      const answered = page.waitForResponse((r) => new URL(r.url()).pathname === PEEK(env), { timeout: UI_READY });
      await panel.getByRole('button', { name: `Peek ${id.slice(0, 8)}` }).click();
      // Check 3.
      const peek = await (await answered).json() as Peek;
      const said = peek.turns.map((t) => t.text).join('\n');
      expect(said).toContain(refund);
      expect(said).not.toContain(email);
      const opened = panel.getByTestId(`observe-peek-${id}`);
      await expect(opened).toContainText(refund, { timeout: UI_READY });
      await expect(opened).not.toContainText(email);
      await expect(opened.getByRole('link', { name: 'Open in Observe ↗' })).toHaveAttribute('target', '_blank');
      stayed();
    });

    let importId = '';
    await test.step('pick both refund sessions and draft them', async () => {
      for (const id of refunds) await panel.getByRole('checkbox', { name: `Pick session ${id.slice(0, 8)}` }).check();
      await page.getByRole('button', { name: 'Continue with 2 sessions' }).click();
      const created = page.waitForResponse((r) => new URL(r.url()).pathname === imports(env)
        && r.request().method() === 'POST', { timeout: UI_READY });
      await page.getByRole('button', { name: CREATE }).click();
      const response = await created;
      expect(response.status()).toBe(201);
      importId = ((await response.json()) as { id: string }).id;
      await expect(page.getByTestId('drafting-progress').getByText(READY, { exact: true })).toBeVisible({ timeout: UI_READY });
      stayed();
    });
    await testInfo.attach('import', { contentType: 'application/json', body: JSON.stringify({ importId }) });

    // Check 4.
    const imported = await probe.pg<{ environment_id: string; project_id: string }>(
      'SELECT environment_id::text, project_id::text FROM simulate_evidence_import WHERE id = $1', [importId]);
    expect(imported).toEqual([{ environment_id: env, project_id: projectId }]);
    const cases = await probe.pg<{ source_id: string }>(
      'SELECT source_id FROM simulate_evidence_import_case WHERE evidence_import_id = $1', [importId]);
    expect(cases.map((c) => c.source_id).sort()).toEqual(refunds);

    await test.step('open the review', async () => {
      await page.getByRole('button', { name: 'Review 2 drafts' }).click();
      const titles = page.getByTestId('draft-list').locator('[data-testid^="draft-row-"]');
      await expect(titles).toHaveCount(2, { timeout: UI_READY });
      // Check 5.
      expect((await titles.allInnerTexts()).map((t) => t.split('\n')[0]).sort()).toEqual(refunds.map(titleOf).sort());
      stayed();
      expect(sent.filter((r) => r.isNavigationRequest()).map((r) => r.url())).toEqual([]);
    });
  },
);
