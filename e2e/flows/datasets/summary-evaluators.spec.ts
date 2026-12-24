import { test, expect } from '../../lib/mock-model-fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { POLL } from '../../lib/state-probe';
import {
  attachIds,
  bindingProjection,
  scoreProjection,
  seedSummaryExperiment,
  storedBindings,
  storedScores,
  type SummaryBinding,
  type SummaryScore,
} from './summary-evaluators-fixture';

const UI_READY = 60_000;
const SETUP = 180_000;

// model_hub/views/experiment_summary.py and frontend utils/axios.js.
const bindingsPath = (experimentId: string) =>
  `/model-hub/experiments/v2/${experimentId}/summary-evaluators/`;
const scoresPath = (experimentId: string, runId: string) =>
  `/model-hub/experiments/v2/${experimentId}/runs/${runId}/summary-scores/`;

const EXPECTED_SCORE = 0.75;
const MAPPING = { rows: 'input.rows' };

type Envelope<T> = { status: boolean; result: T };
type Run = {
  id: string;
  status: string;
  completed_at: string | null;
  dataset_version_id: string;
  prompt_version_id: string;
  organization_id: string;
  workspace_id: string;
  metadata: {
    _futureagi_run_write: {
      plan: { identities: { example_id: string; trial_number: number }[] };
    };
  };
};
type Item = {
  id: string;
  example_id: string;
  trial_number: number;
  row_id: string;
  status: string;
  input: { values: Record<string, string> };
  output: string;
  error: unknown;
};

