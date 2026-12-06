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
//   the import, the Observe list and the hand-off are real. Backend tests cover drafting
//   and the add (simulate/tests/test_evidence_drafts.py, test_evidence_review_api.py).
// - The Observe Calls and traces entries need voice and trace-tab seeding this flow does not
//   do. The frontend's LLMTracingView restricted-org test covers both actions.
//
// Deliberate failures, one run per check; each run must fail on that check and no earlier one:
// 1. seed the second session in another project: the stored set lacks it.
// 2. expect the old order, the environment test last: it is first, and the menu is two items.
// 3. seed the environment without `owner`: the hand-off opens the link modal, not the drawer.
// 4. untick one session before Continue: the import holds one case, not two.
// 5. untick one draft in the review: the add sends one case id.

// One browser action's first-paint budget (see README "UI_READY").
const UI_READY = 60_000;
// Bulk action, pinned from frontend/src/sections/simulate/environments/evidence/evidence.constants.js.
const ACTION = 'Create environment test';
// Copy, pinned from frontend/src/sections/simulate/environments/evidence/reviewCopy.ts and importCopy.ts.
const CREATE = 'Create 2 drafts · reproduce the failure';
const READY = '2 drafts ready';
// The import route, pinned from simulate/views/harness_environment.py (`evidence-imports/`).
const imports = (env: string) => `/simulate/api/harness-environments/${env}/evidence-imports/`;

interface Bundle {
  id: string;
  cases: { id: string; source_id: string; status: string;
    transcript: { status: string; turns: { role: string; text: string }[] } }[];
  redaction: { method: string; reason: string; total: number;
    findings: { case_id: string; part: string; entity: string }[] };
}

