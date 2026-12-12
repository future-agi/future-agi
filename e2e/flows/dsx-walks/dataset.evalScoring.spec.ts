import { randomUUID } from 'node:crypto';
import type { Page } from '@playwright/test';
import { test, expect, type ScopeActor } from '../../lib/scope-actors';
import { flowAnnotation } from '../../lib/flow-meta';

// Acceptance evidence must come from the first attempt, not a retried walk.
test.describe.configure({ retries: 0 });

// This is the inline Scoring section, NOT EVAL-E2E-017's Edit mapping & config
// slider. The candidate must claim dataset.evalScoring; never override launch
// state here. All seeds and writes use served APIs and every binding has run:false.
const dp = (id: string, action: string) => `/model-hub/develops/${id}/${action}/`;
const tp = (id: string, action: string) => `/model-hub/eval-templates/${id}/${action}/`;
const MODEL = 'gpt-4o-mini';
const UI_READY = 60_000;
type Envelope<T> = { result: T };
type Config = Record<string, unknown> & {
  config?: Record<string, unknown>; run_config?: Record<string, unknown>;
};
type Binding = {
  id: string; name: string; config: Config; pinned_version_id: string | null;
  pass_threshold: number; error_localizer: boolean; is_experiment_default: boolean;
};
type Version = { id: string; version_number: number; is_default: boolean };
type Tenant = {
  actor: ScopeActor; name: string; datasetId: string; templateId: string;
  rowId: string; columnId: string; binding: Binding; versions: Version[];
};
type Stored = {
  id: string; config: Config; pinned_version_id: string | null;
  organization_id: string; workspace_id: string; model: string;
  error_localizer: boolean; status: string; is_experiment_default: boolean;
};

