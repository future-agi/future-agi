import type { Page } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';

// The eval runs inside the backend/worker container, so its judge model must reach the gateway over
// the compose network. Address, key and model match flows/evals/working-copy-no-edit-test.spec.ts.
const GATEWAY_INTERNAL_URL = 'http://agentcc-gateway:8080/v1';
const GATEWAY_INTERNAL_KEY = 'local-dev-only-shared-secret-replace-me';
const JUDGE_MODEL = 'gpt-4o-mini';

// Routes pinned from frontend/src/utils/axios.js and futureagi/model_hub/urls.py. Wire bodies:
// EvalTemplateCreateV2RequestSerializer (create-v2), EvalTemplateUpdateV2RequestSerializer (update)
// in futureagi/model_hub/serializers/contracts.py, and EvalPlayGroundSerializer (eval-playground)
// in futureagi/model_hub/serializers/eval_runner.py.
const CUSTOM_MODELS_CREATE = '/model-hub/custom_models/create/';
const TEMPLATES_CREATE = '/model-hub/eval-templates/create-v2/';
const TEMPLATES_LIST = '/model-hub/eval-templates/list/';
const PLAYGROUND = '/model-hub/eval-playground/';
const templatePath = (id: string, rest: string) => `/model-hub/eval-templates/${id}/${rest}`;

// One browser action's first-paint budget (README "UI_READY").
const UI_READY = 60_000;

// Harness gaps (references/harness-gaps.md): none needed. One user in its own organization, the
// mock LLM's echo, no upload, no second service.

interface Created { result: { id: string } }
interface VersionRow { id: string; version_number: number; is_default: boolean }
interface TemplateRow { criteria: string; pass_threshold: number | null }
interface DetailResponse {
  result: {
    id: string;
    current_version: string;
    version_count: number;
    has_unsaved_changes: boolean;
  };
}
interface PlaygroundResponse {
  status: boolean;
  result: {
    output: string;
    reason: string;
    ran_working_copy: boolean;
  };
}

// The mock LLM echoes the last user message, so a prompt that asks for this exact JSON comes back
// as a Pass/Fail verdict naming the marker (custom_prompt_evaluator/evaluator.py reads `result`
// and `explanation`).
const passFailPrompt = (marker: string) =>
  `Reply with exactly this JSON: {"result": "Pass", "explanation": "${marker} saw {{input}}"}`;

// TestPlayground.jsx renders each version as a plain box: the one holding this V<n>, an Actions
// button, and no other version's label, is that version's row.
function versionRow(page: Page, label: string, others: string[]) {
  let row = page.locator('div')
    .filter({ has: page.getByText(label, { exact: true }) })
    .filter({ has: page.getByRole('button', { name: 'Actions' }) });
  for (const other of others) row = row.filter({ hasNot: page.getByText(other, { exact: true }) });
  return row.last();
}

