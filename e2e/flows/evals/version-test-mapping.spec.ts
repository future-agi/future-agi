import { request } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { sendTrace } from '../../lib/otlp';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';
import { E2E } from '../../lib/env';

// The judge model must reach the gateway over the compose network. Address, key and model match
// flows/evals/single-eval-version-set-default.spec.ts. No eval runs in this flow.
const GATEWAY_INTERNAL_URL = 'http://agentcc-gateway:8080/v1';
const GATEWAY_INTERNAL_KEY = E2E.gatewayInternalKey;
const JUDGE_MODEL = 'gpt-4o-mini';

// Routes pinned from frontend/src/utils/axios.js and futureagi/model_hub/urls.py. Wire bodies:
// EvalTemplateCreateV2RequestSerializer (create-v2) and EvalTemplateVersionCreateRequestSerializer
// (versions/create, whose test_mapping shape is model_hub/services/eval_test_mapping.py) in
// futureagi/model_hub/serializers/contracts.py.
const CUSTOM_MODELS_CREATE = '/model-hub/custom_models/create/';
const TEMPLATES_CREATE = '/model-hub/eval-templates/create-v2/';
const templatePath = (id: string, rest: string) => `/model-hub/eval-templates/${id}/${rest}`;

// One browser action's first-paint budget (README "UI_READY").
const UI_READY = 60_000;

// Harness gaps (references/harness-gaps.md): none needed. One user in its own organization, one
// seeded trace for the Tracing project, no eval run.

interface Created { result: { id: string } }
interface TestMapping {
  tracing?: { mapping?: Record<string, string>; project_id?: string; row_type?: string };
  dataset?: { mapping?: Record<string, string> };
}
interface CreateVersionResponse {
  result: { id: string; version_number: number; is_default: boolean; test_mapping: TestMapping | null };
}
interface VersionListResponse {
  result: { versions: { version_number: number; test_mapping: TestMapping | null }[] };
}
interface VersionRow { version_number: number; is_default: boolean; test_mapping: TestMapping | null }

