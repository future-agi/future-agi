import { randomUUID } from 'node:crypto';
import { test, expect } from './live-view-fixture';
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
  submitEnvironmentRun,
  UI_READY_TIMEOUT_MS,
  waitForTerminalResultsLoaded,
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
  'LV-E2E-003: Voice stop unconfirmed shows Stop not confirmed and never claims Stopped',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'LV-E2E-003',
      area: 'live-view',
      userGoal:
        'When Vapi still reports an open call after the check window, the run page shows Stop not confirmed and warns the user to check Vapi instead of showing Stopped',
      steps: [
        'open a running Vapi voice run driven by voice_stop_unconfirmed',
        'click Stop simulation and confirm Stop run',
        'observe Stop requested while waiting for confirmation',
        'after the provider check window expires unconfirmed, verify Stop not confirmed copy appears and Stopped never appears',
      ],
      backendChecks: [
        'GET /live/ transitions run.status to stop_unconfirmed with run.stop.status == unconfirmed',
        'counts invariants hold across every snapshot sample',
      ],
      browserChecks: [
        'chip reads Stop not confirmed and never reads Stopped',
        'note directs the user to check their Vapi dashboard for any still-open call',
      ],
    }),
  },
  async ({ page, actor }, testInfo) => {
    test.setTimeout(300_000);
    await configureLiveViewViewport(page);

    const mode = liveViewExecutionMode();
    let environmentId = 'env-voice-support';
    let runTestId: string = randomUUID();
    let testExecutionId: string = randomUUID();

    if (mode === LiveViewExecutionMode.STACK) {
      const seeded = seedLiveViewEnvironment({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        script: FakeGuestScript.VOICE_STOP_UNCONFIRMED,
        speed: 4,
      });
      environmentId = seeded.environmentId;
      const created = await submitEnvironmentRun(actor.api, seeded);
      runTestId = created.run_test_id;
      testExecutionId = created.test_execution_id;

      const monitor = attachSnapshotSampleMonitor(page, testExecutionId);
      try {
        await pollLiveSnapshot(actor.api, testExecutionId, (snapshot) => snapshot.run.counts.done >= 1);
        await page.goto(runDetailPageUrl(environmentId, runTestId, testExecutionId));

        await page.getByRole('button', { name: LIVE_VIEW_COPY.stopButton }).click({ timeout: UI_READY_TIMEOUT_MS });
        await page.getByRole('button', { name: LIVE_VIEW_COPY.stopConfirmAction, exact: true }).click();

        const unconfirmedSnapshot = await pollLiveSnapshot(
          actor.api,
          testExecutionId,
          (snapshot) =>
            snapshot.run.status === LiveRunStatus.STOP_UNCONFIRMED &&
            snapshot.run.stop?.status === StopStatus.UNCONFIRMED,
        );
        expect(unconfirmedSnapshot.run.status).toBe(LiveRunStatus.STOP_UNCONFIRMED);
        expect(unconfirmedSnapshot.run.stop?.status).toBe(StopStatus.UNCONFIRMED);

        const statusChip = page.getByTestId('run-results-status-chip');
        await expect(statusChip).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        await expect(statusChip).toHaveText(LIVE_VIEW_COPY.chipStopUnconfirmed, {
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect(page.getByText(LIVE_VIEW_COPY.stopNotConfirmedLine).first()).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect(page.getByText(LIVE_VIEW_COPY.chipStopped, { exact: true })).toHaveCount(0);
        await waitForTerminalResultsLoaded(page, { expectedScenarioNames: [seeded.scenarioNames[0]] });
        await expect(page.getByText('Cancelling the run')).toHaveCount(0, {
          timeout: UI_READY_TIMEOUT_MS,
        });
        await captureUiReviewScreenshot(page, testInfo, 'voice-stop-unconfirmed');
        await monitor.assertClean({ minSamples: 1 });
      } finally {
        monitor.dispose();
      }
      return;
    }

    const trials = [
      makeTrial({
        call_execution_id: randomUUID(),
        scenario_key: 'voice-stop-unconf__t1',
        scenario_name: 'Confirm subscription tier',
        state: LiveTrialState.DONE,
        verdict: LiveTrialVerdict.PASSED,
        started_at: FIXTURE_TIMESTAMPS.startedAt,
        ended_at: FIXTURE_TIMESTAMPS.stopRequestedAt,
        turn_count: 2,
      }),
      makeTrial({
        call_execution_id: randomUUID(),
        scenario_key: 'voice-stop-unconf__t2',
        scenario_name: 'Escalated billing call',
        state: LiveTrialState.INTERRUPTED,
        verdict: null,
      }),
    ];

    const runningSnapshot = makeSnapshot({
      environmentId,
      runTestId,
      testExecutionId,
      status: LiveRunStatus.RUNNING,
      typeStage: LiveStageType.CALL,
      connector: LiveAgentConnector.VAPI,
      provider: 'vapi',
      counts: makeCounts({ queued: 2, running: 1, passed: 1 }),
      trials,
    });

    const unconfirmedStop = {
      status: StopStatus.UNCONFIRMED,
      kind: StopKind.PROVIDER,
      provider: 'Vapi',
      requested_at: FIXTURE_TIMESTAMPS.stopRequestedAt,
      confirmed_at: null,
      confirmed_by: 'provider_call_open',
      reason: 'user_canceled',
      check_window_minutes: 5,
      cleanup_grace_minutes: 10,
    };

    const unconfirmedSnapshot = makeSnapshot({
      environmentId,
      runTestId,
      testExecutionId,
      cursor: '29',
      status: LiveRunStatus.STOP_UNCONFIRMED,
      endedAt: FIXTURE_TIMESTAMPS.endedAt,
      typeStage: LiveStageType.CALL,
      connector: LiveAgentConnector.VAPI,
      provider: 'vapi',
      counts: makeCounts({ passed: 1, interrupted: 1, not_started: 2 }),
      stop: unconfirmedStop,
      stops: [unconfirmedStop],
      trials,
    });

    await installLiveViewRoutes(
      page,
      { environmentId, runTestId, testExecutionId },
      {
        snapshots: [runningSnapshot, unconfirmedSnapshot],
        callsV3: makeCallsV3FromSnapshot,
      },
    );
    const monitor = attachSnapshotSampleMonitor(page, testExecutionId);

    await page.goto(runDetailPageUrl(environmentId, runTestId, testExecutionId));
    await page.getByRole('button', { name: LIVE_VIEW_COPY.stopButton }).click({ timeout: UI_READY_TIMEOUT_MS });
    await page.getByRole('button', { name: LIVE_VIEW_COPY.stopConfirmAction, exact: true }).click();

    const mockStatusChip = page.getByTestId('run-results-status-chip');
    await expect(mockStatusChip).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    await expect(mockStatusChip).toHaveText(LIVE_VIEW_COPY.chipStopUnconfirmed, {
      timeout: UI_READY_TIMEOUT_MS,
    });
    await expect(page.getByText(LIVE_VIEW_COPY.stopNotConfirmedLine)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    await expect(page.getByText(LIVE_VIEW_COPY.chipStopped, { exact: true })).toHaveCount(0);
    await captureUiReviewScreenshot(page, testInfo, 'voice-stop-unconfirmed');
    await monitor.assertClean({ minSamples: 1 });
    monitor.dispose();
  },
);
