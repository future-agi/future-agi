import { randomUUID } from 'node:crypto';
import { request, type Locator, type Page } from '@playwright/test';
import { test, expect, type ScopeActor } from '../../lib/scope-actors';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { sendTrace } from '../../lib/otlp';
import { POLL } from '../../lib/state-probe';
import { MockUpstream } from '../../lib/upstream';

// The lead adds exp.results.traces to the launch claims in this candidate.
// No launch overrides, fixture responses, SQL seed writes, or direct component mounts.
// Native experiment setup follows experiments/pairwise-judge-fixture.ts;
// recorded-run/collector setup follows dsx-walks/dataset.sdkRunTraces.spec.ts.
const EXPERIMENTS = '/model-hub/experiments/v2/';
const RUNS = '/model-hub/experiment-runs/';
const tracesPath = (run: string) => `${RUNS}${run}/traces/`;
const UI_READY = 60_000;
type Envelope<T> = { status: boolean; result: T };
type Run = { id: string; label: string; experiment_id: string; dataset_version_id: string };
type CatalogRun = { run_id: string; label: string; name: string };
type Trace = { trace_id: string; root_span_id: string; example_id: string; trial_number: number;
  item_status: string; trace_run_id: string; project_id: string; root_span_name: string; span_count: number };
type TracePage = { run_id: string; traces: Trace[]; not_joined: unknown[]; items_with_trace: number;
  limit: number; offset: number; has_more: boolean };
type Recorded = Omit<Trace, 'project_id'> & { spanIds: string[]; output: string | null; error: string | null };
type StoredItem = { id: string; run_id: string; example_id: string; trial_number: number; status: string;
  trace_id: string | null; root_span_id: string | null; output: string | null; error: string | null };

const projection = (t: Omit<Trace, 'project_id'>) => ({ trace_id: t.trace_id, root_span_id: t.root_span_id,
  example_id: t.example_id, trial_number: t.trial_number, item_status: t.item_status,
  trace_run_id: t.trace_run_id, root_span_name: t.root_span_name, span_count: t.span_count });

// MUI TextField select: the combobox's accessible name is "<label> <displayed value>".
const named = (label: string) =>
  new RegExp(`^${label.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}(?:\\s|$)`);

async function choose(page: Page, label: string, option: string) {
  await page.getByRole('combobox', { name: named(label) }).click();
  await page.getByRole('option', { name: option, exact: true }).click();
}

async function assertRows(panel: Locator, expected: Recorded[]) {
  const rows = panel.getByTestId('run-trace-row');
  await expect(rows).toHaveCount(expected.length, { timeout: UI_READY });
  await expect.poll(() => rows.evaluateAll(elements => elements.map(el => el.getAttribute('data-trace-id'))),
    { timeout: UI_READY }).toEqual(expected.map(t => t.trace_id));
  // These values deliberately stay absent: the run-traces contract does not
  // supply duration, tokens, cost, failed evaluations or the first error.
  for (const index of [...new Set([0, expected.length - 1])]) {
    if (index < 0 || !expected.length) continue;
    const t = expected[index];
    await expect(rows.nth(index).getByRole('cell')).toHaveText([
      `${t.example_id.slice(0, 8)}…`, String(t.trial_number), t.item_status === 'failed' ? 'error' : 'ok',
      '–', '–', '–', '–', '–', 'Open',
    ]);
  }
}

