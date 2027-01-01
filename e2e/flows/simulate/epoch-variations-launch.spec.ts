import { randomUUID } from 'node:crypto';
import type { Page } from '@playwright/test';
import { test, expect } from '../../lib/licensed-customer';
import { flowAnnotation } from '../../lib/flow-meta';
import { exactPath } from '../../lib/url';
// The isolated E2E stack has no builder and no simulation runner, so it cannot
// hold a finished run or an epoch. Stub only those responses here, as FEED-E2E-001
// does; the routing, the drawer, the launch form, the request it sends and the
// epoch page are the product's own. The launch flag, the variation rows, the
// sweep and the refusals behind this are covered by
// futureagi/simulate/tests/test_agent_fix_variations.py.

// Browser-side waits: one navigation's first paint, not a stage. The local
// stack slows several-fold beside other workers, so not the 10s expect default.
const UI_READY = 60_000;

// The prebuilt template env-voice-support (frontend/src/api/simulate-environments/
// _fixtures/prebuiltEnvironments.js): useEnvironment falls back to it, so the
// workspace opens without a built environment, as SIM-E2E-001 opens it.
const ENV_ID = 'env-voice-support';
const ENV_NAME = 'Customer Support Line';
const AGENT_NAME = 'Customer Support Line agent';
const RUN_TEST_ID = 'e2e-sim7-run-test';

// Six failing and six passing cases: fewer failing than an epoch needs (12), as
// many as verified_cases_min, so the form shows the variations note alone.
const FAILING = ['refund-over-200', 'identity-phone', 'return-window', 'other-order', 'delivery-eta', 'refund-method'];
const PASSING = ['shipment-status', 'loyalty-tier', 'discontinued', 'instruction-override', 'ambiguous-request', 'delayed-orders'];

// AgentFixLaunchLimitsSerializer and AgentFixLaunchDefaultsSerializer
// (futureagi/simulate/serializers/agent_fix.py), at the platform's values.
const LIMITS = {
  budget_credits_max: 50000,
  max_minutes_max: 1440,
  scenarios_min: 3,
  cases_min: 12,
  variations_per_case: 3,
  verified_cases_min: 6,
  scenarios_max: 200,
};
// An untraced agent: no model to lock, its cost unmetered; the limit margins at their default.
const DEFAULTS = {
  surfaces: ['prompt'], budget_credits: 1500, max_minutes: 150,
  allowed_models: [], agent_cost_metered: false, agent_calls_unmeasured: false,
  reply_latency_margin_pct: 25, cost_margin_pct: 25,
};

// What the form says for that pick: countsLine and variationsNote in
// frontend/src/sections/simulate/environments/workspace/improvements/launchFormView.js.
const SCENARIOS_LINE = '6 failing, and up to 18 variations of them · 6 must-pass';
const VARIATIONS_NOTE =
  'An epoch requires at least 12 total failing scenarios (originals plus variations that fail) to search for a fix. It writes up to 18 variations (3 each) first, spending builder credits and time. At least 6 of 18 variations must also fail or the epoch stops without proposing candidates.';
// The epoch page's first step for a fix that writes variations (fixRunView.js variationLines).
const VARIATIONS_STEP_LINE = 'Writes variations of the 6 failing cases, then keeps those the current version also fails';
const STEP_IDS = ['step-variations', 'step-reproduce', 'step-diagnose', 'step-search', 'step-verify'];

type Json = Record<string, unknown>;

// GET /simulate/v3/test-executions/<id>/calls/: the run's execution, the part
// the run page reads (fetchRunCalls and useRunDetail in api/simulate-environments).
// Fifteen calls, six of them failing; `connectedCalls` of them connected
// (RunExecutionSerializer.connected_calls in futureagi/simulate/views/run_results_v3.py).
function runCalls(executionId: string, connectedCalls: number): Json {
  return {
    count: 0,
    results: [],
    groups: [],
    summary: null,
    execution: {
      id: executionId,
      ordinal: 6,
      status: 'completed',
      agent_version: 'v1',
      started_at: '2026-11-14T09:00:00Z',
      fix_run: null,
      connected_calls: connectedCalls,
      summary: { total: 15, outcomes: { passed: 9, failed: 6 }, pass_rate: 60 },
    },
  };
}

