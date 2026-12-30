import { request } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { sendTrace } from '../../lib/otlp';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';
import { E2E } from '../../lib/env';

// The judge model must reach the gateway over the compose network. Address, key and model match
// flows/evals/version-test-mapping.spec.ts. No eval runs in this flow.
const GATEWAY_INTERNAL_URL = 'http://agentcc-gateway:8080/v1';
const GATEWAY_INTERNAL_KEY = E2E.gatewayInternalKey;
const JUDGE_MODEL = 'gpt-4o-mini';

// Routes pinned from frontend/src/utils/axios.js and futureagi/model_hub/urls.py. Wire bodies:
// EvalTemplateCreateV2RequestSerializer (create-v2) and EvalTemplateVersionCreateRequestSerializer
// (versions/create, whose test_mapping shape is model_hub/services/eval_test_mapping.py) in
// futureagi/model_hub/serializers/contracts.py.
const CUSTOM_MODELS_CREATE = '/model-hub/custom_models/create/';
const TEMPLATES_CREATE = '/model-hub/eval-templates/create-v2/';
const TEMPLATES_LIST = '/model-hub/eval-templates/list/';

// One browser action's first-paint budget (README "UI_READY").
const UI_READY = 60_000;

// Span detail fields (futureagi/tracer/serializers/observation_span.py) the two variables are named
// after, so TracingTestMode.jsx maps both boxes by itself.
const INPUT = 'input';
const OUTPUT = 'output';

// Harness gaps (references/harness-gaps.md): none needed. One user in its own organization, one
// seeded trace, no eval run.

interface Created { result: { id: string } }
interface TestMapping {
  tracing?: { mapping?: Record<string, string>; project_id?: string; row_type?: string };
  dataset?: { mapping?: Record<string, string> };
}
interface CreateVersionResponse { result: { version_number: number; test_mapping: TestMapping | null } }
interface VersionRow { version_number: number; is_default: boolean; test_mapping: TestMapping | null }

