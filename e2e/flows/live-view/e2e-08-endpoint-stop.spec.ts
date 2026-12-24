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
  'LV-E2E-008: Remote endpoint stop keeps Stop requested and can\'t be confirmed copy permanently',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'LV-E2E-008',
      area: 'live-view',
      userGoal:
        'When a developer stops an agent running at its own remote endpoint URL, the UI explains that stop cannot be confirmed on the customer host and never switches to Stopped',
      steps: [
        'open a running remote endpoint agent driven by endpoint_stop_never_confirmed',
        'click Stop simulation and confirm Stop run',
        'verify Stop requested chip and "can\'t be confirmed" explanation stay visible once the run settles',
        'verify Stopped chip never appears',
      ],
      backendChecks: [
        'GET /live/ keeps run.stop.kind == endpoint and run.stop.status == requested with confirmed_at == null',
        'counts invariants hold across every snapshot sample',
      ],
      browserChecks: [
        'chip remains Stop requested and never reads Stopped',
        'stop note displays "can\'t be confirmed" and "This agent runs at its own URL, so we can\'t see it stop."',
      ],
    }),
  },
  async ({ page, actor }, testInfo) => {
    test.setTimeout(300_000);
    await configureLiveViewViewport(page);

    const mode = liveViewExecutionMode();
    let environmentId = 'env-remote-endpoint';
    let runTestId: string = randomUUID();
    let testExecutionId: string = randomUUID();

    if (mode === LiveViewExecutionMode.STACK) {
      const seeded = seedLiveViewEnvironment({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        script: FakeGuestScript.ENDPOINT_STOP_NEVER_CONFIRMED,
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

        const settledSnapshot = await pollLiveSnapshot(
          actor.api,
          testExecutionId,
          (snapshot) =>
            snapshot.run.stop?.kind === StopKind.ENDPOINT &&
            snapshot.run.ended_at !== null,
        );
        expect(settledSnapshot.run.stop?.status).toBe(StopStatus.REQUESTED);
        expect(settledSnapshot.run.stop?.confirmed_at).toBeNull();

        const resultsStatusChip = page.getByTestId('run-results-status-chip');
        await expect(resultsStatusChip).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        await expect(resultsStatusChip).toHaveText(LIVE_VIEW_COPY.chipStopRequested, {
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect(resultsStatusChip).not.toHaveText(LIVE_VIEW_COPY.chipStopUnconfirmed);
        const stopBanner = page.getByTestId('live-stop-banner');
        await expect(stopBanner).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        await expect(stopBanner).toHaveAttribute('role', 'alert');
        await expect(stopBanner).toHaveClass(/Warning/i);
        await expect(page.getByText(LIVE_VIEW_COPY.endpointCantBeConfirmedLine).first()).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect(page.getByText(LIVE_VIEW_COPY.chipStopped, { exact: true })).toHaveCount(0);
        await waitForTerminalResultsLoaded(page, { expectedScenarioNames: [seeded.scenarioNames[0]] });
        await expect(page.getByText('Cancelling the run')).toHaveCount(0, {
          timeout: UI_READY_TIMEOUT_MS,
        });
        await captureUiReviewScreenshot(page, testInfo, 'endpoint-stop-cant-be-confirmed');
        await monitor.assertClean({ minSamples: 1 });
      } finally {
        monitor.dispose();
      }
      return;
    }

    const trials = [
      makeTrial({
        call_execution_id: randomUUID(),
        scenario_key: 'endpoint-stop__t1',
        scenario_name: 'Return policy inquiry',
        state: LiveTrialState.DONE,
        verdict: LiveTrialVerdict.PASSED,
        started_at: FIXTURE_TIMESTAMPS.startedAt,
        ended_at: FIXTURE_TIMESTAMPS.stopRequestedAt,
        turn_count: 2,
      }),
      makeTrial({
        call_execution_id: randomUUID(),
        scenario_key: 'endpoint-stop__t2',
        scenario_name: 'International return shipment',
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
      connector: LiveAgentConnector.REMOTE,
      provider: null,
      counts: makeCounts({ queued: 2, running: 1, passed: 1 }),
      listenLive: { available: false, reason: LiveListenUnavailableReason.PROVIDER_UNSUPPORTED },
      trials,
    });

    const endpointStop = {
      status: StopStatus.REQUESTED,
      kind: StopKind.ENDPOINT,
      provider: null,
      requested_at: FIXTURE_TIMESTAMPS.stopRequestedAt,
      confirmed_at: null,
      confirmed_by: null,
      reason: 'user_canceled',
      check_window_minutes: null,
      cleanup_grace_minutes: null,
    };

    const settledEndpointStopSnapshot = makeSnapshot({
      environmentId,
      runTestId,
      testExecutionId,
      cursor: '26',
      status: LiveRunStatus.STOP_UNCONFIRMED,
      endedAt: FIXTURE_TIMESTAMPS.endedAt,
      typeStage: LiveStageType.CHAT,
      connector: LiveAgentConnector.REMOTE,
      provider: null,
      counts: makeCounts({ passed: 1, interrupted: 1, not_started: 2 }),
      stop: endpointStop,
      stops: [endpointStop],
      listenLive: { available: false, reason: LiveListenUnavailableReason.PROVIDER_UNSUPPORTED },
      trials,
    });

    await installLiveViewRoutes(
      page,
      { environmentId, runTestId, testExecutionId },
      {
        snapshots: [runningSnapshot, settledEndpointStopSnapshot],
        callsV3: makeCallsV3FromSnapshot,
      },
    );
    const monitor = attachSnapshotSampleMonitor(page, testExecutionId);

    await page.goto(runDetailPageUrl(environmentId, runTestId, testExecutionId));
    await page.getByRole('button', { name: LIVE_VIEW_COPY.stopButton }).click({ timeout: UI_READY_TIMEOUT_MS });
    await page.getByRole('button', { name: LIVE_VIEW_COPY.stopConfirmAction, exact: true }).click();

    const mockResultsStatusChip = page.getByTestId('run-results-status-chip');
    await expect(mockResultsStatusChip).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    await expect(mockResultsStatusChip).toHaveText(LIVE_VIEW_COPY.chipStopRequested, {
      timeout: UI_READY_TIMEOUT_MS,
    });
    await expect(page.getByText(LIVE_VIEW_COPY.endpointCantBeConfirmedLine)).toBeVisible({
      timeout: UI_READY_TIMEOUT_MS,
    });
    const mockStopBanner = page.getByTestId('live-stop-banner');
    await expect(mockStopBanner).toHaveClass(/Warning/i);
    await expect(page.getByText(LIVE_VIEW_COPY.endpointOwnUrlLine)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    await expect(page.getByText(LIVE_VIEW_COPY.chipStopped, { exact: true })).toHaveCount(0);
    await captureUiReviewScreenshot(page, testInfo, 'endpoint-stop-cant-be-confirmed');
    await monitor.assertClean({ minSamples: 1 });
    monitor.dispose();
  },
);
