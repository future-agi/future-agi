// Epoch is Enterprise-only: the licensed customer's org may use it, an ordinary org gets 402
// (harness/licensed-customer.spec.ts).
import { test, expect } from '../../lib/licensed-customer';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedAgentConstraintsJourney } from '../../lib/simulate-seed';
import { exactPath } from '../../lib/url';

// Browser-side waits: one navigation's first paint, not a stage.
const UI_READY = 60_000;

test('SIM-E2E-072: agent Constraints save automatically, narrow Epoch launch, and enforce server-side refusals', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SIM-E2E-072',
    area: 'simulate',
    userGoal:
      'An engineer configures per-agent Epoch Constraints (surfaces and protected files), sees Launch narrow strictly to those rules, and relies on server-side refusal if any caller tries to widen them',
    steps: [
      'open the code agent detail page and switch to the Constraints tab',
      'verify safe defaults (Prompt and Tools on, Settings and Code off, Skills and Memory unavailable, must-pass scenarios count)',
      'toggle Tools off and protect src/billing.py from the version archive',
      'reload the page and verify persisted rules',
      'open Run Epoch from the finished run and verify Tools is omitted, src/billing.py is locked, and Edit agent rules links back to Constraints',
      'verify POST /simulate/api/agent-fix-runs/ refuses wider surfaces or missing protected paths with HTTP 400 epoch_wider_than_agent',
    ],
    browserChecks: [
      'GET /api/capabilities/ grants fix_my_agent and the Constraints tab renders on the agent detail screen',
      'safe defaults show Prompt and Tools enabled, Settings and Code disabled, and 2 must-pass scenarios linked to the environment',
      'toggling Tools off and protecting src/billing.py auto-saves via PUT /simulate/agent-definitions/<id>/edit/ and survives reload',
      'Run Epoch launch dialog displays Instructions · Model locked without Tools, locks src/billing.py under More settings, and links Edit agent rules to the Constraints tab',
      'turning Settings on lets Launch narrow between Instructions and Settings while keeping at least one surface on',
      'real API POST /simulate/api/agent-fix-runs/ returns HTTP 400 epoch_wider_than_agent when requesting a disallowed surface or omitting a protected file',
    ],
  }),
}, async ({ page, actor }, testInfo) => {
  test.setTimeout(360_000);
  const seed = seedAgentConstraintsJourney({
    organizationId: actor.organizationId,
    workspaceId: actor.workspaceId,
  });
  await testInfo.attach('seeded', {
    body: JSON.stringify(seed),
    contentType: 'application/json',
  });

  const constraintsPath = `/dashboard/agents/connected/${seed.agentId}/constraints`;
  const runPath = `/dashboard/simulate/environments/${seed.environmentId}/runs/${seed.runTestId}/${seed.testExecutionId}`;

  await test.step('ui: open agent page and switch to Constraints tab with safe defaults', async () => {
    const [capabilities] = await Promise.all([
      page.waitForResponse(
        (res) => res.request().method() === 'GET' && new URL(res.url()).pathname.endsWith('/api/capabilities/'),
        { timeout: UI_READY },
      ),
      page.goto(`/dashboard/agents/connected/${seed.agentId}/overview`),
    ]);
    expect(capabilities.status()).toBe(200);
    expect((await capabilities.json()).features?.fix_my_agent?.allowed).toBe(true);

    const constraintsTab = page.getByRole('tab', { name: 'Constraints' });
    await expect(constraintsTab).toBeVisible({ timeout: UI_READY });
    await constraintsTab.click();
    await expect(page).toHaveURL(exactPath(constraintsPath), { timeout: UI_READY });
    await expect(page.getByTestId('tab-constraints')).toBeVisible({ timeout: UI_READY });

    await expect(page.getByRole('checkbox', { name: 'Prompt may change' })).toBeChecked();
    await expect(page.getByRole('checkbox', { name: 'Tools may change' })).toBeChecked();
    await expect(page.getByRole('checkbox', { name: 'Settings may change' })).not.toBeChecked();
    await expect(page.getByRole('checkbox', { name: 'Code may change' })).not.toBeChecked();
    await expect(page.getByText(/Skills, Memory/)).toBeVisible();
    await expect(page.getByTestId('constraints-must-pass-total')).toHaveText('2');
  }, { timeout: UI_READY });

  await test.step('ui: toggle Tools off and protect src/billing.py (auto-saves and persists across reload)', async () => {
    const toolsSave = page.waitForResponse(
      (res) =>
        res.request().method() === 'PUT'
        && new URL(res.url()).pathname.endsWith(`/simulate/agent-definitions/${seed.agentId}/edit/`),
      { timeout: UI_READY },
    );
    await page.getByRole('checkbox', { name: 'Tools may change' }).click();
    const toolsRes = await toolsSave;
    expect(toolsRes.status()).toBe(200);

    const picker = page.getByTestId('protected-files-picker');
    const selectTrigger = picker.getByRole('combobox');
    await expect(selectTrigger).toBeVisible({ timeout: UI_READY });
    await selectTrigger.click();

    const fileOption = page.getByRole('option', { name: seed.protectedFile, exact: true });
    await expect(fileOption).toBeVisible({ timeout: UI_READY });
    const fileSave = page.waitForResponse(
      (res) =>
        res.request().method() === 'PUT'
        && new URL(res.url()).pathname.endsWith(`/simulate/agent-definitions/${seed.agentId}/edit/`),
      { timeout: UI_READY },
    );
    await fileOption.click();
    const fileRes = await fileSave;
    expect(fileRes.status()).toBe(200);

    await expect(page.getByTestId(`protected-file-chip-${seed.protectedFile}`)).toBeVisible({ timeout: UI_READY });

    await page.reload();
    await expect(page.getByTestId('tab-constraints')).toBeVisible({ timeout: UI_READY });
    await expect(page.getByRole('checkbox', { name: 'Tools may change' })).not.toBeChecked();
    await expect(page.getByTestId(`protected-file-chip-${seed.protectedFile}`)).toBeVisible({ timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('ui: Run Epoch launch dialog reflects narrowed agent Constraints and locks protected files', async () => {
    await page.goto(runPath);
    const runEpochButton = page.getByRole('button', { name: 'Run Epoch', exact: true });
    await expect(runEpochButton).toBeVisible({ timeout: UI_READY });
    await runEpochButton.click();

    const dialog = page.getByRole('dialog');
    await expect(dialog.getByTestId('launch-may-change-line')).toContainText('Instructions · Model locked', {
      timeout: UI_READY,
    });
    await expect(dialog.getByTestId('launch-may-change-line')).not.toContainText(/tools/i);
    await expect(dialog.getByTestId('launch-narrow-toggle')).toHaveCount(0);
    await expect(dialog.getByTestId('launch-edit-agent-rules')).toHaveAttribute('href', constraintsPath);

    await dialog.getByRole('button', { name: 'More settings' }).click();
    const lockedChip = dialog.getByTestId(`locked-chip-${seed.protectedFile}`);
    await expect(lockedChip).toBeVisible({ timeout: UI_READY });
    await expect(lockedChip.getByTestId('CancelIcon')).toHaveCount(0);
  }, { timeout: UI_READY });

  await test.step('api: backend refuses wider surfaces and missing protected paths with 400 epoch_wider_than_agent', async () => {
    // A request that names no unit counts in $0.01 credits, capped at 50,000, so a $15 budget
    // passes the budget check and each refusal below comes from the agent's Constraints alone.
    const widerSurface = await actor.api.request<{ error?: string }>('post', '/simulate/api/agent-fix-runs/', {
      data: {
        source_run_id: seed.testExecutionId,
        target_scenario_keys: seed.failingKeys,
        protected_scenario_keys: seed.passingKeys,
        surfaces: ['prompt', 'tools'],
        locked_paths: [seed.protectedFile],
        budget_credits: 1500,
        max_minutes: 60,
      },
    });
    expect(widerSurface.status).toBe(400);
    expect(widerSurface.body?.error).toBe('epoch_wider_than_agent');

    const missingLock = await actor.api.request<{ error?: string }>('post', '/simulate/api/agent-fix-runs/', {
      data: {
        source_run_id: seed.testExecutionId,
        target_scenario_keys: seed.failingKeys,
        protected_scenario_keys: seed.passingKeys,
        surfaces: ['prompt'],
        locked_paths: [],
        budget_credits: 1500,
        max_minutes: 60,
      },
    });
    expect(missingLock.status).toBe(400);
    expect(missingLock.body?.error).toBe('epoch_wider_than_agent');
  });

  await test.step('ui: enabling Settings lets Launch narrow surfaces for one epoch while keeping >=1 on', async () => {
    await page.goto(constraintsPath);
    await expect(page.getByTestId('tab-constraints')).toBeVisible({ timeout: UI_READY });
    const settingsSave = page.waitForResponse(
      (res) =>
        res.request().method() === 'PUT'
        && new URL(res.url()).pathname.endsWith(`/simulate/agent-definitions/${seed.agentId}/edit/`),
      { timeout: UI_READY },
    );
    await page.getByRole('checkbox', { name: 'Settings may change' }).click();
    expect((await settingsSave).status()).toBe(200);

    await page.goto(runPath);
    await page.getByRole('button', { name: 'Run Epoch', exact: true }).click();
    const dialog = page.getByRole('dialog');
    await expect(dialog.getByTestId('launch-narrow-toggle')).toBeVisible({ timeout: UI_READY });
    await dialog.getByTestId('launch-narrow-toggle').click();

    await expect(dialog.getByTestId('narrow-surface-chip-prompt')).toBeVisible();
    await expect(dialog.getByTestId('narrow-surface-chip-settings')).toBeVisible();
    await expect(dialog.getByTestId('narrow-surface-chip-tools')).toHaveCount(0);
    await expect(dialog.getByTestId('narrow-surface-chip-code')).toHaveCount(0);

    await dialog.getByTestId('narrow-surface-chip-settings').click();
    await expect(dialog.getByTestId('launch-may-change-line')).toContainText('narrowed for this epoch');
    await expect(dialog.getByTestId('narrow-surface-chip-prompt')).toHaveAttribute('aria-disabled', 'true');
  }, { timeout: UI_READY });
});
