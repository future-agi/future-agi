import { randomUUID } from 'node:crypto';
import { test, expect } from './live-view-fixture';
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
  waitForTerminalResultsLoaded,
  type LiveTrialEvidenceResponse,
  type RunSubmitConfirmed,
} from './helpers';
import {
  FIXTURE_TIMESTAMPS,
  makeCallsV3FromSnapshot,
  makeCounts,
  makeEmptyFinalTrialEvidence,
  makeSnapshot,
  makeTrial,
} from './fixtures';

test(
  'LV-E2E-013: Legacy pre-v1.4 guest with zero turn/heartbeat events renders trial-level live page with no errors (T5)',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'LV-E2E-013',
      area: 'live-view',
      userGoal:
        'A run executed by an older ALK guest that emits only scenario_started, terminal, and receipts renders cleanly at trial granularity with zero runtime errors and hands off to results',
      steps: [
        'open a running simulation driven by legacy_guest_no_turns (zero scenario_turn, heartbeat, or scenario_grading events)',
        'verify scenario rows progress at trial granularity without console or uncaught page errors',
        'verify counts invariants hold on every snapshot sample',
        'wait for completion and verify clean in-place hand-off to results',
      ],
      backendChecks: [
        'GET /live/ derives trial-level states and counts invariants without v1.4 turn/grading events (T5)',
        'GET /live/trials/{id}/ serves empty turns with receipt-backed subgoals and evals when final=true',
      ],
      browserChecks: [
        'zero uncaught page errors occur when turns are absent',
        'live page transitions to Completed results once receipts land',
      ],
    }),
  },
  async ({ page, actor }, testInfo) => {
    test.setTimeout(300_000);
    await configureLiveViewViewport(page);

    const pageErrors: Error[] = [];
    page.on('pageerror', (error) => pageErrors.push(error));

    const mode = liveViewExecutionMode();
    let environmentId = 'env-legacy-guest';
    let runTestId: string = randomUUID();
    let testExecutionId: string = randomUUID();

    if (mode === LiveViewExecutionMode.STACK) {
      const seeded = seedLiveViewEnvironment({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        script: FakeGuestScript.LEGACY_GUEST_NO_TURNS,
        speed: 1,
        // Hold trial 1 active long enough for cold browser navigation on slower CI stacks
        // to observe the live Running state with done/running/queued trials before completion.
        trialActiveDelaySeconds: 35,
        trialActiveDelayRef: 1,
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

        const liveSnapshot = await pollLiveSnapshot(
          actor.api,
          testExecutionId,
          (snapshot) =>
            snapshot.run.status === LiveRunStatus.RUNNING &&
            snapshot.run.counts.done >= 1 &&
            snapshot.run.counts.running >= 1 &&
            snapshot.run.counts.queued >= 1,
          30_000,
        );
        assertSnapshotInvariants(liveSnapshot, 'legacy-guest-live-running');

        const doneTrial = liveSnapshot.trials.find((trial) => trial.state === LiveTrialState.DONE);
        const runningTrial = liveSnapshot.trials.find(
          (trial) => trial.state === LiveTrialState.RUNNING,
        );
        const queuedTrial = liveSnapshot.trials.find(
          (trial) => trial.state === LiveTrialState.QUEUED,
        );
        expect(doneTrial).toBeDefined();
        expect(runningTrial).toBeDefined();
        expect(queuedTrial).toBeDefined();

        for (const trial of liveSnapshot.trials) {
          await expect(page.getByText(trial.scenario_name).first()).toBeVisible({
            timeout: UI_READY_TIMEOUT_MS,
          });
        }
        // Assert rendered trial state badges for finished (Done/Passed), active (Running), and pending (Queued) trials.
        await expect(page.getByText(/^Done$/i).first()).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect(page.getByText(/^Passed$/i).first()).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect(page.getByText(/^Running$/i).nth(1)).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect(page.getByText(/^Queued$/i).first()).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });

        await page.getByText(runningTrial!.scenario_name).first().click({
          timeout: UI_READY_TIMEOUT_MS,
        });
        const liveEvidence = await actor.api.get<LiveTrialEvidenceResponse>(
          LIVE_VIEW_PATHS.liveTrial(testExecutionId, runningTrial!.call_execution_id),
        );
        expect(liveEvidence.turns).toEqual([]);
        expect(pageErrors).toEqual([]);
        await captureUiReviewScreenshot(page, testInfo, 'legacy-guest-live-running');

        const terminalSnapshot = await pollLiveSnapshot(
          actor.api,
          testExecutionId,
          (snapshot) => snapshot.run.status === LiveRunStatus.COMPLETED,
          90_000,
        );
        assertSnapshotInvariants(terminalSnapshot, 'legacy-guest-terminal');
        expect(terminalSnapshot.run.counts.passed).toBe(2);
        expect(terminalSnapshot.run.counts.failed).toBe(1);
        await expect(page.getByText(LIVE_VIEW_COPY.chipCompleted).first()).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await waitForTerminalResultsLoaded(page, {
          expectedScenarioNames: seeded.scenarioNames,
        });
        await captureUiReviewScreenshot(page, testInfo, 'legacy-guest-completed');
        expect(pageErrors).toEqual([]);
        await monitor.assertClean({ minSamples: 2 });
      } finally {
        monitor.dispose();
      }
      return;
    }

    const trialsRunning = [
      makeTrial({
        call_execution_id: randomUUID(),
        scenario_key: 'legacy__t1',
        scenario_name: 'Answer billing FAQ',
        state: LiveTrialState.DONE,
        verdict: LiveTrialVerdict.PASSED,
        started_at: FIXTURE_TIMESTAMPS.startedAt,
        ended_at: FIXTURE_TIMESTAMPS.lastEventFresh,
        turn_count: 0,
      }),
      makeTrial({
        call_execution_id: randomUUID(),
        scenario_key: 'legacy__t2',
        scenario_name: 'Lookup support hours',
        state: LiveTrialState.RUNNING,
        verdict: null,
        started_at: FIXTURE_TIMESTAMPS.lastEventFresh,
        turn_count: 0,
      }),
      makeTrial({
        call_execution_id: randomUUID(),
        scenario_key: 'legacy__t3',
        scenario_name: 'Verify refund cap',
        state: LiveTrialState.QUEUED,
        verdict: null,
        turn_count: 0,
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
      counts: makeCounts({ queued: 1, running: 1, passed: 1 }),
      listenLive: { available: false, reason: LiveListenUnavailableReason.PROVIDER_UNSUPPORTED },
      trials: trialsRunning,
    });

    const completedSnapshot = makeSnapshot({
      environmentId,
      runTestId,
      testExecutionId,
      cursor: '15',
      status: LiveRunStatus.COMPLETED,
      endedAt: FIXTURE_TIMESTAMPS.endedAt,
      typeStage: LiveStageType.CHAT,
      connector: LiveAgentConnector.GITHUB,
      provider: null,
      counts: makeCounts({ passed: 2, failed: 1 }),
      listenLive: { available: false, reason: LiveListenUnavailableReason.PROVIDER_UNSUPPORTED },
      trials: [
        trialsRunning[0],
        { ...trialsRunning[1], state: LiveTrialState.DONE, verdict: LiveTrialVerdict.PASSED, ended_at: FIXTURE_TIMESTAMPS.endedAt },
        { ...trialsRunning[2], state: LiveTrialState.DONE, verdict: LiveTrialVerdict.FAILED, ended_at: FIXTURE_TIMESTAMPS.endedAt },
      ],
    });

    const controller = await installLiveViewRoutes(
      page,
      { environmentId, runTestId, testExecutionId },
      {
        snapshots: [runningSnapshot, completedSnapshot],
        defaultTrialEvidence: makeEmptyFinalTrialEvidence(),
        callsV3: makeCallsV3FromSnapshot,
      },
    );
    const monitor = attachSnapshotSampleMonitor(page, testExecutionId);

    await page.goto(runDetailPageUrl(environmentId, runTestId, testExecutionId));
    await expect(page.getByText('Answer billing FAQ')).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    await expect(page.getByText('Lookup support hours')).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    await captureUiReviewScreenshot(page, testInfo, 'legacy-guest-running');

    controller.advanceSnapshot();
    await expect(page.getByText(LIVE_VIEW_COPY.chipCompleted)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    await captureUiReviewScreenshot(page, testInfo, 'legacy-guest-completed');
    expect(pageErrors).toEqual([]);
    await monitor.assertClean({ minSamples: 1 });
    monitor.dispose();
  },
);