test('EVAL-E2E-084: a Tracing test input cleared before Save Version stays empty after the save and after a reload', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'EVAL-E2E-084',
    area: 'evals',
    userGoal:
      'A developer testing an evaluator on traces clears a variable that was mapped for them, saves a new version, and finds that variable still empty right after the save and when they come back to the page.',
    steps: [
      'seed a mock-backed judge model, a published LLM evaluator that takes input and output, and an observe project with one trace',
      'sign in through the page, open Evals from the sidebar, search for the evaluator and open it',
      'change the instructions, open the Tracing test tab, pick the project and see input and output filled in',
      'delete input one character at a time, press Save Version, go back to Test Evaluation, and see input still empty and output still mapped on the new version',
      'reload the page, open the Tracing test tab, and see the same',
    ],
    backendChecks: [
      'the browser\'s POST /model-hub/eval-templates/<id>/versions/create/ sends input as an empty string and output as mapped, and the 200 response returns the same test_mapping',
      'Postgres model_hub_eval_template_version holds V2 (default) with that test_mapping and V1 with NULL',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // Span visibility, then sign-in, the list, the evaluator, the project list, its fields, the save,
  // the new version's fields and the reload, each at its slowest.
  test.setTimeout(POLL.SPAN_VISIBLE.timeout + 8 * UI_READY);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const evalName = `e2e-cleared-input-${suffix}`;
  const projectName = `e2e-cleared-input-project-${suffix}`;

  const { evalId, projectId } = await test.step('seed a judge model, an LLM evaluator and an observe project', async () => {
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
    const template = await actor.api.post<Created>(TEMPLATES_CREATE, {
      name: evalName,
      eval_type: 'llm',
      instructions: `Reply Pass when {{${OUTPUT}}} answers {{${INPUT}}}.`,
      model: JUDGE_MODEL,
      output_type: 'pass_fail',
      pass_threshold: 0.5,
    });

    const attributes = { 'input.value': `e2e question ${suffix}`, 'output.value': `e2e answer ${suffix}` };
    const req = await request.newContext();
    try {
      const trace = await sendTrace(req, {
        collectorUrl: E2E.collectorUrl,
        apiKey: actor.apiKey,
        secretKey: actor.secretKey,
        projectName,
        resourceAttributes: { project_type: 'observe' },
        rootAttributes: attributes,
        childAttributes: attributes,
      });
      await expect.poll(async () => {
        const rows = await probe.tdb<{ n: string }>(
          'SELECT count() AS n FROM spans FINAL WHERE trace_id = {t:String}',
          { t: trace.traceId },
        );
        return Number(rows[0].n);
      }, POLL.SPAN_VISIBLE).toBe(trace.spanIds.length);
      const projects = await probe.pg<{ id: string }>(
        `SELECT id::text AS id FROM tracer_project
          WHERE name = $1 AND organization_id = $2 AND trace_type = 'observe'`,
        [projectName, actor.organizationId],
      );
      expect(projects).toHaveLength(1);

      const fixture = { evalId: template.result.id, projectId: projects[0].id };
      await testInfo.attach('fixture.json', {
        contentType: 'application/json',
        body: JSON.stringify({
          ...fixture, evalName, projectName, traceId: trace.traceId, organizationId: actor.organizationId,
        }),
      });
      return fixture;
    } finally {
      await req.dispose();
    }
  });
  const createPath = `/model-hub/eval-templates/${evalId}/versions/create/`;

  const saveVersion = page.getByRole('button', { name: 'Save Version', exact: true });
  const tracingTab = page.getByRole('tab', { name: 'Tracing', exact: true });
  // TestPlayground.jsx: the panel's own Test Evaluation tab, not the button of that name that runs a test.
  const testTab = page
    .getByRole('button', { name: 'Test Evaluation', exact: true })
    .and(page.locator('button:not(.MuiButton-root)'));
  const projectPicker = page.getByPlaceholder('Search projects...');
  // TracingTestMode.jsx: the title and the rows share one block. Each row is a variable's name beside
  // its box, and the box has no label of its own.
  const section = page.getByText('Variable Mapping', { exact: true }).locator('..');
  const box = (variable: string) => section.locator('div')
    .filter({ has: page.getByText(variable, { exact: true }) })
    .filter({ has: page.getByRole('combobox') })
    .last()
    .getByRole('combobox');

  // The list offering the span's own input field proves the fields have loaded, which is when an empty
  // box used to be filled in.
  const expectInputCleared = async () => {
    await expect(projectPicker).toHaveValue(projectName, { timeout: UI_READY });
    await expect(box(OUTPUT)).toHaveValue(OUTPUT, { timeout: UI_READY });
    await box(OUTPUT).click({ timeout: UI_READY });
    await expect(page.getByRole('option', { name: INPUT, exact: true })).toBeVisible({ timeout: UI_READY });
    await page.keyboard.press('Escape');
    await expect(box(INPUT)).toHaveValue('');
    await expect(box(OUTPUT)).toHaveValue(OUTPUT);
  };

  await test.step('open the evaluator from Evals and change its instructions', async () => {
    await signInThroughPage(page, actor);
    await page.getByRole('navigation').getByRole('link', { name: 'Evals', exact: true })
      .click({ timeout: UI_READY });
    const filtered = page.waitForResponse(
      r => new URL(r.url()).pathname === TEMPLATES_LIST && r.request().method() === 'POST'
        && (r.request().postData()?.includes(evalName) ?? false) && r.status() === 200,
      { timeout: UI_READY },
    );
    await page.getByPlaceholder('Search').fill(evalName, { timeout: UI_READY });
    await filtered;
    const row = page.getByRole('row').filter({ hasText: evalName });
    await expect(row).toHaveCount(1, { timeout: UI_READY });
    await row.getByText(evalName, { exact: true }).click();
    await expect(page).toHaveURL(new RegExp(`/dashboard/evaluations/${evalId}(\\?|$)`), { timeout: UI_READY });

    // EvalDetailPage.jsx keeps Save Version off until the evaluator itself is edited. Its instructions
    // are a Quill contenteditable, not a textarea.
    await expect(saveVersion).toBeDisabled({ timeout: UI_READY });
    const instructions = page.locator('.ql-editor[contenteditable="true"]').first();
    await expect(instructions).toContainText('Reply Pass when', { timeout: UI_READY });
    await instructions.fill(`Reply Pass when {{${OUTPUT}}} politely answers {{${INPUT}}}.`);
    await expect(saveVersion).toBeEnabled({ timeout: UI_READY });
  });

  await test.step('pick the project on the Tracing tab and delete the input it filled in', async () => {
    await tracingTab.click();
    await projectPicker.click({ timeout: UI_READY });
    await projectPicker.fill(projectName);
    await page.getByRole('option', { name: projectName, exact: true }).click({ timeout: UI_READY });
    await expect(box(INPUT)).toHaveValue(INPUT, { timeout: UI_READY });
    await expect(box(OUTPUT)).toHaveValue(OUTPUT, { timeout: UI_READY });

    // One character at a time, as a person does. Clicking selects the text; the arrow puts the caret at
    // its end.
    await box(INPUT).click();
    await page.keyboard.press('ArrowRight');
    for (let left = INPUT.length - 1; left >= 0; left -= 1) {
      await page.keyboard.press('Backspace');
      await expect(box(INPUT)).toHaveValue(INPUT.slice(0, left));
    }
    // Closes the box's list, which could cover Save Version.
    await page.keyboard.press('Escape');
    await expect(box(INPUT)).toHaveValue('');
  });

  await test.step('save the version: input is sent, stored and shown empty', async () => {
    const testMapping: TestMapping = {
      tracing: { mapping: { [INPUT]: '', [OUTPUT]: OUTPUT }, project_id: projectId, row_type: 'Span' },
    };
    const saved = page.waitForResponse(
      r => new URL(r.url()).pathname === createPath && r.request().method() === 'POST',
      { timeout: UI_READY },
    );
    await saveVersion.click();
    const response = await saved;
    expect(response.status(), await response.text()).toBe(200);
    const sent = response.request().postDataJSON() as { test_mapping?: TestMapping };
    const { result } = await response.json() as CreateVersionResponse;
    await testInfo.attach('versions-create.json', {
      contentType: 'application/json',
      body: JSON.stringify({ sent: sent.test_mapping, returned: result.test_mapping }),
    });
    expect(sent.test_mapping).toEqual(testMapping);
    expect(result.version_number).toBe(2);
    expect(result.test_mapping).toEqual(testMapping);

    const rows = await probe.pg<VersionRow>(
      `SELECT version_number, is_default, test_mapping
         FROM model_hub_eval_template_version
        WHERE eval_template_id = $1 AND organization_id = $2 AND deleted = false
        ORDER BY version_number`,
      [evalId, actor.organizationId],
    );
    expect(rows).toEqual([
      { version_number: 1, is_default: false, test_mapping: null },
      { version_number: 2, is_default: true, test_mapping: testMapping },
    ]);

    // The page moves to V2 and opens its Versions tab (EvalDetailPage.jsx handleSaveVersion). Going back
    // to the test inputs opens a fresh Tracing tab with the ones saved.
    await expect(page).toHaveURL(/[?&]v=2(&|$)/, { timeout: UI_READY });
    await expect(projectPicker).toBeHidden({ timeout: UI_READY });
    await testTab.click();
    await expectInputCleared();
  });

  await test.step('reload the page: input is still empty', async () => {
    await page.reload({ waitUntil: 'domcontentloaded' });
    await tracingTab.click({ timeout: UI_READY });
    await expectInputCleared();
  });
});
