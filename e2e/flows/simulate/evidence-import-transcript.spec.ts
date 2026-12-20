import type { Page, Request } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { redactionSafeSuffix } from '../../lib/redaction-safe-suffix';
import { seedEnvironment } from '../../lib/environment-seed';

// Coverage this flow does not claim, and what covers it instead:
// - Uploaded files, and the JSON and CSV formats: the frontend's UploadPanel test and the
//   backend's simulate/tests/test_transcript_parse.py and test_evidence_transcripts.py.
// - The cuts to the import's size, and a cut that ends at whitespace so no value is left in two
//   pieces: test_evidence_transcripts.py.
// - The builder's draft and the add to the suite: as in SIM-E2E-003, this stack starts no
//   sandbox, so the draft POST is stubbed in the browser (FAKE below); test_evidence_drafts.py
//   drafts a transcript import. With nothing drafted the drawer's Review stays disabled, so the
//   review is reached as a person reaches it then: close the drafting view, Resume the import.
//   The review's own layout: the review flows.
//
// Deliberate failures, one run per check; each run must fail on that check and no earlier one:
// 1. paste the fixed transcript the first time: the import is answered 201, not 400.
// 2. after the import lands, Create again from Draft settings: three requests are sent.
// 3. tick "From production": the row is declared production.
// 4. pick "Make variations": the row stores goal variants.
// 5. look for the minted ask in the stored text instead of the email: the ask is stored,
//    which proves the probe reads the stored columns.
// 6. paste the fixed transcript without the email: check 5 still holds (no email, the ask
//    stored), but no <EMAIL_ADDRESS> token is shown and the count is 0.
// 7. point the drawer's Continue at Observe: the URL leaves the environment.

// One browser action's first-paint budget (see README "UI_READY").
const UI_READY = 60_000;
// The way in: the toolbar button's accessible name, pinned from SCENARIOS_COPY.addLabel in
// frontend/src/sections/simulate/environments/workspace/scenarios/scenarios.constants.js, and
// the drawer's tile, named by its title then its one line, pinned from SOURCES in
// frontend/src/sections/simulate/environments/workspace/scenarios/AddScenariosDrawer.jsx.
const ADD_SCENARIOS = 'Add scenarios';
const UPLOAD_SOURCE = /^Upload transcript or file/;
// The drawer's subtitle, pinned from AddScenariosDrawer.jsx: on screen while the drawer is open.
const DRAWER = /Add the ones it couldn't work out from your agent/;
// Copy, pinned from frontend/src/sections/simulate/environments/evidence/importCopy.ts
// (UPLOAD_COPY.continue, SETTINGS_COPY.create, SETTINGS_COPY.changeSelection).
const CONTINUE = 'Continue with 1 transcript';
const CREATE = 'Create 1 draft';
const CHANGE_SELECTION = 'Change selection';
// The import routes, pinned from simulate/views/harness_environment.py (`evidence-imports/`,
// `evidence-imports/<id>/draft/`).
const imports = (env: string) => `/simulate/api/harness-environments/${env}/evidence-imports/`;
const draft = (env: string, id: string) => `${imports(env)}${id}/draft/`;

interface Bundle {
  id: string;
  source_kind: string;
  production: boolean;
  cases: { id: string; source_id: string; name: string; status: string;
    transcript: { status: string; turns: { role: string; text: string }[] } }[];
  redaction: { method: string; total: number; findings: unknown[] };
}

/** FAKE: this stack starts no sandbox, so the browser's one POST to an import's draft route is
 * answered here and never reaches the server. Every other request goes to the real backend. */
async function stubDrafting(page: Page, env: string): Promise<void> {
  await page.route(
    (url) => url.pathname.startsWith(imports(env)) && url.pathname.endsWith('/draft/'),
    (route) => (route.request().method() === 'POST'
      ? route.fulfill({ status: 200, contentType: 'application/json', body: '{}' })
      : route.continue()),
  );
}