test('EVAL-E2E-031: the Tracing test tab reopens on the project saved with each evaluator version', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'EVAL-E2E-031',
    area: 'evals',
    userGoal:
      'A developer who saved a version with a Tracing project and variable mapping opens the evaluator later, finds the Tracing test tab already on that project, and sees an older version (saved without one) open with no project picked.',
    steps: [
      'seed a mock-backed judge model, a published LLM evaluator (V1) and an observe project with one trace',
      'save V2 with the Tracing project, row type and a variable mapping as its test inputs',
      'sign in through the page, open the evaluator on V2, open the Tracing test tab, and verify the project picker shows the saved project',
      'open V1 from the Versions tab, return to the Tracing test tab, and verify no project is picked',
    ],
    backendChecks: [
      'POST /model-hub/eval-templates/<id>/versions/create/ returns 200 with test_mapping echoing the Tracing bucket',
      'Postgres model_hub_eval_template_version holds V1 with test_mapping NULL and V2 (default) with the saved project, row type and mapping',
      'GET /model-hub/eval-templates/<id>/versions/ returns each version with its own test_mapping',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // Span visibility (POLL.SPAN_VISIBLE) plus seeding, sign-in and four UI_READY waits.
  test.setTimeout(300_000);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const evalName = `e2e-test-mapping-${suffix}`;
  const projectName = `e2e-test-mapping-project-${suffix}`;

  const versions = (templateId: string) => probe.pg<VersionRow>(
    `SELECT version_number, is_default, test_mapping
       FROM model_hub_eval_template_version
      WHERE eval_template_id = $1 AND organization_id = $2 AND deleted = false
      ORDER BY version_number`,
    [templateId, actor.organizationId],
  );

  const seeded = await test.step('seed a judge model, an LLM evaluator and an observe project', async () => {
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
      instructions: 'Reply Pass when {{input}} is polite.',
      model: JUDGE_MODEL,
      output_type: 'pass_fail',
      pass_threshold: 0.5,
    })).result.id;

    const req = await request.newContext();
    const trace = await sendTrace(req, {
      collectorUrl: E2E.collectorUrl,
      apiKey: actor.apiKey,
      secretKey: actor.secretKey,
      projectName,
      resourceAttributes: { project_type: 'observe' },
    });
    await req.dispose();
    await expect
      .poll(async () => {
        const rows = await probe.tdb<{ n: string }>(
          'SELECT count() AS n FROM spans FINAL WHERE trace_id = {t:String}',
          { t: trace.traceId },
        );
        return Number(rows[0].n);
      }, POLL.SPAN_VISIBLE)
      .toBe(trace.spanIds.length);
    const projects = await probe.pg<{ id: string }>(
      `SELECT id::text AS id FROM tracer_project
        WHERE name = $1 AND organization_id = $2 AND trace_type = 'observe'`,
      [projectName, actor.organizationId],
    );
    expect(projects).toHaveLength(1);

    const fixture = { evalId, projectId: projects[0].id, projectName, evalName };
    await testInfo.attach('fixture.json', { contentType: 'application/json', body: JSON.stringify(fixture) });
    return fixture;
  });

  const { evalId, projectId } = seeded;
  const savedTracing = {
    mapping: { input: 'input' },
    project_id: projectId,
    row_type: 'Span',
  };

  await test.step('save V2 with the Tracing project and mapping as its test inputs', async () => {
    const created = await actor.api.post<CreateVersionResponse>(templatePath(evalId, 'versions/create/'), {
      test_mapping: { tracing: savedTracing },
    });
    await testInfo.attach('versions-create.json', { contentType: 'application/json', body: JSON.stringify(created) });
    expect(created.result.version_number).toBe(2);
    expect(created.result.is_default).toBe(true);
    expect(created.result.test_mapping).toEqual({ tracing: savedTracing });

    const rows = await versions(evalId);
    expect(rows.map(r => [r.version_number, r.is_default])).toEqual([[1, false], [2, true]]);
    expect(rows[0].test_mapping).toBeNull();
    expect(rows[1].test_mapping).toEqual({ tracing: savedTracing });

    const listed = await actor.api.get<VersionListResponse>(templatePath(evalId, 'versions/'));
    const byNumber = new Map(listed.result.versions.map(v => [v.version_number, v.test_mapping]));
    expect(byNumber.get(1)).toBeNull();
    expect(byNumber.get(2)).toEqual({ tracing: savedTracing });
  });

  const projectPicker = page.getByPlaceholder('Search projects...');
  const tracingTab = page.getByRole('tab', { name: 'Tracing', exact: true });
  const versionsTab = page.getByRole('button', { name: 'Versions', exact: true });
  const testTab = page
    .getByRole('button', { name: 'Test Evaluation', exact: true })
    .and(page.locator('button:not(.MuiButton-root)'));

  await test.step('open the evaluator on V2 and find the Tracing tab on the saved project', async () => {
    await signInThroughPage(page, actor);
    await page.goto(`/dashboard/evaluations/${evalId}`, { waitUntil: 'domcontentloaded' });
    await expect(page).toHaveURL(new RegExp(`/dashboard/evaluations/${evalId}\\?(.*&)?v=2(&|$)`), {
      timeout: UI_READY,
    });

    await expect(tracingTab).toBeVisible({ timeout: UI_READY });
    await tracingTab.click();
    await expect(projectPicker).toBeVisible({ timeout: UI_READY });
    await expect(projectPicker).toBeEnabled();
    await expect(projectPicker).toHaveValue(projectName, { timeout: UI_READY });
  });

  await test.step('open V1, saved without test inputs, and find no project picked', async () => {
    await versionsTab.click();
    // TestPlayground.jsx renders each version as a box holding its V<n> label and an Actions
    // button; clicking the label opens that version.
    const v1Label = page
      .locator('div')
      .filter({ has: page.getByRole('button', { name: 'Actions' }) })
      .filter({ hasNot: page.getByText('V2', { exact: true }) })
      .getByText('V1', { exact: true })
      .last();
    await expect(v1Label).toBeVisible({ timeout: UI_READY });
    await v1Label.click();
    await expect(page).toHaveURL(/[?&]v=1(&|$)/, { timeout: UI_READY });

    await testTab.click();
    await expect(tracingTab).toBeVisible({ timeout: UI_READY });
    await tracingTab.click();
    await expect(projectPicker).toBeVisible({ timeout: UI_READY });
    await expect(projectPicker).toHaveValue('', { timeout: UI_READY });
  });
});
