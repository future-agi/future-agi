import { randomUUID } from 'node:crypto';
import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import {
  assertSnapshotInvariants,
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
  submitEnvironmentRun,
  UI_READY_TIMEOUT_MS,
  type LiveRunSnapshot,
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
  'LV-E2E-012: Stalled guest triggers "No heartbeat for Ns" after 15 s and clears when events resume (T15)',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'LV-E2E-012',
      area: 'live-view',
      userGoal:
        'When a running guest emits no events for more than 15 seconds, the live header displays a ticking stalled notice based on last_event_at and clears it once guest events resume',
      steps: [
        'open a running simulation driven by stalled_guest',
        'verify no stalled notice appears while server_now - last_event_at <= 15 s',
        'when guest silence exceeds 15 s (without platform polls masking liveness), verify "No heartbeat for Ns — the run may be stalled" appears',
        'when guest events resume, verify the stalled line disappears and the run completes cleanly',
      ],
      backendChecks: [
        'GET /live/ keeps last_event_at frozen during guest silence (ignoring 15 s platform polls, T3)',
        'last_event_at advances when guest events resume and counts invariants hold on every sample',
      ],
      browserChecks: [
        '"No heartbeat for Ns — the run may be stalled" renders once server_now - last_event_at > 15 s',
        'stalled line disappears immediately after guest events resume',
      ],
    }),
  },
  async ({ page, actor }, testInfo) => {
    test.setTimeout(300_000);
    await configureLiveViewViewport(page);

    const mode = liveViewExecutionMode();
    let environmentId = 'env-stalled-guest';
    let runTestId: string = randomUUID();
    let testExecutionId: string = randomUUID();

    if (mode === LiveViewExecutionMode.STACK) {
      const seeded = seedLiveViewEnvironment({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        script: FakeGuestScript.STALLED_GUEST,
        speed: 1.5,
        preTerminalDelaySeconds: 10,
      });
      environmentId = seeded.environmentId;
      const created = await submitEnvironmentRun(actor.api, seeded);
      runTestId = created.run_test_id;
      testExecutionId = created.test_execution_id;

      const monitor = attachSnapshotSampleMonitor(page, testExecutionId);
      try {
        await page.goto(runDetailPageUrl(environmentId, runTestId, testExecutionId));
        await expect(page.getByText(LIVE_VIEW_COPY.chipRunning).first()).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect(page.getByText(LIVE_VIEW_COPY.stalledLine)).toBeVisible({ timeout: 45_000 });
        await captureUiReviewScreenshot(page, testInfo, 'stalled-no-heartbeat');

        await expect(page.getByText(LIVE_VIEW_COPY.stalledLine)).toHaveCount(0, {
          timeout: 45_000,
        });
        await expect(page.getByText(LIVE_VIEW_COPY.chipRunning).first()).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        const recoveredSnapshot = await actor.api.get<LiveRunSnapshot>(
          LIVE_VIEW_PATHS.liveSnapshot(testExecutionId),
        );
        assertSnapshotInvariants(recoveredSnapshot, 'stalled-recovered-running');
        expect(recoveredSnapshot.run.status).toBe(LiveRunStatus.RUNNING);
        await captureUiReviewScreenshot(page, testInfo, 'stalled-recovered-running');

        const terminalSnapshot = await pollLiveSnapshot(
          actor.api,
          testExecutionId,
          (snapshot) => snapshot.run.status === LiveRunStatus.COMPLETED,
          60_000,
        );
        assertSnapshotInvariants(terminalSnapshot, 'stalled-terminal');
        await expect(page.getByText(LIVE_VIEW_COPY.chipCompleted).first()).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await captureUiReviewScreenshot(page, testInfo, 'stalled-resumed-completed');
        await monitor.assertClean({ minSamples: 3 });
      } finally {
        monitor.dispose();
      }
      return;
    }

    const trials = [
      makeTrial({
        call_execution_id: randomUUID(),
        scenario_key: 'stalled__t1',
        scenario_name: 'Long-running order reconciliation',
        state: LiveTrialState.RUNNING,
        verdict: null,
        started_at: FIXTURE_TIMESTAMPS.startedAt,
        turn_count: 1,
      }),
    ];

    const healthySnapshot = makeSnapshot({
      environmentId,
      runTestId,
      testExecutionId,
      cursor: '8',
      status: LiveRunStatus.RUNNING,
      serverNow: FIXTURE_TIMESTAMPS.serverNowFresh,
      lastEventAt: FIXTURE_TIMESTAMPS.lastEventFresh,
      typeStage: LiveStageType.CHAT,
      connector: LiveAgentConnector.GITHUB,
      provider: null,
      counts: makeCounts({ running: 1 }),
      listenLive: { available: false, reason: LiveListenUnavailableReason.PROVIDER_UNSUPPORTED },
      trials,
    });

    const stalledSnapshot = makeSnapshot({
      environmentId,
      runTestId,
      testExecutionId,
      cursor: '8',
      status: LiveRunStatus.RUNNING,
      serverNow: FIXTURE_TIMESTAMPS.serverNowStalled,
      lastEventAt: FIXTURE_TIMESTAMPS.lastEventStalled,
      typeStage: LiveStageType.CHAT,
      connector: LiveAgentConnector.GITHUB,
      provider: null,
      counts: makeCounts({ running: 1 }),
      listenLive: { available: false, reason: LiveListenUnavailableReason.PROVIDER_UNSUPPORTED },
      trials,
    });

    const resumedSnapshot = makeSnapshot({
      environmentId,
      runTestId,
      testExecutionId,
      cursor: '14',
      status: LiveRunStatus.RUNNING,
      serverNow: FIXTURE_TIMESTAMPS.endedAt,
      lastEventAt: '2026-12-04T10:15:58.000Z',
      typeStage: LiveStageType.CHAT,
      connector: LiveAgentConnector.GITHUB,
      provider: null,
      counts: makeCounts({ passed: 1 }),
      listenLive: { available: false, reason: LiveListenUnavailableReason.PROVIDER_UNSUPPORTED },
      trials: [
        {
          ...trials[0],
          state: LiveTrialState.DONE,
          verdict: LiveTrialVerdict.PASSED,
          ended_at: FIXTURE_TIMESTAMPS.endedAt,
        },
      ],
    });

    const controller = await installLiveViewRoutes(
      page,
      { environmentId, runTestId, testExecutionId },
      {
        snapshots: [healthySnapshot, stalledSnapshot, resumedSnapshot],
        callsV3: makeCallsV3FromSnapshot,
      },
    );
    const monitor = attachSnapshotSampleMonitor(page, testExecutionId);

    await page.goto(runDetailPageUrl(environmentId, runTestId, testExecutionId));
    await expect(page.getByText(LIVE_VIEW_COPY.stalledLine)).toHaveCount(0);

    controller.advanceSnapshot();
    await expect(page.getByText(LIVE_VIEW_COPY.stalledLine)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    await captureUiReviewScreenshot(page, testInfo, 'stalled-no-heartbeat');

    controller.advanceSnapshot();
    await expect(page.getByText(LIVE_VIEW_COPY.stalledLine)).toHaveCount(0);
    await captureUiReviewScreenshot(page, testInfo, 'stalled-cleared');
    await monitor.assertClean({ minSamples: 1 });
    monitor.dispose();
  },
);
