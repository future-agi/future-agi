import { test, expect } from '../../lib/scope-actors';
import { inspectManagedMock, registerMockModel } from '../../lib/managed-mock';
import { flowAnnotation } from '../../lib/flow-meta';

// Supplements EVAL-E2E-068 without changing its judge/step execution proof.
const CREATE = '/model-hub/eval-templates/create-composite/';
const composite = (id: string) => `/model-hub/eval-templates/${id}/composite/`;
const UI_READY = 60_000;
const NO_CONFIG = 'No jury configured. Add a judge or check to get started.';
const NO_REPORT = 'No saved jury evaluations yet.';
const CONFIG_ERROR = 'The jury configuration could not be loaded. Try again.';
const REPORT_ERROR = 'The jury report could not be loaded. Try again.';
type Definition = { seats: Array<{ id: string; kind: string; check_key: string; weight: number }> };
type SavedRun = { run_id: string; run_label: string };

function gate() {
  let release!: () => void;
  const pending = new Promise<void>(resolve => { release = resolve; });
  return { pending, release };
}

test.beforeAll(() => { inspectManagedMock(); });

test('opens the jury from the evaluation list and distinguishes pending and failed reads', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DSX-WALK-EVAL-93', area: 'dsx-walks',
    userGoal: 'Open my saved jury from Evaluations and distinguish unavailable reads from a genuinely empty jury or report',
    steps: [
      'create a scoped composite and click its name from the Evaluations landing list',
      'hold real configuration and report reads, then release them and verify successful empty states',
      'abort read requests, verify independent errors, and retry each real endpoint',
      'save a stored check through the browser and persist one passing and one failing run',
      'select an uncached run, retain its identity through pending and failure, and retry its saved report',
      'refuse reads, writes and execution from another organization and workspace without changing stored data',
    ],
    backendChecks: [
      'delayed and recovered browser reads use the real scoped endpoints; no response bodies are fabricated',
      'the configuration and two exact check verdicts persist in scoped PostgreSQL records',
      'report retries do not execute an evaluator or mutate the stored jury',
      'foreign organization and workspace requests return 404 and leave the saved definition and runs unchanged',
    ],
  }),
}, async ({ browser, scopeActors, scopeProbe }, testInfo) => {
  // Provisioning, bounded UI read/recovery phases and teardown share a 10 min cap.
  test.setTimeout(600_000);
  const ui = expect.configure({ timeout: UI_READY });
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const actor = scopeActors.ownerA;
  const name = `e2e-jury-read-states-${suffix}`;
  const model = await registerMockModel(scopeActors.owners[0], scopeProbe);
  const child = await actor.api.post<{ result: { id: string } }>('/model-hub/eval-templates/create-v2/', {
    name: `${name}-child`, eval_type: 'llm', model: model.model,
    instructions: 'Reply with exactly this JSON: {"result":"Pass","explanation":"saw {{output}}"}',
    output_type: 'pass_fail', pass_threshold: 0.5,
  });
  const parent = await actor.api.post<{ result: { id: string } }>(CREATE, {
    name, child_template_ids: [child.result.id],
    aggregation_enabled: true, aggregation_function: 'avg',
  });
  const id = parent.result.id;
  const configPath = `${composite(id)}jury/config/`;
  const reportPath = `${composite(id)}jury/`;
  const executePath = `${composite(id)}execute/`;
  await testInfo.attach('jury-seeded-ids', { contentType: 'application/json', body: JSON.stringify({
    templateId: id, childId: child.result.id, organizationId: actor.organizationId,
    workspaceId: actor.workspaceId, foreignOrganizationId: scopeActors.ownerB.organizationId,
  }) });
  expect(scopeActors.ownerB.organizationId).not.toBe(actor.organizationId);

  const configGate = gate(), reportGate = gate(), selectedGate = gate();
  let failConfig = false, failReport = false, failSelected = false;
  let selectedRun = '';
  const context = await scopeActors.openContext(browser, actor);
  // Only delay or abort reads. Every successful payload comes from the backend.
  await context.route('**/*', async route => {
    const request = route.request();
    const url = new URL(request.url());
    if (!['localhost', '127.0.0.1', '::1'].includes(url.hostname)) {
      await route.abort('blockedbyclient');
      return;
    }
    if (request.method() === 'GET' && url.pathname === configPath) {
      await configGate.pending;
      if (failConfig) { await route.abort('failed'); return; }
    }
    if (request.method() === 'GET' && url.pathname === reportPath) {
      await reportGate.pending;
      if (selectedRun && url.searchParams.get('run_id') === selectedRun) {
        await selectedGate.pending;
        if (failSelected) { await route.abort('failed'); return; }
      }
      if (failReport) { await route.abort('failed'); return; }
    }
    await route.continue();
  });
  try {
    const page = await context.newPage();
    page.setDefaultTimeout(UI_READY);
    const executions: string[] = [];
    page.on('request', request => {
      if (request.method() === 'POST' && new URL(request.url()).pathname === executePath) {
        executions.push(executePath);
      }
    });
    const panel = page.getByRole('region', { name: 'Composite jury' });
    const table = panel.getByRole('table', { name: 'Jury verdicts' });
    // EvalsListView.jsx:522-524 exposes the saved template name as a detail link.
    await page.goto('/dashboard/evaluations', { waitUntil: 'domcontentloaded' });
    await page.getByPlaceholder('Search', { exact: true }).fill(name);
    const entry = page.getByRole('link', { name, exact: true });
    await ui(entry).toHaveAttribute('href', `/dashboard/evaluations/${id}`);
    await entry.click();
    await ui(panel).toBeVisible();
    await ui(panel.getByText('Loading jury…', { exact: true })).toBeVisible();
    await ui(panel.getByText('Loading jury report…', { exact: true })).toBeVisible();
    await expect(panel.getByText(NO_CONFIG, { exact: true })).toHaveCount(0);
    await expect(panel.getByText(NO_REPORT, { exact: true })).toHaveCount(0);
    await expect(panel.getByRole('button', { name: 'Add check', exact: true })).toBeDisabled();
    configGate.release();
    await ui(panel.getByText(NO_CONFIG, { exact: true })).toBeVisible();
    await expect(panel.getByText(NO_REPORT, { exact: true })).toHaveCount(0);
    reportGate.release();
    await ui(panel.getByText(NO_REPORT, { exact: true })).toBeVisible();

    failConfig = true;
    failReport = true;
    await page.reload({ waitUntil: 'domcontentloaded' });
    await ui(panel.getByText(CONFIG_ERROR, { exact: true })).toBeVisible();
    await ui(panel.getByText(REPORT_ERROR, { exact: true })).toBeVisible();
    await expect(panel.getByRole('alert')).toHaveCount(2);
    await expect(panel.getByText(NO_CONFIG, { exact: true })).toHaveCount(0);
    await expect(panel.getByText(NO_REPORT, { exact: true })).toHaveCount(0);
    await expect(panel.getByRole('button', { name: 'Save jury', exact: true })).toBeDisabled();
    failConfig = false;
    await panel.getByRole('button', { name: 'Retry configuration', exact: true }).click();
    await ui(panel.getByText(NO_CONFIG, { exact: true })).toBeVisible();
    await expect(panel.getByText(REPORT_ERROR, { exact: true })).toBeVisible();
    failReport = false;
    await panel.getByRole('button', { name: 'Retry report', exact: true }).click();
    await ui(panel.getByText(NO_REPORT, { exact: true })).toBeVisible();
    await expect(panel.getByRole('alert')).toHaveCount(0);

    await panel.getByRole('button', { name: 'Add check', exact: true }).click();
    await panel.getByLabel('Check key', { exact: true }).fill('safe');
    const savedResponse = page.waitForResponse(response =>
      new URL(response.url()).pathname === configPath && response.request().method() === 'PUT');
    await panel.getByRole('button', { name: 'Save jury', exact: true }).click();
    const saved = await savedResponse;
    expect(saved.status()).toBe(200);
    const definition = (await saved.json() as { result: Definition }).result;
    expect(definition.seats).toHaveLength(1);
    expect(definition.seats[0]).toEqual({
      id: definition.seats[0].id, kind: 'check', check_key: 'safe', weight: 1,
    });
    await ui(panel.getByText('Jury saved. Future evaluations use these seats.', { exact: true })).toBeVisible();
    const storedDefinition = () => scopeProbe.pg<{ config: { jury: Definition } }>(
      'SELECT config FROM model_hub_evaltemplate WHERE id=$1 AND organization_id=$2 AND workspace_id=$3',
      [id, actor.organizationId, actor.workspaceId]);
    expect(await storedDefinition()).toEqual([{ config: { jury: definition } }]);
    const runIds: string[] = [];
    for (const passed of [true, false]) {
      // A check-only jury reads stored boolean evidence; it does not call the child model.
      await panel.getByLabel('Mapped inputs (JSON)', { exact: true }).fill(JSON.stringify({ checks: [{ key: 'safe', passed }] }));
      const executed = page.waitForResponse(response =>
        new URL(response.url()).pathname === executePath && response.request().method() === 'POST');
      await panel.getByRole('button', { name: 'Run saved jury', exact: true }).click();
      const response = await executed;
      expect(response.status()).toBe(200);
      const result = (await response.json()).result;
      expect(result.aggregate_score).toBe(passed ? 1 : 0);
      expect(result.aggregate_pass).toBe(passed);
      expect(result.evaluation_id).toMatch(/^[0-9a-f-]{36}$/);
      runIds.push(result.evaluation_id);
      await ui(table.locator('tbody tr td:last-child')).toHaveText([passed ? 'Pass' : 'Fail']);
    }
    const storedRuns = () => scopeProbe.pg<{ id: string; data: { jury: { seats: Array<{ passed: boolean }> } } }>(
      'SELECT id,data FROM model_hub_evaluation WHERE eval_template_id=$1 AND organization_id=$2 AND workspace_id=$3 AND NOT deleted ORDER BY id',
      [id, actor.organizationId, actor.workspaceId]);
    const baseline = await storedRuns();
    expect(baseline).toHaveLength(2);
    expect(runIds.map(runId => baseline.find(row => row.id === runId)?.data.jury.seats.map(seat => seat.passed))).toEqual([[true], [false]]);
    const report = await actor.api.get<{ result: { runs: SavedRun[] } }>(reportPath);
    const firstRun = report.result.runs.find(run => run.run_id === runIds[0]);
    expect(firstRun).toBeDefined();

    // Reload clears the browser query cache: the first run is now an uncached selection.
    await page.reload({ waitUntil: 'domcontentloaded' });
    await ui(table.locator('tbody tr td:last-child')).toHaveText(['Fail']);
    selectedRun = runIds[0];
    failSelected = true;
    // JuryPanel.jsx: a labelled MUI select is named `Jury run <selected run label>`, so match the label prefix.
    await panel.getByRole('combobox', { name: /^Jury run\b/ }).click();
    await page.getByRole('option', { name: firstRun!.run_label, exact: true }).click();
    await ui(panel.getByText('Loading jury report…', { exact: true })).toBeVisible();
    await expect(panel.getByText(`Selected jury run: ${selectedRun}`, { exact: true })).toBeVisible();
    await expect(panel.getByText(NO_REPORT, { exact: true })).toHaveCount(0);
    await expect(table).toHaveCount(0);
    selectedGate.release();
    await ui(panel.getByText(REPORT_ERROR, { exact: true })).toBeVisible();
    await expect(panel.getByText(`Selected jury run: ${selectedRun}`, { exact: true })).toBeVisible();
    await expect(panel.getByText(NO_REPORT, { exact: true })).toHaveCount(0);
    await expect(table).toHaveCount(0);
    failSelected = false;
    const recovered = page.waitForResponse(response => {
      const url = new URL(response.url());
      return url.pathname === reportPath && url.searchParams.get('run_id') === selectedRun;
    });
    await panel.getByRole('button', { name: 'Retry report', exact: true }).click();
    const response = await recovered;
    expect(response.status()).toBe(200);
    expect(response.request().method()).toBe('GET');
    expect(response.request().headers()['x-organization-id']).toBe(actor.organizationId);
    expect(response.request().headers()['x-workspace-id']).toBe(actor.workspaceId);
    expect((await response.json()).result.run_id).toBe(selectedRun);
    await ui(table.locator('tbody tr td:last-child')).toHaveText(['Pass']);
    expect(executions).toEqual([executePath, executePath]);

    for (const outsider of [scopeActors.ownerB, scopeActors.withWorkspace(actor, scopeActors.emptyWorkspace.id)]) {
      for (const [method, path, body] of [
        ['GET', `${reportPath}?run_id=${runIds[0]}`, undefined],
        ['GET', configPath, undefined],
        ['PUT', configPath, definition],
        ['POST', executePath, { mapping: { checks: [{ key: 'safe', passed: true }] } }],
      ] as const) {
        const denied = await scopeActors.send(outsider, method, path, body);
        expect(denied.status).toBe(404);
        expect(JSON.stringify(denied.body)).not.toContain(name);
      }
    }
    expect(await storedDefinition()).toEqual([{ config: { jury: definition } }]);
    expect(await storedRuns()).toEqual(baseline);
    await testInfo.attach('jury-read-state-proof', { contentType: 'application/json', body: JSON.stringify({
      runIds, definition, baseline, executions, scopeReceipts: scopeActors.receipts,
    }) });
    await page.screenshot({ path: testInfo.outputPath('jury-read-states.png'), fullPage: true });
    await testInfo.attach('jury-read-states.png', { path: testInfo.outputPath('jury-read-states.png'), contentType: 'image/png' });
  } finally {
    configGate.release();
    reportGate.release();
    selectedGate.release();
    await context.close();
  }
});
