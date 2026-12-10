import { randomUUID } from 'node:crypto';
import type { Response } from '@playwright/test';
import { test, expect } from '../../lib/scope-actors';
import { flowAnnotation } from '../../lib/flow-meta';

// Wire/locators: SkillEditorSession (deleteFile, header Retry), CheckpointCapPanel and
// FileTree; r3/draft_recovery.py (checkpoint_draft_locked, delete_checkpoint) and
// authoring_foundation.save_owned_draft (the save's own deletion checkpoint).
type File = { path: string; content: string };
type Draft = { revision: number; base_version: number | null; files: File[]; recovery_digest: string };
type Checkpoint = { id: string; draft_revision: number; reason: string; digest: string; payload_expired: boolean };
type CheckpointPage = { results: Checkpoint[]; count: number };
type Row = { id: string; owner_id: string; reason: string; draft_revision: number; cleared: boolean; files: File[] | null };
type DraftRow = { revision: number; files: File[] };
const API = '/model-hub/skills/contexts/';
const UI = '/dashboard/skills/contexts/';
const UI_READY = 60_000;
const LIMIT = 20; // MAX_CHECKPOINTS, model_hub/services/skills_hub/v12/limits.py
const PURPOSE = 'Synthetic checkpoint cap context';
const DELETED = 'references/policy.md';
const REFUSED = 'Your recovery checkpoints are full, so the recovery checkpoint for this change could not be taken and the change was not applied. Your edits are still here. Delete a checkpoint you no longer need, then retry.';
const agents: File = { path: 'AGENTS.md', content: '# Synthetic refund policy\nCheck the refund tool result before answering.\n' };
const policy = (label: string): File => ({ path: DELETED, content: `Synthetic supporting note: ${label}.\n` });

// Independent API + PG observations. Each oracle has a one-sided mutation below:
// only the observed side changes, and the same assertion must reject it.
function assertSeeded(seeded: Checkpoint[], listed: CheckpointPage, saved: Draft) {
  // Identical revision+digest checkpoints are reused, and one equal to the saved
  // draft is evicted at the cap, so every seed must be distinct from both.
  expect(new Set(seeded.map(row => row.digest)).size).toBe(LIMIT);
  expect(new Set(seeded.map(row => row.draft_revision)).size).toBe(LIMIT);
  expect(seeded.map(row => row.digest)).not.toContain(saved.recovery_digest);
  expect(listed.count).toBe(LIMIT);
  expect(listed.results.filter(row => !row.payload_expired).map(row => row.id).sort()).toEqual(seeded.map(row => row.id).sort());
}
function assertRefreshed(listed: CheckpointPage, seeded: Checkpoint[], deleted: string) {
  expect(listed.results.filter(row => row.payload_expired).map(row => row.id)).toEqual([deleted]);
  expect(listed.results.filter(row => !row.payload_expired).map(row => row.id).sort())
    .toEqual(seeded.filter(row => row.id !== deleted).map(row => row.id).sort());
}
function assertSaved(draft: Draft, rows: DraftRow[], revision: number) {
  expect(draft.revision).toBe(revision);
  expect(draft.files).toEqual([agents]);
  expect(rows).toEqual([{ revision, files: [agents] }]);
}
function assertStore(rows: Row[], owner: string, seeded: Checkpoint[], deleted: string, before: Draft) {
  expect(rows.map(row => row.owner_id)).toEqual(Array(LIMIT + 1).fill(owner));
  expect(rows.filter(row => row.cleared).map(row => row.id)).toEqual([deleted]);
  expect(rows.filter(row => row.reason === 'manual').map(row => row.id).sort()).toEqual(seeded.map(row => row.id).sort());
  // One live deletion checkpoint of the pre-deletion files: the save reused it.
  expect(rows.filter(row => row.reason === 'deletion').map(({ draft_revision, cleared, files }) => ({ draft_revision, cleared, files })))
    .toEqual([{ draft_revision: before.revision, cleared: false, files: before.files }]);
  expect(rows.filter(row => !row.cleared)).toHaveLength(LIMIT);
}