test('@DSX-WALK-EVAL-92: Save an inline dataset pass threshold, reopen it, and refuse another organization.', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DSX-WALK-EVAL-92', area: 'dsx-walks',
    userGoal: 'Change a saved dataset evaluation’s pass threshold in its inline Scoring section without changing its version or another organization’s data.',
    steps: [
      'seed a minted dataset, input row, score template with two versions and a pinned saved evaluation in each of two organizations through APIs; attach all seeded identities',
      'from each dataset page open More actions, Evaluate, expand the saved row and inspect the inline Scoring controls',
      'reject invalid thresholds locally, save a valid threshold, and wait for the exact readback-confirmed success message',
      'reload and reopen the same inline editor; the saved threshold persists and unchanged Save is disabled',
      'try each organization’s list and scoring write as the other actor, including a foreign binding addressed through the caller’s own dataset',
    ],
    backendChecks: [
      'the UI sends the stored config, pin, error-localizer flag, run:false and the new top-level pass_threshold to edit_and_run_user_eval with the actor’s organization/workspace headers',
      'get_evals_list reports the saved threshold; PostgreSQL stores it under config.run_config while every other binding field, dataset column and template version is preserved',
      'each foreign read and write is exactly 404 without private names or ids, and PostgreSQL snapshots of both tenants stay unchanged',
    ],
  }),
}, async ({ browser, scopeActors: scopes, scopeProbe: probe }, testInfo) => {
  test.setTimeout(1_200_000);
  const suffix = `${testInfo.workerIndex}-${randomUUID().slice(0, 8)}`;
  const ui = expect.configure({ timeout: UI_READY });
  const attach = (name: string, value: unknown) => testInfo.attach(name, {
    contentType: 'application/json', body: JSON.stringify(value),
  });
  const call = async <T,>(actor: ScopeActor, method: string, path: string, body?: unknown,
    params?: Record<string, string | number>): Promise<T> => {
    const response = await scopes.send<T>(actor, method, path, body, params);
    expect(response.status, `${method} ${path}`).toBe(200);
    return response.body;
  };
  const list = async (actor: ScopeActor, datasetId: string) =>
    (await call<Envelope<{ evals: Binding[] }>>(actor, 'GET', dp(datasetId, 'get_evals_list'),
      undefined, { eval_type: 'user' })).result.evals;

  async function seed(actor: ScopeActor, label: string): Promise<Tenant> {
    const name = `walk_scoring_${label}_${suffix}`;
    const created = await call<Envelope<{ dataset_id: string }>>(actor, 'POST',
      '/model-hub/develops/create-empty-dataset/', { new_dataset_name: name });
    const datasetId = created.result.dataset_id;
    await attach(`${label}-dataset`, { datasetId, name, organizationId: actor.organizationId,
      workspaceId: actor.workspaceId });
    await call(actor, 'POST', dp(datasetId, 'add_static_column'), {
      new_column_name: 'output', column_type: 'text',
    });
    const rowId = randomUUID();
    await call(actor, 'POST', dp(datasetId, 'add_rows'), {
      rows: [{ id: rowId, cells: [{ column_name: 'output', value: `Synthetic reply ${label}` }] }],
    });
    const columns = await probe.pg<{ id: string }>(
      "SELECT id FROM model_hub_column WHERE dataset_id=$1 AND name='output' AND NOT deleted", [datasetId]);
    expect(columns).toHaveLength(1);
    const columnId = columns[0].id;
    const cells = await probe.pg<{ id: string }>(
      'SELECT id FROM model_hub_cell WHERE dataset_id=$1 AND row_id=$2 AND NOT deleted', [datasetId, rowId]);
    expect(cells).toHaveLength(1);
    await attach(`${label}-input`, { datasetId, rowId, columnId, cellIds: cells.map(cell => cell.id) });
    const template = await call<Envelope<{ id: string }>>(actor, 'POST',
      '/model-hub/eval-templates/create-v2/', {
        name, eval_type: 'llm', model: MODEL, output_type: 'percentage', pass_threshold: 0.5,
        instructions: 'Score from 0 to 1 how polite this reply is: {{output}}',
        check_internet: false, error_localizer_enabled: false,
      });
    const templateId = template.result.id;
    await attach(`${label}-template`, { templateId });
    await call(actor, 'PUT', tp(templateId, 'update'), {
      instructions: 'Score from 0 to 1 how polite and complete this reply is: {{output}}',
    });
    await call(actor, 'POST', tp(templateId, 'versions/create'), {});
    const versions = (await call<Envelope<{ versions: Version[] }>>(actor, 'GET',
      tp(templateId, 'versions'))).result.versions.sort((a, b) => a.version_number - b.version_number);
    expect(versions.map(v => [v.version_number, v.is_default])).toEqual([[1, false], [2, true]]);
    await attach(`${label}-versions`, { templateId, versions });
    await call(actor, 'POST', dp(datasetId, 'add_user_eval'), {
      name, template_id: templateId, model: MODEL, run: false, pinned_version_id: versions[0].id,
      error_localizer: false,
      config: { mapping: { output: columnId }, config: {}, reason_column: false,
        description: `Keep these synthetic notes ${label}`, run_config: { pass_threshold: 0.5 } },
    });
    const bindings = await list(actor, datasetId);
    expect(bindings).toHaveLength(1);
    expect(bindings[0]).toMatchObject({ name, pinned_version_id: versions[0].id,
      pass_threshold: 0.5, is_experiment_default: false, error_localizer: false });
    await attach(`${label}-binding`, { datasetId, bindingId: bindings[0].id });
    return { actor, name, datasetId, templateId, rowId, columnId, binding: bindings[0], versions };
  }

  const a = await seed(scopes.ownerA, 'a');
  const b = await seed(scopes.ownerB, 'b');
  const stored = async (t: Tenant) => {
    const rows = await probe.pg<Stored>(
      `SELECT id,config,pinned_version_id,organization_id,workspace_id,model,error_localizer,status,is_experiment_default
       FROM model_hub_userevalmetric WHERE dataset_id=$1 AND NOT deleted`, [t.datasetId]);
    expect(rows).toHaveLength(1);
    expect(rows[0]).toMatchObject({ id: t.binding.id, organization_id: t.actor.organizationId,
      workspace_id: t.actor.workspaceId, pinned_version_id: t.versions[0].id });
    return rows[0];
  };
  const unchangedState = async (t: Tenant) => ({
    columns: await probe.pg(
      'SELECT id,name,source,source_id,data_type FROM model_hub_column WHERE dataset_id=$1 AND NOT deleted ORDER BY id', [t.datasetId]),
    dataset: await probe.pg('SELECT column_order FROM model_hub_dataset WHERE id=$1', [t.datasetId]),
    versions: await probe.pg(
      'SELECT id,version_number,is_default FROM model_hub_eval_template_version WHERE eval_template_id=$1 AND NOT deleted ORDER BY version_number', [t.templateId]),
    template: await probe.pg('SELECT config,pass_threshold FROM model_hub_evaltemplate WHERE id=$1', [t.templateId]),
  });
  const row = (page: Page, t: Tenant) => page.getByTestId('saved-eval-row').filter({ visible: true })
    .filter({ has: page.getByText(t.name, { exact: true }) });
  async function openScoring(page: Page, t: Tenant) {
    await page.goto(`/dashboard/develop/${t.datasetId}?tab=data`, { waitUntil: 'domcontentloaded' });
    const more = page.locator('[data-action-bar="grid"]')
      .getByRole('button', { name: 'More actions', exact: true });
    // Wait for the rendered toolbar, then enter once. Its open menu updates
    // as dataset/access data arrives; never close and replay the entry clicks.
    await ui(more).toBeVisible();
    await ui(more).toBeEnabled();
    await more.click();
    const evaluate = page.getByRole('menuitem', { name: /^Evaluate(?! guide)/ });
    await ui(evaluate).toBeVisible();
    await ui(evaluate).toBeEnabled();
    await evaluate.click();
    await ui(page.getByTestId('saved-eval-row').filter({ visible: true })).toHaveCount(1);
    // The collapsed Details section also mounts the template's identical name.
    const rowName = row(page, t).getByText(t.name, { exact: true }).filter({ visible: true });
    await ui(rowName).toHaveCount(1);
    await rowName.click();
    // The output-type chip also reads Scoring; the section heading comes first.
    await ui(row(page, t).getByText('Scoring', { exact: true }).first()).toBeVisible();
    await ui(row(page, t).getByRole('textbox', { name: 'Pass threshold', exact: true })).toBeVisible();
  }

  for (const [t, other, next] of [[a, b, 0.8], [b, a, 0.6]] as const) {
    const before = await stored(t);
    const surroundingBefore = await unchangedState(t);
    const context = await scopes.openContext(browser, t.actor);
    // Use the existing loopback-only browser guard; no API response is mocked.
    const { lockToLoopback } = await import('../evals/editor-proof/browser-guard');
    await lockToLoopback(context, testInfo.outputPath(`browser-network-${t.name}`));
    const page = await context.newPage();
    page.setDefaultTimeout(UI_READY);
    try {
      await openScoring(page, t);
      await expect(page.getByTestId('saved-eval-row').filter({ visible: true })
        .filter({ has: page.getByText(other.name, { exact: true }) })).toHaveCount(0);
      const input = row(page, t).getByRole('textbox', { name: 'Pass threshold', exact: true });
      const save = row(page, t).getByRole('button', { name: 'Save', exact: true });
      await expect(input).toHaveValue('0.5');
      await expect(save).toBeDisabled();
      for (const direction of ['↑ Higher is better', '↓ Lower is better']) {
        const button = row(page, t).getByRole('button', { name: direction, exact: true });
        await expect(button).toBeDisabled();
        await expect(button).toHaveAccessibleDescription('Not available in this release');
      }
      await expect(row(page, t).getByRole('button', { name: '↑ Higher is better', exact: true }))
        .toHaveAttribute('aria-pressed', 'true');
      for (const invalid of ['', '-0.1', '1.1']) {
        await input.fill(invalid);
        await expect(row(page, t).getByText('Between 0 and 1', { exact: true })).toBeVisible();
        await expect(save).toBeDisabled();
      }
      expect(await stored(t)).toEqual(before);
      await input.fill(String(next));
      await expect(save).toBeEnabled();
      const path = dp(t.datasetId, `edit_and_run_user_eval/${t.binding.id}`);
      const pending = page.waitForResponse(r => new URL(r.url()).pathname === path && r.request().method() === 'POST');
      await save.click();
      const response = await pending;
      expect(response.status()).toBe(200);
      expect(response.request().headers()['x-organization-id']).toBe(t.actor.organizationId);
      expect(response.request().headers()['x-workspace-id']).toBe(t.actor.workspaceId);
      expect(response.request().postDataJSON()).toEqual({
        config: t.binding.config, pinned_version_id: t.versions[0].id, error_localizer: false,
        save_as_template: false, run: false, pass_threshold: next,
      });
      await ui(page.getByText(`${t.name}: pass threshold saved (Pass ≥ ${next.toFixed(2)})`, { exact: true })).toBeVisible();
      const listed = await list(t.actor, t.datasetId);
      expect(listed).toHaveLength(1);
      expect(listed[0]).toMatchObject({ id: t.binding.id, pass_threshold: next, pinned_version_id: t.versions[0].id });
      const after = await stored(t);
      const expectedConfig: Config = { ...before.config,
        run_config: { ...before.config.run_config, pass_threshold: next } };
      // Older saved configs can carry a second copy; both must agree after Save.
      if (Object.hasOwn(expectedConfig, 'pass_threshold')) expectedConfig.pass_threshold = next;
      if (expectedConfig.config && Object.hasOwn(expectedConfig.config, 'pass_threshold'))
        expectedConfig.config = { ...expectedConfig.config, pass_threshold: next };
      expect(after).toEqual({ ...before, config: expectedConfig });
      expect(await unchangedState(t)).toEqual(surroundingBefore);
      await attach(`saved-${t.name}`, { bindingId: t.binding.id, threshold: next, stored: after });

      await openScoring(page, t);
      await expect(input).toHaveValue(String(next));
      await expect(save).toBeDisabled();
      expect(await stored(t)).toEqual(after);
    } finally {
      await context.close();
    }
  }

  const beforeA = { binding: await stored(a), surrounding: await unchangedState(a) };
  const beforeB = { binding: await stored(b), surrounding: await unchangedState(b) };
  for (const [caller, foreign] of [[a, b], [b, a]] as const) {
    const body = { config: foreign.binding.config, pinned_version_id: foreign.versions[0].id,
      error_localizer: false, save_as_template: false, run: false, pass_threshold: 0.1 };
    const refusals = {
      list: await scopes.send(caller.actor, 'GET', dp(foreign.datasetId, 'get_evals_list'), undefined, { eval_type: 'user' }),
      foreignDataset: await scopes.send(caller.actor, 'POST',
        dp(foreign.datasetId, `edit_and_run_user_eval/${foreign.binding.id}`), body),
      ownDatasetForeignBinding: await scopes.send(caller.actor, 'POST',
        dp(caller.datasetId, `edit_and_run_user_eval/${foreign.binding.id}`), body),
    };
    for (const [kind, response] of Object.entries(refusals)) {
      expect(response.status, kind).toBe(404);
      const text = JSON.stringify(response.body);
      for (const privateValue of [foreign.name, foreign.binding.id, foreign.templateId, ...foreign.versions.map(v => v.id)])
        expect(text).not.toContain(privateValue);
    }
    await attach(`refusals-${caller.name}`, Object.fromEntries(Object.entries(refusals).map(([kind, response]) => [kind, response.status])));
  }
  expect({ binding: await stored(a), surrounding: await unchangedState(a) }).toEqual(beforeA);
  expect({ binding: await stored(b), surrounding: await unchangedState(b) }).toEqual(beforeB);
  await attach('tenant-receipts', scopes.receipts);
});