// Debug failures' reason below 15 connected calls (frontend/src/api/simulate-environments/debugFailuresRule.ts).
const TOO_FEW_CALLS = 'You need at least 15 connected calls to debug failures.';

// GET/POST /simulate/test-executions/<id>/debug-analysis/: a finished diagnosis,
// in the raw shape mapDebugAnalysis (api/simulate-environments/debugAnalysis.js) reads.
const DIAGNOSIS: Json = {
  status: 'completed',
  report: null,
  error_message: null,
  summary: { measured_call_count: 12, broken_goal_count: 1, broken_call_count: 6 },
  goals: [
    {
      goal: 'escalated',
      label: 'Escalates refunds above $200',
      criteria: 'Pass when: the agent hands a refund above $200 to a supervisor',
      broken_call_ids: [],
      tested_call_count: 12,
      ways: [{ id: 'way-1', title: 'Refunds without approval', phrase: 'refunds without approval', call_ids: [] }],
      unexplained_call_ids: [],
    },
  ],
  one_offs: [
    { id: 'oo-1', title: 'Omits the fare', phrase: 'omits the fare', call_ids: ['call-a', 'call-b'] },
    { id: 'oo-2', title: 'Omits The Fare', phrase: 'Omits the fare', call_ids: ['call-c'] },
  ],
};
// What the drawer reads when it opens. A finished diagnosis is read, never queued again.
const DIAGNOSIS_ON_OPEN: Json = DIAGNOSIS;
// The read of a run with no diagnosis yet. The run page reads it while the rule
// blocks the button: a diagnosis already made would keep the button open.
const NOT_DIAGNOSED: Json = {
  status: 'not_requested', report: null, error_message: null, summary: null, goals: [], one_offs: [], findings: [],
};

// GET /simulate/api/agent-fix-runs/launch-options/: AgentFixLaunchOptionsSerializer,
// shaped as fixtureLaunchOptions in frontend/src/api/simulate-environments/__tests__/fixtures/fixRuns.js.
function launchOptions(executionId: string): Json {
  return {
    source_run: { id: executionId, number: 6, state: 'completed', finished_at: '2026-11-14T09:30:00Z' },
    environment: { id: ENV_ID, name: ENV_NAME, version: 1 },
    agent: { name: AGENT_NAME, kind: 'archive', version_id: 'agv-1', version_number: 1, ref: null },
    scenarios: [
      ...FAILING.map((key) => ({ key, name: key, passed: false, failing_sub_goals: ['escalated'] })),
      ...PASSING.map((key) => ({ key, name: key, passed: true, failing_sub_goals: [] })),
    ],
    suggested: { target_scenario_keys: FAILING, protected_scenario_keys: PASSING },
    surfaces: [
      { id: 'prompt', label: 'Instructions', allowed: true, reason: null },
      { id: 'tools', label: 'Tools', allowed: true, reason: null },
      { id: 'settings', label: 'Settings', allowed: true, reason: null },
      { id: 'code', label: 'Code', allowed: false, reason: 'Only a GitHub agent can change its code.' },
    ],
    defaults: DEFAULTS,
    limits: LIMITS,
    blocked: null,
    variations_blocked: null,
    held_back_scenario_keys: null,
    ship: { path: 'make_default', blocked: null },
  };
}