test('@DSX-WALK-RES-63: Open experiment Traces, filter and page recorded trials, and keep another organization out', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DSX-WALK-RES-63', area: 'dsx-walks',
    userGoal: 'Reach an experiment’s Traces tab from its dataset, inspect real recorded traces, and open their span details',
    steps: ['seed an API-created experiment and recorded runs in each of two synthetic organizations',
      'send run-tagged traces to the owned collector and attach every seed identity',
      'open the dataset experiment row, click Traces, and select the recorded run',
      'assert exact rows, status filters, pagination, the disabled failed-eval control and the real trace drawer',
      'switch to a trace-free run, reload, and recover a failed read with Retry',
      'refuse foreign reads and result writes, then read back unchanged Postgres rows'],
    backendChecks: ['trace pages contain exactly the recorded run, example, trial, root and project identities',
      'Postgres run items retain the recorded statuses, outputs, errors and trace/root links in the owning dataset',
      'a foreign experiment, run and trace return 404, as does a foreign result upload',
      'Postgres items and owning trace pages are identical before and after the walk'],
  }),
}, async ({ browser, scopeActors: scopes, scopeProbe: probe }, testInfo) => {
  test.setTimeout(900_000);
  const ui = expect.configure({ timeout: UI_READY });
  expect(new URL(E2E.collectorUrl).hostname).toMatch(/^(localhost|127\.0\.0\.1)$/);
  const collector = await request.newContext();
  const attach = (name: string, ids: unknown) => testInfo.attach(name, {
    contentType: 'application/json', body: JSON.stringify(ids),
  });

  async function seed(actor: ScopeActor, tag: string, count: number) {
    const name = `${scopes.prefix}-res63-${tag}`;
    const made = await actor.api.post<Envelope<{ dataset_id: string }>>(
      '/model-hub/develops/create-dataset-manually/', {
        dataset_name: name, number_of_rows: 1, number_of_columns: 1,
      });
    const dataset = made.result.dataset_id;
    await attach(`dataset-${tag}`, { dataset, organizationId: actor.organizationId, workspaceId: actor.workspaceId });
    const rows = await probe.pg<{ id: string }>(
      'SELECT id FROM model_hub_row WHERE dataset_id=$1 AND NOT deleted', [dataset]);
    const columns = await probe.pg<{ id: string }>(
      'SELECT id FROM model_hub_column WHERE dataset_id=$1 AND NOT deleted', [dataset]);
    expect(rows).toHaveLength(1);
    expect(columns).toHaveLength(1);
    await attach(`dataset-children-${tag}`, { rows, columns });
    await actor.api.post(`/model-hub/develops/${dataset}/update_cell_value/`, {
      row_id: rows[0].id, column_id: columns[0].id, new_value: `${name}-input`,
    });

    // One native seed trial uses only the harness's scoped mock provider. The
    // trace claim below uses externally recorded evidence, not this model output.
    const model = `${name}-model`;
    const custom = await actor.api.post<Envelope<{ data: { id: string } }>>('/model-hub/custom_models/create/', {
      model_provider: 'openai', model_name: model, input_token_cost: 0, output_token_cost: 0,
      config_json: {
        key: 'e2e-res63-placeholder', // gitleaks:allow
        api_base: `${new MockUpstream().baseUrl(name)}/v1`,
      },
    });
    await attach(`model-${tag}`, { id: custom.result.data.id });
    const prompt = await actor.api.post<Envelope<{ id: string }>>('/model-hub/prompt-templates/create-draft/', {
      name: `${name}-prompt`, is_draft: false, variable_names: {}, prompt_config: [{
        messages: [{ role: 'user', content: [{ type: 'text', text: `${name}-native` }] }],
        configuration: { model, model_detail: { value: model }, temperature: 0, max_tokens: 32 },
      }],
    });
    await attach(`prompt-${tag}`, { id: prompt.result.id });
    const promptVersions = await probe.pg<{ id: string }>(
      `SELECT id FROM model_hub_promptversion WHERE original_template_id=$1
       AND template_version='v1' AND NOT deleted`, [prompt.result.id]);
    expect(promptVersions).toHaveLength(1);
    await attach(`prompt-version-${tag}`, promptVersions);
    const evaluation = await actor.api.post<Envelope<{ id: string }>>('/model-hub/eval-templates/create-v2/', {
      name: `${name}-evaluation`, eval_type: 'llm', model, output_type: 'pass_fail',
      instructions: '{"result":"Pass","explanation":"synthetic"}\nObserved: {{output}}',
      pass_threshold: 0.5, check_internet: false, error_localizer_enabled: false,
    });
    await attach(`evaluation-${tag}`, { id: evaluation.result.id });
    const created = await actor.api.post<Envelope<string>>(EXPERIMENTS, {
      name: `${name}-experiment`, dataset_id: dataset, experiment_type: 'llm',
      prompt_config: [{ name: `${name}-native`, prompt_id: prompt.result.id,
        prompt_version: promptVersions[0].id, model, model_params: { temperature: 0, max_tokens: 32 } }],
      user_eval_metrics: [{ template_id: evaluation.result.id, name: `${name}-binding`, model,
        config: { mapping: { output: columns[0].id } } }],
    });
    const matched = /experiment_id=([0-9a-f-]{36})/.exec(created.result);
    expect(matched).not.toBeNull();
    const experiment = matched![1];
    await attach(`experiment-${tag}`, { experiment });
    await expect.poll(async () => (await probe.pg<{ status: string }>(
      'SELECT status FROM model_hub_experimentstable WHERE id=$1 AND NOT deleted', [experiment]))[0]?.status,
    { timeout: 150_000, intervals: [1_000, 2_000, 5_000] }).toMatch(/^(Completed|Failed|Error|Cancelled)$/);
    await attach(`native-seed-${tag}`, {
      experiments: await probe.pg<{ id: string; snapshot_dataset_id: string }>(
        'SELECT id,snapshot_dataset_id FROM model_hub_experimentstable WHERE id=$1', [experiment]),
      runs: await probe.pg<{ id: string; dataset_version_id: string }>(
        'SELECT id,dataset_version_id FROM model_hub_experimentrun WHERE experiment_id=$1 AND NOT deleted', [experiment]),
      metrics: await probe.pg<{ id: string }>(
        'SELECT id FROM model_hub_userevalmetric WHERE dataset_id=$1 AND NOT deleted', [dataset]),
    });

    const example = randomUUID();
    const versionResponse = await scopes.send<Envelope<{ id: string }>>(actor, 'POST',
      `/model-hub/datasets/${dataset}/versions/`, { description: name, items: [{
        example_id: example, legacy_row_id: rows[0].id, input: { question: `${name}-input` },
      }] });
    expect(versionResponse.status).toBe(201);
    const version = versionResponse.body.result.id;
    await attach(`version-${tag}`, { version, example });
    const run = randomUUID(), emptyRun = randomUUID();
    const runNames = new Map([[run, `${name}-recorded`], [emptyRun, `${name}-no-traces`]]);
    for (const id of [run, emptyRun]) {
      const header = await actor.api.post<Envelope<Run>>(RUNS, {
        run_id: id, dataset_version_id: version, experiment_id: experiment,
        expected_items: Array.from({ length: id === run ? count : 1 }, (_, i) => ({
          example_id: example, trial_number: i + 1,
        })), evaluator_metric_ids: [], metadata: { name: runNames.get(id) },
      });
      expect(header.result).toMatchObject({ id, dataset_version_id: version, experiment_id: experiment });
      await attach(`run-${tag}-${id}`, { id, label: header.result.label, name: runNames.get(id) });
    }
    const owner = scopes.owners.find(candidate => candidate.organizationId === actor.organizationId)!;
    const recorded: Recorded[] = [];
    for (let trial = 1; trial <= count; trial++) {
      const root = `${name}-trial-${trial}`;
      const failed = trial === 1;
      const trace = await sendTrace(collector, {
        collectorUrl: E2E.collectorUrl, apiKey: owner.apiKey, secretKey: owner.secretKey,
        projectName: name, resourceAttributes: { project_type: 'observe' }, rootName: root,
        rootStatus: { code: failed ? 2 : 1 },
        rootAttributes: { 'fi.experiment.run_id': run, 'fi.experiment.example_id': example,
          'fi.experiment.trial': trial, 'input.value': `${name}-input`, 'output.value': `${name}-output-${trial}` },
      });
      recorded.push({ trace_id: trace.traceId, root_span_id: trace.spanIds[0], spanIds: trace.spanIds,
        example_id: example, trial_number: trial, item_status: failed ? 'failed' : 'completed',
        trace_run_id: run, root_span_name: root, span_count: 2,
        output: failed ? null : `${name}-output-${trial}`, error: failed ? `${name}-synthetic-error` : null });
    }
    await attach(`traces-${tag}`, recorded);
    for (let offset = 0; offset < recorded.length; offset += 100) {
      await actor.api.post(`${RUNS}${run}/results/`, { items: recorded.slice(offset, offset + 100).map(t => ({
        example_id: example, trial_number: t.trial_number, receipt_key: `${name}-${t.trial_number}`,
        status: t.item_status, output: t.output, error: t.error, trace_id: t.trace_id, root_span_id: t.root_span_id,
      })) });
    }
    await actor.api.post(`${RUNS}${emptyRun}/results/`, { items: [{ example_id: example, trial_number: 1,
      receipt_key: `${name}-no-traces`, status: 'completed', output: `${name}-no-traces-output` }] });
    await expect.poll(async () => (await probe.pg<{ id: string }>(
      'SELECT id FROM tracer_project WHERE name=$1 AND organization_id=$2 AND NOT deleted',
      [name, actor.organizationId])).length, POLL.SPAN_VISIBLE).toBe(1);
    const projects = await probe.pg<{ id: string; organization_id: string; workspace_id: string | null }>(
      'SELECT id,organization_id,workspace_id FROM tracer_project WHERE name=$1 AND organization_id=$2 AND NOT deleted',
      [name, actor.organizationId]);
    expect(projects).toHaveLength(1);
    expect([actor.workspaceId, null]).toContain(projects[0].workspace_id);
    const project = projects[0].id;
    await attach(`project-${tag}`, projects);
    const detail = await actor.api.get<Envelope<{ id: string; dataset_id: string; opens_in_full_results: boolean; runs: CatalogRun[] }>>(`${EXPERIMENTS}${experiment}/`);
    expect(detail.result).toMatchObject({ id: experiment, dataset_id: dataset, opens_in_full_results: true });
    const options = new Map<string, string>();
    for (const id of [run, emptyRun]) {
      const entry = detail.result.runs.find(r => r.run_id === id)!;
      expect(entry).toBeDefined();
      expect(entry.name).toBe(runNames.get(id));
      options.set(id, `${entry.label} ${entry.name}`);
    }
    return { actor, tag, name, dataset, experiment, version, example, run, emptyRun, project, recorded, options };
  }

  type Seed = Awaited<ReturnType<typeof seed>>;
  async function tracePage(t: Seed, offset: number) {
    return (await t.actor.api.get<Envelope<TracePage>>(tracesPath(t.run), { limit: 100, offset })).result;
  }
  async function assertTracePage(t: Seed, offset: number) {
    const expected = t.recorded.slice(offset, offset + 100).map(projection);
    await expect.poll(async () => (await tracePage(t, offset)).traces.map(projection), POLL.SPAN_VISIBLE).toEqual(expected);
    const result = await tracePage(t, offset);
    expect(result).toMatchObject({ run_id: t.run, not_joined: [], items_with_trace: t.recorded.length,
      limit: 100, offset, has_more: offset + 100 < t.recorded.length });
    expect(result.traces.map(t => t.project_id)).toEqual(expected.map(() => t.project));
  }
  async function storedItems(t: Seed) {
    return probe.pg<StoredItem>(`SELECT i.id,i.run_id,i.example_id,i.trial_number,i.status,i.trace_id,
      i.root_span_id,i.output,i.error FROM model_hub_experimentrunitem i
      JOIN model_hub_experimentrun r ON r.id=i.run_id
      JOIN model_hub_dataset_version v ON v.id=r.dataset_version_id
      JOIN model_hub_dataset d ON d.id=v.dataset_id
      WHERE r.id=ANY($1::uuid[]) AND r.experiment_id=$2 AND d.id=$3
        AND d.organization_id=$4 AND d.workspace_id=$5
        AND NOT i.deleted AND NOT r.deleted AND NOT v.deleted AND NOT d.deleted
      ORDER BY i.run_id,i.example_id,i.trial_number`,
    [[t.run, t.emptyRun], t.experiment, t.dataset, t.actor.organizationId, t.actor.workspaceId]);
  }

  let tenants: Seed[];
  try {
    tenants = [await seed(scopes.ownerA, 'a', 101), await seed(scopes.ownerB, 'b', 2)];
  } finally { await collector.dispose(); }
  const before = new Map<string, StoredItem[]>();
  for (const t of tenants) {
    await assertTracePage(t, 0);
    if (t.recorded.length > 100) await assertTracePage(t, 100);
    const stored = await storedItems(t);
    expect(stored).toHaveLength(t.recorded.length + 1);
    expect(stored.filter(i => i.run_id === t.run).map(({ id: _id, run_id: _run, ...item }) => item))
      .toEqual(t.recorded.map(t => ({ example_id: t.example_id, trial_number: t.trial_number,
        status: t.item_status, trace_id: t.trace_id, root_span_id: t.root_span_id, output: t.output, error: t.error })));
    expect(stored.find(i => i.run_id === t.emptyRun)).toMatchObject({ example_id: t.example, trial_number: 1,
      status: 'completed', trace_id: null, root_span_id: null, output: `${t.name}-no-traces-output`, error: null });
    before.set(t.run, stored);
    await attach(`stored-items-${t.tag}`, stored);
  }

  for (const t of tenants) {
    const context = await scopes.openContext(browser, t.actor);
    await context.route(url => ['http:', 'https:'].includes(url.protocol) &&
      ![new URL(E2E.appUrl).origin, new URL(E2E.apiUrl).origin].includes(url.origin), route => route.abort());
    try {
      const page = await context.newPage();
      page.setDefaultTimeout(UI_READY);
      await page.setViewportSize({ width: 1600, height: 1000 });
      // Entry proof: do not jump straight to /traces or mount its panel.
      await page.goto(`/dashboard/develop/${t.dataset}?tab=experiments`, { waitUntil: 'domcontentloaded' });
      await ui(page.getByText(`${t.name}-experiment`, { exact: true }).first()).toBeVisible();
      await page.getByText(`${t.name}-experiment`, { exact: true }).first().click();
      await ui(page).toHaveURL(new RegExp(`/dashboard/develop/experiment/${t.experiment}/`));
      await page.getByRole('tab', { name: 'Traces', exact: true }).click();
      await ui(page).toHaveURL(new RegExp(`/experiment/${t.experiment}/traces(?:\\?|$)`));
      try {
        await choose(page, 'Run', t.options.get(t.run)!);
      } catch (error) {
        // Labels only (each combobox's own displayed value is left out), tab and button names.
        const diag = await page.evaluate(() => {
          const vis = (el: Element) => !!(el as HTMLElement).offsetParent;
          const txt = (id: string) => document.getElementById(id)?.textContent?.trim() ?? null;
          return {
            url: location.pathname,
            tabs: [...document.querySelectorAll('[role=tab]')].filter(vis)
              .map(el => ({ name: el.textContent?.trim(), selected: el.getAttribute('aria-selected') })),
            comboboxes: [...document.querySelectorAll('[role=combobox]')].filter(vis).map(el => {
              const ids = (el.getAttribute('aria-labelledby') ?? '').split(/\s+/).filter(Boolean);
              return { label: ids.filter(i => i !== el.id).map(txt).join(' ') || el.getAttribute('aria-label'),
                selfReferenced: ids.includes(el.id), disabled: el.getAttribute('aria-disabled') === 'true' };
            }),
            buttons: [...document.querySelectorAll('button,[role=button]')].filter(vis)
              .map(el => el.getAttribute('aria-label') ?? el.textContent?.trim()).filter(Boolean).slice(0, 60),
            runTracesMounted: !!document.querySelector('[data-testid=run-traces]'),
            runSelectMounted: !!document.querySelector('[data-testid=traces-run-select]'),
            busy: document.querySelectorAll('[aria-busy=true]').length,
          };
        });
        await testInfo.attach('diag-res63-traces', { contentType: 'application/json', body: JSON.stringify(diag) });
        throw error;
      }
      await ui(page.getByTestId('traces-run-select')).toHaveValue(t.run);
      const panel = page.getByTestId('run-traces');
      const firstPage = t.recorded.slice(0, 100);
      await assertRows(panel, firstPage);
      await ui(panel.getByTestId('run-traces-summary')).toHaveText(`${firstPage.length} traces · 1 error`);
      await ui(panel.getByRole('combobox', { name: named('Failed eval') })).toBeDisabled();
      await choose(page, 'Status', 'Error');
      await assertRows(panel, [t.recorded[0]]);
      await ui(panel.getByTestId('run-traces-filtered')).toHaveText(`Showing 1 of ${firstPage.length}`);
      await choose(page, 'Status', 'OK');
      await assertRows(panel, firstPage.slice(1));
      await choose(page, 'Status', 'Infra');
      await ui(panel.getByText('No traces match these filters.', { exact: true })).toBeVisible();
      await ui(panel.getByTestId('run-trace-row')).toHaveCount(0);
      await choose(page, 'Status', 'Any status');
      await assertRows(panel, firstPage);

      if (t.recorded.length > 100) {
        const next = page.waitForResponse(r => new URL(r.url()).pathname === tracesPath(t.run)
          && new URL(r.url()).searchParams.get('offset') === '100');
        await panel.getByRole('button', { name: 'Next', exact: true }).click();
        expect((await next).status()).toBe(200);
        await assertRows(panel, t.recorded.slice(100));
        await ui(panel.getByTestId('run-traces-summary')).toHaveText('1 trace · 0 errors');
        await ui(panel.getByRole('button', { name: 'Next', exact: true })).toBeDisabled();
        await panel.getByRole('button', { name: 'Previous', exact: true }).click();
        await assertRows(panel, firstPage);
        await ui(panel.getByRole('button', { name: 'Previous', exact: true })).toBeDisabled();
      }
      const first = t.recorded[0];
      const opened = page.waitForResponse(r => new URL(r.url()).pathname === `/tracer/trace/${first.trace_id}/`
        && new URL(r.url()).searchParams.get('project_id') === t.project);
      await panel.getByTestId('run-trace-row').first().getByRole('button', { name: 'Open', exact: true }).click();
      const detail = await opened;
      expect(detail.status()).toBe(200);
      expect(detail.request().headers()['x-organization-id']).toBe(t.actor.organizationId);
      await ui(page.getByText(first.trace_id, { exact: true })).toBeVisible();
      await ui(page.getByText(first.root_span_name, { exact: true }).first()).toBeVisible();
      await page.getByRole('button', { name: 'Close (Esc)', exact: true }).click();
      await ui(page.getByText(first.trace_id, { exact: true })).toHaveCount(0);

      await choose(page, 'Run', t.options.get(t.emptyRun)!);
      await ui(panel.getByText('This run has no traces yet.', { exact: true })).toBeVisible();
      await ui(panel.getByTestId('run-traces-summary')).toHaveText('0 traces · 0 errors');
      await ui(panel.getByTestId('run-trace-row')).toHaveCount(0);
      await page.reload({ waitUntil: 'domcontentloaded' });
      await ui(page.getByTestId('traces-run-select')).toHaveValue(t.emptyRun);
      await ui(panel.getByText('This run has no traces yet.', { exact: true })).toBeVisible();
      await choose(page, 'Run', t.options.get(t.run)!);
      await assertRows(panel, firstPage);
      await page.reload({ waitUntil: 'domcontentloaded' });
      await ui(page.getByTestId('traces-run-select')).toHaveValue(t.run);
      await assertRows(panel, firstPage);

      // A real transport failure, never a synthetic success body. Reload clears
      // query memory; the shipped Retry button must restore the served rows.
      await page.route(url => url.pathname === tracesPath(t.run), route => route.abort('failed'));
      await page.reload({ waitUntil: 'domcontentloaded' });
      await ui(panel.getByText('Couldn’t load this run’s traces. Retry, or reload the page.', { exact: true })).toBeVisible();
      await ui(panel.getByTestId('run-trace-row')).toHaveCount(0);
      await page.unrouteAll({ behavior: 'wait' });
      const retried = page.waitForResponse(r => new URL(r.url()).pathname === tracesPath(t.run));
      await panel.getByRole('button', { name: 'Retry', exact: true }).click();
      expect((await retried).status()).toBe(200);
      await assertRows(panel, firstPage);
      await ui(panel.getByRole('button', { name: 'Retry', exact: true })).toHaveCount(0);

      const foreign = tenants.find(candidate => candidate.actor.organizationId !== t.actor.organizationId)!;
      const refused = page.waitForResponse(r => new URL(r.url()).pathname === `${EXPERIMENTS}${foreign.experiment}/`);
      await page.goto(`/dashboard/develop/experiment/${foreign.experiment}/traces?run=${foreign.run}`);
      expect((await refused).status()).toBe(404);
      await ui(page.getByTestId('experiment-not-found')).toBeVisible();
      await ui(page.getByTestId('experiment-not-found').getByText('Experiment not found', { exact: true })).toBeVisible();
      await ui(page.getByTestId('run-trace-row')).toHaveCount(0);
      await ui(page.getByText(foreign.recorded[0].root_span_name, { exact: true })).toHaveCount(0);
    } finally { await context.close(); }
  }

  for (const [own, foreign] of [[tenants[0], tenants[1]], [tenants[1], tenants[0]]]) {
    for (const path of [`${EXPERIMENTS}${foreign.experiment}/`, `${RUNS}${foreign.run}/`, tracesPath(foreign.run),
      `/tracer/trace/${foreign.recorded[0].trace_id}/?project_id=${foreign.project}`]) {
      const denied = await scopes.send(own.actor, 'GET', path);
      expect(denied.status, path).toBe(404);
      expect(JSON.stringify(denied.body)).not.toContain(foreign.recorded[0].root_span_name);
      expect(JSON.stringify(denied.body)).not.toContain(foreign.recorded[0].trace_id);
    }
    const deniedWrite = await scopes.send(own.actor, 'POST', `${RUNS}${foreign.run}/results/`, {
      items: [{ example_id: foreign.example, trial_number: 1, receipt_key: `${own.name}-foreign-attempt`,
        status: 'completed', output: 'must not be stored' }],
    });
    expect(deniedWrite.status).toBe(404);
    expect(await storedItems(foreign)).toEqual(before.get(foreign.run));
    await assertTracePage(foreign, 0);
    if (foreign.recorded.length > 100) await assertTracePage(foreign, 100);
    await attach(`unchanged-after-foreign-refusal-${foreign.tag}`, await storedItems(foreign));
  }
});
