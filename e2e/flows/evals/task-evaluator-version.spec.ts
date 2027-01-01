import { request } from '@playwright/test';
import { test, expect } from '../../lib/mock-model-fixtures';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { sendTrace } from '../../lib/otlp';
import { POLL } from '../../lib/state-probe';

// The judge model runs in the worker, so its route is attested before anything calls it.
test.use({ evalBackground: true, viewport: { width: 1600, height: 1100 } });

// EvalTemplateCreateV2RequestSerializer and EvalTemplateUpdateV2RequestSerializer.
const TEMPLATES = '/model-hub/eval-templates/create-v2/';
const updatePath = (templateId: string) => `/model-hub/eval-templates/${templateId}/update/`;
const CONFIG_PATH = '/tracer/custom-eval-config/';
const TASK_PATH = '/tracer/eval-task/';
const ATTRIBUTE = 'e2e.task.version';
const UI_READY = 60_000;

/** The mock model echoes its prompt, so the stored explanation names the version whose prompt ran. */
const passJudge = (marker: string) =>
  `Reply with exactly this JSON: {"result": "Pass", "explanation": "${marker} saw {{output}}"}`;

// The usage log's config is JSON, sometimes stored as a JSON string (as in EVAL-E2E-014).
const parseConfig = (raw: string): Record<string, unknown> => {
  let value: unknown = raw;
  for (let i = 0; i < 3 && typeof value === 'string'; i++) value = JSON.parse(value);
  return value as Record<string, unknown>;
};

