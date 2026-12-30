import { request } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { sendTrace } from '../../lib/otlp';
import { POLL } from '../../lib/state-probe';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';

// One browser action's first-paint budget (README "UI_READY").
const UI_READY = 60_000;

// futureagi/model_hub/urls.py; the body is EvalTemplateCreateV2RequestSerializer's
// (model_hub/serializers/contracts.py). The view's agent branch marks the eval user-built, and a
// user-built eval may be saved with an input left unmapped (tracer/views/custom_eval_config.py
// _missing_required_mapping_error).
const TEMPLATES_CREATE = '/model-hub/eval-templates/create-v2/';
// frontend/src/utils/axios.js endpoints.project createEvalTaskConfig and updateEvalTaskConfig, as
// sections/tasks/components/TaskConfigPanel.jsx handleEvalAdded calls them.
const CONFIG_PATH = '/tracer/custom-eval-config/';
// frontend/src/hooks/useDashboards.js usePropertyCatalog, which the mapping box searches through. It
// reads with a POST and sends the typed text as `search` in the body.
const FIELD_SEARCH = '/tracer/dashboard/metrics/';
// frontend/src/utils/axios.js getEvalTasksWithProjectName, the workspace-wide list behind the Tasks page
// (frontend/src/sections/common/EvalsTasks/TaskListView.jsx, whose isFirstRun is the empty state).
const TASK_LIST = '/tracer/eval-task/list_eval_tasks_with_project_name/';

// frontend/src/sections/evals/components/TracingTestMode.jsx: the task drawer's "Variable Mapping"
// block. Each row is a variable's name beside its box, and the box has no label of its own.
const MAPPING_SECTION = 'task-variable-mapping-section';
// The native span fields the two inputs are named after (frontend/src/sections/tasks/taskEvalMapping.js
// SPAN_FIELDS), so both boxes fill themselves in.
const INPUT = 'input';
const OUTPUT = 'output';

interface Created { result: { id: string } }
interface ConfigBody { mapping: Record<string, string>; config: { mapping: Record<string, string> } }
type ConfigRow = { mapping: Record<string, string> };

