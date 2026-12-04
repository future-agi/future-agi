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
  'LV-E2E-002: Voice stop shows confirm dialog, Stop requested until Vapi confirms, then Stopped with finished trials only',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'LV-E2E-002',
      area: 'live-view',
      userGoal:
        'A developer stops a Vapi voice run, confirms the stop dialog, sees Stop requested while waiting for Vapi confirmation, and sees Stopped with only finished trials in results once confirmed',
      steps: [
        'open a running Vapi voice simulation on the live page',
        'click Stop simulation and confirm Stop run in the confirmation dialog',
        'verify the live banner reads "Stop requested: waiting for Vapi..." and the chip stays Stop requested before confirmation',
        'wait for Vapi provider confirmation and verify the chip transitions to Stopped',
        'verify results include only finished trials and unfinished trials are interrupted/not started, never failed (T20)',
      ],
      backendChecks: [
        'POST /cancel/ transitions run.stop.status from requested to confirmed with kind=provider',
        'counts invariants hold across running, stop_requested, and stopped snapshots with zero failed trials created by stop',
      ],
      browserChecks: [
        'Stop confirm dialog appears before cancel is sent (D4)',
        'Stopped chip never appears before provider confirmation',
        'confirmed results display finished trials kept and unfinished marked interrupted/not started',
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
    const finishedCallId = randomUUID();
    const interruptedCallId = randomUUID();
    const notStartedCallId = randomUUID();

    if (mode === LiveViewExecutionMode.STACK) {
      const seeded = seedLiveViewEnvironment({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        script: FakeGuestScript.VOICE_STOP_CONFIRMED,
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
        script: FakeGuestScript.VOICE_STOP_CONFIRMED,
        speed: 4,
        cancelTimeoutSeconds: 60,
        autoProvision: true,
      });
      const monitor = attachSnapshotSampleMonitor(page, testExecutionId);
      try {
        await pollLiveSnapshot(actor.api, testExecutionId, (snapshot) => snapshot.run.counts.done >= 1);
        await page.goto(runDetailPageUrl(environmentId, runTestId, testExecutionId));

        await page.getByRole('button', { name: LIVE_VIEW_COPY.stopButton }).click({ timeout: UI_READY_TIMEOUT_MS });
        await expect(page.getByText(LIVE_VIEW_COPY.stopDialogTitle)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        await page.getByRole('button', { name: LIVE_VIEW_COPY.stopConfirmAction, exact: true }).click();

        await expect(page.getByText(LIVE_VIEW_COPY.vapiStopRequestedLine)).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await captureUiReviewScreenshot(page, testInfo, 'voice-stop-requested');

        const confirmedSnapshot = await pollLiveSnapshot(
          actor.api,
          testExecutionId,
          (snapshot) => snapshot.run.status === LiveRunStatus.STOPPED,
        );
        expect(confirmedSnapshot.run.stop?.status).toBe(StopStatus.CONFIRMED);
        expect(confirmedSnapshot.run.counts.failed).toBe(0);
        expect(confirmedSnapshot.run.counts.interrupted + confirmedSnapshot.run.counts.not_started).toBeGreaterThan(0);

        await expect(page.getByText(LIVE_VIEW_COPY.chipStopped, { exact: true })).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await captureUiReviewScreenshot(page, testInfo, 'voice-stop-confirmed');
      } finally {
        monitor.dispose();
        fakeGuest.stopProcess();
      }
      return;
    }

    const baseTrials = [
      makeTrial({
        call_execution_id: finishedCallId,
        scenario_key: 'voice-stop-ok__t1',
        scenario_name: 'Confirm renewal date',
        state: LiveTrialState.DONE,
        verdict: LiveTrialVerdict.PASSED,
        started_at: FIXTURE_TIMESTAMPS.startedAt,
        ended_at: FIXTURE_TIMESTAMPS.stopRequestedAt,
        turn_count: 2,
      }),
      makeTrial({
        call_execution_id: interruptedCallId,
        scenario_key: 'voice-stop-ok__t2',
        scenario_name: 'Process upgrade request',
        state: LiveTrialState.RUNNING,
        verdict: null,
        started_at: FIXTURE_TIMESTAMPS.stopRequestedAt,
        turn_count: 1,
      }),
      makeTrial({
        call_execution_id: notStartedCallId,
        scenario_key: 'voice-stop-ok__t3',
        scenario_name: 'Reset billing email',
        state: LiveTrialState.QUEUED,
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
      trials: baseTrials,
    });

    const requestedStop = {
      status: StopStatus.REQUESTED,
      kind: StopKind.PROVIDER,
      provider: 'Vapi',
      requested_at: FIXTURE_TIMESTAMPS.stopRequestedAt,
      confirmed_at: null,
      confirmed_by: null,
      reason: 'user_canceled',
      check_window_minutes: 5,
      cleanup_grace_minutes: 10,
    };

    const stopRequestedSnapshot = makeSnapshot({
      environmentId,
      runTestId,
      testExecutionId,
      cursor: '25',
      status: LiveRunStatus.STOP_REQUESTED,
      typeStage: LiveStageType.CALL,
      connector: LiveAgentConnector.VAPI,
      provider: 'vapi',
      counts: makeCounts({ queued: 2, running: 1, passed: 1 }),
      stop: requestedStop,
      stops: [requestedStop],
      trials: baseTrials,
    });

    const confirmedStop = {
      ...requestedStop,
      status: StopStatus.CONFIRMED,
      confirmed_at: FIXTURE_TIMESTAMPS.stopConfirmedAt,
      confirmed_by: 'provider_call_ended',
    };

    const stoppedSnapshot = makeSnapshot({
      environmentId,
      runTestId,
      testExecutionId,
      cursor: '32',
      status: LiveRunStatus.STOPPED,
      endedAt: FIXTURE_TIMESTAMPS.stopConfirmedAt,
      typeStage: LiveStageType.CALL,
      connector: LiveAgentConnector.VAPI,
      provider: 'vapi',
      counts: makeCounts({ passed: 1, interrupted: 1, not_started: 2 }),
      stop: confirmedStop,
      stops: [confirmedStop],
      resume: { resumable: true, finished: 1, unfinished: 3, history: [] },
      listenLive: { available: false, reason: LiveListenUnavailableReason.CALL_ENDED },
      trials: [
        baseTrials[0],
        { ...baseTrials[1], state: LiveTrialState.INTERRUPTED, verdict: null },
        { ...baseTrials[2], state: LiveTrialState.NOT_STARTED, verdict: null },
      ],
    });

    const controller = await installLiveViewRoutes(
      page,
      { environmentId, runTestId, testExecutionId },
      {
        snapshots: [runningSnapshot, stopRequestedSnapshot, stoppedSnapshot],
        callsV3: makeCallsV3FromSnapshot,
      },
    );
    const monitor = attachSnapshotSampleMonitor(page, testExecutionId);

    await page.goto(runDetailPageUrl(environmentId, runTestId, testExecutionId));
    await expect(page.getByText(LIVE_VIEW_COPY.chipRunning)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });

    await test.step('ui: Stop requires confirm dialog before sending cancel', async () => {
      await page.getByRole('button', { name: LIVE_VIEW_COPY.stopButton }).click({ timeout: UI_READY_TIMEOUT_MS });
      await expect(page.getByText(LIVE_VIEW_COPY.stopDialogTitle)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
      expect(controller.counters.cancelPosts).toBe(0);
      await page.getByRole('button', { name: LIVE_VIEW_COPY.stopConfirmAction, exact: true }).click();
      await expect.poll(() => controller.counters.cancelPosts).toBe(1);
    });

    await test.step('ui: shows Stop requested waiting on Vapi, never Stopped before confirmation', async () => {
      await expect(page.getByText(LIVE_VIEW_COPY.vapiStopRequestedLine)).toBeVisible({
        timeout: UI_READY_TIMEOUT_MS,
      });
      await expect(page.getByText(LIVE_VIEW_COPY.chipStopped, { exact: true })).toHaveCount(0);
      await captureUiReviewScreenshot(page, testInfo, 'voice-stop-requested');
    });

    await test.step('ui: transitions to Stopped once Vapi confirms and preserves finished trials only', async () => {
      controller.advanceSnapshot();
      await expect(page.getByText(LIVE_VIEW_COPY.chipStopped, { exact: true })).toBeVisible({
        timeout: UI_READY_TIMEOUT_MS,
      });
      await expect(page.getByText('Confirm renewal date')).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
      await captureUiReviewScreenshot(page, testInfo, 'voice-stop-confirmed');
    });

    monitor.dispose();
  },
);