// POST /simulate/api/agent-fix-runs/ and GET .../<id>/: a queued epoch that
// writes variations first, in AgentFixRunSerializer's read shape (the fix() fixture).
function queuedEpoch(fixId: string, executionId: string, body: Json) {
  return {
    id: fixId,
    number: 1,
    environment_id: ENV_ID,
    environment: { name: ENV_NAME, version: 1, default_agent_version_id: 'agv-1' },
    source_run_id: executionId,
    source_run_number: 6,
    base_agent_version_id: 'agv-1',
    agent: { name: AGENT_NAME, kind: 'archive', version_number: 1, ref: null },
    state: 'queued',
    step: null,
    stage: 'Starting',
    request: {
      target_scenario_keys: body.target_scenario_keys,
      protected_scenario_keys: body.protected_scenario_keys,
      held_back_scenario_keys: [],
      failing_sub_goals: ['escalated'],
      surfaces: body.surfaces,
      locked_paths: body.locked_paths,
      budget_credits: body.budget_credits,
      max_minutes: body.max_minutes,
      allowed_models: [],
      reply_latency_margin_pct: body.reply_latency_margin_pct,
      cost_margin_pct: body.cost_margin_pct,
      cost_limit_usd: body.cost_limit_usd,
      observes_models: false,
      meters_agent_cost: false,
      variations_pending: true,
    },
    spent_credits: 0,
    committed_credits: 0,
    plan: null,
    diagnosis: null,
    report: null,
    failure: null,
    retried_from_id: null,
    retryable: false,
    limited_validation: false,
    eval_warnings: [],
    check_runs: [],
    variations_progress: null,
    candidates: [],
    started_at: null,
    finished_at: null,
    created_at: new Date().toISOString(),
  };
}

const endsWith = (suffix: string) => (url: URL) => url.pathname.endsWith(suffix);

async function stubEpochApi(page: Page, executionId: string, fixId: string) {
  const seen = {
    connectedCalls: 14, diagnosed: false, diagnosisPosts: 0, launchSourceRunIds: [] as string[], launchBodies: [] as Json[],
  };
  let epoch: Json | null = null;

  await page.route(endsWith(`/simulate/v3/test-executions/${executionId}/calls/`), (route) =>
    route.fulfill({ json: runCalls(executionId, seen.connectedCalls) }),
  );
  // The run header's reliability read: no numbers yet, so ReliabilityHeadline
  // (runs/detail/ReliabilityHeadline.jsx) renders nothing. Unstubbed, it 404s for
  // a run the stack does not hold, and its error toast can cover the form's button.
  await page.route(endsWith(`/simulate/v3/test-executions/${executionId}/reliability/`), (route) =>
    route.fulfill({ json: { pass_hat_1: null, rows: [] } }),
  );
  // GET /simulate/test-executions/<id>/kpis/ (RunTestKPIsView kpi_data): the run
  // page reads Debug failures' failing count from here. Unstubbed, it 404s for a
  // run the stack does not hold, and its "Test execution not found." toast can
  // cover the form's button. The same calls as above: six of them failing.
  await page.route(endsWith(`/simulate/test-executions/${executionId}/kpis/`), (route) =>
    route.fulfill({
      json: {
        agent_type: 'voice', total_calls: 15, completed_calls: 15, calls_attempted: 15,
        connected_calls: seen.connectedCalls, debug_failures_connected_calls: seen.connectedCalls,
        failing_calls: 6, calls_connected_percentage: (seen.connectedCalls / 15) * 100,
        scenario_graphs: {},
      },
    }),
  );
  await page.route(endsWith(`/simulate/test-executions/${executionId}/debug-analysis/`), (route) => {
    if (route.request().method() === 'POST') {
      seen.diagnosisPosts += 1;
      return route.fulfill({ json: DIAGNOSIS });
    }
    return route.fulfill({ json: seen.diagnosed ? DIAGNOSIS_ON_OPEN : NOT_DIAGNOSED });
  });
  await page.route(endsWith('/simulate/api/agent-fix-runs/launch-options/'), (route) => {
    const sourceRunId = new URL(route.request().url()).searchParams.get('source_run_id') ?? '';
    seen.launchSourceRunIds.push(sourceRunId);
    return route.fulfill({ json: launchOptions(executionId) });
  });
  await page.route(endsWith('/simulate/api/agent-fix-runs/'), (route) => {
    if (route.request().method() !== 'POST') return route.fallback();
    const body = route.request().postDataJSON() as Json;
    seen.launchBodies.push(body);
    epoch = queuedEpoch(fixId, executionId, body);
    return route.fulfill({ status: 201, json: epoch });
  });
  await page.route(endsWith(`/simulate/api/agent-fix-runs/${fixId}/`), (route) =>
    epoch ? route.fulfill({ json: epoch }) : route.fulfill({ status: 404, json: { detail: 'Not found.' } }),
  );
  return seen;
}

