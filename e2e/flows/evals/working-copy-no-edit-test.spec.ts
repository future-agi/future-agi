// TODO(KS-82): switch to page sign-in helper once future-agi/future-agi#6147 merges to dev
import { test, expect } from '../../lib/fixtures';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';
import { E2E } from '../../lib/env';
import { plantLegacyTemplateShape } from '../../lib/legacy-eval-template';

// The eval runs inside the backend/worker container, so its judge model must
// reach the gateway over the compose network — E2E.gatewayUrl is a host port
// the container cannot resolve. Address, key, and model match
// docker-compose.distributed.yml (AGENTCC_INTERNAL_URL / AGENTCC_INTERNAL_API_KEY),
// stack/gateway.e2e.yaml, and flows/evals/eval-task.spec.ts.
const GATEWAY_INTERNAL_URL = 'http://agentcc-gateway:8080/v1';
const GATEWAY_INTERNAL_KEY = E2E.gatewayInternalKey;
const JUDGE_MODEL = 'gpt-4o-mini';

// Routes pinned from frontend/src/utils/axios.js and futureagi/model_hub/urls.py;
// wire bodies pinned from EvalTemplateCreateV2RequestSerializer in
// futureagi/model_hub/serializers/contracts.py:2515 and
// EvalPlayGroundSerializer in futureagi/model_hub/serializers/eval_runner.py:229.
const CUSTOM_MODELS_CREATE = '/model-hub/custom_models/create/';
const TEMPLATES_CREATE = '/model-hub/eval-templates/create-v2/';
const TEMPLATES_LIST = '/model-hub/eval-templates/list/';
const PLAYGROUND = '/model-hub/eval-playground/';
const UI_READY = 60_000;

interface CreatedId {
  result: { id: string };
}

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

