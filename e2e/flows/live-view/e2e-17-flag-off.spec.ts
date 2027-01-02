import { randomUUID } from 'node:crypto';
import type { Page } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import {
  captureUiReviewScreenshot,
  configureLiveViewViewport,
  FakeGuestScript,
  installLiveViewRoutes,
  LIVE_VIEW_CAPABILITY_KEY,
  LIVE_VIEW_COPY,
  LIVE_VIEW_PATHS,
  LiveAgentConnector,
  LiveRunStatus,
  LiveStageType,
  LiveTrialState,
  LiveTrialVerdict,
  LiveViewExecutionMode,
  liveViewExecutionMode,
  RunSubmitOutcomeCode,
  runDetailPageUrl,
  seedLiveViewEnvironment,
  setOrgLiveViewDisabled,
  setOrgLiveViewEnabled,
  submitEnvironmentRun,
  UI_READY_TIMEOUT_MS,
  type RunSubmitConfirmed,
} from './helpers';
import {
  FIXTURE_TIMESTAMPS,
  makeCallsV3FromSnapshot,
  makeCounts,
  makeSnapshot,
  makeTrial,
} from './fixtures';

interface LegacyRunDetailDomLandmarks {
  hasBackButton: boolean;
  tabLabels: string[];
  hasTable: boolean;
  hasExpandAll: boolean;
  liveTestIds: string[];
  liveResultsTestIds: string[];
}

const LEGACY_DEV_BASELINE_TABS = ['Test runs', 'Analytics'] as const;
const FLAG_OFF_FORBIDDEN_API_PATH_RE =
  /^\/simulate\/(?:.*\/)?(?:live|cost|share|run-groups)(?:\/|$)/;

function isFlagOffForbiddenApiPath(pathname: string): boolean {
  return FLAG_OFF_FORBIDDEN_API_PATH_RE.test(pathname);
}

async function waitForLegacyRunDetailLoaded(
  page: Page,
  options: { requireZeroSkeletons: boolean },
): Promise<void> {
  await expect(page.getByRole('tab', { name: /^Test runs/i })).toBeVisible({
    timeout: UI_READY_TIMEOUT_MS,
  });
  await expect(page.getByRole('table')).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
  await expect(page.getByTestId('run-title-skeleton')).toHaveCount(0, {
    timeout: UI_READY_TIMEOUT_MS,
  });
  await expect(page.getByRole('status', { name: 'Loading calls' })).toHaveCount(0, {
    timeout: UI_READY_TIMEOUT_MS,
  });
  await expect(page.getByText(/Loading calls/i)).toHaveCount(0, {
    timeout: UI_READY_TIMEOUT_MS,
  });
  if (options.requireZeroSkeletons) {
    await expect(page.locator('.MuiSkeleton-root')).toHaveCount(0, {
      timeout: UI_READY_TIMEOUT_MS,
    });
  } else {
    await expect(
      page.locator('.MuiSkeleton-root:not(tbody .MuiSkeleton-root)'),
    ).toHaveCount(0, {
      timeout: UI_READY_TIMEOUT_MS,
    });
    await expect(page.locator('tbody tr').first()).toBeVisible({
      timeout: UI_READY_TIMEOUT_MS,
    });
  }
}

async function collectRunDetailDomLandmarks(page: Page): Promise<LegacyRunDetailDomLandmarks> {
  return page.evaluate(() => {
    const hasBackButton = Boolean(document.querySelector('button[aria-label="Back"]'));
    const tabLabels = Array.from(document.querySelectorAll('[role="tab"]'))
      .map((el) => (el.textContent ?? '').trim())
      .filter(Boolean);
    const hasTable = Boolean(document.querySelector('table'));
    const hasExpandAll = Array.from(document.querySelectorAll('label, span')).some(
      (el) => (el.textContent ?? '').trim() === 'Expand all',
    );
    const liveTestIds = Array.from(document.querySelectorAll('[data-testid^="live-"]'))
      .map((el) => el.getAttribute('data-testid') ?? '')
      .filter(Boolean);
    const liveResultsTestIds = Array.from(
      document.querySelectorAll('[data-testid^="run-results-"]'),
    )
      .map((el) => el.getAttribute('data-testid') ?? '')
      .filter(Boolean);
    return {
      hasBackButton,
      tabLabels,
      hasTable,
      hasExpandAll,
      liveTestIds,
      liveResultsTestIds,
    };
  });
}

