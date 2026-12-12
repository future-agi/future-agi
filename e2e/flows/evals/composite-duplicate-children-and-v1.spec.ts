import type { Page } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { E2E } from '../../lib/env';

// The children's judge runs inside the backend/worker container, so it must reach the gateway over
// the compose network. Address, key and model as in flows/evals/composite-version-set-default.spec.ts.
const GATEWAY_INTERNAL_URL = 'http://agentcc-gateway:8080/v1';
const GATEWAY_INTERNAL_KEY = E2E.gatewayInternalKey;
const JUDGE_MODEL = 'gpt-4o-mini';

// Routes pinned from frontend/src/utils/axios.js and futureagi/model_hub/urls.py.
const CUSTOM_MODELS_CREATE = '/model-hub/custom_models/create/';
const TEMPLATES_CREATE = '/model-hub/eval-templates/create-v2/';
const COMPOSITE_CREATE = '/model-hub/eval-templates/create-composite/';
const TEMPLATES_LIST = '/model-hub/eval-templates/list/';
const DUPLICATE_TEMPLATE = '/model-hub/duplicate-eval-template/';
const templatePath = (id: string, rest: string) => `/model-hub/eval-templates/${id}/${rest}`;

// One browser action's first-paint budget (README "UI_READY").
const UI_READY = 60_000;

interface Created { result: { id: string } }
interface DuplicateResult { status: boolean; result: { eval_template_id: string; message: string } }
interface LinkRow { child_id: string; order: number; weight: number; pinned_version_id: string | null }
interface VersionRow { id: string; version_number: number; is_default: boolean; criteria: string; child_count: number }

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