test('SKILLS-E2E-132: free a recovery checkpoint slot and retry a file deletion refused at the cap', {
  tag: ['@flow'],
  annotation: flowAnnotation({ id: 'SKILLS-E2E-132', area: 'skills',
    userGoal: 'An author whose recovery checkpoints for a context are full deletes one checkpoint in the editor and retries a refused file deletion without losing work',
    steps: [
      'create a synthetic agent context and save twenty distinct draft revisions, each followed by its own manual recovery checkpoint, then save the current work, through the public API',
      'open the context draft editor and delete the supporting references/policy.md file',
      'see the recovery checkpoint refused at the cap: the Recovery checkpoints panel says the change was not applied and lists exactly the twenty checkpoints',
      'delete the oldest checkpoint from the panel and confirm it',
      'press Retry and see the file removed and the draft saved',
    ],
    backendChecks: [
      'the seeded store holds exactly twenty live checkpoints with distinct revisions and digests, none equal to the saved draft',
      'the deletion checkpoint request is refused with 429 context_rate_limited and the public draft read is unchanged',
      'the confirmed panel delete returns 204 for that checkpoint and the refreshed list the panel reads reports it cleared beside the nineteen other seeds',
      'Retry repeats the same checkpoint request body and idempotency key and succeeds; the autosave PUT carries only AGENTS.md; the browser sent exactly these four draft writes',
      'the public draft read and the PostgreSQL draft row hold only AGENTS.md at the next revision',
      'PostgreSQL holds twenty-one checkpoint rows for this author and context: the deleted seed is a cleared receipt and one live deletion checkpoint retains the pre-deletion files, so the store is back at twenty live rows',
    ],
  }),
}, async ({ browser, scopeActors, scopeProbe }, testInfo) => {
  test.setTimeout(480_000); // provisioning and 42 seed requests (120s), four UI_READY stages (240s), checks.
  const owner = scopeActors.ownerA;
  const name = `e2e-checkpoint-cap-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const read = async <T>(path: string, params?: Record<string, string | number>) => (await owner.api.get<{ result: T }>(path, params)).result;
  const post = async <T>(path: string, data: unknown, status: number) => {
    const response = await owner.api.request<{ result: T }>('post', path, { data, headers: { 'Idempotency-Key': randomUUID() } });
    expect(response.status, `seed ${path}: ${JSON.stringify(response.body)}`).toBe(status);
    return response.body.result;
  };
  // Prerequisites only: the cap is reached through the real routes, one distinct revision per checkpoint.
  const { context_id: id } = await post<{ context_id: string }>(API, { name, description: PURPOSE, tags: [], files: [agents] }, 201);
  const root = `${API}${id}/`;
  let draft = await read<Draft>(`${root}draft/`);
  const seeded: Checkpoint[] = [];
  for (let n = 1; n <= LIMIT; n++) {
    draft = (await owner.api.put<{ result: Draft }>(`${root}draft/`, { revision: draft.revision, base_version: draft.base_version,
      files: [agents, policy(`seed ${n}`)], description: PURPOSE, note: `Seed checkpoint ${n}` })).result;
    seeded.push((await post<{ checkpoint: Checkpoint }>(`${root}draft/checkpoints/`,
      { revision: draft.revision, expected_digest: draft.recovery_digest, reason: 'manual', suspend: false }, 200)).checkpoint);
  }
  const before = (await owner.api.put<{ result: Draft }>(`${root}draft/`, { revision: draft.revision, base_version: draft.base_version,
    files: [agents, policy('current work')], description: PURPOSE, note: 'Current work' })).result;
  const listedBefore = await read<CheckpointPage>(`${root}draft/checkpoints/`, { page_size: 100 });
  assertSeeded(seeded, listedBefore, before);
  expect(() => assertSeeded([...seeded.slice(1), seeded[1]], listedBefore, before)).toThrow();
  expect(() => assertSeeded(seeded, listedBefore, { ...before, recovery_digest: seeded[0].digest })).toThrow();
  await testInfo.attach('checkpoint-cap-seed', { contentType: 'application/json', body: JSON.stringify({ contextId: id,
    seeded: seeded.map(row => ({ id: row.id, draft_revision: row.draft_revision })), savedRevision: before.revision }) });

  const isCall = (method: string, tail: string) => (response: Response) => response.request().method() === method
    && new URL(response.url()).pathname.endsWith(`/contexts/${id}/draft/${tail}`);
  const target = seeded[0];
  const context = await scopeActors.openContext(browser, owner);
  const page = await context.newPage();
  page.setDefaultTimeout(UI_READY);
  // Every draft write the browser sends for this context, in order, with its status.
  const writes: string[] = [];
  const writePath = new RegExp(`/contexts/${id}/draft/((?:checkpoints/(?:[0-9a-f-]{36}/)?)?)$`);
  page.on('response', response => {
    const method = response.request().method();
    const match = writePath.exec(new URL(response.url()).pathname);
    if (match && ['POST', 'PUT', 'DELETE'].includes(method)) writes.push(`${method} draft/${match[1]} ${response.status()}`);
  });
  const tree = page.getByRole('tree', { name: 'Skill files' });
  const policyItem = tree.getByRole('treeitem', { name: 'policy.md', exact: true });
  const panel = page.getByRole('region', { name: 'Recovery checkpoints' });
  const rows = panel.getByRole('button', { name: /^Delete checkpoint r\d+ / });
  // Only the editor's own header Retry; page-level error states have their own Retry buttons.
  const retry = page.locator('[data-slot="editor-session"]').getByRole('button', { name: 'Retry', exact: true });
  const labels = async () => (await rows.evaluateAll(elements => elements.map(element => element.getAttribute('aria-label')))).sort();
  try {
    await test.step('open the context draft editor', async () => {
      await page.goto(`${UI}${id}/edit`);
      await expect(policyItem).toBeVisible({ timeout: UI_READY });
      await expect(panel).toHaveCount(0);
    }, { timeout: UI_READY });

    const refusal = await test.step('delete the supporting file and meet the checkpoint cap', async () => {
      await policyItem.click();
      await page.getByRole('group', { name: 'File actions' }).getByRole('button', { name: 'Delete file', exact: true }).click();
      const refused = page.waitForResponse(isCall('POST', 'checkpoints/'));
      await page.getByRole('dialog').getByRole('button', { name: 'Delete file', exact: true }).click();
      const response = await refused;
      await expect(panel.getByText(REFUSED, { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(panel.getByText(/this draft was not saved/)).toHaveCount(0);
      await expect(page.getByRole('status').filter({ hasText: "Couldn't save" })).toBeVisible();
      await expect(page.getByRole('alert').filter({ hasText: /^Deletion was not applied\. Preserve the latest edits and retry the recovery checkpoint\.$/ })).toBeVisible();
      await expect(policyItem).toBeVisible();
      await expect(rows).toHaveCount(LIMIT, { timeout: UI_READY });
      return response;
    }, { timeout: UI_READY });
    expect([refusal.status(), ((await refusal.json()) as { code: string }).code]).toEqual([429, 'context_rate_limited']);
    expect(refusal.request().postDataJSON()).toEqual({ revision: before.revision, expected_digest: before.recovery_digest, reason: 'deletion', suspend: false });
    const refusedKey = refusal.request().headers()['idempotency-key'];
    expect(refusedKey).toMatch(/^[0-9a-f-]{36}$/);
    const panelLabels = seeded.map(row => `Delete checkpoint r${row.draft_revision} manual`).sort();
    expect(await labels()).toEqual(panelLabels);
    const unchanged = await read<Draft>(`${root}draft/`);
    expect([unchanged.revision, unchanged.files]).toEqual([before.revision, before.files]);

    let deleteSeen = false;
    const [removal, refresh] = await test.step('delete the oldest checkpoint from the panel', async () => {
      await panel.getByRole('button', { name: `Delete checkpoint r${target.draft_revision} manual`, exact: true }).click();
      const removed = page.waitForResponse(response => {
        const hit = isCall('DELETE', `checkpoints/${target.id}/`)(response);
        if (hit) deleteSeen = true;
        return hit;
      });
      // The list read that follows the confirmed delete, not the panel's first read.
      const refreshed = page.waitForResponse(response => deleteSeen && isCall('GET', 'checkpoints/')(response));
      await page.getByRole('dialog').getByRole('button', { name: 'Delete checkpoint', exact: true }).click();
      const responses = [await removed, await refreshed] as const;
      await expect(panel.getByRole('status')).toHaveText('Checkpoint deleted. Retry when you are ready.');
      await expect(rows).toHaveCount(LIMIT - 1);
      return responses;
    }, { timeout: UI_READY });
    expect([removal.status(), refresh.status()]).toEqual([204, 200]);
    const refreshed = ((await refresh.json()) as { result: CheckpointPage }).result;
    assertRefreshed(refreshed, seeded, target.id);
    expect(() => assertRefreshed({ ...refreshed, results: refreshed.results.map(row => ({ ...row, payload_expired: false })) }, seeded, target.id)).toThrow();
    expect(await labels()).toEqual(panelLabels.filter(label => label !== `Delete checkpoint r${target.draft_revision} manual`));

    const [retried, save] = await test.step('retry the refused file deletion', async () => {
      await expect(retry).toBeEnabled();
      const checkpointed = page.waitForResponse(isCall('POST', 'checkpoints/'));
      const saved = page.waitForResponse(isCall('PUT', ''));
      await retry.click();
      const responses = [await checkpointed, await saved] as const;
      await expect(policyItem).toHaveCount(0);
      await expect(panel).toHaveCount(0);
      await expect(page.getByText(/Deletion was not applied/)).toHaveCount(0);
      await expect(page.getByRole('status').filter({ hasText: /^Saved$/ })).toBeVisible();
      return responses;
    }, { timeout: UI_READY });
    expect([retried.status(), save.status()]).toEqual([200, 200]);
    expect(retried.request().headers()['idempotency-key']).toBe(refusedKey);
    expect(retried.request().postDataJSON()).toEqual(refusal.request().postDataJSON());
    const deletion = ((await retried.json()) as { result: { checkpoint: Checkpoint } }).result.checkpoint;
    expect([deletion.reason, deletion.draft_revision, deletion.digest]).toEqual(['deletion', before.revision, before.recovery_digest]);
    expect((save.request().postDataJSON() as { files: File[] }).files).toEqual([agents]);
    expect(writes).toEqual([
      'POST draft/checkpoints/ 429',
      `DELETE draft/checkpoints/${target.id}/ 204`,
      'POST draft/checkpoints/ 200',
      'PUT draft/ 200',
    ]);

    const after = await read<Draft>(`${root}draft/`);
    const draftRows = await scopeProbe.pg<DraftRow>('SELECT d.revision::int AS revision, d.files FROM model_hub_hubskilldraft d JOIN model_hub_hubskill s ON s.id = d.skill_id WHERE d.skill_id = $1 AND d.user_id = $2 AND s.workspace_id = $3 AND d.discarded_at IS NULL', [id, owner.userId, owner.workspaceId]);
    assertSaved(after, draftRows, before.revision + 1);
    expect(() => assertSaved({ ...after, files: before.files }, draftRows, before.revision + 1)).toThrow();
    expect(() => assertSaved(after, [{ ...draftRows[0], revision: before.revision }], before.revision + 1)).toThrow();
    const store = await scopeProbe.pg<Row>("SELECT id::text AS id, owner_id::text AS owner_id, reason, draft_revision::int AS draft_revision, payload IS NULL AS cleared, payload->'files' AS files FROM model_hub_hubskilldraftcheckpoint WHERE skill_id = $1 AND workspace_id = $2 ORDER BY created_at, id", [id, owner.workspaceId]);
    assertStore(store, owner.userId, seeded, target.id, before);
    expect(() => assertStore(store.map(row => row.id === target.id ? { ...row, cleared: false } : row), owner.userId, seeded, target.id, before)).toThrow();
    const live = store.find(row => row.reason === 'deletion')!;
    expect(() => assertStore([...store, { ...live, id: randomUUID() }], owner.userId, seeded, target.id, before)).toThrow();
    expect(() => assertStore(store.map(row => row.reason === 'deletion' ? { ...row, files: [agents] } : row), owner.userId, seeded, target.id, before)).toThrow();
    await testInfo.attach('checkpoint-cap-state', { contentType: 'application/json', body: JSON.stringify({ contextId: id,
      deletedCheckpoint: target.id, deletionCheckpoint: deletion.id, writes, savedRevision: after.revision,
      store: store.map(({ id: rowId, reason, draft_revision, cleared }) => ({ id: rowId, reason, draft_revision, cleared })),
      fallibility: ['duplicate-seed-rejected', 'superseded-seed-rejected', 'uncleared-delete-rejected', 'retained-file-rejected', 'stale-revision-rejected', 'uncleared-receipt-rejected', 'second-deletion-copy-rejected', 'wrong-deletion-payload-rejected'],
      scope: 'synthetic fixture; one author and one context in a fresh organization' }) });
  } finally { await context.close(); }
});