async function assertLiveOnlyControlsAbsent(
  page: Page,
  options: { expectStopAbsent: boolean },
): Promise<void> {
  await expect(page.locator('[data-testid^="live-"]')).toHaveCount(0);
  await expect(page.locator('[data-testid^="run-results-"]')).toHaveCount(0);
  await expect(page.getByTestId('live-run-view')).toHaveCount(0);
  await expect(page.getByTestId('live-run-header')).toHaveCount(0);
  await expect(page.getByTestId('live-column-stage')).toHaveCount(0);
  await expect(page.getByTestId('live-call-player')).toHaveCount(0);
  await expect(page.getByTestId('live-run-group-bar')).toHaveCount(0);
  await expect(page.getByTestId('run-results-header')).toHaveCount(0);
  await expect(page.getByTestId('run-results-header-share-button')).toHaveCount(0);
  await expect(page.getByTestId('run-results-stop-history-slot')).toHaveCount(0);
  await expect(page.getByRole('button', { name: /^Share$/i })).toHaveCount(0);
  await expect(page.getByRole('region', { name: LIVE_VIEW_COPY.runGroupRegion })).toHaveCount(0);
  await expect(page.getByRole('button', { name: /^Retry\b/i })).toHaveCount(0);
  await expect(page.getByRole('button', { name: LIVE_VIEW_COPY.listenLive })).toHaveCount(0);
  await expect(
    page.getByRole('button', { name: LIVE_VIEW_COPY.backToRunningCall }),
  ).toHaveCount(0);
  await expect(page.getByText(LIVE_VIEW_COPY.providerPauseBanner)).toHaveCount(0);
  await expect(page.getByText(LIVE_VIEW_COPY.stalledLine)).toHaveCount(0);
  if (options.expectStopAbsent) {
    await expect(page.getByRole('button', { name: LIVE_VIEW_COPY.stopButton })).toHaveCount(0);
  }
}

async function assertMatchesLegacyDevBaseline(
  page: Page,
  options: { isRunning: boolean },
): Promise<void> {
  const landmarks = await collectRunDetailDomLandmarks(page);
  expect(landmarks.hasBackButton).toBe(true);
  expect(landmarks.hasTable).toBe(true);
  expect(landmarks.hasExpandAll).toBe(true);
  expect(landmarks.liveTestIds).toEqual([]);
  expect(landmarks.liveResultsTestIds).toEqual([]);
  for (const expectedTabPrefix of LEGACY_DEV_BASELINE_TABS) {
    expect(
      landmarks.tabLabels.some((label) => label.startsWith(expectedTabPrefix)),
      `Expected legacy RunDetail tab starting with "${expectedTabPrefix}", got ${JSON.stringify(landmarks.tabLabels)}`,
    ).toBe(true);
  }
  const runningStatusBadge = page
    .locator('.sim-status-dot--pulse')
    .filter({ hasText: /^Running$/i })
    .first();
  const moreActions = page.getByRole('button', { name: 'More actions' });
  await expect(moreActions).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
  if (options.isRunning) {
    await expect(runningStatusBadge).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
  } else {
    await expect(page.getByText(/^Completed$/i).first()).toBeVisible({
      timeout: UI_READY_TIMEOUT_MS,
    });
    await expect(runningStatusBadge).toHaveCount(0);
  }
  await moreActions.click();
  const exportCsv = page.getByRole('menuitem', { name: /^Export CSV/ });
  if (options.isRunning) await expect(exportCsv).toBeDisabled();
  else await expect(exportCsv).toBeEnabled();
  await page.keyboard.press('Escape');
  await expect(exportCsv).toHaveCount(0);
}

