import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

const PROJECTS = '/tracer/project/';
const DATASETS = '/model-hub/develops/';
const QUEUES = '/model-hub/annotation-queues/';

type Envelope<T> = { result: T };

type ProjectAutomationRule = {
  id: string;
  name: string;
  queue: string | null;
  destination: string;
  source_type: string;
  enabled: boolean;
  has_webhook_secret: boolean;
};

type RulePage = {
  count: number;
  results: ProjectAutomationRule[];
};

type RuleDbRow = {
  id: string;
  project_id: string | null;
  queue_id: string | null;
  destination: string;
  deleted: boolean;
};

type AddPairsResult = {
  added: number;
  duplicates: number;
  queue_status: string;
  items: { id: string }[];
};

type PairwiseSubmitResult = {
  id: string;
  choice: string;
  comment: string;
  review_count: number;
  status: string;
};

type PairwiseResultsResult = {
  count: number;
  page: number;
  limit: number;
  pairs: {
    id: string;
    status: string;
    tallies: { A: number; B: number; tie: number };
    total_votes: number;
  }[];
  overall: {
    total_votes: number;
    tallies: { A: number; B: number; tie: number };
    win_rates: { A: number; B: number; tie: number };
  };
};

type PairwiseVoteDbRow = {
  id: string;
  choice: string;
  comment: string;
  deleted: boolean;
};