test('EVAL-E2E-026: duplicating a V2 composite clones its children, pins and weights into a V1 copy and resets version state', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'EVAL-E2E-026',
    area: 'evals',
    userGoal:
      'A developer duplicates a V2 composite evaluator from its detail page and lands on a working V1 copy carrying both member evaluators, their weights and pinned version, with no stale V2 badge or version banner before or after reload.',
    steps: [
      'seed a mock-backed judge model, two Pass/Fail child evaluators (the first with V1 and V2), and a composite whose V2 default includes both children with weights 2 and 3 and the first child pinned to its V2',
      'sign in through the page, click Evals, search for the seeded composite and open it: header shows V2, description shows V2\'s description, and both children show their V2 weights and pin',
      'open the 3-dot More actions menu and click Duplicate: the page navigates to the cloned composite, header badge resets immediately to V1 with no V2 badge or non-default viewing banner, both children keep their weights and pin, and the Versions tab shows only V1 as Default',
      'reload the cloned composite detail page and confirm V1 badge, description, both children, weights, pin and single Default V1 version persist',
    ],
    backendChecks: [
      'POST /model-hub/duplicate-eval-template/ returns 200 with a new eval_template_id distinct from the source composite',
      'Postgres model_hub_composite_eval_child (joined to its parent for the organization) has both cloned live links in order with weights 2 and 3 and the first child pinned to its V2',
      'Postgres model_hub_eval_template_version has exactly one default V1 row on the clone whose criteria matches V2\'s description and whose config_snapshot records both children',
      'the source composite retains its original two versions (V1, V2 default) and live child links untouched',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // Seed + sign-in + detail open + duplicate + reload (4 x UI_READY 60 s + PG/seed headroom): 360 s.
  test.setTimeout(360_000);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const child1Name = `e2e-cd-tone-${suffix}`;
  const child2Name = `e2e-cd-acc-${suffix}`;
  const compositeName = `e2e-cd-${suffix}`;
  const v1Desc = `e2e-cd-v1-${suffix}`;
  const v2Desc = `e2e-cd-v2-${suffix}`;

  const links = (compositeId: string) => probe.pg<LinkRow>(
    `SELECT c.child_id::text AS child_id, c."order", c.weight, c.pinned_version_id::text AS pinned_version_id
       FROM model_hub_composite_eval_child c
       JOIN model_hub_evaltemplate p ON p.id = c.parent_id
      WHERE c.parent_id = $1 AND p.organization_id = $2 AND c.deleted = false
      ORDER BY c."order"`,
    [compositeId, actor.organizationId],
  );
  const versions = (templateId: string) => probe.pg<VersionRow>(
    `SELECT id::text AS id,
            version_number,
            is_default,
            criteria,
            COALESCE(jsonb_array_length(config_snapshot->'children'), 0)::int AS child_count
       FROM model_hub_eval_template_version
      WHERE eval_template_id = $1 AND organization_id = $2 AND deleted = false
      ORDER BY version_number`,
    [templateId, actor.organizationId],
  );
  const linkTuples = async (compositeId: string) => (await links(compositeId))
    .map(l => [l.order, l.child_id, Number(l.weight), l.pinned_version_id]);

  const seeded = await test.step('seed a judge model, two children and a V2 composite', async () => {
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
      {
        name,
        eval_type: 'llm',
        instructions: passFailPrompt(marker),
        model: JUDGE_MODEL,
        output_type: 'pass_fail',
        pass_threshold: 0.5,
      },
    )).result.id;

    const child1Id = await createChild(child1Name, `${child1Name}-v1`);
    await actor.api.put(templatePath(child1Id, 'update/'), {
      instructions: passFailPrompt(`${child1Name}-v2`),
    });
    const child2Id = await createChild(child2Name, child2Name);
    const child1Versions = await versions(child1Id);
    expect(child1Versions.map(v => v.version_number)).toEqual([1, 2]);
    const [child1V1Id, child1V2Id] = child1Versions.map(v => v.id);

    const sourceId = (await actor.api.post<Created>(COMPOSITE_CREATE, {
      name: compositeName,
      description: v1Desc,
      child_template_ids: [child1Id, child2Id],
      aggregation_enabled: true,
      aggregation_function: 'weighted_avg',
      child_weights: { [child1Id]: 1, [child2Id]: 1 },
      child_pinned_versions: { [child1Id]: child1V1Id, [child2Id]: null },
    })).result.id;

    await actor.api.patch(templatePath(sourceId, 'composite/'), {
      description: v2Desc,
      child_template_ids: [child1Id, child2Id],
      child_weights: { [child1Id]: 2, [child2Id]: 3 },
      child_pinned_versions: { [child1Id]: child1V2Id, [child2Id]: null },
    });

    expect(await linkTuples(sourceId)).toEqual([
      [0, child1Id, 2, child1V2Id],
      [1, child2Id, 3, null],
    ]);
    const sourceVersions = await versions(sourceId);
    expect(sourceVersions.map(v => [v.version_number, v.is_default])).toEqual([[1, false], [2, true]]);

    const fixture = {
      sourceId, child1Id, child2Id, child1V1Id, child1V2Id,
      compositeName, child1Name, child2Name, organizationId: actor.organizationId,
    };
    await testInfo.attach('fixture.json', { contentType: 'application/json', body: JSON.stringify(fixture) });
    return fixture;
  });

  const { sourceId, child1Id, child2Id, child1V2Id } = seeded;
  const description = page.getByPlaceholder('Describe what this composite evaluates');
  const versionsTab = page.getByRole('button', { name: 'Versions', exact: true });
  const moreActions = page.getByRole('button', { name: 'More actions', exact: true });
  const viewingBanner = page.getByText(/Edit and save to create a new version\./);
  const headerMeta = page
    .locator('div')
    .filter({ has: page.getByText('Evals List', { exact: true }) })
    .filter({ hasNot: page.getByRole('tab', { name: 'Eval Details' }) })
    .filter({ hasNot: moreActions })
    .last();

  await test.step('sign in, open the V2 composite from Evals, and verify V2 state', async () => {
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
    await expect(page).toHaveURL(new RegExp(`/dashboard/evaluations/${sourceId}\\?(.*&)?v=2(&|$)`), { timeout: UI_READY });

    await expect(headerMeta.getByText('V2', { exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(description).toHaveValue(v2Desc, { timeout: UI_READY });
    const card1 = childCard(page, child1Name, [child2Name]);
    const card2 = childCard(page, child2Name, [child1Name]);
    await expect(card1.getByText('llm · recorded v2', { exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(card1.getByLabel('Weight')).toHaveValue('2', { timeout: UI_READY });
    await expect(card2.getByLabel('Weight')).toHaveValue('3', { timeout: UI_READY });
  });

  const cloneId = await test.step('duplicate from the 3-dot menu and confirm V1 clone renders immediately with DB parity', async () => {
    await moreActions.click();
    const duplicateItem = page.getByRole('menuitem').filter({ hasText: 'Duplicate' });
    await expect(duplicateItem).toBeVisible({ timeout: UI_READY });

    const duplicated = page.waitForResponse(
      r => new URL(r.url()).pathname === DUPLICATE_TEMPLATE && r.request().method() === 'POST',
      { timeout: UI_READY },
    );
    const cloneCompositeLoaded = page.waitForResponse(
      r => {
        const pathname = new URL(r.url()).pathname;
        return r.request().method() === 'GET'
          && pathname.startsWith('/model-hub/eval-templates/')
          && pathname.endsWith('/composite/')
          && pathname !== templatePath(sourceId, 'composite/')
          && r.status() === 200;
      },
      { timeout: UI_READY },
    );
    await duplicateItem.click();
    const response = await duplicated;
    const body = await response.json() as DuplicateResult;
    await testInfo.attach('duplicate-response.json', {
      contentType: 'application/json',
      body: JSON.stringify({ status: response.status(), body }),
    });
    expect(response.status(), JSON.stringify(body)).toBe(200);
    const newId = body.result.eval_template_id;
    expect(newId).toBeTruthy();
    expect(newId).not.toBe(sourceId);

    await expect(page).toHaveURL(new RegExp(`/dashboard/evaluations/${newId}(?:\\?.*)?$`), { timeout: UI_READY });
    await expect(page).not.toHaveURL(/[?&]v=2(&|$)/, { timeout: UI_READY });
    const cloneCompResponse = await cloneCompositeLoaded;
    expect(new URL(cloneCompResponse.url()).pathname).toBe(templatePath(newId, 'composite/'));

    await expect(headerMeta.getByText('V1', { exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(headerMeta.getByText('V2', { exact: true })).toHaveCount(0, { timeout: UI_READY });
    await expect(viewingBanner).toHaveCount(0, { timeout: UI_READY });
    await expect(description).toHaveValue(v2Desc, { timeout: UI_READY });

    const card1 = childCard(page, child1Name, [child2Name]);
    const card2 = childCard(page, child2Name, [child1Name]);
    await expect(card1.getByText('llm · recorded v2', { exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(card1.getByLabel('Weight')).toHaveValue('2', { timeout: UI_READY });
    await expect(card2.getByLabel('Weight')).toHaveValue('3', { timeout: UI_READY });

    await versionsTab.click();
    const cloneV1Row = versionRow(page, 'V1', ['V2']);
    await expect(cloneV1Row.getByText('Default', { exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(versionRow(page, 'V2', ['V1'])).toHaveCount(0, { timeout: UI_READY });

    // Postgres proof: clone has both live links (weights + pin) and default V1 with snapshot; source untouched.
    expect(await linkTuples(newId)).toEqual([
      [0, child1Id, 2, child1V2Id],
      [1, child2Id, 3, null],
    ]);
    const cloneVersions = await versions(newId);
    expect(cloneVersions.map(v => [v.version_number, v.is_default, v.criteria, v.child_count])).toEqual([
      [1, true, v2Desc, 2],
    ]);
    expect(await linkTuples(sourceId)).toEqual([
      [0, child1Id, 2, child1V2Id],
      [1, child2Id, 3, null],
    ]);
    expect((await versions(sourceId)).map(v => [v.version_number, v.is_default])).toEqual([
      [1, false],
      [2, true],
    ]);
    return newId;
  });

  await test.step('reload the clone and confirm V1 badge, children, weights and pin persist', async () => {
    await page.reload({ waitUntil: 'domcontentloaded' });
    await expect(page).toHaveURL(new RegExp(`/dashboard/evaluations/${cloneId}(?:\\?.*)?$`), { timeout: UI_READY });
    await expect(headerMeta.getByText('V1', { exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(headerMeta.getByText('V2', { exact: true })).toHaveCount(0, { timeout: UI_READY });
    await expect(viewingBanner).toHaveCount(0, { timeout: UI_READY });
    await expect(description).toHaveValue(v2Desc, { timeout: UI_READY });

    const card1 = childCard(page, child1Name, [child2Name]);
    const card2 = childCard(page, child2Name, [child1Name]);
    await expect(card1.getByText('llm · recorded v2', { exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(card1.getByLabel('Weight')).toHaveValue('2', { timeout: UI_READY });
    await expect(card2.getByLabel('Weight')).toHaveValue('3', { timeout: UI_READY });

    await versionsTab.click();
    const cloneV1Row = versionRow(page, 'V1', ['V2']);
    await expect(cloneV1Row.getByText('Default', { exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(versionRow(page, 'V2', ['V1'])).toHaveCount(0, { timeout: UI_READY });
  });
});