test('EVAL-E2E-032: a task runs the evaluator version that was chosen for it', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'EVAL-E2E-032', area: 'evals',
    userGoal: 'Evaluate traces with version 1 of an evaluator whose default is version 2, and get the results of version 1',
    steps: ['seed a trace and an evaluator with version 1 and the default version 2',
      'open New task, choose the project and all rows',
      'add the evaluator, choose version 1 and map its input',
      'create the task and wait for its result',
      'open the result on the span and read the explanation of version 1'],
    backendChecks: ['the evaluator of the task is stored with version 1 as its pinned version',
      'the one result was written by the prompt of version 1',
      'the usage log of the result names version 1',
      'the default of the evaluator is still version 2'],
    browserChecks: ['the evaluator window says that version 1 is pinned'],
  }),
}, async ({ page, actor, probe, mockModel }, testInfo) => {
  // SPAN_VISIBLE (15 s) + EVAL_RESULT (90 s) + CDC_VISIBLE (180 s) + 8 UI_READY steps (480 s) + headroom.
  test.setTimeout(840_000);
  page.setDefaultTimeout(UI_READY);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const projectName = `e2e-task-version-${suffix}`;
  const childName = `e2e-versioned-call-${suffix}`;
  const evalName = `e2e-versioned-judge-${suffix}`;
  const v1Marker = `e2e-version-one-${suffix}`;
  const v2Marker = `e2e-version-two-${suffix}`;
  const answer = `answer-${suffix}`;
  const req = await request.newContext();
  try {
    const { traceId, spanId, projectId } = await test.step('seed one trace', async () => {
      // Only the child carries the mapped attribute, so the evaluator can run on that span alone.
      const seeded = await sendTrace(req, {
        collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey, secretKey: actor.secretKey,
        projectName, childName, childAttributes: { [ATTRIBUTE]: answer },
        resourceAttributes: { project_type: 'observe' },
      });
      await expect.poll(async () => (await probe.ch<{ n: string }>(
        'SELECT count() AS n FROM spans FINAL WHERE trace_id = {t:String}', { t: seeded.traceId }))[0].n,
      POLL.SPAN_VISIBLE).toBe('2');
      const [{ project_id: id }] = await probe.ch<{ project_id: string }>(
        'SELECT DISTINCT project_id FROM spans FINAL WHERE trace_id = {t:String}', { t: seeded.traceId });
      return { traceId: seeded.traceId, spanId: seeded.spanIds[1], projectId: id };
    });

    const versions = async (templateId: string) => probe.pg<{ id: string; version_number: number; is_default: boolean }>(
      `SELECT id::text AS id, version_number, is_default FROM model_hub_eval_template_version
        WHERE eval_template_id = $1 AND deleted = false ORDER BY version_number`, [templateId]);
    const { templateId, v1Id } = await test.step('save an evaluator with two versions', async () => {
      const created = await actor.api.post<{ result: { id: string } }>(TEMPLATES, {
        name: evalName, eval_type: 'llm', instructions: passJudge(v1Marker), model: mockModel.model,
        output_type: 'pass_fail', pass_threshold: 0.5,
      });
      const id = created.result.id;
      await actor.api.put(updatePath(id), { instructions: passJudge(v2Marker) });
      const saved = await versions(id);
      expect(saved.map((v) => [v.version_number, v.is_default])).toEqual([[1, false], [2, true]]);
      return { templateId: id, v1Id: saved[0].id };
    });

    await test.step('open New task on the project, all rows', async () => {
      // Supported deep-link date inputs keep this run on the seeded trace.
      const window = new URLSearchParams({ startDate: new Date(Date.now() - 600_000).toISOString(),
        endDate: new Date(Date.now() + 600_000).toISOString() });
      await page.goto(`/dashboard/tasks/create?${window}`, { waitUntil: 'domcontentloaded' });
      await page.getByPlaceholder('Enter task name').fill(`e2e-version-task-${suffix}`);
      await page.getByRole('combobox', { name: /^Project/ }).click();
      await page.getByRole('option', { name: projectName, exact: true }).click();
      await page.getByRole('button', { name: 'All', exact: true }).click();
    });

    const { configId, configName } = await test.step('add the evaluator with version 1 chosen', async () => {
      await mockModel.assertReady();
      await page.getByRole('button', { name: 'Add evaluation', exact: true }).click();
      await page.getByPlaceholder('Search evaluations...').fill(evalName);
      await page.getByRole('row').filter({ hasText: evalName })
        .getByRole('button', { name: 'Add', exact: true }).click();
      await page.getByRole('combobox', { name: 'Saved eval version', exact: true }).click();
      await page.getByRole('option', { name: 'V1', exact: true }).click();
      await expect(page.getByText('Pinned · V1', { exact: true })).toBeVisible({ timeout: UI_READY });
      await page.getByPlaceholder('Search or type a path (e.g. attributes.input.value)').fill(ATTRIBUTE);
      await page.getByRole('option', { name: ATTRIBUTE, exact: true }).click();
      const saved = page.waitForResponse((r) => new URL(r.url()).pathname === CONFIG_PATH
        && r.request().method() === 'POST', { timeout: UI_READY });
      await page.getByRole('button', { name: 'Add Evaluation', exact: true }).click();
      const response = await saved;
      const body = await response.json() as { result: { id: string } };
      expect(response.ok(), JSON.stringify(body)).toBe(true);
      // The window names the task's evaluator itself (evaluator name, "task" and the time, 50 characters at most).
      return { configId: body.result.id, configName: (response.request().postDataJSON() as { name: string }).name };
    });

    const taskId = await test.step('create the task', async () => {
      const created = page.waitForResponse((r) => new URL(r.url()).pathname === TASK_PATH
        && r.request().method() === 'POST', { timeout: UI_READY });
      await page.getByRole('button', { name: 'Create task', exact: true }).click();
      const response = await created;
      const body = await response.json() as { result: { id: string } };
      expect(response.ok(), JSON.stringify(body)).toBe(true);
      return body.result.id;
    });

    await test.step('storage: version 1 is pinned, ran and is named by the usage log', async () => {
      expect(await probe.pg(
        `SELECT eval_template_id::text AS template_id, pinned_version_id::text AS version_id
           FROM tracer_custom_eval_config WHERE id = $1`, [configId]))
        .toEqual([{ template_id: templateId, version_id: v1Id }]);
      await expect.poll(async () => (await actor.api.get<{ status: string }>(`${TASK_PATH}${taskId}/`)).status,
        POLL.EVAL_RESULT).toBe('completed');
      const completed = await probe.pg<{ span_id: string; explanation: string }>(
        `SELECT observation_span_id AS span_id, eval_explanation AS explanation FROM tracer_eval_logger
          WHERE eval_task_id = $1 AND deleted = false AND status = 'completed'`, [taskId]);
      expect(completed).toEqual([{ span_id: spanId, explanation: `${v1Marker} saw ${answer}` }]);
      const logged = (await probe.pg<{ config: string }>(
        `SELECT config::text AS config FROM usage_apicalllog
          WHERE source_id = $1 AND deleted = false AND status = 'success'`, [templateId]))
        .map((row) => parseConfig(row.config));
      expect(logged.map((config) => [config.trace_id, config.version_id, config.version_number]))
        .toEqual([[traceId, v1Id, 1]]);
      expect((await versions(templateId)).map((v) => [v.version_number, v.is_default]))
        .toEqual([[1, false], [2, true]]);
    });

    await test.step('UI: the span shows the explanation of version 1', async () => {
      // The Observe pages read results from the ClickHouse mirror.
      await expect.poll(async () => (await probe.ch<{ status: string }>(
        `SELECT status FROM tracer_eval_logger FINAL
          WHERE eval_task_id = {t:String} AND observation_span_id = {s:String}`,
        { t: taskId, s: spanId }))[0]?.status, POLL.CDC_VISIBLE).toBe('completed');
      await page.goto(`/dashboard/observe/${projectId}/llm-tracing?selectedTab=spans`,
        { waitUntil: 'domcontentloaded' });
      await page.getByText(childName, { exact: true }).first().click();
      await page.getByRole('tab', { name: 'Evals' }).click();
      await page.getByText(configName, { exact: true }).first().click();
      await expect(page.getByText(`${v1Marker} saw ${answer}`)).toBeVisible({ timeout: UI_READY });
      await expect(page.getByText(v2Marker)).toHaveCount(0);
    });
  } finally {
    await req.dispose();
  }
});
