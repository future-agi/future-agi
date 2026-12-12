import type { Page, Request } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';
import { E2E } from '../../lib/env';

// The children's judge runs inside the backend/worker container, so it must reach the gateway over
// the compose network. Address, key and model as in flows/evals/working-copy-no-edit-test.spec.ts.
const GATEWAY_INTERNAL_URL = 'http://agentcc-gateway:8080/v1';
const GATEWAY_INTERNAL_KEY = E2E.gatewayInternalKey;
const JUDGE_MODEL = 'gpt-4o-mini';

// Routes pinned from frontend/src/utils/axios.js and futureagi/model_hub/urls.py. Wire bodies:
// EvalTemplateCreateV2RequestSerializer (create-v2), EvalTemplateUpdateV2RequestSerializer (update),
// CompositeEvalCreateRequestSerializer (create-composite) and CompositeEvalUpdateRequestSerializer
// (PATCH composite/), all in futureagi/model_hub/serializers/contracts.py.
const CUSTOM_MODELS_CREATE = '/model-hub/custom_models/create/';
const TEMPLATES_CREATE = '/model-hub/eval-templates/create-v2/';
const COMPOSITE_CREATE = '/model-hub/eval-templates/create-composite/';
const TEMPLATES_LIST = '/model-hub/eval-templates/list/';
const templatePath = (id: string, rest: string) => `/model-hub/eval-templates/${id}/${rest}`;

// One browser action's first-paint budget (README "UI_READY").
const UI_READY = 60_000;

// Harness gaps (references/harness-gaps.md): none needed. One user in its own organization, the
// mock LLM's echo, no upload, no second service.

interface Created { result: { id: string } }
interface PatchResult { status: boolean; result: { version_number: number } }
interface ExecuteResult { status: boolean; result: { completed_children: number } }
interface LinkRow { child_id: string; weight: number; pinned_version_id: string | null }
interface VersionRow { id: string; version_number: number; is_default: boolean }

// The mock LLM echoes the last user message, so a prompt that asks for this exact JSON comes back
// as a Pass/Fail verdict naming the marker (custom_prompt_evaluator/evaluator.py reads `result`
// and `explanation`).
const passFailPrompt = (marker: string) =>
  `Reply with exactly this JSON: {"result": "Pass", "explanation": "${marker} saw {{input}}"}`;

// CompositeDetailPanel.jsx renders each child as a plain box with no role or test id: the box that
// holds this child's name and a Weight field, and no other child's name, is that child's card.
function childCard(page: Page, name: string, others: string[]) {
  let card = page.locator('div')
    .filter({ has: page.getByText(name, { exact: true }) })
    .filter({ has: page.getByLabel('Weight') });
  for (const other of others) card = card.filter({ hasNot: page.getByText(other, { exact: true }) });
  return card.last();
}

// TestPlayground.jsx renders each version as a plain box: the one holding this V<n>, an Actions
// button, and no other version's label, is that version's row.
function versionRow(page: Page, label: string, others: string[]) {
  let row = page.locator('div')
    .filter({ has: page.getByText(label, { exact: true }) })
    .filter({ has: page.getByRole('button', { name: 'Actions' }) });
  for (const other of others) row = row.filter({ hasNot: page.getByText(other, { exact: true }) });
  return row.last();
}