test('EVAL-E2E-025: Set as Default on a single evaluator switches to the new default version and keeps Test Evaluation clean', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'EVAL-E2E-025',
    area: 'evals',
    userGoal:
      'A developer clicks Set as Default on an earlier version of a single evaluator, sees the page immediately switch to that version with Test Evaluation enabled and no old-version banner, and runs an unedited Test Evaluation that stays clean after reload.',
    steps: [
      'seed a mock-backed judge model and a published LLM evaluator with V1 (pass_threshold 0.4, v1Marker) and V2 default (pass_threshold 0.9, v2Marker)',
      'sign in through the page, open Evals from the sidebar, search for the seeded evaluator, and open its detail page on V2',
      'open the Versions tab, click Set as Default on V1, and verify the page switches to V1 (?v=1) with no old-version banner and Test Evaluation enabled',
      'switch to Test Evaluation, enter sample input, click Test Evaluation without editing, verify V1 grades cleanly, and reload to verify no unsaved-changes badge or old-version banner appears',
    ],
    backendChecks: [
      'PUT /model-hub/eval-templates/<id>/versions/<v1Id>/set-default/ returns 200 and Postgres model_hub_eval_template_version marks V1 is_default=true and V2 is_default=false while model_hub_evaltemplate carries v1Marker and pass_threshold=0.4',
      'PUT /model-hub/eval-templates/<id>/update/ triggered by unedited Test Evaluation carries { is_draft: true } with zero graded keys (no V2 pass_threshold bleed)',
      'POST /model-hub/eval-playground/ returns 200 with ran_working_copy: true and result.reason containing v1Marker',
      'Postgres model_hub_evaltemplate and model_hub_eval_template_version retain V1 default (pass_threshold=0.4) with no new version created after reload',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // One playground run (POLL.EVAL_RESULT, 90 s) plus seeding, sign-in, detail load, set-default,
  // and reload waits (UI_READY each, normally seconds): 360 s so a slow step fails on its own check.
  test.setTimeout(360_000);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const evalName = `e2e-sv-default-${suffix}`;
  const v1Marker = `e2e-sv-v1-${suffix}`;
  const v2Marker = `e2e-sv-v2-${suffix}`;
  const sampleInput = `e2e-sv-input-${suffix}`;

  const versions = (templateId: string) => probe.pg<VersionRow>(
    `SELECT id::text AS id, version_number, is_default
       FROM model_hub_eval_template_version
      WHERE eval_template_id = $1 AND organization_id = $2 AND deleted = false
      ORDER BY version_number`,
    [templateId, actor.organizationId],
  );
  const defaults = async (templateId: string) => (await versions(templateId))
    .map(v => [v.version_number, v.is_default]);
  const liveTemplate = (templateId: string) => probe.pg<TemplateRow>(
    `SELECT criteria, pass_threshold
       FROM model_hub_evaltemplate
      WHERE id = $1 AND organization_id = $2`,
    [templateId, actor.organizationId],
  );

  const seeded = await test.step('seed a judge model and a single LLM evaluator with V1 and V2', async () => {
    // The actor is worker-scoped and user_model_id is unique per organization: an earlier flow in
    // this worker may have registered the judge model already.
    const registered = await probe.pg<{ id: string }>(
      `SELECT id FROM model_hub_customaimodel
        WHERE organization_id = $1 AND user_model_id = $2 AND deleted = false`,
      [actor.organizationId, JUDGE_MODEL],
    );
    if (registered.length === 0) {
      await actor.api.post(CUSTOM_MODELS_CREATE, {
        model_provider: 'openai',
        model_name: JUDGE_MODEL,
        input_token_cost: 0,
        output_token_cost: 0,
        config_json: { key: GATEWAY_INTERNAL_KEY, api_base: GATEWAY_INTERNAL_URL },
      });
    }

    const evalId = (await actor.api.post<Created>(TEMPLATES_CREATE, {
      name: evalName,
      eval_type: 'llm',
      instructions: passFailPrompt(v1Marker),
      model: JUDGE_MODEL,
      output_type: 'pass_fail',
      pass_threshold: 0.4,
    })).result.id;

    // Distinct prompt and pass_threshold save V2 as default and exercise version-snapshot parity.
    await actor.api.put(templatePath(evalId, 'update/'), {
      instructions: passFailPrompt(v2Marker),
      pass_threshold: 0.9,
    });

    const evalVersions = await versions(evalId);
    expect(evalVersions.map(v => [v.version_number, v.is_default])).toEqual([[1, false], [2, true]]);
    const fixture = {
      evalId,
      v1Id: evalVersions[0].id,
      v2Id: evalVersions[1].id,
      evalName,
      v1Marker,
      v2Marker,
      sampleInput,
      organizationId: actor.organizationId,
    };
    await testInfo.attach('fixture.json', { contentType: 'application/json', body: JSON.stringify(fixture) });
    return fixture;
  });

  const { evalId, v1Id } = seeded;
  const updatePath = templatePath(evalId, 'update/');
  const detailPath = templatePath(evalId, 'detail/');
  const versionsPath = templatePath(evalId, 'versions/');
  const setDefaultPath = templatePath(evalId, `versions/${v1Id}/set-default/`);

  const testButton = page
    .getByRole('button', { name: 'Test Evaluation', exact: true })
    .and(page.locator('button.MuiButton-root'));
  const saveVersion = page.getByRole('button', { name: 'Save Version', exact: true });
  const versionsTab = page.getByRole('button', { name: 'Versions', exact: true });
  const testTab = page
    .getByRole('button', { name: 'Test Evaluation', exact: true })
    .and(page.locator('button:not(.MuiButton-root)'));
  const viewingBanner = page.getByText(/Edit and save to create a new version\./);

  await test.step('sign in, open the evaluator from Evals, and see V2 as default', async () => {
    await signInThroughPage(page, actor);
    const evalsLink = page.getByRole('navigation').getByRole('link', { name: 'Evals', exact: true });
    await expect(evalsLink).toBeVisible({ timeout: UI_READY });
    await evalsLink.click();
    await expect(page).toHaveURL(/\/dashboard\/evaluations$/, { timeout: UI_READY });

    const search = page.getByPlaceholder('Search');
    await expect(search).toBeVisible({ timeout: UI_READY });
    const filtered = page.waitForResponse(
      r => new URL(r.url()).pathname === TEMPLATES_LIST && r.request().method() === 'POST'
        && (r.request().postData()?.includes(evalName) ?? false) && r.status() === 200,
      { timeout: UI_READY },
    );
    await search.fill(evalName);
    await filtered;

    const row = page.getByRole('row').filter({ hasText: evalName });
    await expect(row).toHaveCount(1, { timeout: UI_READY });
    await row.getByText(evalName, { exact: true }).click();
    await expect(page).toHaveURL(
      new RegExp(`/dashboard/evaluations/${evalId}\\?(.*&)?v=2(&|$)`),
      { timeout: UI_READY },
    );

    await expect(page.getByText(v2Marker)).toBeVisible({ timeout: UI_READY });
    await expect(viewingBanner).toHaveCount(0, { timeout: UI_READY });
    await expect(testButton).toBeEnabled({ timeout: UI_READY });
    await expect(saveVersion).toBeDisabled({ timeout: UI_READY });
  });

  await test.step('set V1 as default from the Versions tab and verify the page switches to V1', async () => {
    await versionsTab.click();
    const v1Row = versionRow(page, 'V1', ['V2']);
    const v2Row = versionRow(page, 'V2', ['V1']);
    await expect(v1Row.getByRole('button', { name: 'Actions' })).toHaveCount(1, { timeout: UI_READY });
    await expect(v2Row.getByText('Default', { exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(v1Row.getByText('Default', { exact: true })).toHaveCount(0, { timeout: UI_READY });

    await v1Row.getByRole('button', { name: 'Actions' }).click();
    const setDefault = page.getByRole('menuitem', { name: /Set as Default/ });
    await expect(setDefault).toBeEnabled({ timeout: UI_READY });

    const setDefaultDone = page.waitForResponse(
      r => new URL(r.url()).pathname === setDefaultPath && r.request().method() === 'PUT',
      { timeout: UI_READY },
    );
    const versionsRefetch = page.waitForResponse(
      r => new URL(r.url()).pathname === versionsPath && r.request().method() === 'GET',
      { timeout: UI_READY },
    );
    const detailRefetch = page.waitForResponse(
      r => new URL(r.url()).pathname === detailPath && r.request().method() === 'GET',
      { timeout: UI_READY },
    );

    await setDefault.click();
    const setDefaultResponse = await setDefaultDone;
    await testInfo.attach('set-default-v1.json', {
      contentType: 'application/json',
      body: JSON.stringify({ status: setDefaultResponse.status(), body: await setDefaultResponse.json() }),
    });
    expect(setDefaultResponse.status()).toBe(200);

    // Backend check 1: Postgres flips V1 default and restores V1 prompt + pass_threshold onto the row.
    expect(await defaults(evalId)).toEqual([[1, true], [2, false]]);
    const liveRows = await liveTemplate(evalId);
    expect(liveRows).toHaveLength(1);
    expect(liveRows[0].criteria).toContain(v1Marker);
    expect(Number(liveRows[0].pass_threshold)).toBe(0.4);

    // UI switches straight to V1 with no old-version banner and Test Evaluation kept enabled.
    await expect(page).toHaveURL(/[?&]v=1(&|$)/, { timeout: UI_READY });
    await expect(v1Row.getByText('Default', { exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(v2Row.getByText('Default', { exact: true })).toHaveCount(0, { timeout: UI_READY });
    await expect(v2Row.getByText('Viewing', { exact: true })).toHaveCount(0, { timeout: UI_READY });
    await expect(page.getByText(v1Marker)).toBeVisible({ timeout: UI_READY });
    await expect(viewingBanner).toHaveCount(0, { timeout: UI_READY });
    await expect(testButton).toBeEnabled({ timeout: UI_READY });
    await expect(saveVersion).toBeDisabled({ timeout: UI_READY });
    await expect(page.getByTestId('unsaved-changes-badge')).toHaveCount(0, { timeout: UI_READY });

    expect((await versionsRefetch).status()).toBe(200);
    expect((await detailRefetch).status()).toBe(200);
  });

  await test.step('run unedited Test Evaluation on V1 and confirm reload stays clean', async () => {
    await testTab.click();
    const editorView = page.locator('.monaco-editor .view-lines').first();
    const editor = page.locator('.monaco-editor textarea.inputarea').first();
    await expect(editor).toBeVisible({ timeout: UI_READY });
    await expect(editorView).toContainText('"input"', { timeout: UI_READY });
    await editor.focus();
    await expect(editor).toBeFocused({ timeout: UI_READY });
    await editor.press('ControlOrMeta+a');
    await editor.press('Backspace');
    await page.keyboard.insertText(JSON.stringify({ input: sampleInput }));
    await expect(editorView).toContainText(sampleInput, { timeout: UI_READY });
    await expect(page.getByText('Invalid JSON', { exact: true })).toBeHidden({ timeout: UI_READY });

    await expect(saveVersion).toBeDisabled({ timeout: UI_READY });
    await expect(testButton).toBeEnabled({ timeout: UI_READY });

    const updateDone = page.waitForResponse(
      r => new URL(r.url()).pathname === updatePath && r.request().method() === 'PUT',
      { timeout: UI_READY },
    );
    const playgroundDone = page.waitForResponse(
      r => new URL(r.url()).pathname === PLAYGROUND && r.request().method() === 'POST',
      { timeout: POLL.EVAL_RESULT.timeout },
    );

    await testButton.click();

    // Backend check 2: unedited Test sends only { is_draft: true } with zero V2 pass_threshold bleed.
    const updateResponse = await updateDone;
    expect(updateResponse.status()).toBe(200);
    const putBody = updateResponse.request().postDataJSON() as Record<string, unknown>;
    await testInfo.attach('put-update.json', {
      contentType: 'application/json',
      body: JSON.stringify({ status: updateResponse.status(), sent: putBody }),
    });
    expect(putBody).toEqual({ is_draft: true });

    // Backend check 3: playground grades V1 against the mock judge.
    const playgroundResponse = await playgroundDone;
    const playgroundJson = (await playgroundResponse.json()) as PlaygroundResponse;
    await testInfo.attach('eval-playground.json', {
      contentType: 'application/json',
      body: JSON.stringify({
        status: playgroundResponse.status(),
        sent: playgroundResponse.request().postDataJSON(),
        body: playgroundJson,
      }),
    });
    expect(playgroundResponse.status(), JSON.stringify(playgroundJson)).toBe(200);
    expect(playgroundJson.status).toBe(true);
    expect(playgroundJson.result.ran_working_copy).toBe(true);
    expect(playgroundJson.result.reason).toContain(v1Marker);

    await expect(page.getByText('Test completed (working copy)', { exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(page.getByTestId('unsaved-changes-badge')).toHaveCount(0, { timeout: UI_READY });

    await page.reload({ waitUntil: 'domcontentloaded' });
    await expect(page.getByText(v1Marker)).toBeVisible({ timeout: UI_READY });
    await expect(viewingBanner).toHaveCount(0, { timeout: UI_READY });
    await expect(page.getByTestId('unsaved-changes-badge')).toHaveCount(0, { timeout: UI_READY });
    await expect(saveVersion).toBeDisabled({ timeout: UI_READY });
    await expect(testButton).toBeEnabled({ timeout: UI_READY });

    // Backend check 4: detail API and Postgres still hold V1 default with pass_threshold=0.4.
    const detail = await actor.api.get<DetailResponse>(detailPath);
    expect(detail.result.has_unsaved_changes).toBe(false);
    expect(detail.result.current_version).toBe('V1');
    expect(detail.result.version_count).toBe(2);

    expect(await defaults(evalId)).toEqual([[1, true], [2, false]]);
    const reloadedRows = await liveTemplate(evalId);
    expect(reloadedRows).toHaveLength(1);
    expect(reloadedRows[0].criteria).toContain(v1Marker);
    expect(Number(reloadedRows[0].pass_threshold)).toBe(0.4);
  });
});
