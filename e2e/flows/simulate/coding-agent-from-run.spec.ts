import { randomUUID } from 'node:crypto';
import type { Page, Route } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { fetchRoute } from '../../lib/backend-request';
import { flowAnnotation } from '../../lib/flow-meta';
import { COPIED, codingAgentBrief, copiedPrompt, type Ids } from './coding-agent-attempt.payload';

// The isolated E2E stack has no Enterprise license (fix_my_agent is
// requires_license), no runner and no AGENT_FIX_OUTSIDE_ATTEMPTS_ENABLED, so it
// cannot hold a finished run or serve a coding-agent brief. Stub only the reads
// around the run, as SIM-E2E-043, 044 and 007 do: the capabilities gate, the run's
// calls and reliability, its launch options, its debug-analysis route and the
// brief. The brief comes from coding-agent-attempt.payload.ts, which the frontend
// suite parses with the generated contract, so it cannot drift from the API. The
// run header, its button, the brief drawer, the Debug failures drawer and the
// requests they send are the product's own. The drawer's states are also covered by
// frontend/src/sections/simulate/environments/workspace/runs/detail/fixmyagent/__tests__/CodingAgentBriefDrawer.test.tsx
// and frontend/src/sections/simulate/environments/workspace/runs/detail/__tests__/RunDetail.test.jsx.

// Browser-side waits: one navigation's first paint, not a stage. The local
// stack slows several-fold beside other workers, so not the 10s expect default.
const UI_READY = 60_000;

// The prebuilt template env-voice-support (frontend/src/api/simulate-environments/
// _fixtures/prebuiltEnvironments.js): useEnvironment falls back to it, so the
// workspace opens without a built environment, as SIM-E2E-001 opens it.
const ENV_ID = 'env-voice-support';
const ENV_NAME = 'Customer Support Line';
const AGENT_NAME = 'Customer Support Line agent';
const RUN_TEST_ID = 'e2e-sim53-run-test';

const BUTTON = 'Fix with your coding agent';
// attemptsLine() in runs/detail/fixmyagent/codingAgentBrief.ts, for the brief's
// attempts {used: 2, max: 4}.
const ATTEMPTS_LINE =
  "Future AGI checks each attempt your coding agent sends as an Epoch on this run, and charges it to this workspace's credits. A run takes at most 4 attempts; this one has 2 left.";

type Json = Record<string, unknown>;

// Six failing and six passing cases: the run page offers the brief only when a
// launch option has a failing case (fixable in runs/detail/RunDetail.jsx).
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

// GET /simulate/v3/test-executions/<id>/calls/: the run's execution, the part
// the run page reads (fetchRunCalls and useRunDetail in api/simulate-environments).
// Fifteen connected calls, six of them failing: the run Debug failures accepts
// (frontend/src/sections/test-detail/debugFailuresRule.ts).
function runCalls(executionId: string): Json {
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
      connected_calls: 15,
      summary: { total: 15, outcomes: { passed: 9, failed: 6 }, pass_rate: 60 },
    },
  };
}

// GET/POST /simulate/test-executions/<id>/debug-analysis/, in the raw shape
// mapDebugAnalysis (api/simulate-environments/debugAnalysis.js) reads: a run with
// no diagnosis yet, and a diagnosis still running (a working state, so the drawer
// stays open with its footer).
const NOT_DIAGNOSED: Json = {
  status: 'not_requested', report: null, error_message: null, summary: null, goals: [], one_offs: [], findings: [],
};
const RUNNING: Json = { ...NOT_DIAGNOSED, status: 'running' };

const endsWith = (suffix: string) => (url: URL) => url.pathname.endsWith(suffix);

async function stubApi(page: Page, ids: Ids, executionId: string) {
  const seen = { posts: 0, read: NOT_DIAGNOSED, briefRuns: [] as string[] };
  // The real capabilities, with Epoch and coding-agent attempts switched on
  // (useCodingAgentAttemptsEnabled in frontend/src/api/simulate-environments/codingAgent.ts).
  await page.route(endsWith('/api/capabilities/'), async (route: Route) => {
    const response = await fetchRoute(route);
    const json = await response.json();
    json.features = { ...json.features, fix_my_agent: { ...json.features?.fix_my_agent, allowed: true } };
    json.coding_agent_attempts_enabled = true;
    await route.fulfill({ response, json });
  });
  await page.route(endsWith(`/simulate/v3/test-executions/${executionId}/calls/`), (route: Route) =>
    route.fulfill({ json: runCalls(executionId) }),
  );
  // The run header's reliability read: no numbers yet, so ReliabilityHeadline
  // (runs/detail/ReliabilityHeadline.jsx) renders nothing. Unstubbed, it 404s for
  // a run the stack does not hold, and its error toast can cover the drawer.
  await page.route(endsWith(`/simulate/v3/test-executions/${executionId}/reliability/`), (route: Route) =>
    route.fulfill({ json: { pass_hat_1: null, rows: [] } }),
  );
  await page.route(endsWith('/simulate/api/agent-fix-runs/launch-options/'), (route: Route) =>
    route.fulfill({ json: launchOptions(executionId) }),
  );
  await page.route(endsWith(`/simulate/test-executions/${executionId}/debug-analysis/`), (route: Route) => {
    if (route.request().method() !== 'POST') return route.fulfill({ json: seen.read });
    seen.posts += 1;
    seen.read = RUNNING;
    return route.fulfill({ json: RUNNING });
  });
  // endpoints.agentFixRuns.codingAgentBrief in frontend/src/utils/axios.js.
  await page.route(endsWith('/simulate/api/agent-fix-runs/coding-agent-brief/'), (route: Route) => {
    seen.briefRuns.push(new URL(route.request().url()).searchParams.get('source_run_id') ?? '');
    return route.fulfill({ json: codingAgentBrief(ids) });
  });
  return seen;
}

