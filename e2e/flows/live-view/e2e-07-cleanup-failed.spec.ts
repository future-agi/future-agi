import { randomUUID } from 'node:crypto';
import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import {
  attachSnapshotSampleMonitor,
  captureUiReviewScreenshot,
  configureLiveViewViewport,
  FakeGuestScript,
  installLiveViewRoutes,
  LIVE_VIEW_COPY,
  LIVE_VIEW_PATHS,
  LiveAgentConnector,
  LiveListenUnavailableReason,
  LiveRunStatus,
  LiveStageType,
  LiveTrialState,
  LiveTrialVerdict,
  LiveViewExecutionMode,
  liveViewExecutionMode,
  pollLiveSnapshot,
  runDetailPageUrl,
  seedLiveViewEnvironment,
  StopKind,
  StopStatus,
  triggerFakeGuestRun,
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

test(
  'LV-E2E-007: Sandbox cleanup failure shows Cleanup failed copy and never reports Stopped',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'LV-E2E-007',
      area: 'live-view',
      userGoal:
        'When sandbox teardown fails after the grace window, the run shows Cleanup failed with clear warning copy and never displays Stopped',
      steps: [
        'open a running sandboxed agent driven by sandbox_stop_cleanup_failed',
        'click Stop simulation and confirm Stop run',
        'wait for cleanup verification to fail after the grace period',
        'verify Cleanup failed chip and banner appear while Stopped never appears',
      ],
      backendChecks: [
        'GET /live/ sets run.status == cleanup_failed and run.stop.status == cleanup_failed',
        'counts invariants hold across every snapshot sample',
      ],
      browserChecks: [
        'Cleanup failed chip and "Cleanup failed: the stop wasn\'t confirmed..." copy are visible',
        'Stopped chip is never shown',
      ],
    }),
  },
  async ({ page, actor }, testInfo) => {
    test.setTimeout(300_000);
    await configureLiveViewViewport(page);

    const mode = liveViewExecutionMode();
    let environmentId = 'env-sandbox-cleanup-failed';
    let runTestId: string = randomUUID();
    let testExecutionId: string = randomUUID();

    if (mode === LiveViewExecutionMode.STACK) {
      const seeded = seedLiveViewEnvironment({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        script: FakeGuestScript.SANDBOX_STOP_CLEANUP_FAILED,
        refunds: 2,
        lookups: 2,
      });
      environmentId = seeded.environmentId;
      const created = await actor.api.post<RunSubmitConfirmed>(LIVE_VIEW_PATHS.run(environmentId), {
        trials: 1,
        agent_version_id: seeded.agentVersionId,
        environment_version_id: seeded.environmentVersionId,
        suite_version_id: seeded.suiteVersionId,
      });
      runTestId = created.run_test_id;
      testExecutionId = created.test_execution_id;

      const fakeGuest = triggerFakeGuestRun({
        jobId: created.job_id,
        script: FakeGuestScript.SANDBOX_STOP_CLEANUP_FAILED,
        speed: 4,
        cancelTimeoutSeconds: 60,
        autoProvision: true,
      });
      const monitor = attachSnapshotSampleMonitor(page, testExecutionId);
      try {
        await pollLiveSnapshot(actor.api, testExecutionId, (snapshot) => snapshot.run.counts.done >= 1);
        await page.goto(runDetailPageUrl(environmentId, runTestId, testExecutionId));

        await page.getByRole('button', { name: LIVE_VIEW_COPY.stopButton }).click({ timeout: UI_READY_TIMEOUT_MS });
        await page.getByRole('button', { name: LIVE_VIEW_COPY.stopConfirmAction, exact: true }).click();

        const failedCleanupSnapshot = await pollLiveSnapshot(
          actor.api,
          testExecutionId,
          (snapshot) => snapshot.run.status === LiveRunStatus.CLEANUP_FAILED,
        );
        expect(failedCleanupSnapshot.run.stop?.status).toBe(StopStatus.CLEANUP_FAILED);

        await expect(page.getByText(LIVE_VIEW_COPY.chipCleanupFailed)).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect(page.getByText(LIVE_VIEW_COPY.cleanupFailedLine)).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect(page.getByText(LIVE_VIEW_COPY.chipStopped, { exact: true })).toHaveCount(0);
        await captureUiReviewScreenshot(page, testInfo, 'sandbox-cleanup-failed');
      } finally {
        monitor.dispose();
        fakeGuest.stopProcess();
      }
      return;
    }

    const trials = [
      makeTrial({
        call_execution_id: randomUUID(),
        scenario_key: 'cleanup-fail__t1',
        scenario_name: 'Verify account status',
        state: LiveTrialState.DONE,
        verdict: LiveTrialVerdict.PASSED,
        started_at: FIXTURE_TIMESTAMPS.startedAt,
        ended_at: FIXTURE_TIMESTAMPS.stopRequestedAt,
        turn_count: 2,
      }),
      makeTrial({
        call_execution_id: randomUUID(),
        scenario_key: 'cleanup-fail__t2',
        scenario_name: 'Process bulk export',
        state: LiveTrialState.INTERRUPTED,
        verdict: null,
      }),
    ];

    const runningSnapshot = makeSnapshot({
      environmentId,
      runTestId,
      testExecutionId,
      status: LiveRunStatus.RUNNING,
      typeStage: LiveStageType.CHAT,
      connector: LiveAgentConnector.GITHUB,
      provider: null,
      counts: makeCounts({ queued: 2, running: 1, passed: 1 }),
      listenLive: { available: false, reason: LiveListenUnavailableReason.PROVIDER_UNSUPPORTED },
      trials,
    });

    const cleanupFailedStop = {
      status: StopStatus.CLEANUP_FAILED,
      kind: StopKind.SANDBOX,
      provider: null,
      requested_at: FIXTURE_TIMESTAMPS.stopRequestedAt,
      confirmed_at: null,
      confirmed_by: 'cleanup_failed',
      reason: 'user_canceled',
      check_window_minutes: null,
      cleanup_grace_minutes: 10,
    };

    const cleanupFailedSnapshot = makeSnapshot({
      environmentId,
      runTestId,
      testExecutionId,
      cursor: '31',
      status: LiveRunStatus.CLEANUP_FAILED,
      endedAt: FIXTURE_TIMESTAMPS.endedAt,
      typeStage: LiveStageType.CHAT,
      connector: LiveAgentConnector.GITHUB,
      provider: null,
      counts: makeCounts({ passed: 1, interrupted: 1, not_started: 2 }),
      stop: cleanupFailedStop,
      stops: [cleanupFailedStop],
      listenLive: { available: false, reason: LiveListenUnavailableReason.PROVIDER_UNSUPPORTED },
      trials,
    });

    await installLiveViewRoutes(
      page,
      { environmentId, runTestId, testExecutionId },
      {
        snapshots: [runningSnapshot, cleanupFailedSnapshot],
        callsV3: makeCallsV3FromSnapshot,
      },
    );
    const monitor = attachSnapshotSampleMonitor(page, testExecutionId);

    await page.goto(runDetailPageUrl(environmentId, runTestId, testExecutionId));
    await page.getByRole('button', { name: LIVE_VIEW_COPY.stopButton }).click({ timeout: UI_READY_TIMEOUT_MS });
    await page.getByRole('button', { name: LIVE_VIEW_COPY.stopConfirmAction, exact: true }).click();

    await expect(page.getByText(LIVE_VIEW_COPY.chipCleanupFailed)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    await expect(page.getByText(LIVE_VIEW_COPY.cleanupFailedLine)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    await expect(page.getByText(LIVE_VIEW_COPY.chipStopped, { exact: true })).toHaveCount(0);
    await captureUiReviewScreenshot(page, testInfo, 'sandbox-cleanup-failed');
    monitor.dispose();
  },
);
