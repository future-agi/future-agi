import { randomUUID } from 'node:crypto';
import { request } from '@playwright/test';
import { test, expect } from '../../lib/scope-actors';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';

// Pinned: dataset_result_reviews.py; ReviewLinkView.jsx; label-input.jsx.
// Draft until the review launch claim, managed browser and fallibility runs land.
const UI_READY = 60_000;
const reviews = (dataset: string) => `/model-hub/datasets/${dataset}/result-reviews/`;
const invites = (queue: string) => `/model-hub/annotation-queues/${queue}/invites/`;
type Queue = { queue_id: string; item_ids: string[]; added: number };
type Invite = { id: string; url_path: string };
type View = { item_ids: string[]; next_item_id: string | null; progress: { done: number; total: number } };

test('An outside reviewer answers their sampled result without granting another tenant queue access', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DSX-WALK-COLLAB-03', area: 'dsx-walks',
    userGoal: 'An outside reviewer answers only their sampled result and another tenant cannot administer the review',
    steps: ['seed completed results in two tenants and create a sampled copy/share review link',
      'open the anonymous link, read the exact result, submit Yes and reload the completed page',
      'deny the other tenant review administration, then revoke the link and reload'],
    backendChecks: ['queue provenance and sampled item IDs match the selected completed results',
      'the exact outside answer is persisted once and progress is complete',
      'foreign review and invite requests return 404 without changing the owner answer',
      'revocation returns 410 to the anonymous reviewer'],
  }),
}, async ({ browser, scopeActors: scopes, scopeProbe: probe }, testInfo) => {
  test.setTimeout(360_000); // 4 × UI_READY + 90s API seeding/readback + 30s headroom.
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const seeds: { dataset: string; run: string; examples: string[]; name: string; input: string; output: string; label: string }[] = [];
  for (const [actor, side] of [[scopes.ownerA, 'a'], [scopes.ownerB, 'b']] as const) {
    const name = `e2e-review-${side}-${suffix}`;
    // Pinned: ManuallyCreateDataset submit, dataset_versions and experiment_run_api serializers.
    const created = await scopes.send<{ result: { dataset_id: string } }>(actor, 'POST',
      '/model-hub/develops/create-dataset-manually/', {
        dataset_name: name, model_type: 'GenerativeLLM', number_of_rows: 2, number_of_columns: 1,
      });
    expect(created.status).toBe(200);
    const dataset = created.body.result.dataset_id;
    const table = await actor.api.get<{ result: { table: { row_id: string }[] } }>(
      `/model-hub/develops/${dataset}/get-dataset-table/`, { page_size: 100, current_page_index: 0 });
    expect(table.result.table).toHaveLength(2);
    const examples = table.result.table.map(() => randomUUID());
    const input = `question-${name}`;
    const output = `answer-${name}`;
    const version = await scopes.send<{ result: { id: string } }>(actor, 'POST',
      `/model-hub/datasets/${dataset}/versions/`, { description: name,
        items: table.result.table.map((row, index) => ({ example_id: examples[index], legacy_row_id: row.row_id,
          input: { question: input }, expected: { answer: `reference-${name}` } })) });
    expect(version.status).toBe(201);
    const run = randomUUID();
    expect((await scopes.send(actor, 'POST', '/model-hub/experiment-runs/', {
      run_id: run, dataset_version_id: version.body.result.id,
      expected_items: examples.map(example_id => ({ example_id, trial_number: 1 })),
      evaluator_metric_ids: [], metadata: { name },
    })).status).toBe(200);
    expect((await scopes.send(actor, 'POST', `/model-hub/experiment-runs/${run}/results/`, {
      items: examples.map(example_id => ({ example_id, trial_number: 1,
        receipt_key: `${name}-${example_id}`, status: 'completed', output, score_refs: [] })),
    })).status).toBe(200);
    // Pinned: AnnotationsLabelsSerializer and AnnotationsLabelsViewSet.create.
    const label = await scopes.send<{ result: { id: string } }>(actor, 'POST', '/model-hub/annotations-labels/',
      { name: `Quality-${name}`, type: 'thumbs_up_down', settings: {}, allow_notes: false });
    expect(label.status).toBe(200);
    seeds.push({ dataset, run, examples, name, input, output, label: label.body.result.id });
  }
  const own = seeds[0];
  const reviewBody = { name: own.name, mode: 'rubric', run_id: own.run,
    example_ids: own.examples, label_ids: [own.label] };
  const created = await scopes.send<{ result: Queue }>(scopes.ownerA, 'POST', reviews(own.dataset), reviewBody);
  expect(created.status).toBe(201);
  const queue = created.body.result;
  expect(queue.added).toBe(2);
  const inviteBody = { emails: ['synthetic-reviewer@example.test'], expires_in_days: 7,
    sample: { mode: 'count', value: 1, seed: 8, split: 'same', filter: { key: 'all', metric: null } } };
  const issued = await scopes.send<{ result: { invites: Invite[] } }>(scopes.ownerA, 'POST', invites(queue.queue_id), inviteBody);
  expect(issued.status).toBe(201);
  const invitation = issued.body.result.invites[0];
  // Never attach a bearer URL or token; only the invitation's non-secret database ID.
  await testInfo.attach('seeded-reviews', { contentType: 'application/json', body: JSON.stringify({
    seeds, queue: queue.queue_id, items: queue.item_ids, invite: invitation.id,
  }) });
  const token = invitation.url_path.split('/').pop()!;
  const root = `${E2E.apiUrl}/model-hub/review-links/${token}/`;
  const publicApi = await request.newContext();
  const context = await browser.newContext({ baseURL: E2E.appUrl });
  await context.route('**/*', route => ['localhost', '127.0.0.1'].includes(new URL(route.request().url()).hostname)
    ? route.continue() : route.abort('blockedbyclient'));
  try {
    const response = await publicApi.get(root);
    expect(response.status()).toBe(200);
    const view = (await response.json() as { result: View }).result;
    expect(view.progress).toEqual({ done: 0, total: 1 });
    expect(view.item_ids).toHaveLength(1);
    expect(queue.item_ids).toContain(view.next_item_id);
    const hidden = queue.item_ids.find(id => id !== view.next_item_id)!;
    expect((await publicApi.get(`${root}items/${hidden}/`)).status()).toBe(404);
    const stored = await probe.pg<{ example_id: string; run_id: string; content: { output: string }; organization_id: string }>(
      'SELECT r.example_id, r.run_id, r.content, q.organization_id FROM model_hub_reviewresultitem r JOIN model_hub_queueitem q ON q.id=r.item_id WHERE q.queue_id=$1 ORDER BY r.example_id', [queue.queue_id]);
    expect(stored.map(row => row.example_id)).toEqual([...own.examples].sort());
    expect(stored.map(row => ({ run: row.run_id, output: row.content.output, org: row.organization_id })))
      .toEqual(own.examples.map(() => ({ run: own.run, output: own.output, org: scopes.ownerA.organizationId })));
    const sample = await probe.pg<{ item_ids: string[] }>('SELECT item_ids FROM model_hub_reviewinvite WHERE id=$1', [invitation.id]);
    expect(sample).toEqual([{ item_ids: view.item_ids }]);
    const page = await context.newPage();
    page.setDefaultTimeout(UI_READY);
    await page.goto(invitation.url_path, { waitUntil: 'domcontentloaded' });
    await expect(page.getByTestId('review-link-title')).toHaveText(`Review for shared review · ${own.name}`);
    await expect(page.getByText(own.input, { exact: true })).toBeVisible();
    await expect(page.getByText(own.output, { exact: true })).toBeVisible();
    await page.getByText('Yes', { exact: true }).click();
    await page.getByRole('button', { name: 'Submit and next' }).click();
    const done = 'Thanks, you reviewed 1 item. You can close this tab.';
    await expect(page.getByText(done, { exact: true })).toBeVisible();
    await page.reload({ waitUntil: 'domcontentloaded' });
    await expect(page.getByText(done, { exact: true })).toBeVisible();
    const expected = [{ item_id: view.next_item_id, values: [{ label_id: own.label, value: { value: 'up' } }] }];
    const sql = 'SELECT item_id, "values" FROM model_hub_reviewanswer WHERE invite_id=$1';
    expect(await probe.pg(sql, [invitation.id])).toEqual(expected);
    expect((await (await publicApi.get(root)).json() as { result: View }).result.progress).toEqual({ done: 1, total: 1 });
    for (const method of ['GET', 'POST']) {
      expect((await scopes.send(scopes.ownerB, method, reviews(own.dataset), method === 'POST' ? reviewBody : undefined)).status).toBe(404);
      expect((await scopes.send(scopes.ownerB, method, invites(queue.queue_id), method === 'POST' ? inviteBody : undefined)).status).toBe(404);
    }
    const detail = `${invites(queue.queue_id)}${invitation.id}/`;
    expect((await scopes.send(scopes.ownerB, 'DELETE', detail)).status).toBe(404);
    expect(await probe.pg(sql, [invitation.id])).toEqual(expected);
    expect((await scopes.send(scopes.ownerA, 'DELETE', detail)).status).toBe(200);
    expect((await publicApi.get(root)).status()).toBe(410);
    await page.reload({ waitUntil: 'domcontentloaded' });
    await expect(page.getByTestId('review-link-error')).toHaveText('Link expired');
  } finally {
    await context.close();
    await publicApi.dispose();
  }
});