test(
  'LV-E2E-017: With simulate.liveView disabled, live endpoints fail closed (404), submit keeps legacy 503 behavior, and running/completed RunDetail matches legacy baseline',
  {
    tag: ['@flow', '@smoke'],
    annotation: flowAnnotation({
      id: 'LV-E2E-017',
      area: 'live-view',
      userGoal:
        'When the simulate.liveView feature flag is off via real deployment settings, every Live View endpoint returns 404 live_view_disabled, run submit preserves legacy 503 error behavior, and both running and completed RunDetail pages render today\'s production baseline unchanged',
      steps: [
        'disable simulate.liveView through the real SIMULATE_LIVE_VIEW_ENABLED/SIMULATE_LIVE_VIEW_ORG_IDS settings path (no monkeypatch)',
        'verify GET /api/capabilities/ reports simulate.liveView.allowed == false and every Live View API route fails closed with HTTP 404 live_view_disabled',
        'verify POST /run/ dispatch timeout returns legacy 503 (never 202 run_submit_unconfirmed) and a healthy flag-off submit returns real run IDs',
        'open both a running run and a completed run with flag off, assert all live-only controls (Live stage/header, Share, Run group, Retry, and Stop on completed) are absent, and compare rendered DOM landmarks against the legacy RunDetail baseline',
      ],
      backendChecks: [
        'simulate.services.live_view_flag.live_view_enabled is unpatched and evaluates SIMULATE_LIVE_VIEW_ENABLED=False / SIMULATE_LIVE_VIEW_ORG_IDS',
        'GET /api/capabilities/ exposes features["simulate.liveView"].allowed == false and /live/, /live/events/, /cost/, /share/, /runs/by-idempotency-key/ return 404 live_view_disabled',
        'POST /run/ under a timeout dispatch fault returns legacy 503 instead of 202 run_submit_unconfirmed when flag is off',
      ],
      browserChecks: [
        'both running and completed flag-off RunDetail pages match legacy dev DOM landmarks with zero Live View controls or banners',
        'zero /live/ HTTP requests, zero /ws/simulate/runs/ WebSocket attempts, and zero uncaught page errors occur while flag is off',
      ],
    }),
  },
  async ({ page, actor }, testInfo) => {
    // Chained budget: four synchronous docker-exec seeds (~50 s each on a CI shard), six flag
    // toggles through the same seed script (~20 s each), three RunDetail first paints (~20-25 s
    // each) plus the live-run attach. CI measured ~400 s to reach the rollback reload, so 360 s
    // cut the third RunDetail load mid-boot; 600 s keeps every UI wait at its full budget.
    test.setTimeout(600_000);
    await configureLiveViewViewport(page);

    const pageErrors: Error[] = [];
    page.on('pageerror', (error) => pageErrors.push(error));

    const environmentId = 'env-voice-support';
    const runTestId = randomUUID();
    const testExecutionId = randomUUID();

    if (liveViewExecutionMode() === LiveViewExecutionMode.STACK) {
      const completedSeeded = seedLiveViewEnvironment({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        script: FakeGuestScript.LEGACY_GUEST_NO_TURNS,
        createRun: true,
        preReplay: true,
      });
      const runningSeeded = seedLiveViewEnvironment({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        script: FakeGuestScript.CHAT_CODE_AGENT_HAPPY,
        scenarioCount: 4,
        speed: 0.25,
        preTerminalDelaySeconds: 120,
        trialActiveDelaySeconds: 120,
        trialActiveDelayRef: 1,
        name: 'Flag-Off Running Env',
      });
      const faultSeeded = seedLiveViewEnvironment({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        script: FakeGuestScript.CHAT_CODE_AGENT_HAPPY,
        scenarioCount: 4,
        dispatchFaults: ['timeout'],
        name: 'Flag-Off Dispatch Timeout Env',
      });
      const rollbackSeeded = seedLiveViewEnvironment({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        script: FakeGuestScript.CHAT_CODE_AGENT_HAPPY,
        scenarioCount: 4,
        speed: 0.25,
        preTerminalDelaySeconds: 120,
        trialActiveDelaySeconds: 120,
        trialActiveDelayRef: 1,
        name: 'Flag-Off Rollback Env',
      });
      const completedEnvId = completedSeeded.environmentId;
      const completedRunTestId = completedSeeded.runTestId as string;
      const completedExecId = completedSeeded.testExecutionId as string;

      // Disable simulate.liveView via the REAL SIMULATE_LIVE_VIEW_ENABLED / SIMULATE_LIVE_VIEW_ORG_IDS settings path.
      const flagState = setOrgLiveViewDisabled(actor.organizationId, true);
      expect(flagState.liveViewFlagUnpatched).toBe(true);
      expect(flagState.settingsEnabled).toBe(false);
      expect(flagState.effectiveAllowed).toBe(false);

      try {
        const capabilities = await actor.api.get<{
          features: Record<string, { allowed: boolean }>;
        }>(LIVE_VIEW_PATHS.capabilities);
        expect(capabilities.features[LIVE_VIEW_CAPABILITY_KEY]?.allowed).toBe(false);

        // Verify fail-closed 404 live_view_disabled across Live View API endpoints.
        for (const [method, path] of [
          ['get', LIVE_VIEW_PATHS.liveSnapshot(completedExecId)],
          ['get', LIVE_VIEW_PATHS.liveEvents(completedExecId)],
          ['get', LIVE_VIEW_PATHS.cost(completedExecId)],
          ['post', LIVE_VIEW_PATHS.share(completedExecId)],
          ['get', `${LIVE_VIEW_PATHS.runByIdempotencyKey(completedEnvId)}?key=e2e-flag-off-probe`],
        ] as const) {
          const disabledResp = await actor.api.request<{ code?: string }>(method, path);
          expect(disabledResp.status, `Expected 404 on ${method.toUpperCase()} ${path}`).toBe(404);
          expect(disabledResp.body.code).toBe('live_view_disabled');
        }

        // Verify flag-off dispatch timeout keeps legacy 503 behavior and NEVER hits the broken 202 unconfirmed path.
        const faultSubmitResp = await actor.api.request<{
          code?: string;
          run_test_id?: string;
          test_execution_id?: string;
        }>('post', LIVE_VIEW_PATHS.run(faultSeeded.environmentId), {
          headers: { 'Idempotency-Key': `e2e-flag-off-fault-${randomUUID().slice(0, 8)}` },
          data: {
            trials: 1,
            agent_version_id: faultSeeded.agentVersionId,
            environment_version_id: faultSeeded.environmentVersionId,
            suite_version_id: faultSeeded.suiteVersionId,
          },
        });
        expect(faultSubmitResp.status).toBe(503);
        expect(faultSubmitResp.body.code).not.toBe(RunSubmitOutcomeCode.RUN_SUBMIT_UNCONFIRMED);

        // Start a real running run while flag is off and verify it returns full run IDs cleanly.
        const runningSubmitResp = await actor.api.request<
          RunSubmitConfirmed & { code?: string }
        >('post', LIVE_VIEW_PATHS.run(runningSeeded.environmentId), {
          headers: { 'Idempotency-Key': `e2e-flag-off-run-${randomUUID().slice(0, 8)}` },
          data: {
            trials: 1,
            agent_version_id: runningSeeded.agentVersionId,
            environment_version_id: runningSeeded.environmentVersionId,
            suite_version_id: runningSeeded.suiteVersionId,
          },
        });
        expect(runningSubmitResp.status).toBe(202);
        expect(runningSubmitResp.body.code).not.toBe(RunSubmitOutcomeCode.RUN_SUBMIT_UNCONFIRMED);
        expect(runningSubmitResp.body.run_test_id).toBeTruthy();
        expect(runningSubmitResp.body.test_execution_id).toBeTruthy();

        const runningExecId = runningSubmitResp.body.test_execution_id;
        const runningRunTestId = runningSubmitResp.body.run_test_id;

        const liveApiRequests: string[] = [];
        let liveWsAttempts = 0;
        const onFlagOffRequest = (outgoing: { url: () => string; method: () => string }) => {
          const pathname = new URL(outgoing.url()).pathname;
          if (isFlagOffForbiddenApiPath(pathname)) {
            liveApiRequests.push(`${outgoing.method()} ${pathname}`);
          }
        };
        const onFlagOffWebSocket = (websocket: { url: () => string }) => {
          if (websocket.url().includes('/ws/simulate/runs/')) {
            liveWsAttempts += 1;
          }
        };
        page.on('request', onFlagOffRequest);
        page.on('websocket', onFlagOffWebSocket);

        try {
          // 1) Running run with flag off: renders legacy RunDetail baseline with explicit Running status and real table rows.
          await page.goto(
            runDetailPageUrl(runningSeeded.environmentId, runningRunTestId, runningExecId),
          );
          await waitForLegacyRunDetailLoaded(page, { requireZeroSkeletons: false });
          await assertLiveOnlyControlsAbsent(page, { expectStopAbsent: false });
          await assertMatchesLegacyDevBaseline(page, { isRunning: true });
          await captureUiReviewScreenshot(page, testInfo, 'flag-off-running-run-detail');

          // 2) Completed run with flag off: renders legacy RunDetail baseline with zero Live View UI or Stop button.
          await page.goto(runDetailPageUrl(completedEnvId, completedRunTestId, completedExecId));
          await expect(page.getByRole('tab', { name: 'Test runs (3)' })).toBeVisible({
            timeout: UI_READY_TIMEOUT_MS,
          });
          await waitForLegacyRunDetailLoaded(page, { requireZeroSkeletons: true });
          // legacy_guest_no_turns emits zero turns and uploads no transcript, so dev's
          // silent-agent verdict withhold marks the 2 passed trials Not scored and keeps
          // the 1 failed trial -> 0% passed on legacy RunDetail.
          await expect(page.getByText('0% passed', { exact: true })).toBeVisible({
            timeout: UI_READY_TIMEOUT_MS,
          });
          const expandToggle = page.getByRole('checkbox', { name: 'Expand all' });
          if (!(await expandToggle.isChecked())) {
            await page.getByText('Expand all', { exact: true }).click();
          }
          await expect(
            page.getByRole('table').getByText(completedSeeded.scenarioNames[0], { exact: false }).first(),
          ).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
          await expect(
            page.getByRole('table').getByText(completedSeeded.scenarioNames[1], { exact: false }).first(),
          ).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });

          await assertLiveOnlyControlsAbsent(page, { expectStopAbsent: true });
          await assertMatchesLegacyDevBaseline(page, { isRunning: false });
          await captureUiReviewScreenshot(page, testInfo, 'flag-off-run-detail');

          expect(liveApiRequests).toEqual([]);
          expect(liveWsAttempts).toBe(0);
        } finally {
          page.off('request', onFlagOffRequest);
          page.off('websocket', onFlagOffWebSocket);
        }

        // 3) Flipped-mid-run rollback: start live run with flag ON, flip flag OFF mid-run, reload,
        // and verify clean rollback to legacy RunDetail with Running status and zero live-only traffic.
        setOrgLiveViewDisabled(actor.organizationId, false);
        const enabledFlagState = setOrgLiveViewEnabled(actor.organizationId, true);
        expect(enabledFlagState.effectiveAllowed).toBe(true);
        const enabledCapabilities = await actor.api.get<{
          features: Record<string, { allowed: boolean }>;
        }>(LIVE_VIEW_PATHS.capabilities);
        expect(enabledCapabilities.features[LIVE_VIEW_CAPABILITY_KEY]?.allowed).toBe(true);

        const rollbackCreated = await submitEnvironmentRun(actor.api, rollbackSeeded);
        await page.goto(
          runDetailPageUrl(
            rollbackSeeded.environmentId,
            rollbackCreated.run_test_id,
            rollbackCreated.test_execution_id,
          ),
        );
        await expect(page.getByTestId('live-run-view')).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect(page.getByTestId('live-run-header')).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });

        const rollbackDisabledState = setOrgLiveViewDisabled(actor.organizationId, true);
        expect(rollbackDisabledState.effectiveAllowed).toBe(false);
        const postFlipCapabilities = await actor.api.get<{
          features: Record<string, { allowed: boolean }>;
        }>(LIVE_VIEW_PATHS.capabilities);
        expect(postFlipCapabilities.features[LIVE_VIEW_CAPABILITY_KEY]?.allowed).toBe(false);

        const rollbackForbiddenRequests: string[] = [];
        let rollbackWsAttempts = 0;
        let reloadNavigationStarted = false;
        const onRollbackRequest = (outgoing: {
          url: () => string;
          method: () => string;
          isNavigationRequest: () => boolean;
          frame: () => unknown;
        }) => {
          if (outgoing.isNavigationRequest() && outgoing.frame() === page.mainFrame()) {
            reloadNavigationStarted = true;
            return;
          }
          if (!reloadNavigationStarted) return;
          const pathname = new URL(outgoing.url()).pathname;
          if (isFlagOffForbiddenApiPath(pathname)) {
            rollbackForbiddenRequests.push(`${outgoing.method()} ${pathname}`);
          }
        };
        const onRollbackWebSocket = (websocket: { url: () => string }) => {
          if (!reloadNavigationStarted) return;
          if (websocket.url().includes('/ws/simulate/runs/')) {
            rollbackWsAttempts += 1;
          }
        };
        page.on('request', onRollbackRequest);
        page.on('websocket', onRollbackWebSocket);

        try {
          await page.reload({ waitUntil: 'domcontentloaded' });
          expect(reloadNavigationStarted).toBe(true);
          await waitForLegacyRunDetailLoaded(page, { requireZeroSkeletons: false });
          await assertLiveOnlyControlsAbsent(page, { expectStopAbsent: false });
          await assertMatchesLegacyDevBaseline(page, { isRunning: true });
          await captureUiReviewScreenshot(page, testInfo, 'flag-off-mid-run-rollback');

          expect(rollbackForbiddenRequests).toEqual([]);
          expect(rollbackWsAttempts).toBe(0);
        } finally {
          page.off('request', onRollbackRequest);
          page.off('websocket', onRollbackWebSocket);
        }

        expect(pageErrors).toEqual([]);
      } finally {
        setOrgLiveViewDisabled(actor.organizationId, false);
        setOrgLiveViewEnabled(actor.organizationId, false);
      }
      return;
    }

    const runningMockSnapshot = makeSnapshot({
      environmentId,
      runTestId,
      testExecutionId,
      status: LiveRunStatus.RUNNING,
      typeStage: LiveStageType.CALL,
      connector: LiveAgentConnector.VAPI,
      provider: 'vapi',
      counts: makeCounts({ running: 1, queued: 2 }),
      trials: [
        makeTrial({
          call_execution_id: randomUUID(),
          scenario_key: 'flag-off-running__t1',
          scenario_name: 'Active refund inquiry',
          state: LiveTrialState.RUNNING,
          verdict: null,
          started_at: FIXTURE_TIMESTAMPS.startedAt,
        }),
      ],
    });

    const completedMockSnapshot = makeSnapshot({
      environmentId,
      runTestId,
      testExecutionId,
      status: LiveRunStatus.COMPLETED,
      endedAt: FIXTURE_TIMESTAMPS.endedAt,
      typeStage: LiveStageType.CALL,
      connector: LiveAgentConnector.VAPI,
      provider: 'vapi',
      counts: makeCounts({ passed: 2, failed: 1 }),
      trials: [
        makeTrial({
          call_execution_id: randomUUID(),
          scenario_key: 'flag-off__t1',
          scenario_name: 'Eligible refund request',
          state: LiveTrialState.DONE,
          verdict: LiveTrialVerdict.PASSED,
          started_at: FIXTURE_TIMESTAMPS.startedAt,
          ended_at: FIXTURE_TIMESTAMPS.endedAt,
        }),
      ],
    });

    const mockLiveApiRequests: string[] = [];
    let mockLiveWsAttempts = 0;
    let mockGuardActive = true;
    page.on('request', (outgoing) => {
      if (!mockGuardActive) return;
      const pathname = new URL(outgoing.url()).pathname;
      if (isFlagOffForbiddenApiPath(pathname)) {
        mockLiveApiRequests.push(`${outgoing.method()} ${pathname}`);
      }
    });
    page.on('websocket', (websocket) => {
      if (!mockGuardActive) return;
      if (websocket.url().includes('/ws/simulate/runs/')) {
        mockLiveWsAttempts += 1;
      }
    });

    const controller = await installLiveViewRoutes(
      page,
      { environmentId, runTestId, testExecutionId },
      {
        liveViewAllowed: false,
        snapshots: [runningMockSnapshot, completedMockSnapshot],
        callsV3: makeCallsV3FromSnapshot,
      },
    );

    // Running run with flag off (mock mode).
    await page.goto(runDetailPageUrl(environmentId, runTestId, testExecutionId));
    await expect(page.locator('#root')).not.toBeEmpty({ timeout: UI_READY_TIMEOUT_MS });
    await assertLiveOnlyControlsAbsent(page, { expectStopAbsent: false });
    await captureUiReviewScreenshot(page, testInfo, 'flag-off-running-run-detail');

    // Completed run with flag off (mock mode).
    controller.advanceSnapshot();
    await page.reload({ waitUntil: 'domcontentloaded' });
    await expect(page.locator('#root')).not.toBeEmpty({ timeout: UI_READY_TIMEOUT_MS });
    await assertLiveOnlyControlsAbsent(page, { expectStopAbsent: true });
    await captureUiReviewScreenshot(page, testInfo, 'flag-off-run-detail');

    expect(controller.counters.snapshotGets).toBe(0);
    expect(mockLiveApiRequests).toEqual([]);
    expect(mockLiveWsAttempts).toBe(0);

    // Flipped-mid-run rollback (mock mode): enable live view on running run, then flip OFF and reload.
    mockGuardActive = false;
    controller.setSnapshotIndex(0);
    controller.setLiveViewAllowed(true);
    await page.reload({ waitUntil: 'domcontentloaded' });
    await expect(page.locator('#root')).not.toBeEmpty({ timeout: UI_READY_TIMEOUT_MS });

    controller.setLiveViewAllowed(false);
    mockLiveApiRequests.length = 0;
    mockLiveWsAttempts = 0;
    let mockReloadStarted = false;
    const onMockRollbackRequest = (outgoing: {
      isNavigationRequest: () => boolean;
      frame: () => unknown;
    }) => {
      if (outgoing.isNavigationRequest() && outgoing.frame() === page.mainFrame()) {
        mockReloadStarted = true;
        mockGuardActive = true;
      }
    };
    page.on('request', onMockRollbackRequest);
    try {
      await page.reload({ waitUntil: 'domcontentloaded' });
      expect(mockReloadStarted).toBe(true);
      await expect(page.locator('#root')).not.toBeEmpty({ timeout: UI_READY_TIMEOUT_MS });
      await assertLiveOnlyControlsAbsent(page, { expectStopAbsent: false });
    } finally {
      page.off('request', onMockRollbackRequest);
    }

    expect(mockLiveApiRequests).toEqual([]);
    expect(mockLiveWsAttempts).toBe(0);
    expect(pageErrors).toEqual([]);
  },
);