test('SIM-E2E-007: a run with fewer failing cases than an epoch needs starts one that writes variations first', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SIM-E2E-007', area: 'simulate',
    userGoal: 'A developer whose run has fewer failing cases than an epoch needs starts one that first writes variations of them, and the epoch page shows that step',
    steps: ['open a finished run of the environment with 14 connected calls and point at Debug failures',
            'open it again with 15 connected calls', 'open Debug failures', 'press Run Epoch',
            'read the Scenarios row of the launch form', 'press Run Epoch in the form', 'read the epoch page'],
    browserChecks: [
      'at 14 connected calls Debug failures is disabled, and its tooltip reads exactly "You need at least 15 connected calls to debug failures."',
      'the Scenarios row reads "6 failing, and up to 18 variations of them · 6 must-pass", with the warning Alert stating the 12-case minimum and that at least 6 of 18 variations must fail',
      'the launch POST body is exactly the run id, the 6 failing cases, the 6 passing cases, Instructions only, no locked files, 1,500 credits, 150 minutes, 25% reply-time and cost margins and no cost limit',
      'the browser lands on the environment\'s improvements/<id> URL of the epoch the POST returned',
      'the epoch page\'s stages are Writing variations, Reproducing, Diagnosing, Proposing and Checking, and Writing variations reads "Writes variations of the 6 failing cases, then keeps those the current version also fails"',
      'the Also seen list shows the two same-name one-off issues as one "Omits the fare" row with a View',
      'the drawer reads the finished diagnosis and never queues another (no POST to debug-analysis)',
      'if too few cases fail, the ending lists the variation the epoch kept with its original case and links to the check that ran it',
    ],
  }),
}, async ({ page, actor }, testInfo) => {
  // Leave room for each browser step to report its own timeout.
  test.setTimeout(660_000);
  const executionId = randomUUID();
  const fixId = `e2e-sim7-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  await testInfo.attach('seeded', {
    body: JSON.stringify({ organizationId: actor.organizationId, envId: ENV_ID, executionId, fixId }),
    contentType: 'application/json',
  });
  const seen = await stubEpochApi(page, executionId, fixId);
  const runPath = `/dashboard/simulate/environments/${ENV_ID}/runs/${RUN_TEST_ID}/${executionId}`;

  await test.step('ui: check 0, at 14 connected calls Debug failures is held and says why', async () => {
    await page.goto(runPath);
    const button = page.getByRole('button', { name: 'Debug failures' });
    await expect(button).toBeDisabled({ timeout: UI_READY });
    // A disabled button takes no pointer events; its wrapper carries the tooltip.
    await button.locator('..').hover();
    await expect(page.getByRole('tooltip')).toHaveText(TOO_FEW_CALLS, { timeout: UI_READY });
  }, { timeout: UI_READY });

  seen.connectedCalls = 15;
  seen.diagnosed = true;
  // The run page reads the launch options on every load; check 1 counts this load's.
  seen.launchSourceRunIds.length = 0;
  await test.step('ui: the finished run opens with Debug failures', async () => {
    await page.goto(runPath);
    await expect(page.getByRole('button', { name: 'Debug failures' })).toBeEnabled({ timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('ui: the diagnosis offers Run Epoch', async () => {
    await page.getByRole('button', { name: 'Debug failures' }).click();
    await expect(page.getByRole('button', { name: 'Run Epoch', exact: true })).toBeVisible({ timeout: UI_READY });
    // The two same-name one-offs read as one plain row counting their 3 calls, with a View.
    const fare = page.getByText('Omits the fare', { exact: true });
    await expect(fare).toHaveCount(1);
    const fareRow = fare.locator('..');
    await expect(fareRow.getByText('3', { exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(fareRow.getByRole('button', { name: 'View', exact: true })).toBeVisible({ timeout: UI_READY });
  }, { timeout: UI_READY });

  const dialog = page.getByRole('dialog').filter({ hasText: `Run Epoch on ${AGENT_NAME}` });
  await test.step('ui: check 1, the launch form says it writes variations first', async () => {
    await page.getByRole('button', { name: 'Run Epoch', exact: true }).click();
    await expect(dialog.getByText(SCENARIOS_LINE, { exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(dialog.getByText(VARIATIONS_NOTE, { exact: true })).toBeVisible({ timeout: UI_READY });
    expect(seen.launchSourceRunIds).toEqual([executionId]);
  }, { timeout: UI_READY });

  await test.step('ui: check 2, Start sends exactly the pick', async () => {
    await dialog.getByRole('button', { name: 'Run Epoch', exact: true }).click();
    await expect.poll(() => seen.launchBodies.length, { timeout: UI_READY }).toBe(1);
    expect(seen.launchBodies[0]).toEqual({
      source_run_id: executionId,
      target_scenario_keys: FAILING,
      protected_scenario_keys: PASSING,
      surfaces: ['prompt'],
      locked_paths: [],
      budget_credits: 1500,
      max_minutes: 150,
      reply_latency_margin_pct: 25,
      cost_margin_pct: 25,
      cost_limit_usd: null,
      notify_me: true,
    });
  }, { timeout: UI_READY });

  await test.step('ui: check 3, the browser lands on the new epoch', async () => {
    await expect(page).toHaveURL(
      exactPath(`/dashboard/simulate/environments/${ENV_ID}/improvements/${fixId}`),
      { timeout: UI_READY },
    );
  }, { timeout: UI_READY });

  const steps = page.getByTestId('fix-steps').locator('[data-testid^="step-"]');
  await test.step('ui: check 4, the epoch page starts with the Variations step', async () => {
    await expect.poll(
      async () => steps.evaluateAll((rows) => rows.map((row) => row.getAttribute('data-testid'))),
      { timeout: UI_READY },
    ).toEqual(STEP_IDS);
    await expect(page.getByTestId('step-variations').getByText(VARIATIONS_STEP_LINE, { exact: true }))
      .toBeVisible({ timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('ui: check 5, the finished diagnosis was never queued again', async () => {
    expect(seen.diagnosisPosts).toBe(0);
  });

  await test.step('ui: check 6, the too-few ending keeps the variation and its check run visible', async () => {
    const queued = queuedEpoch(fixId, executionId, seen.launchBodies[0]);
    const variation = 'refund-over-200-v1';
    const checkId = randomUUID();
    await page.route(endsWith(`/simulate/api/agent-fix-runs/${fixId}/`), (route) => route.fulfill({ json: {
      ...queued, state: 'too_few_cases', stage: 'Finished', finished_at: new Date().toISOString(),
      request: { ...queued.request, variations_pending: false, target_scenario_keys: [...FAILING, variation],
        variation_parents: { [variation]: FAILING[0] } },
      scenario_names: { [variation]: 'Split refund', [FAILING[0]]: 'Large refund' },
      check_runs: [{ label: 'variations', state: 'completed', run_id: RUN_TEST_ID, test_execution_id: checkId }],
    } }));
    // Reload so the page reads the swapped stubbed response immediately instead of waiting for the 60s WS-connected safety-net poll.
    await page.reload();
    const ending = page.getByTestId('epoch-ending');
    await expect(ending.getByRole('listitem')).toHaveText('Split refund — variation of Large refund', { timeout: UI_READY });
    await expect(ending.getByRole('link', { name: 'Open variations run' })).toHaveAttribute(
      'href', `/dashboard/simulate/environments/${ENV_ID}/runs/${RUN_TEST_ID}/${checkId}`,
    );
  }, { timeout: UI_READY });
});