test(
  'SIM-E2E-003: Observe sessions land, already picked, in the linked environment\'s Add scenarios drawer and become drafts there',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-003',
      area: 'simulate',
      userGoal:
        'An environment-only organisation turns production sessions from Observe into drafted scenarios of the environment that tests their agent, picking, drafting and reviewing them in that environment\'s Add scenarios drawer without leaving it',
      steps: [
        'seed two sessions in a minted Observe project; one user turn carries a minted ask and a minted email',
        'seed a built, versioned environment whose code agent is linked to the minted project (lib/environment-seed.ts, owner)',
        "open the project's Sessions and select the two seeded rows",
        'open Actions and read the menu',
        'choose Create environment test: the one linked environment opens with its Add scenarios drawer on From production',
        'see both sessions picked, continue to Draft settings and create 2 drafts',
        'see drafting finish, open the review and add both drafts to the suite',
      ],
      backendChecks: [
        'both seeded sessions are stored for the minted project in ClickHouse trace_sessions (FINAL)',
        'the Actions menu is exactly "Create environment test", first, then "Add to annotation queue": no Replay for an environment-only org',
        "the hand-off lands on the linked environment's Scenarios tab with the drawer on From production, and the picker shows exactly the two seeded sessions, both picked",
        'simulate_evidence_import has one row for the actor org, the seeded environment and the minted project, goal reproduce, with two cases whose source ids are the seeded sessions; its import re-reads Observe with the minted ask and the minted email redacted',
        'from the Actions click on, the only mutating /simulate/ requests are the evidence-imports POST (201), its draft/ and its add/, the add carries both case ids, no request names replay, and the page never leaves the environment',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // SPAN_VISIBLE 15 s + seven UI_READY browser steps (grid, menu, hand-off, picker,
    // settings, drafting, review) + seeding.
    test.setTimeout(540_000);
    const suffix = redactionSafeSuffix(testInfo.workerIndex);
    const projectName = `e2e-sim3-${suffix}`;
    const sessions = [`e2e-sim3-a-${suffix}`, `e2e-sim3-b-${suffix}`];
    const asks = [`e2e-ask-a-${suffix}`, `e2e-ask-b-${suffix}`];
    const email = `e2e-${suffix}@example.com`;

    // Seed: one trace per session; the root's input/output is one exchange
    // (tracer/selectors/observe_evidence.py::_session_turns).
    const cfg = { collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey, secretKey: actor.secretKey, projectName };
    for (const [index, session] of sessions.entries()) {
      await sendTrace(page.request, {
        ...cfg,
        traceId: randomUUID(),
        resourceAttributes: { project_type: 'observe' },
        rootName: `e2e-sim3-turn-${index}`,
        childName: 'llm_call',
        rootAttributes: {
          'session.id': session,
          'input.value': index === 0 ? `${asks[0]}: my refund never arrived, write to ${email}` : `${asks[1]}: where is my order`,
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
      organizationId: actor.organizationId, workspaceId: actor.workspaceId, name: `e2e-sim3-env-${suffix}`,
      owner: { projectId },
    });
    const env = environment.environmentId;
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({ projectName, projectId, sessions, environment }) });

    // Check 1: both sessions stored.
    let stored: { trace_session_id: string; external_session_id: string }[] = [];
    await expect.poll(async () => {
      stored = await probe.ch<{ trace_session_id: string; external_session_id: string }>(
        'SELECT toString(trace_session_id) AS trace_session_id, external_session_id FROM trace_sessions FINAL WHERE project_id={p:UUID} AND is_deleted=0',
        { p: projectId });
      return stored.map((s) => s.external_session_id).sort();
    }, POLL.SPAN_VISIBLE).toEqual([...sessions].sort());
    const sessionUuids = stored.map((s) => s.trace_session_id).sort();

    const drafting = await stubDrafting(page, { environmentId: env, projectId });

    await test.step('select the seeded sessions', async () => {
      await page.goto(`/dashboard/observe/${projectId}/sessions`);
      // A row shows the session's UUID, not its external id; its first message is the minted ask.
      for (const ask of asks) {
        const row = page.locator('.ag-center-cols-container .ag-row').filter({ hasText: ask });
        await expect(row).toHaveCount(1, { timeout: UI_READY });
        const index = await row.getAttribute('row-index');
        // Clicked, not check(): AG Grid redraws the cell as it selects the row.
        await page.locator(`.ag-row[row-index="${index}"] .ag-checkbox-input`).first().click({ force: true });
        await expect(page.locator(`.ag-row.ag-row-selected[row-index="${index}"]`).first()).toBeVisible({ timeout: UI_READY });
      }
    });

    // Check 5 records from here: every request the hand-off and the drawer make.
    const sent: Request[] = [];
    page.on('request', (request) => sent.push(request));
    const envPath = new RegExp(`/dashboard/simulate/environments/${env}\\?`);

    await test.step('read the Actions menu', async () => {
      await page.getByRole('button', { name: 'Actions', exact: true }).click();
      // Check 2. Exact on purpose: a bulk action another PR adds fails this, so its author
      // decides whether an environment-only org should see it.
      await expect(page.getByRole('menuitem')).toHaveText([ACTION, 'Add to annotation queue'], { timeout: UI_READY });
    });

    const panel = page.getByTestId('observe-panel');
    await test.step('hand the sessions to the linked environment', async () => {
      await page.getByRole('menuitem', { name: ACTION }).click();
      // Check 3: one linked environment, so no Menu and no modal: straight into its drawer.
      await expect(page).toHaveURL(
        new RegExp(`/dashboard/simulate/environments/${env}\\?tab=scenarios&add=production&kind=session$`),
        { timeout: UI_READY });
      const boxes = panel.getByRole('checkbox', { name: /^Pick session / });
      await expect(boxes).toHaveCount(2, { timeout: UI_READY });
      for (const box of await boxes.all()) await expect(box).toBeChecked();
      await expect(panel.getByTestId('observe-count')).toContainText('2 of 2 picked · 2 picked in Observe');
    });

    let bundle!: Bundle;
    await test.step('draft the two sessions', async () => {
      await page.getByRole('button', { name: 'Continue with 2 sessions' }).click();
      const created = page.waitForResponse((r) => new URL(r.url()).pathname === imports(env)
        && r.request().method() === 'POST', { timeout: UI_READY });
      await page.getByRole('button', { name: CREATE }).click();
      const response = await created;
      expect(response.status()).toBe(201);
      bundle = await response.json() as Bundle;
      await expect(page.getByTestId('drafting-progress').getByText(READY, { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(page).toHaveURL(envPath);
    });
    await testInfo.attach('import', { contentType: 'application/json', body: JSON.stringify({ importId: bundle.id }) });

    await test.step('review and add both drafts', async () => {
      await page.getByRole('button', { name: 'Review 2 drafts' }).click();
      const review = page.getByTestId('evidence-review');
      const titles = review.getByTestId('draft-list').locator('[data-testid^="draft-row-"]');
      await expect(titles).toHaveCount(2, { timeout: UI_READY });
      expect((await titles.allInnerTexts()).map((t) => t.split('\n')[0]).sort())
        .toEqual(sessionUuids.map(titleOf).sort());
      await review.getByRole('button', { name: 'Add 2 to the suite' }).click();
      await expect.poll(() => drafting.added.length, { timeout: UI_READY }).toBe(1);
      await expect(page).toHaveURL(envPath);
    });

    // Check 4.
    const rows = await probe.pg<{ organization_id: string; environment_id: string; project_id: string; source_kind: string; goal: string }>(
      `SELECT organization_id::text, environment_id::text, project_id::text, source_kind, goal
         FROM simulate_evidence_import WHERE id = $1`, [bundle.id]);
    expect(rows).toEqual([{ organization_id: actor.organizationId, environment_id: env,
      project_id: projectId, source_kind: 'session', goal: 'reproduce' }]);
    const cases = await probe.pg<{ id: string; source_id: string }>(
      'SELECT id::text, source_id FROM simulate_evidence_import_case WHERE evidence_import_id = $1', [bundle.id]);
    // Sorted here, not in SQL: a database collation can order these strings differently.
    expect(cases.map((c) => c.source_id).sort()).toEqual(sessionUuids);
    const again = await actor.api.get<Bundle>(`${imports(env)}${bundle.id}/`);
    const transcripts = again.cases.map((c) => c.transcript.turns.map((t) => t.text).join('\n'));
    expect(asks.map((ask) => transcripts.some((text) => text.includes(ask)))).toEqual([true, true]);
    const emailCase = again.cases.find((c) => c.transcript.turns.some((t) => t.text.includes(email)));
    expect(emailCase).toBeDefined();
    expect(again.redaction.findings.filter((f) => f.case_id === emailCase!.id && f.part === 'transcript')
      .map((f) => f.entity)).toContain('EMAIL_ADDRESS');

    // Check 5.
    const mutating = sent.filter((r) => r.url().startsWith(E2E.apiUrl) && r.url().includes('/simulate/')
      && r.method() !== 'GET').map((r) => `${r.method()} ${new URL(r.url()).pathname}`);
    expect(mutating).toEqual([
      `POST ${imports(env)}`,
      `POST ${imports(env)}${bundle.id}/draft/`,
      `POST ${imports(env)}${bundle.id}/add/`,
    ]);
    expect(drafting.added).toEqual([expect.arrayContaining(cases.map((c) => c.id))]);
    expect(drafting.added[0]).toHaveLength(2);
    expect(sent.filter((r) => /replay/i.test(r.url())).map((r) => r.url())).toEqual([]);
    // The hand-off is an in-app route change; nothing after it loads another page.
    expect(sent.filter((r) => r.isNavigationRequest()).map((r) => r.url())).toEqual([]);
  },
);
