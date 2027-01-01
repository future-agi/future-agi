import { request } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { sendTrace } from '../../lib/otlp';
import { POLL } from '../../lib/state-probe';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';

const GATEWAY_INTERNAL_URL = 'http://agentcc-gateway:8080/v1';
const GATEWAY_INTERNAL_KEY = E2E.gatewayInternalKey;
const JUDGE_MODEL = 'gpt-4o-mini';
const MAPPED_ATTRIBUTE = 'fi.span.kind';
const UI_READY = 60_000;

interface CreatedId {
  result: { id: string };
}

interface ConfigRow {
  id: string;
  version_id: string | null;
}

test('TASK-E2E-001: configured evaluation cards on a task detail page display pinned evaluator versions', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'TASK-E2E-001',
    area: 'tasks',
    userGoal: 'A developer inspecting an evaluation task sees the pinned evaluator version chip on configured evaluation cards while unpinned cards omit the chip',
    steps: [
      'seed an isolated project via OTLP trace ingestion and a custom LLM evaluator with V1 and V2',
      'attach both a V2-pinned evaluation config and an unpinned evaluation config to a continuous evaluation task',
      'open the task detail page in the browser and inspect the configured evaluation cards in TaskConfigPanel',
    ],
    backendChecks: [
      'Postgres tracer_custom_eval_config holds the V2 version as pinned_version of the pinned config and none on the unpinned config',
      'POST /tracer/eval-task/ creates the continuous task linked to both evaluation configs',
    ],
    browserChecks: [
      'both configured evaluation cards render on /dashboard/tasks/<taskId>',
      'exactly one configured-eval-version chip is rendered and displays "V2 · pinned"',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  test.setTimeout(180_000);
  const req = await request.newContext();
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const projectName = `e2e-task-ver-${suffix}`;
  const evalTemplateName = `e2e-task-ver-tpl-${suffix}`;
  const pinnedEvalName = `e2e pinned eval ${suffix}`;
  const unpinnedEvalName = `e2e unpinned eval ${suffix}`;

  try {
    const seeded = await sendTrace(req, {
      collectorUrl: E2E.collectorUrl,
      apiKey: actor.apiKey,
      secretKey: actor.secretKey,
      projectName,
    });
    await expect.poll(async () => {
      const rows = await probe.ch<{ n: string }>(
        'SELECT count() AS n FROM spans FINAL WHERE trace_id = {t:String}',
        { t: seeded.traceId },
      );
      return Number(rows[0].n);
    }, POLL.SPAN_VISIBLE).toBe(seeded.spanIds.length);

    const [{ project_id: projectId }] = await probe.ch<{ project_id: string }>(
      'SELECT DISTINCT project_id FROM spans FINAL WHERE trace_id = {t:String}',
      { t: seeded.traceId },
    );

    const { pinnedConfigId, unpinnedConfigId, v2Id } = await test.step('seed evaluator V1/V2 and pinned + unpinned configs', async () => {
      const registered = await probe.pg<{ id: string }>(
        `SELECT id FROM model_hub_customaimodel
          WHERE organization_id = $1 AND user_model_id = $2 AND deleted = false`,
        [actor.organizationId, JUDGE_MODEL],
      );
      if (registered.length === 0) {
        await actor.api.post('/model-hub/custom_models/create/', {
          model_provider: 'openai',
          model_name: JUDGE_MODEL,
          input_token_cost: 0,
          output_token_cost: 0,
          config_json: { key: GATEWAY_INTERNAL_KEY, api_base: GATEWAY_INTERNAL_URL },
        });
      }

      const template = await actor.api.post<CreatedId>('/model-hub/eval-templates/create-v2/', {
        name: evalTemplateName,
        eval_type: 'llm',
        instructions: 'Reply with exactly this JSON: {"result": "Pass", "explanation": "v1 saw {{output}}"}',
        model: JUDGE_MODEL,
        output_type: 'pass_fail',
        pass_threshold: 0.5,
      });

      await actor.api.put(`/model-hub/eval-templates/${template.result.id}/update/`, {
        instructions: 'Reply with exactly this JSON: {"result": "Pass", "explanation": "v2 saw {{output}}"}',
        pass_threshold: 0.8,
      });
      const versions = await probe.pg<{ id: string; version_number: number }>(
        `SELECT id::text AS id, version_number FROM model_hub_eval_template_version
          WHERE eval_template_id = $1 AND deleted = false ORDER BY version_number`,
        [template.result.id],
      );
      expect(versions.map((v) => v.version_number)).toEqual([1, 2]);

      const pinned = await actor.api.post<CreatedId>('/tracer/custom-eval-config/', {
        project: projectId,
        eval_template: template.result.id,
        name: pinnedEvalName,
        model: JUDGE_MODEL,
        mapping: { output: MAPPED_ATTRIBUTE },
        config: { mapping: { output: MAPPED_ATTRIBUTE } },
        error_localizer: false,
        // CustomEvalConfigSerializer: the id of the saved version, not its number.
        pinned_version: versions[1].id,
      });

      const unpinned = await actor.api.post<CreatedId>('/tracer/custom-eval-config/', {
        project: projectId,
        eval_template: template.result.id,
        name: unpinnedEvalName,
        model: JUDGE_MODEL,
        mapping: { output: MAPPED_ATTRIBUTE },
        config: { mapping: { output: MAPPED_ATTRIBUTE } },
        error_localizer: false,
      });

      return {
        pinnedConfigId: pinned.result.id,
        unpinnedConfigId: unpinned.result.id,
        v2Id: versions[1].id,
      };
    });

    const taskId = await test.step('create a continuous eval task and verify PG config rows', async () => {
      const created = await actor.api.post<CreatedId>('/tracer/eval-task/', {
        name: `e2e version badge task ${suffix}`,
        project: projectId,
        evals: [pinnedConfigId, unpinnedConfigId],
        filters: { project_id: projectId },
        run_type: 'continuous',
        row_type: 'spans',
        sampling_rate: 100,
      });

      const rows = await probe.pg<ConfigRow>(
        `SELECT id::text AS id, pinned_version_id::text AS version_id
           FROM tracer_custom_eval_config WHERE id = ANY($1::uuid[])`,
        [[pinnedConfigId, unpinnedConfigId]],
      );
      expect(rows).toHaveLength(2);
      expect(rows.find((r) => r.id === pinnedConfigId)?.version_id).toBe(v2Id);
      expect(rows.find((r) => r.id === unpinnedConfigId)?.version_id).toBeNull();

      return created.result.id;
    });

    await test.step('open task detail page and verify V2 chip renders only on the pinned eval card', async () => {
      await page.goto(`/dashboard/tasks/${taskId}`);
      await expect(
        page.getByTestId('task-settings-scroll').getByText(pinnedEvalName, { exact: true }),
      ).toBeVisible({ timeout: UI_READY });
      await expect(
        page.getByTestId('task-settings-scroll').getByText(unpinnedEvalName, { exact: true }),
      ).toBeVisible({ timeout: UI_READY });

      const versionChips = page.getByTestId('configured-eval-version');
      await expect(versionChips).toHaveCount(1);
      await expect(versionChips).toHaveText('V2 · pinned');
    });
  } finally {
    await req.dispose();
  }
});