test('EVAL-E2E-022: no-edit Test Evaluation on an older template leaves row clean after reload', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'EVAL-E2E-022',
    area: 'evals',
    userGoal:
      'A developer runs Test Evaluation on an older saved evaluation without editing it, reloads the page, and sees no false unsaved-changes badge.',
    steps: [
      'configure a mock-backed judge model (gpt-4o-mini -> internal gateway) and seed an older published LLM evaluation (V1 default, legacy config lacking template_format, error_localizer_enabled, check_internet, pass_threshold, few_shot_examples, choices)',
      'open /dashboard, click Evals in the sidebar, search for the seeded evaluation, click its row to open the detail page, and verify Unsaved changes badge is absent and Save Version is disabled',
      'enter a minted test value for input on the Custom test tab and click Test Evaluation without editing any evaluation field',
      'wait for Test completed (working copy) and verify the mock judge result renders',
      'reload the page and verify Unsaved changes badge remains absent and Save Version remains disabled',
    ],
    backendChecks: [
      'PUT /model-hub/eval-templates/<id>/update/ triggered by no-edit Test carries is_draft: true and zero graded keys',
      'POST /model-hub/eval-playground/ sends use_working_copy: true and returns ran_working_copy: true with the mock judge\'s minted verdict',
      'GET /model-hub/eval-templates/<id>/detail/ after reload returns has_unsaved_changes: false and current_version: \'V1\'',
      'Postgres model_hub_evaltemplate.config (scoped to id + actor.organizationId) still omits template_format and error_localizer_enabled, matching V1\'s model_hub_eval_template_version.config_snapshot',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // EVAL_RESULT (90 s) + 2 x UI_READY (120 s: initial detail load + reload) = 210 s > 120 s
  // default; 30 s headroom for seeding and navigation so slow runs fail on the inner assertion.
  test.setTimeout(240_000);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const evalName = `e2e-legacy-noedit-${suffix}`;
  const verdict = `e2e-verdict-${suffix}`;
  const sampleInput = `e2e-sample-${suffix}`;

  const { templateId, plantedConfig } = await test.step(
    'seed a mock-backed judge model and an older published LLM evaluation',
    async () => {
      // The actor is worker-scoped and user_model_id is unique per org: a flow
      // that ran earlier in this worker (e.g. EVAL-E2E-001, EVAL-E2E-015) may
      // have already registered gpt-4o-mini against the internal gateway.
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
          config_json: {
            key: GATEWAY_INTERNAL_KEY,
            api_base: GATEWAY_INTERNAL_URL,
          },
        });
      }

      // CustomPromptEvaluator (Pass/Fail) expects JSON with `result` and
      // `explanation` (custom_prompt_evaluator/evaluator.py). Mock LLM echoes
      // the user message, so embedding the exact JSON with `{{input}}` proves
      // substitution and end-to-end execution against the mock gateway.
      const created = await actor.api.post<CreatedId>(TEMPLATES_CREATE, {
        name: evalName,
        eval_type: 'llm',
        instructions: `Reply with exactly this JSON: {"result": "Pass", "explanation": "${verdict} saw {{input}}"}`,
        model: JUDGE_MODEL,
        output_type: 'pass_fail',
        pass_threshold: 0.5,
      });
      const id = created.result.id;
      const planted = await plantLegacyTemplateShape(id, actor.organizationId);
      await testInfo.attach('fixture.json', {
        contentType: 'application/json',
        body: JSON.stringify({
          templateId: id,
          evalName,
          verdict,
          sampleInput,
          organizationId: actor.organizationId,
          workspaceId: actor.workspaceId,
          plantedConfigKeys: Object.keys(planted).sort(),
        }),
      });
      return { templateId: id, plantedConfig: planted };
    },
  );

  const updatePath = `/model-hub/eval-templates/${templateId}/update/`;
  const detailPath = `/model-hub/eval-templates/${templateId}/detail/`;

  await test.step('open the evaluation from Evals list and verify clean initial state', async () => {
    await page.goto('/dashboard', { waitUntil: 'domcontentloaded' });
    const evalsNavLink = page
      .getByRole('navigation')
      .getByRole('link', { name: 'Evals', exact: true });
    await expect(evalsNavLink).toBeVisible({ timeout: UI_READY });
    await evalsNavLink.click();
    await expect(page).toHaveURL(/\/dashboard\/evaluations$/, { timeout: UI_READY });

    const searchInput = page.getByPlaceholder('Search');
    await expect(searchInput).toBeVisible({ timeout: UI_READY });
    const filteredListPromise = page.waitForResponse(
      (r) =>
        new URL(r.url()).pathname === TEMPLATES_LIST
        && r.request().method() === 'POST'
        && (r.request().postData()?.includes(evalName) ?? false)
        && r.status() === 200,
      { timeout: UI_READY },
    );
    await searchInput.fill(evalName);
    await filteredListPromise;

    const evalRow = page.getByRole('row').filter({ hasText: evalName });
    await expect(evalRow).toHaveCount(1, { timeout: UI_READY });
    await evalRow.getByText(evalName, { exact: true }).click();
    await expect(page).toHaveURL(
      new RegExp(`/dashboard/evaluations/${templateId}$`),
      { timeout: UI_READY },
    );

    await expect(page.getByText(evalName, { exact: true }).first()).toBeVisible({
      timeout: UI_READY,
    });
    await expect(
      page
        .getByRole('button', { name: 'Test Evaluation', exact: true })
        .and(page.locator('button.MuiButton-root')),
    ).toBeVisible({ timeout: UI_READY });
    await expect(page.getByTestId('unsaved-changes-badge')).toHaveCount(0);
    await expect(
      page.getByRole('button', { name: 'Save Version', exact: true }),
    ).toBeDisabled({ timeout: UI_READY });
  });

  await test.step('run Test Evaluation on Custom input without editing any eval field', async () => {
    // CodeEditor.jsx mounts Monaco in the Custom tab. Waiting for the variable
    // scaffold ("input") ensures CustomJsonInput's prevVarsRef effect has
    // reconciled before replacing the JSON via insertText (avoids auto-closing
    // pair distortion without clipboard permissions or page.evaluate).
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
    await expect(page.getByText('Invalid JSON', { exact: true })).toBeHidden({
      timeout: UI_READY,
    });

    const runButton = page
      .getByRole('button', { name: 'Test Evaluation', exact: true })
      .and(page.locator('button.MuiButton-root'));
    await expect(runButton).toBeEnabled({ timeout: UI_READY });
    await runButton.focus();
    await expect(runButton).toBeFocused({ timeout: UI_READY });

    const updatePromise = page.waitForResponse(
      (r) =>
        new URL(r.url()).pathname === updatePath
        && r.request().method() === 'PUT',
      { timeout: UI_READY },
    );
    const playgroundPromise = page.waitForResponse(
      (r) =>
        new URL(r.url()).pathname === PLAYGROUND
        && r.request().method() === 'POST',
      { timeout: POLL.EVAL_RESULT.timeout },
    );

    await runButton.press('Enter');

    // Backend check 1: no-edit Test sends is_draft: true and zero graded keys.
    const updateResponse = await updatePromise;
    expect(updateResponse.status()).toBe(200);
    const putBody = updateResponse.request().postDataJSON() as Record<
      string,
      unknown
    >;
    await testInfo.attach('put-update.json', {
      contentType: 'application/json',
      body: JSON.stringify({ status: updateResponse.status(), sent: putBody }),
    });
    expect(putBody).toEqual({ is_draft: true });

    // Backend check 2: playground runs working copy against mock judge.
    const playgroundResponse = await playgroundPromise;
    const playgroundJson = (await playgroundResponse.json()) as PlaygroundResponse;
    await testInfo.attach('eval-playground.json', {
      contentType: 'application/json',
      body: JSON.stringify({
        status: playgroundResponse.status(),
        sent: playgroundResponse.request().postDataJSON(),
        body: playgroundJson,
      }),
    });
    expect(
      playgroundResponse.status(),
      JSON.stringify(playgroundJson),
    ).toBe(200);
    expect(playgroundResponse.request().postDataJSON()).toMatchObject({
      template_id: templateId,
      use_working_copy: true,
      config: { mapping: { input: sampleInput } },
    });
    expect(playgroundJson.status).toBe(true);
    expect(playgroundJson.result.ran_working_copy).toBe(true);
    expect(playgroundJson.result.output).toBe('Passed');
    expect(playgroundJson.result.reason).toBe(`${verdict} saw ${sampleInput}`);

    await expect(
      page.getByText('Test completed (working copy)', { exact: true }),
    ).toBeVisible({ timeout: UI_READY });
    await expect(page.getByTestId('working-copy-badge')).toHaveText(
      'Working copy',
      { timeout: UI_READY },
    );
    await expect(
      page.getByText(`${verdict} saw ${sampleInput}`, { exact: true }),
    ).toBeVisible({ timeout: UI_READY });
    await expect(page.getByTestId('unsaved-changes-badge')).toHaveCount(0);
  });

  await test.step('reload and confirm UI, detail API, and Postgres stay clean', async () => {
    await page.reload({ waitUntil: 'domcontentloaded' });
    await expect(
      page
        .getByRole('button', { name: 'Test Evaluation', exact: true })
        .and(page.locator('button.MuiButton-root')),
    ).toBeVisible({ timeout: UI_READY });
    await expect(page.getByTestId('unsaved-changes-badge')).toHaveCount(0);
    await expect(
      page.getByRole('button', { name: 'Save Version', exact: true }),
    ).toBeDisabled({ timeout: UI_READY });
    await page.screenshot({ path: testInfo.outputPath('after-reload.png') });

    // Backend check 3: detail API reports clean V1 with no unsaved changes.
    const detail = await actor.api.get<DetailResponse>(detailPath);
    expect(detail.result.has_unsaved_changes).toBe(false);
    expect(detail.result.current_version).toBe('V1');
    expect(detail.result.version_count).toBe(1);

    // Backend check 4: Postgres row config still omits legacy keys and matches V1 snapshot.
    const rows = await probe.pg<{ config: Record<string, unknown> }>(
      'SELECT config FROM model_hub_evaltemplate WHERE id = $1 AND organization_id = $2',
      [templateId, actor.organizationId],
    );
    expect(rows).toHaveLength(1);
    const liveConfig = rows[0].config;
    expect(liveConfig).not.toHaveProperty('template_format');
    expect(liveConfig).not.toHaveProperty('error_localizer_enabled');
    expect(liveConfig).toEqual(plantedConfig);

    const versionRows = await probe.pg<{
      version_number: number;
      config_snapshot: Record<string, unknown>;
    }>(
      `SELECT version_number, config_snapshot
         FROM model_hub_eval_template_version
        WHERE eval_template_id = $1 AND organization_id = $2 AND is_default = true AND deleted = false`,
      [templateId, actor.organizationId],
    );
    expect(versionRows).toHaveLength(1);
    expect(versionRows[0].version_number).toBe(1);
    expect(liveConfig).toEqual(versionRows[0].config_snapshot);
  }, { timeout: UI_READY });
});