test('TASK-E2E-002: a variable mapping cleared in a task evaluation stays empty while mapping, on save and on reopen', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'TASK-E2E-002',
    area: 'tasks',
    userGoal:
      'A developer adding an evaluation to a task clears the input box because the evaluation reads the whole span, and the box stays empty while they map the other input, after they save, and when they open the evaluation again.',
    steps: [
      'seed an observe project with one trace and a user-built agent evaluation that takes input and output and reads span context',
      'sign in through the page, open Tasks from the sidebar, press Create task, pick the project and add the evaluation',
      'see input and output filled in, delete input one character at a time, then search for a span attribute and pick it for output',
      'add the evaluation with input empty',
      'open the evaluation again, see input still empty, change output and update the evaluation',
    ],
    backendChecks: [
      'the browser\'s POST /tracer/custom-eval-config/ sends output only, and Postgres tracer_custom_eval_config stores that mapping',
      'the browser\'s PATCH /tracer/custom-eval-config/<id>/ sends the new output only, and Postgres stores it with no input',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // Span visibility, then sign-in and seven first paints or server answers at their slowest. The other
  // waits follow something already on screen.
  test.setTimeout(POLL.SPAN_VISIBLE.timeout + 8 * UI_READY);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const projectName = `e2e-task-cleared-${suffix}`;
  const evalName = `e2e-task-cleared-eval-${suffix}`;
  // One attribute per search: the page keeps a search's answer, so a repeated one sends no request.
  const firstAttribute = `e2e.first.${suffix}`;
  const secondAttribute = `e2e.second.${suffix}`;

  await test.step('seed a trace and an agent evaluation that reads span context', async () => {
    const attributes = {
      'input.value': `e2e question ${suffix}`,
      'output.value': `e2e answer ${suffix}`,
      [firstAttribute]: `e2e first ${suffix}`,
      [secondAttribute]: `e2e second ${suffix}`,
    };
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

      const template = await actor.api.post<Created>(TEMPLATES_CREATE, {
        name: evalName,
        eval_type: 'agent',
        mode: 'quick',
        output_type: 'deterministic',
        pass_threshold: 0.5,
        choice_scores: { Yes: 1, No: 0 },
        model: 'gpt-4o',
        instructions: `Answer Yes when {{${OUTPUT}}} answers {{${INPUT}}}.`,
        data_injection: { span_context: true },
        check_internet: false,
        error_localizer_enabled: false,
      });
      await testInfo.attach('fixture.json', {
        contentType: 'application/json',
        body: JSON.stringify({
          organizationId: actor.organizationId, projectName, traceId: trace.traceId, evalName,
          templateId: template.result.id, firstAttribute, secondAttribute,
        }),
      });
    } finally {
      await req.dispose();
    }
  });

  const storedMapping = async (configId: string) => {
    const rows = await probe.pg<ConfigRow>(
      'SELECT mapping FROM tracer_custom_eval_config WHERE id = $1 AND deleted = false',
      [configId],
    );
    expect(rows).toHaveLength(1);
    return rows[0].mapping;
  };

  const section = page.getByTestId(MAPPING_SECTION);
  // The innermost block holding both the variable's name and a box is that variable's row.
  const box = (variable: string) => section.locator('div')
    .filter({ has: page.getByText(variable, { exact: true }) })
    .filter({ has: page.getByRole('combobox') })
    .last()
    .getByRole('combobox');

  // Types a field name into a box, waits for the server's answer to that search and picks the
  // field. The answer reloads the list of fields, which is what used to fill a cleared box again.
  const mapTo = async (variable: string, field: string) => {
    const searched = page.waitForResponse(
      res => res.ok() && res.request().method() === 'POST'
        && new URL(res.url()).pathname.endsWith(FIELD_SEARCH)
        && res.request().postDataJSON()?.search === field,
      { timeout: UI_READY },
    );
    await box(variable).fill(field);
    await searched;
    await page.getByRole('option', { name: field, exact: true }).click({ timeout: UI_READY });
    await expect(box(variable)).toHaveValue(field, { timeout: UI_READY });
  };

  await test.step('open Create task from the sidebar and add the evaluation', async () => {
    await signInThroughPage(page, actor, { timeout: UI_READY });
    // Two budgets: the sidebar's first paint, then the list's answer.
    const listed = page.waitForResponse(
      res => res.ok() && new URL(res.url()).pathname.endsWith(TASK_LIST), { timeout: 2 * UI_READY },
    );
    await page.getByRole('navigation').getByRole('link', { name: 'Tasks', exact: true })
      .click({ timeout: UI_READY });
    // While the list loads, the top bar shows a Create task button. An empty list then hides that bar
    // and shows its own button, and a click that already found the first one waits on it for good. So
    // the list is on screen first: empty, or with a task another flow left on this worker's account.
    await listed;
    await expect(page.getByRole('heading', { name: 'No tasks yet', exact: true })
      .or(page.getByRole('cell')).first()).toBeVisible({ timeout: UI_READY });
    await page.getByRole('button', { name: 'Create task', exact: true }).click({ timeout: UI_READY });
    await page.getByRole('combobox', { name: /^Project/ }).click({ timeout: UI_READY });
    await page.getByRole('option', { name: projectName, exact: true }).click({ timeout: UI_READY });
    await page.getByRole('button', { name: 'Add evaluation', exact: true }).click({ timeout: UI_READY });
    await page.getByPlaceholder('Search evaluations...').fill(evalName, { timeout: UI_READY });
    await page.getByRole('row').filter({ hasText: evalName })
      .getByRole('button', { name: 'Add', exact: true }).click({ timeout: UI_READY });
  });

  await test.step('clear input and map output: input stays empty', async () => {
    await expect(box(INPUT)).toHaveValue(INPUT, { timeout: UI_READY });
    await expect(box(OUTPUT)).toHaveValue(OUTPUT, { timeout: UI_READY });
    // One character at a time, as a person does. Clicking selects the text; the arrow puts the caret at
    // its end. Deleting the last character is what used to bring the whole name back.
    await box(INPUT).click();
    await page.keyboard.press('ArrowRight');
    for (let left = INPUT.length - 1; left >= 0; left -= 1) {
      await page.keyboard.press('Backspace');
      await expect(box(INPUT)).toHaveValue(INPUT.slice(0, left));
    }
    // Tab leaves the box and closes its list, which can cover the row below.
    await page.keyboard.press('Tab');
    await mapTo(OUTPUT, firstAttribute);
    await expect(box(INPUT)).toHaveValue('');
  });

  const configId = await test.step('add the evaluation: only output is sent and stored', async () => {
    const saved = page.waitForResponse(
      res => new URL(res.url()).pathname.endsWith(CONFIG_PATH) && res.request().method() === 'POST',
      { timeout: UI_READY },
    );
    await page.getByRole('button', { name: 'Add Evaluation', exact: true }).click();
    const response = await saved;
    expect(response.status(), await response.text()).toBe(200);
    const body = response.request().postDataJSON() as ConfigBody;
    expect(body.mapping).toEqual({ [OUTPUT]: firstAttribute });
    expect(body.config.mapping).toEqual({ [OUTPUT]: firstAttribute });
    const { id } = (await response.json() as Created).result;
    await testInfo.attach('config.json', { contentType: 'application/json', body: JSON.stringify({ id }) });
    expect(await storedMapping(id)).toEqual({ [OUTPUT]: firstAttribute });
    return id;
  });

  await test.step('open the evaluation again and change output: input is still empty', async () => {
    await page.getByRole('button', { name: 'Edit evaluation', exact: true }).click({ timeout: UI_READY });
    await expect(box(OUTPUT)).toHaveValue(firstAttribute, { timeout: UI_READY });
    // The list offering the span's own input field proves the fields have loaded, which is when an
    // empty box used to be filled in.
    await box(OUTPUT).click({ timeout: UI_READY });
    await expect(page.getByRole('option', { name: INPUT, exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(box(INPUT)).toHaveValue('');
    await mapTo(OUTPUT, secondAttribute);
    await expect(box(INPUT)).toHaveValue('');

    const updated = page.waitForResponse(
      res => new URL(res.url()).pathname.endsWith(`${CONFIG_PATH}${configId}/`)
        && res.request().method() === 'PATCH',
      { timeout: UI_READY },
    );
    await page.getByRole('button', { name: 'Update Evaluation', exact: true }).click();
    const response = await updated;
    expect(response.status(), await response.text()).toBe(200);
    const body = response.request().postDataJSON() as ConfigBody;
    expect(body.mapping).toEqual({ [OUTPUT]: secondAttribute });
    expect(body.config.mapping).toEqual({ [OUTPUT]: secondAttribute });
    expect(await storedMapping(configId)).toEqual({ [OUTPUT]: secondAttribute });
  });
});