test(
  'SIM-E2E-004: a person pastes a transcript into an environment and sees its personal data replaced and marked as their transcript',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-004',
      area: 'simulate',
      userGoal:
        'A person pastes a transcript in the Add scenarios drawer, drafts it into an environment without leaving it, and sees its personal data replaced and marked as their transcript',
      steps: [
        'seed a built, versioned environment in the actor workspace (lib/environment-seed.ts)',
        "open the environment's Scenarios tab, choose Add scenarios, then the Upload transcript or file tile",
        'paste a transcript whose second line has an unknown speaker, continue to Draft settings, create, and read the refusal there',
        'go back with Change selection, fix the line, name the transcript, continue and create (drafting stubbed: no sandbox)',
        'see the drafting view stay in the drawer with nothing to review yet, and close it',
        "resume the import from Draft imports: its review opens on the Scenarios tab",
      ],
      backendChecks: [
        'the first create is answered 400 transcript_unreadable naming transcript 1 and line 2, Draft settings shows that message, and no simulate_evidence_import row is made',
        'from the fixed create on, the only mutating /simulate/ requests are one POST to the environment evidence-imports route, answered 201, then one POST to that import\'s draft route with all_pending',
        'simulate_evidence_import has one row for the actor org and the seeded environment: source_kind transcript, no project, not declared production, goal reproduce, starting_data synthetic, with one pending case transcript-1',
        "neither the import's stored redaction nor its case's stored transcript holds the minted email, and the stored transcript holds the minted ask",
        'the bundle read again holds the minted ask, shows the email as <EMAIL_ADDRESS>, counts at least one replaced value, lists no finding and is not production',
        'the URL stays on the environment at every step: the drawer never navigates away',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // Seeding + eight UI_READY browser steps (tab, drawer, refusal, back, create, drafting,
    // strip, review).
    test.setTimeout(300_000);
    const suffix = redactionSafeSuffix(testInfo.workerIndex);
    const ask = `e2e-ask-${suffix}`;
    const email = `e2e-${suffix}@example.com`;
    const name = `e2e-sim4-${suffix}`;
    const unreadable = `User: ${ask}: where is my refund\nManager: let me check`;
    const fixed = `User: ${ask}: my refund never arrived, write to ${email}\nAgent: I have issued a second refund.`;
    const refusal = "Transcript 1 (Pasted transcript): Line 2: Unknown speaker 'Manager': use User or Agent.";

    const environment = seedEnvironment({
      organizationId: actor.organizationId, workspaceId: actor.workspaceId, name: `e2e-sim4-env-${suffix}`,
    });
    const env = environment.environmentId;
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({ environment, ask }) });
    await stubDrafting(page, env);

    // Check 6, run after every step: the drawer keeps the person on the environment.
    const onEnvironment = () => expect(page).toHaveURL(
      new RegExp(`/simulate/environments/${env}\\?tab=scenarios(&|$)`), { timeout: UI_READY });
    const drawer = page.getByText(DRAWER);

    await test.step('open Upload transcript or file', async () => {
      await page.goto(`/dashboard/simulate/environments/${env}?tab=scenarios`);
      const addBtn = page.getByRole('button', { name: ADD_SCENARIOS });
      const uploadTile = page.getByRole('button', { name: UPLOAD_SOURCE });
      await expect(addBtn).toBeVisible({ timeout: UI_READY });
      await expect(async () => {
        if (!(await uploadTile.isVisible())) {
          // Dismiss any transient tooltip overlay before clicking Add scenarios.
          await page.keyboard.press('Escape');
          await addBtn.click({ timeout: 10_000 });
        }
        await expect(uploadTile).toBeVisible({ timeout: 10_000 });
      }).toPass({ timeout: UI_READY });
      await uploadTile.click({ timeout: UI_READY });
      await expect(page.getByLabel('Transcript', { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(drawer).toBeVisible();
      await onEnvironment();
    });

    await test.step('create from a transcript with an unknown speaker', async () => {
      await page.getByLabel('Transcript', { exact: true }).fill(unreadable);
      await page.getByRole('button', { name: CONTINUE }).click();
      const answered = page.waitForResponse((r) => r.url().endsWith(imports(env))
        && r.request().method() === 'POST', { timeout: UI_READY });
      await page.getByRole('button', { name: CREATE }).click({ timeout: UI_READY });
      const response = await answered;
      // Check 1.
      expect(response.status()).toBe(400);
      expect(await response.json()).toMatchObject({ error: 'transcript_unreadable', message: refusal });
      await expect(page.getByText(refusal)).toBeVisible({ timeout: UI_READY });
      expect(await probe.pg('SELECT id FROM simulate_evidence_import WHERE environment_id = $1', [env])).toEqual([]);
      await expect(drawer).toBeVisible();
      await onEnvironment();
    });

    // Check 2 records from here: every request the fixed import makes.
    const sent: Request[] = [];
    page.on('request', (request) => sent.push(request));

    let bundle!: Bundle;
    await test.step('go back, fix the line, name it and create', async () => {
      await page.getByRole('button', { name: CHANGE_SELECTION }).click();
      await page.getByLabel('Transcript', { exact: true }).fill(fixed);
      await page.getByLabel('Name', { exact: true }).fill(name);
      await onEnvironment();
      await page.getByRole('button', { name: CONTINUE }).click();
      const created = page.waitForResponse((r) => r.url().endsWith(imports(env))
        && r.request().method() === 'POST', { timeout: UI_READY });
      await page.getByRole('button', { name: CREATE }).click({ timeout: UI_READY });
      const response = await created;
      expect(response.status()).toBe(201);
      bundle = await response.json() as Bundle;
      // The drafting view stays in the drawer; Review waits for a first draft, which this
      // stack never makes.
      const drafting = page.getByTestId('drafting-progress');
      await expect(drafting).toBeVisible({ timeout: UI_READY });
      await expect(drafting.getByRole('button', { name: 'Review 0 drafts' })).toBeDisabled();
      await expect(page).toHaveURL(new RegExp(`/simulate/environments/${env}\\?tab=scenarios$`));
    });
    await testInfo.attach('import', { contentType: 'application/json', body: JSON.stringify({ importId: bundle.id }) });

    // Check 2.
    const mutating = sent.filter((r) => r.url().startsWith(E2E.apiUrl) && r.url().includes('/simulate/')
      && r.method() !== 'GET');
    expect(mutating.map((r) => `${r.method()} ${new URL(r.url()).pathname}`)).toEqual(
      [`POST ${imports(env)}`, `POST ${draft(env, bundle.id)}`]);
    expect(mutating[1].postDataJSON()).toEqual({ all_pending: true });

    // Check 3.
    const rows = await probe.pg<{ organization_id: string; project_id: string | null; source_kind: string;
      declared_production: boolean; goal: string; starting_data: string }>(
      `SELECT organization_id::text, project_id::text, source_kind, declared_production, goal, starting_data
         FROM simulate_evidence_import WHERE environment_id = $1`, [env]);
    expect(rows).toEqual([{ organization_id: actor.organizationId, project_id: null,
      source_kind: 'transcript', declared_production: false, goal: 'reproduce', starting_data: 'synthetic' }]);
    // Drafting is stubbed, so the case is as create left it.
    const cases = await probe.pg<{ source_id: string; status: string }>(
      'SELECT source_id, status FROM simulate_evidence_import_case WHERE evidence_import_id = $1', [bundle.id]);
    expect(cases).toEqual([{ source_id: 'transcript-1', status: 'pending' }]);

    // Check 4: only redacted text is stored.
    const stored = await probe.pg<{ redaction: string; transcript: string }>(
      `SELECT i.redaction::text AS redaction, c.transcript::text AS transcript
         FROM simulate_evidence_import i JOIN simulate_evidence_import_case c ON c.evidence_import_id = i.id
        WHERE i.id = $1`, [bundle.id]);
    expect(stored).toHaveLength(1);
    expect(`${stored[0].redaction}\n${stored[0].transcript}`).not.toContain(email);
    expect(stored[0].transcript).toContain(ask);
    const storedTranscript = JSON.parse(stored[0].transcript) as Bundle['cases'][number]['transcript'];
    const firstUserTurn = storedTranscript.turns.find(turn => turn.role === 'user');
    expect(firstUserTurn).toBeDefined();
    await testInfo.attach('stored-first-user-turn', {
      contentType: 'application/json', body: JSON.stringify(firstUserTurn),
    });
    expect(firstUserTurn!.text).toBe(`${ask}: my refund never arrived, write to <EMAIL_ADDRESS>`);

    // Check 5: read again through the route the review reads.
    const again = await actor.api.get<Bundle>(`${imports(env)}${bundle.id}/`);
    const text = again.cases[0].transcript.turns.map((t) => t.text).join('\n');
    expect(text).toContain(ask);
    expect(text).toContain('<EMAIL_ADDRESS>');
    expect(text).not.toContain(email);
    expect(again.redaction.total).toBeGreaterThanOrEqual(1);
    expect(again.redaction.findings).toEqual([]);
    expect(again.production).toBe(false);

    await test.step('close the drafting view and resume the import', async () => {
      // The drafting view's own Close, not SideDrawer's X beside it.
      await page.getByTestId('drafting-progress').getByRole('button', { name: 'Close' }).click();
      await expect(drawer).toBeHidden({ timeout: UI_READY });
      await onEnvironment();
      // Status copy pinned from EVIDENCE_COPY.importStatus in evidence.constants.js.
      const row = page.getByTestId(`draft-import-${bundle.id}`);
      await expect(row).toContainText('waiting to be drafted', { timeout: UI_READY });
      await row.getByRole('button', { name: 'Resume' }).click();
      await expect(page).toHaveURL(new RegExp(`/simulate/environments/${env}\\?tab=scenarios&import=${bundle.id}$`), { timeout: UI_READY });
      await expect(page.getByTestId('evidence-review')).toBeVisible({ timeout: UI_READY });
    });
  },
);