test('EVAL-E2E-024: Set as Default on a composite version puts its evaluators back, and Run Composite saves only an edit', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'EVAL-E2E-024',
    area: 'evals',
    userGoal:
      'A developer sets an older version of a composite evaluator as default and gets that version\'s child evaluators, pins and weights back; an unedited Run Composite makes no new version, and after an edited Run or a Save the page goes on letting them run.',
    steps: [
      'seed a mock-backed judge model, two Pass/Fail children (the first with versions V1 and V2), a composite whose V1 pins the first child to its V1 with weight 2 and has the second child with weight 1, and a V2 (by the API) that keeps only the first child, pinned to its V2 with weight 3',
      'sign in through the page, click Evals, search for the composite and open it: it shows V2 (the first child pinned to v2, weight 3, no second child)',
      'on the Versions tab, open V1\'s Actions menu and click Set as Default: V1 is the default and the form shows the first child pinned to v1 with weight 2 and the second child back with weight 1',
      'on the Test Evaluation tab, type a custom input and click Run Composite without editing: both children complete',
      'edit the description and click Run Composite again: both children complete and the page stops viewing V1',
      'on the Versions tab, click V3 to view it, edit the description and click Save Changes: the page stops viewing V3 and Run Composite stays enabled',
    ],
    backendChecks: [
      'Postgres model_hub_composite_eval_child (joined to its parent for the organization) after Set as Default: the first child with weight 2 pinned to its V1, and the second child back with weight 1 and no pin; the composite\'s description is V1\'s',
      'an unedited Run Composite sends no PATCH to the composite, and Postgres still has 2 versions of it with V1 the default',
      'the PATCH an edited Run or a Save sends carries child_pinned_versions with the first child\'s V1 and null for the second, and Postgres keeps those links',
      'Postgres has 3 versions after the edited Run (V3 the default) and 4 after the Save (V4 the default)',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // Two composite runs (2 x POLL.EVAL_RESULT, 180 s) and 180 s for the seed, sign-in and the page's
  // waits (UI_READY each, normally seconds): 360 s, so a slow run fails on its own assertion.
  test.setTimeout(360_000);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const child1Name = `e2e-cv-tone-${suffix}`;
  const child2Name = `e2e-cv-acc-${suffix}`;
  const compositeName = `e2e-cv-${suffix}`;
  const v1Desc = `e2e-cv-v1-${suffix}`;
  const v2Desc = `e2e-cv-v2-${suffix}`;
  const v3Desc = `e2e-cv-v3-${suffix}`;
  const v4Desc = `e2e-cv-v4-${suffix}`;
  const sampleInput = `e2e-cv-input-${suffix}`;

  const links = (compositeId: string) => probe.pg<LinkRow>(
    `SELECT c.child_id::text AS child_id, c.weight, c.pinned_version_id::text AS pinned_version_id
       FROM model_hub_composite_eval_child c
       JOIN model_hub_evaltemplate p ON p.id = c.parent_id
      WHERE c.parent_id = $1 AND p.organization_id = $2 AND c.deleted = false
      ORDER BY c."order"`,
    [compositeId, actor.organizationId],
  );
  const versions = (templateId: string) => probe.pg<VersionRow>(
    `SELECT id::text AS id, version_number, is_default
       FROM model_hub_eval_template_version
      WHERE eval_template_id = $1 AND organization_id = $2 AND deleted = false
      ORDER BY version_number`,
    [templateId, actor.organizationId],
  );
  const linkTuples = async (compositeId: string) => (await links(compositeId))
    .map(l => [l.child_id, Number(l.weight), l.pinned_version_id]);
  const defaults = async (templateId: string) => (await versions(templateId))
    .map(v => [v.version_number, v.is_default]);

  const seeded = await test.step('seed a judge model, two children and a composite with V1 and V2', async () => {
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

    const createChild = async (name: string, marker: string) => (await actor.api.post<Created>(
      TEMPLATES_CREATE,
      { name, eval_type: 'llm', instructions: passFailPrompt(marker), model: JUDGE_MODEL,
        output_type: 'pass_fail', pass_threshold: 0.5 },
    )).result.id;
    const child1Id = await createChild(child1Name, `${child1Name}-v1`);
    // A change to the instructions is a graded change: the update saves the child's V2.
    await actor.api.put(templatePath(child1Id, 'update/'), {
      instructions: passFailPrompt(`${child1Name}-v2`),
    });
    const child2Id = await createChild(child2Name, child2Name);
    const child1Versions = await versions(child1Id);
    expect(child1Versions.map(v => v.version_number)).toEqual([1, 2]);
    const [child1V1Id, child1V2Id] = child1Versions.map(v => v.id);

    const compositeId = (await actor.api.post<Created>(COMPOSITE_CREATE, {
      name: compositeName,
      description: v1Desc,
      child_template_ids: [child1Id, child2Id],
      aggregation_enabled: true,
      aggregation_function: 'weighted_avg',
      child_weights: { [child1Id]: 2, [child2Id]: 1 },
      child_pinned_versions: { [child1Id]: child1V1Id, [child2Id]: null },
    })).result.id;
    // V2 differs from V1 in every part Set as Default puts back: the child set, the pin and the weight.
    await actor.api.patch(templatePath(compositeId, 'composite/'), {
      description: v2Desc,
      child_template_ids: [child1Id],
      child_weights: { [child1Id]: 3 },
      child_pinned_versions: { [child1Id]: child1V2Id },
    });

    expect(await linkTuples(compositeId)).toEqual([[child1Id, 3, child1V2Id]]);
    const compositeVersions = await versions(compositeId);
    expect(compositeVersions.map(v => [v.version_number, v.is_default])).toEqual([[1, false], [2, true]]);
    const fixture = {
      compositeId, child1Id, child2Id, child1V1Id, child1V2Id,
      compositeV1Id: compositeVersions[0].id, compositeName, child1Name, child2Name,
      organizationId: actor.organizationId,
    };
    await testInfo.attach('fixture.json', { contentType: 'application/json', body: JSON.stringify(fixture) });
    return fixture;
  });
  const { compositeId, child1Id, child2Id, child1V1Id, compositeV1Id } = seeded;
  const compositePath = templatePath(compositeId, 'composite/');
  const executePath = templatePath(compositeId, 'composite/execute/');
  const expectedPins = { [child1Id]: child1V1Id, [child2Id]: null };

  // Every PATCH to the composite, as the browser sends it.
  const patches: Request[] = [];
  page.on('request', r => {
    if (r.method() === 'PATCH' && new URL(r.url()).pathname === compositePath) patches.push(r);
  });
  const description = page.getByPlaceholder('Describe what this composite evaluates');
  const runComposite = page.getByRole('button', { name: 'Run Composite', exact: true });
  const saveChanges = page.getByRole('button', { name: 'Save Changes', exact: true });
  const versionsTab = page.getByRole('button', { name: 'Versions', exact: true });
  const testTab = page.getByRole('button', { name: 'Test Evaluation', exact: true });
  const viewingBanner = page.getByText(/Edit and save to create a new version\./);
  const viewingParam = /[?&]v=\d+/;

  await test.step('sign in, open the composite from Evals, and see V2', async () => {
    await signInThroughPage(page, actor);
    const evalsLink = page.getByRole('navigation').getByRole('link', { name: 'Evals', exact: true });
    await expect(evalsLink).toBeVisible({ timeout: UI_READY });
    await evalsLink.click();
    await expect(page).toHaveURL(/\/dashboard\/evaluations$/, { timeout: UI_READY });

    const search = page.getByPlaceholder('Search');
    await expect(search).toBeVisible({ timeout: UI_READY });
    const filtered = page.waitForResponse(
      r => new URL(r.url()).pathname === TEMPLATES_LIST && r.request().method() === 'POST'
        && (r.request().postData()?.includes(compositeName) ?? false) && r.status() === 200,
      { timeout: UI_READY },
    );
    await search.fill(compositeName);
    await filtered;
    const row = page.getByRole('row').filter({ hasText: compositeName });
    await expect(row).toHaveCount(1, { timeout: UI_READY });
    await row.getByText(compositeName, { exact: true }).click();
    await expect(page).toHaveURL(new RegExp(`/dashboard/evaluations/${compositeId}\\?(.*&)?v=2(&|$)`), { timeout: UI_READY });

    await expect(description).toHaveValue(v2Desc, { timeout: UI_READY });
    const card1 = childCard(page, child1Name, [child2Name]);
    await expect(card1.getByLabel('Weight')).toHaveCount(1, { timeout: UI_READY });
    await expect(card1.getByText('llm · recorded v2', { exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(card1.getByLabel('Weight')).toHaveValue('3', { timeout: UI_READY });
    await expect(page.getByText(child2Name, { exact: true })).toHaveCount(0, { timeout: UI_READY });
    await expect(runComposite).toBeEnabled({ timeout: UI_READY });
  });

  await test.step('set V1 as default from the Versions tab', async () => {
    await versionsTab.click();
    const v1Row = versionRow(page, 'V1', ['V2']);
    const v2Row = versionRow(page, 'V2', ['V1']);
    await expect(v1Row.getByRole('button', { name: 'Actions' })).toHaveCount(1, { timeout: UI_READY });
    await expect(v2Row.getByText('Default', { exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(v1Row.getByText('Default', { exact: true })).toHaveCount(0, { timeout: UI_READY });

    await v1Row.getByRole('button', { name: 'Actions' }).click();
    const setDefault = page.getByRole('menuitem', { name: /Set as Default/ });
    await expect(setDefault).toBeEnabled({ timeout: UI_READY });
    const answer = page.waitForResponse(
      r => new URL(r.url()).pathname === templatePath(compositeId, `versions/${compositeV1Id}/set-default/`)
        && r.request().method() === 'PUT',
      { timeout: UI_READY },
    );
    await setDefault.click();
    const response = await answer;
    await testInfo.attach('set-default-v1.json', {
      contentType: 'application/json',
      body: JSON.stringify({ status: response.status(), body: await response.json() }),
    });
    expect(response.status()).toBe(200);

    // The restore: the links are V1's again, the second child included (Postgres is this step's
    // proof; the form below could be filled from the snapshot alone).
    expect(await linkTuples(compositeId)).toEqual([[child1Id, 2, child1V1Id], [child2Id, 1, null]]);
    expect(await defaults(compositeId)).toEqual([[1, true], [2, false]]);
    expect(await probe.pg<{ description: string }>(
      'SELECT description FROM model_hub_evaltemplate WHERE id = $1 AND organization_id = $2',
      [compositeId, actor.organizationId],
    )).toEqual([{ description: v1Desc }]);

    await expect(v1Row.getByText('Default', { exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(page).toHaveURL(/[?&]v=1(&|$)/, { timeout: UI_READY });
    await expect(description).toHaveValue(v1Desc, { timeout: UI_READY });
    const card1 = childCard(page, child1Name, [child2Name]);
    const card2 = childCard(page, child2Name, [child1Name]);
    await expect(card1.getByText('llm · recorded v1', { exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(card1.getByLabel('Weight')).toHaveValue('2', { timeout: UI_READY });
    await expect(card2.getByLabel('Weight')).toHaveValue('1', { timeout: UI_READY });
    await expect(viewingBanner).toHaveCount(0, { timeout: UI_READY });
  });

  await test.step('run the composite without editing it: no save, no new version', async () => {
    await testTab.click();
    // The variable scaffold ("input") means CustomJsonInput has reconciled before its JSON is replaced.
    const editorView = page.locator('.monaco-editor .view-lines').first();
    await expect(editorView).toContainText('"input"', { timeout: UI_READY });
    await editorView.click();
    await page.keyboard.press('ControlOrMeta+a');
    await page.keyboard.press('Backspace');
    await page.keyboard.insertText(JSON.stringify({ input: sampleInput }));
    await expect(editorView).toContainText(sampleInput, { timeout: UI_READY });
    await expect(page.getByText('Invalid JSON', { exact: true })).toBeHidden({ timeout: UI_READY });

    await expect(saveChanges).toBeDisabled({ timeout: UI_READY });
    await expect(runComposite).toBeEnabled({ timeout: UI_READY });
    const executed = page.waitForResponse(
      r => new URL(r.url()).pathname === executePath && r.request().method() === 'POST',
      { timeout: POLL.EVAL_RESULT.timeout },
    );
    await runComposite.click();
    const response = await executed;
    const body = await response.json() as ExecuteResult;
    await testInfo.attach('execute-unedited.json', { contentType: 'application/json', body: JSON.stringify(body) });
    expect(response.status(), JSON.stringify(body)).toBe(200);
    expect(body.result.completed_children).toBe(2);
    await expect(page.getByText('2/2 completed', { exact: true })).toBeVisible({ timeout: UI_READY });

    expect(patches).toHaveLength(0);
    expect(await defaults(compositeId)).toEqual([[1, true], [2, false]]);
    expect(await linkTuples(compositeId)).toEqual([[child1Id, 2, child1V1Id], [child2Id, 1, null]]);
  });

  await test.step('edit the description and run again: saved once with the pins, and V1 is no longer viewed', async () => {
    await expect(page).toHaveURL(/[?&]v=1(&|$)/, { timeout: UI_READY });
    await description.fill(v3Desc);
    // The save reads the composite's detail again: the next step edits the form only after that.
    const detailRead = page.waitForResponse(
      r => new URL(r.url()).pathname === compositePath && r.request().method() === 'GET',
      { timeout: POLL.EVAL_RESULT.timeout },
    );
    const executed = page.waitForResponse(
      r => new URL(r.url()).pathname === executePath && r.request().method() === 'POST',
      { timeout: POLL.EVAL_RESULT.timeout },
    );
    await runComposite.click();
    const executeResponse = await executed;
    const executeBody = await executeResponse.json() as ExecuteResult;
    await testInfo.attach('execute-edited.json', { contentType: 'application/json', body: JSON.stringify(executeBody) });
    expect(executeResponse.status(), JSON.stringify(executeBody)).toBe(200);
    expect(executeBody.result.completed_children).toBe(2);

    expect(patches).toHaveLength(1);
    const patchResponse = await patches[0].response();
    const patchBody = await patchResponse?.json() as PatchResult;
    await testInfo.attach('patch-v3.json', {
      contentType: 'application/json',
      body: JSON.stringify({ sent: patches[0].postDataJSON(), body: patchBody }),
    });
    expect(patches[0].postDataJSON()).toMatchObject({
      description: v3Desc, child_pinned_versions: expectedPins,
    });
    expect(patchBody.result.version_number).toBe(3);

    // The save made V3 the default, so the page stops viewing V1 (its ?v= goes); without that, V1
    // would read as not the default once the list is read again, and Run Composite would be off.
    await expect(page).not.toHaveURL(viewingParam, { timeout: UI_READY });
    await detailRead;
    await versionsTab.click();
    await expect(versionRow(page, 'V3', ['V1', 'V2']).getByText('Default', { exact: true }))
      .toBeVisible({ timeout: UI_READY });
    await expect(viewingBanner).toHaveCount(0, { timeout: UI_READY });
    await expect(runComposite).toBeEnabled({ timeout: UI_READY });

    expect(await defaults(compositeId)).toEqual([[1, false], [2, false], [3, true]]);
    expect(await linkTuples(compositeId)).toEqual([[child1Id, 2, child1V1Id], [child2Id, 1, null]]);
  });

  await test.step('view V3, edit the description and save: V3 is no longer viewed and Run Composite stays on', async () => {
    await versionRow(page, 'V3', ['V1', 'V2']).getByText('V3', { exact: true }).click();
    await expect(page).toHaveURL(/[?&]v=3(&|$)/, { timeout: UI_READY });
    await expect(description).toHaveValue(v3Desc, { timeout: UI_READY });
    await description.fill(v4Desc);
    await expect(saveChanges).toBeEnabled({ timeout: UI_READY });
    await saveChanges.click();
    await expect(page.getByText('Composite evaluation saved — V4', { exact: true }))
      .toBeVisible({ timeout: UI_READY });

    expect(patches).toHaveLength(2);
    expect(patches[1].postDataJSON()).toMatchObject({
      description: v4Desc, child_pinned_versions: expectedPins,
    });

    await expect(page).not.toHaveURL(viewingParam, { timeout: UI_READY });
    await expect(versionRow(page, 'V4', ['V1', 'V2', 'V3']).getByText('Default', { exact: true }))
      .toBeVisible({ timeout: UI_READY });
    await expect(viewingBanner).toHaveCount(0, { timeout: UI_READY });
    await expect(runComposite).toBeEnabled({ timeout: UI_READY });
    await expect(saveChanges).toBeDisabled({ timeout: UI_READY });

    expect(await defaults(compositeId)).toEqual([[1, false], [2, false], [3, false], [4, true]]);
    expect(await linkTuples(compositeId)).toEqual([[child1Id, 2, child1V1Id], [child2Id, 1, null]]);
  });
});