test('ANNOT-E2E-010: project automation rules CRUD and pairwise annotation queue lifecycle', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'ANNOT-E2E-010',
    area: 'annotations',
    userGoal:
      'A workspace manager creates, lists, updates, and deletes a queue-less project automation rule, then adds dataset-row pairs to a pairwise annotation queue, submits a vote, and reads aggregated pairwise results.',
    steps: [
      'create an Observe project, a two-row manual dataset, and an active pairwise annotation queue',
      'POST, GET, PATCH, and DELETE a queue-less add_tags rule on /model-hub/projects/<project_id>/automation-rules/',
      'verify identical pairs are rejected with 400 and duplicate pairs in one add-pairs request are deduplicated',
      'submit a pairwise vote on the added pair and fetch aggregated tallies and win rates from pairwise-results',
      'delete the pairwise queue, dataset, and project during cleanup',
    ],
    backendChecks: [
      'model_hub_automationrule persists the project-scoped rule with queue_id IS NULL and destination=add_tags, then marks deleted=true on DELETE',
      'POST /model-hub/annotation-queues/<id>/items/add-pairs/ rejects self-pairs with 400 and inserts one model_hub_queueitem for deduplicated pairs',
      'POST pairwise/submit persists one model_hub_pairwiseannotation row and GET pairwise-results returns matching tallies and win_rates',
    ],
  }),
}, async ({ actor, probe }, testInfo) => {
  test.setTimeout(180_000);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const projectName = `e2e-annot10-proj-${suffix}`;
  const datasetName = `e2e-annot10-ds-${suffix}`;
  const queueName = `e2e-annot10-pw-${suffix}`;
  const ruleName = `e2e-annot10-rule-${suffix}`;

  let projectId: string | undefined;
  let datasetId: string | undefined;
  let queueId: string | undefined;

  try {
    // 1. Seed project, 2-row dataset, and active pairwise annotation queue.
    const createdProject = await actor.api.post<Envelope<{ project_id: string }>>(PROJECTS, {
      name: projectName,
      trace_type: 'observe',
      model_type: 'GenerativeLLM',
    });
    projectId = createdProject.result.project_id;

    const createdDataset = await actor.api.post<Envelope<{ dataset_id: string }>>(
      `${DATASETS}create-dataset-manually/`,
      { dataset_name: datasetName, number_of_rows: 2, number_of_columns: 1 },
    );
    datasetId = createdDataset.result.dataset_id;

    const table = (
      await actor.api.get<
        Envelope<{ table: { row_id: string; order: number }[]; column_config: { id: string }[] }>
      >(`${DATASETS}${datasetId}/get-dataset-table/`, { page_size: 100 })
    ).result;
    expect(table.table).toHaveLength(2);
    const rowAId = table.table[0].row_id;
    const rowBId = table.table[1].row_id;
    const columnId = table.column_config[0].id;

    await actor.api.post(`${DATASETS}${datasetId}/update_cell_value/`, {
      row_id: rowAId,
      column_id: columnId,
      new_value: `option-a-${suffix}`,
    });
    await actor.api.post(`${DATASETS}${datasetId}/update_cell_value/`, {
      row_id: rowBId,
      column_id: columnId,
      new_value: `option-b-${suffix}`,
    });

    const queue = await actor.api.post<{ id: string; mode: string }>(QUEUES, {
      name: queueName,
      mode: 'pairwise',
      auto_assign: false,
      assignment_strategy: 'manual',
      annotations_required: 1,
      requires_review: false,
    });
    queueId = queue.id;
    expect(queue.mode).toBe('pairwise');

    await actor.api.post(`${QUEUES}${queueId}/update-status/`, { status: 'active' });

    // 2. Project automation rules CRUD (queue-less add_tags rule).
    const rulesPath = `/model-hub/projects/${projectId}/automation-rules/`;
    const createdRule = await actor.api.request<ProjectAutomationRule>('post', rulesPath, {
      data: {
        name: ruleName,
        destination: 'add_tags',
        source_type: 'trace',
        action_config: { tags: ['needs-review'] },
        sampling_rate: 100,
        conditions: { filter: [] },
      },
    });
    expect(createdRule.status).toBe(201);
    const ruleId = createdRule.body.id;
    expect(createdRule.body.name).toBe(ruleName);
    expect(createdRule.body.destination).toBe('add_tags');
    expect(createdRule.body.source_type).toBe('trace');
    expect(createdRule.body.queue).toBeNull();
    expect(createdRule.body.enabled).toBe(true);
    expect(createdRule.body.has_webhook_secret).toBe(false);

    const listedRules = await actor.api.get<RulePage>(rulesPath);
    expect(listedRules.count).toBe(1);
    expect(listedRules.results).toEqual([
      expect.objectContaining({ id: ruleId, name: ruleName, destination: 'add_tags' }),
    ]);

    const ruleRows = await probe.pg<RuleDbRow>(
      'SELECT id, project_id, queue_id, destination, deleted FROM model_hub_automationrule WHERE id = $1',
      [ruleId],
    );
    expect(ruleRows).toEqual([
      { id: ruleId, project_id: projectId, queue_id: null, destination: 'add_tags', deleted: false },
    ]);

    const patchedRule = await actor.api.patch<ProjectAutomationRule>(`${rulesPath}${ruleId}/`, {
      enabled: false,
    });
    expect(patchedRule.id).toBe(ruleId);
    expect(patchedRule.enabled).toBe(false);

    const deletedRule = await actor.api.request('delete', `${rulesPath}${ruleId}/`);
    expect(deletedRule.status).toBe(204);

    const afterDeleteList = await actor.api.get<RulePage>(rulesPath);
    expect(afterDeleteList.count).toBe(0);
    expect(afterDeleteList.results).toEqual([]);

    const deletedRuleRows = await probe.pg<{ deleted: boolean }>(
      'SELECT deleted FROM model_hub_automationrule WHERE id = $1',
      [ruleId],
    );
    expect(deletedRuleRows).toEqual([{ deleted: true }]);

    // 3. Pairwise annotation queue actions: add-pairs, pairwise/submit, pairwise-results.
    const itemsPath = `${QUEUES}${queueId}/items/`;
    const identicalPairRes = await actor.api.request('post', `${itemsPath}add-pairs/`, {
      data: {
        pairs: [
          {
            source_a: { source_type: 'dataset_row', source_id: rowAId },
            source_b: { source_type: 'dataset_row', source_id: rowAId },
          },
        ],
      },
    });
    expect(identicalPairRes.status).toBe(400);

    const pairPayload = {
      source_a: { source_type: 'dataset_row', source_id: rowAId },
      source_b: { source_type: 'dataset_row', source_id: rowBId },
    };
    const addPairsRes = await actor.api.request<Envelope<AddPairsResult>>(
      'post',
      `${itemsPath}add-pairs/`,
      { data: { pairs: [pairPayload, pairPayload] } },
    );
    expect(addPairsRes.status).toBe(200);
    expect(addPairsRes.body.result.added).toBe(1);
    expect(addPairsRes.body.result.duplicates).toBe(1);
    expect(addPairsRes.body.result.items).toHaveLength(1);
    const itemId = addPairsRes.body.result.items[0].id;

    const submitRes = await actor.api.request<Envelope<PairwiseSubmitResult>>(
      'post',
      `${itemsPath}${itemId}/pairwise/submit/`,
      { data: { choice: 'A', comment: 'Clearer response' } },
    );
    expect(submitRes.status).toBe(200);
    expect(submitRes.body.result.choice).toBe('A');
    expect(submitRes.body.result.comment).toBe('Clearer response');
    expect(submitRes.body.result.review_count).toBe(1);

    const voteRows = await probe.pg<PairwiseVoteDbRow>(
      'SELECT id, choice, comment, deleted FROM model_hub_pairwiseannotation WHERE queue_item_id = $1 AND deleted = false',
      [itemId],
    );
    expect(voteRows).toEqual([
      { id: submitRes.body.result.id, choice: 'A', comment: 'Clearer response', deleted: false },
    ]);

    const resultsRes = await actor.api.get<Envelope<PairwiseResultsResult>>(
      `${itemsPath}pairwise-results/`,
    );
    expect(resultsRes.result.count).toBe(1);
    expect(resultsRes.result.overall.total_votes).toBe(1);
    expect(resultsRes.result.overall.tallies).toEqual({ A: 1, B: 0, tie: 0 });
    expect(resultsRes.result.overall.win_rates.A).toBe(1);
    expect(resultsRes.result.pairs).toEqual([
      expect.objectContaining({
        id: itemId,
        total_votes: 1,
        tallies: { A: 1, B: 0, tie: 0 },
      }),
    ]);
  } finally {
    if (queueId) {
      await actor.api.request('delete', `${QUEUES}${queueId}/`).catch(() => undefined);
    }
    if (datasetId) {
      await actor.api
        .request('delete', `${DATASETS}delete_dataset/`, { data: { dataset_ids: [datasetId] } })
        .catch(() => undefined);
    }
    if (projectId) {
      await actor.api
        .request('delete', PROJECTS, { data: { project_ids: [projectId], project_type: 'observe' } })
        .catch(() => undefined);
    }
  }
});