test('SIM-E2E-053: a finished run opens the coding-agent brief without a diagnosis, and the brief copies as shown', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SIM-E2E-053', area: 'simulate',
    userGoal: 'From a finished run, a developer opens Fix with your coding agent without starting a diagnosis, reads the brief and copies it',
    steps: [
      'open a finished run: 15 connected calls, 6 failing, failing cases in its launch options',
      'click Fix with your coding agent in the run header',
      'read the brief drawer',
      'click Copy brief',
      'close the drawer, open Debug failures, and click Fix with your coding agent in its footer',
    ],
    browserChecks: [
      'the header click opens the brief drawer and reads the brief once, for this run; it sends no debug-analysis request, and the Diagnosis tab never appears',
      'the drawer shows exactly the prompt to be copied, with the attempts line below it',
      'Copy brief puts exactly that text on the clipboard with no second brief read; the snackbar says "Copied. Paste it into your coding agent." and the button reads Copied',
      'opening Debug failures sends its one diagnosis request; its footer button closes Debug failures, opens the brief drawer and reads the brief again for the same run',
    ],
  }),
}, async ({ page, actor }, testInfo) => {
  // 5 browser waits × UI_READY 60s = 300s + 60s headroom
  test.setTimeout(360_000);
  const executionId = randomUUID();
  const ids: Ids = {
    sourceRun: executionId,
    attempt: randomUUID(),
    attemptOf: randomUUID(),
    candidate: randomUUID(),
  };
  await testInfo.attach('seeded', {
    body: JSON.stringify({ organizationId: actor.organizationId, envId: ENV_ID, executionId }),
    contentType: 'application/json',
  });
  await page.context().grantPermissions(['clipboard-read', 'clipboard-write']);
  const seen = await stubApi(page, ids, executionId);
  const runPath = `/dashboard/simulate/environments/${ENV_ID}/runs/${RUN_TEST_ID}/${executionId}`;

  const codingAgent = page.getByRole('button', { name: BUTTON });
  const debugFailures = page.getByRole('button', { name: 'Debug failures' });
  const diagnosisTab = page.getByRole('tab', { name: 'Diagnosis' });
  const brief = page.getByTestId('coding-agent-brief');
  let prompt = '';

  await test.step('ui: the finished run offers Fix with your coding agent', async () => {
    await page.goto(runPath);
    await expect(codingAgent).toBeVisible({ timeout: UI_READY });
    await expect(codingAgent).toBeEnabled({ timeout: UI_READY });
    prompt = copiedPrompt(ids, await page.evaluate(() => window.location.origin));
  }, { timeout: UI_READY });

  await test.step('ui: check 1, the header click reads the brief once and starts no diagnosis', async () => {
    await codingAgent.click();
    await expect(brief).toBeVisible({ timeout: UI_READY });
    expect(seen.briefRuns).toEqual([executionId]);
    expect(seen.posts).toBe(0);
    await expect(diagnosisTab).toHaveCount(0);
  }, { timeout: UI_READY });

  await test.step('ui: check 2, the drawer shows exactly the copied prompt and the attempts line', async () => {
    // The prompt names the minted run in its `fagi epoch submit --run` line, so it can only be this run's brief.
    expect(prompt.split('\n')).toContain(`fagi epoch submit --run ${executionId} --summary "<what you changed and why>"`);
    await expect.poll(() => brief.textContent(), { timeout: UI_READY }).toBe(prompt);
    await expect(page.getByText(ATTEMPTS_LINE, { exact: true })).toBeVisible({ timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('ui: check 3, Copy brief copies that text without a second read', async () => {
    await page.getByRole('button', { name: 'Copy brief' }).click();
    await expect
      .poll(() => page.evaluate(() => navigator.clipboard.readText()), { timeout: UI_READY })
      .toBe(prompt);
    await expect(page.getByText(COPIED, { exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(page.getByRole('button', { name: 'Copied', exact: true })).toBeVisible({ timeout: UI_READY });
    expect(seen.briefRuns).toEqual([executionId]);
  }, { timeout: UI_READY });

  await test.step('ui: check 4, the Debug failures footer closes it and opens the brief again', async () => {
    await page.keyboard.press('Escape');
    await expect(brief).toBeHidden({ timeout: UI_READY });
    await debugFailures.click();
    await expect(diagnosisTab).toBeVisible({ timeout: UI_READY });
    await expect.poll(() => seen.posts, { timeout: UI_READY }).toBe(1);
    // The open Debug failures drawer hides the page behind it, so this is its footer button.
    await codingAgent.click();
    await expect(diagnosisTab).toBeHidden({ timeout: UI_READY });
    await expect(brief).toBeVisible({ timeout: UI_READY });
    await expect.poll(() => seen.briefRuns, { timeout: UI_READY }).toEqual([executionId, executionId]);
    expect(seen.posts).toBe(1);
  }, { timeout: UI_READY });
});