test(
  'DATA-E2E-047: create a summary evaluator and see its sealed run result',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'DATA-E2E-047',
      area: 'datasets',
      userGoal:
        'Create a version-pinned experiment summary evaluator, run it on a sealed dataset run, and see the saved aggregate result',
      steps: [
        'API seed two marked dataset rows with weights 1 and 0.5, a mock-backed prompt, a saved prompt version, an LLM row evaluator, a Jinja summary template, and an experiment',
        'wait for the canonical run to seal with both planned rows completed and echoed prompt outputs',
        'open Summary and add a named evaluator by searching the saved LLM template, pinning v1, and mapping rows to input.rows',
        'save the binding and click Evaluate in its run score row',
        'read the exact score 0.75 and rendered 2-row reason, reload Summary, and read both again',
        'read back the exact binding and score through the APIs and compare their identities and microsecond timestamps with PostgreSQL',
      ],
      backendChecks: [
        'Storage lane, ASYNC_JOB 60s for native run sealing: one scoped completed run has completed_at and both planned items with seeded inputs and completed outputs',
        'Storage lane, within save UI_READY 60s after the binding response: the binding pins the selected template and version, rows mapping, and actor organization/workspace',
        'Storage lane, EVAL_RESULT 90s for summary execution: one completed result has score 0.75, the rendered 2-row explanation, mock usage 7 prompt / 7 completion / 14 total tokens, attempt 1, and no error code',
        'API lane, ASYNC_JOB 60s readback allowance after reload: summary evaluator and score lists equal the PostgreSQL projections including pinned IDs and microsecond timestamps',
      ],
    }),
  },
  async ({ page, actor, probe, mockModel }, testInfo) => {
    test.setTimeout(
      SETUP +
        POLL.ASYNC_JOB.timeout +
        9 * UI_READY +
        POLL.EVAL_RESULT.timeout +
        POLL.ASYNC_JOB.timeout,
    );
    const prefix = `e2e-summary-${testInfo.workerIndex}-${Date.now().toString(36)}`;
    page.setDefaultTimeout(UI_READY);
    const ui = expect.configure({ timeout: UI_READY });

    await mockModel.assertReady();

    const seeded = await test.step(
      'API: seed a dataset experiment and saved summary template',
      () => seedSummaryExperiment(actor, probe, mockModel.model, prefix, testInfo),
      { timeout: SETUP },
    );

    const run = await test.step(
      'Storage: wait for the completed sealed run',
      async () => {
        const runs = () =>
          probe.pg<Run>(
            `SELECT r.id, r.status, r.completed_at::text, r.dataset_version_id,
              r.prompt_version_id, r.metadata, d.organization_id, d.workspace_id
             FROM model_hub_experimentrun r
             JOIN model_hub_dataset_version v ON v.id=r.dataset_version_id
             JOIN model_hub_dataset d ON d.id=v.dataset_id
             WHERE r.experiment_id=$1 AND v.dataset_id=$2
               AND NOT r.deleted AND NOT v.deleted AND NOT d.deleted
             ORDER BY r.id`,
            [seeded.experimentId, seeded.datasetId],
          );

        await expect
          .poll(
            async () =>
              (await runs()).map((r) => ({
                status: r.status,
                sealed: r.completed_at !== null,
              })),
            {
              ...POLL.ASYNC_JOB,
              message:
                'the native dataset run completes and seals before adding a summary binding',
            },
          )
          .toEqual([{ status: 'completed', sealed: true }]);

        const [sealedRun] = await runs();
        await attachIds(testInfo, 'summary-sealed-run', {
          runId: sealedRun.id,
          datasetVersionId: sealedRun.dataset_version_id,
          status: sealedRun.status,
          completedAt: sealedRun.completed_at,
        });
        expect({
          prompt: sealedRun.prompt_version_id,
          org: sealedRun.organization_id,
          workspace: sealedRun.workspace_id,
        }).toEqual({
          prompt: seeded.promptVersionId,
          org: actor.organizationId,
          workspace: actor.workspaceId,
        });

        const items = await probe.pg<Item>(
          `SELECT i.id, i.example_id, i.trial_number, v.legacy_row_id AS row_id,
            i.status, i.input, i.output, i.error
           FROM model_hub_experimentrunitem i
           JOIN model_hub_dataset_version_item v
             ON v.dataset_version_id=$2 AND v.example_id=i.example_id AND NOT v.deleted
           WHERE i.run_id=$1 AND NOT i.deleted
           ORDER BY i.example_id, i.trial_number`,
          [sealedRun.id, sealedRun.dataset_version_id],
        );

        expect(
          items.map((item) => ({
            example_id: item.example_id,
            trial_number: item.trial_number,
          })),
        ).toEqual(
          [...sealedRun.metadata._futureagi_run_write.plan.identities].sort(
            (a, b) =>
              a.example_id.localeCompare(b.example_id) ||
              a.trial_number - b.trial_number,
          ),
        );
        expect(items.map((item) => item.row_id).sort()).toEqual(
          [...seeded.rowIds].sort(),
        );

        for (const item of items) {
          expect(item.status).toBe('completed');
          expect(item.error).toBeNull();
          expect(item.output).toContain(seeded.promptInput);
        }
        expect(
          items
            .map((item) => ({
              row_id: item.row_id,
              trial: item.trial_number,
              input: item.input,
            }))
            .sort((a, b) => a.row_id.localeCompare(b.row_id)),
        ).toEqual(
          seeded.rowIds
            .map((rowId, index) => ({
              row_id: rowId,
              trial: 1,
              input: {
                values: {
                  [seeded.markerColumnId]: seeded.markers[index],
                  [seeded.weightColumnId]: ['1', '0.5'][index],
                },
              },
            }))
            .sort((a, b) => a.row_id.localeCompare(b.row_id)),
        );

        await attachIds(testInfo, 'summary-sealed-items', items);
        return sealedRun;
      },
      { timeout: POLL.ASYNC_JOB.timeout },
    );

    const bindingUrl = bindingsPath(seeded.experimentId);
    const scoreUrl = scoresPath(seeded.experimentId, run.id);
    const summaryUrl = `/dashboard/develop/experiment/${seeded.experimentId}/summary`;

    await test.step(
      'UI: open the experiment Summary',
      async () => {
        await page.goto(summaryUrl, {
          waitUntil: 'domcontentloaded',
          timeout: UI_READY,
        });
        await ui(page.getByRole('tab', { name: 'Summary', exact: true })).toHaveAttribute(
          'aria-selected',
          'true',
        );
        await ui(
          page.getByRole('button', { name: 'Add summary evaluator', exact: true }),
        ).toBeVisible();
      },
      { timeout: UI_READY },
    );

    await test.step(
      'UI: add and name the summary evaluator',
      async () => {
        await page
          .getByRole('button', { name: 'Add summary evaluator', exact: true })
          .click();
        await page
          .getByRole('textbox', { name: 'Summary name', exact: true })
          .fill(seeded.summaryName);
        await ui(
          page.getByRole('textbox', { name: 'Summary name', exact: true }),
        ).toHaveValue(seeded.summaryName);
      },
      { timeout: UI_READY },
    );

    await test.step(
      'UI: search and select the saved LLM evaluator',
      async () => {
        await page
          .getByRole('textbox', { name: 'Search evaluators', exact: true })
          .fill(seeded.templateName);
        await page.getByRole('combobox', { name: 'Evaluator', exact: true }).click();
        await page
          .getByRole('option', { name: seeded.templateName, exact: true })
          .click();
        await ui(
          page.getByRole('combobox', {
            name: `Evaluator ${seeded.templateName}`,
            exact: true,
          }),
        ).toHaveText(seeded.templateName);
      },
      { timeout: UI_READY },
    );

    await test.step(
      'UI: pin the saved first version',
      async () => {
        await page
          .getByRole('combobox', { name: 'Pinned version', exact: true })
          .click();
        await page.getByRole('option', { name: 'v1', exact: true }).click();
        await ui(
          page.getByRole('combobox', { name: 'Pinned version v1', exact: true }),
        ).toHaveText('v1');
      },
      { timeout: UI_READY },
    );

    await test.step(
      'UI: map the complete run rows',
      async () => {
        const mapping = page.getByRole('textbox', {
          name: 'Input mapping (JSON)',
          exact: true,
        });
        await mapping.fill(JSON.stringify(MAPPING));
        await ui(mapping).toHaveValue('{"rows":"input.rows"}');
      },
      { timeout: UI_READY },
    );

    const table = page.getByRole('table', {
      name: 'Run summary scores',
      exact: true,
    });
    const row = table.getByRole('row').filter({
      has: page.getByRole('cell', {
        name: `${seeded.summaryName} · v1`,
        exact: true,
      }),
    });

    const binding = await test.step(
      'UI and storage: save the pinned summary binding',
      async () => {
        const pending = page.waitForResponse(
          (r) =>
            new URL(r.url()).pathname === bindingUrl &&
            r.request().method() === 'POST',
          { timeout: UI_READY },
        );
        const [response] = await Promise.all([
          pending,
          page
            .getByRole('button', { name: 'Save summary evaluator', exact: true })
            .click(),
        ]);
        expect(response.status()).toBe(201);
        expect(response.request().postDataJSON()).toEqual({
          name: seeded.summaryName,
          template_id: seeded.templateId,
          version_id: seeded.versionId,
          mapping: MAPPING,
        });
        const body = (await response.json()) as Envelope<SummaryBinding>;
        expect(body.status).toBe(true);
        await attachIds(testInfo, 'summary-binding', {
          bindingId: body.result.id,
          runId: run.id,
        });

        const stored = await storedBindings(probe, seeded.experimentId);
        expect(stored).toHaveLength(1);
        const { experiment_id, definition, ...projection } = stored[0];
        expect(experiment_id).toBe(seeded.experimentId);
        expect({
          name: projection.name,
          template: projection.template_id,
          version: projection.version_id,
          versionNumber: projection.version_number,
          mapping: projection.mapping,
        }).toEqual({
          name: seeded.summaryName,
          template: seeded.templateId,
          version: seeded.versionId,
          versionNumber: 1,
          mapping: MAPPING,
        });
        expect({
          mapping: definition.mapping,
          org: definition.organization_id,
          workspace: definition.workspace_id,
          template: definition.pin.template_id,
          version: definition.pin.evaluator_version_id,
        }).toEqual({
          mapping: MAPPING,
          org: actor.organizationId,
          workspace: actor.workspaceId,
          template: seeded.templateId,
          version: seeded.versionId,
        });
        expect({
          eval_type: definition.template.eval_type,
          model: definition.template.model,
          eval_type_id: definition.template.config.eval_type_id,
          output: definition.template.config.output,
          required_keys: definition.template.config.required_keys,
          rule_prompt: definition.template.config.rule_prompt,
        }).toEqual({
          eval_type: 'llm',
          model: seeded.summaryModel,
          eval_type_id: 'CustomPromptEvaluator',
          output: 'score',
          required_keys: ['rows'],
          rule_prompt: seeded.instructions,
        });
        expect(bindingProjection(body.result)).toEqual(projection);
        await ui(table.getByRole('columnheader')).toHaveText([
          'Evaluator',
          `Run ${run.id}`,
        ]);
        await ui(row).toHaveCount(1);
        await ui(
          row.getByRole('button', { name: 'Evaluate', exact: true }),
        ).toBeEnabled();
        return projection;
      },
      { timeout: UI_READY },
    );

    const resultId = await test.step(
      'UI: evaluate this binding on the sealed run',
      async () => {
        const pending = page.waitForResponse(
          (r) =>
            new URL(r.url()).pathname === scoreUrl &&
            r.request().method() === 'POST',
          { timeout: UI_READY },
        );
        const [response] = await Promise.all([
          pending,
          row.getByRole('button', { name: 'Evaluate', exact: true }).click(),
        ]);
        expect(response.status()).toBe(202);
        expect(response.request().postDataJSON()).toEqual({
          binding_id: binding.id,
          retry_failed: false,
        });
        const body = (await response.json()) as Envelope<SummaryScore>;
        expect(body.status).toBe(true);
        expect({
          run: body.result.run_id,
          binding: body.result.binding_id,
          version: body.result.version_id,
        }).toEqual({
          run: run.id,
          binding: binding.id,
          version: seeded.versionId,
        });
        await attachIds(testInfo, 'summary-requested-result', {
          resultId: body.result.id,
          bindingId: binding.id,
          runId: run.id,
        });
        return body.result.id;
      },
      { timeout: UI_READY },
    );

    const storedScore = await test.step(
      'Storage: await one exact completed summary result',
      async () => {
        try {
          await expect
            .poll(
              async () =>
                (await storedScores(probe, run.id)).map((score) => ({
                  status: score.status,
                  score: score.score,
                  reason: score.reason,
                  usage: score.metadata.usage,
                  error: score.error_code,
                  attempt: score.attempt,
                  sealed: score.completed_at !== null,
                })),
              {
                ...POLL.EVAL_RESULT,
                message:
                  'one completed whole-run summary, with no failed or repeated attempt',
              },
            )
            .toEqual([
              {
                status: 'completed',
                score: EXPECTED_SCORE,
                reason: seeded.expectedReason,
                usage: {
                  prompt_tokens: 7,
                  completion_tokens: 7,
                  total_tokens: 14,
                },
                error: '',
                attempt: 1,
                sealed: true,
              },
            ]);
        } catch (error) {
          const diag = (await storedScores(probe, run.id)).map((score) => ({
            status: score.status,
            error_code: score.error_code,
            attempt: score.attempt,
            sealed: score.completed_at !== null,
          }));
          await testInfo.attach('diag-summary-poll', {
            contentType: 'application/json',
            body: JSON.stringify(diag),
          });
          throw error;
        }

        const [score] = await storedScores(probe, run.id);
        expect({
          id: score.id,
          run: score.run_id,
          binding: score.binding_id,
          version: score.version_id,
          versionNumber: score.version_number,
          name: score.name,
        }).toEqual({
          id: resultId,
          run: run.id,
          binding: binding.id,
          version: seeded.versionId,
          versionNumber: 1,
          name: seeded.summaryName,
        });
        expect(scoreProjection(score)).toEqual(score);
        await attachIds(testInfo, 'summary-stored-result', score);
        return score;
      },
      { timeout: POLL.EVAL_RESULT.timeout },
    );

    await test.step(
      'UI: show the exact aggregate and explanation',
      async () => {
        await ui(row.getByRole('cell')).toHaveText([
          `${seeded.summaryName} · v1`,
          `${EXPECTED_SCORE}${seeded.expectedReason}Metadata${JSON.stringify(storedScore.metadata, null, 2)}`,
        ]);
      },
      { timeout: UI_READY },
    );

    await test.step(
      'UI: reload and retain the exact saved result',
      async () => {
        await page.reload({ waitUntil: 'domcontentloaded', timeout: UI_READY });
        await ui(row.getByRole('cell')).toHaveText([
          `${seeded.summaryName} · v1`,
          `${EXPECTED_SCORE}${seeded.expectedReason}Metadata${JSON.stringify(storedScore.metadata, null, 2)}`,
        ]);
      },
      { timeout: UI_READY },
    );

    await test.step(
      'API: binding and score readback agree exactly with PostgreSQL',
      async () => {
        const [bindingList, scoreList] = await Promise.all([
          actor.api.get<Envelope<{ bindings: SummaryBinding[] }>>(bindingUrl),
          actor.api.get<Envelope<{ scores: SummaryScore[] }>>(scoreUrl),
        ]);
        expect(bindingList.status).toBe(true);
        expect(scoreList.status).toBe(true);
        expect(bindingList.result.bindings.map(bindingProjection)).toEqual([
          binding,
        ]);
        expect(scoreList.result.scores.map(scoreProjection)).toEqual([
          storedScore,
        ]);
        expect(await storedScores(probe, run.id)).toEqual([storedScore]);
        await attachIds(testInfo, 'summary-api-readback', {
          binding: bindingList.result,
          scores: scoreList.result,
        });
      },
      { timeout: POLL.ASYNC_JOB.timeout },
    );
  },
);
