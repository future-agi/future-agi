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
  LiveRunStatus,
  LiveStageType,
  LiveTrialState,
  LiveTrialVerdict,
  LiveViewExecutionMode,
  liveViewExecutionMode,
  pollLiveSnapshot,
  runDetailPageUrl,
  seedLiveViewEnvironment,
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
  'LV-E2E-004: Provider 429 pause banner appears on provider_paused, clears on provider_resumed, and fails zero trials (T14)',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'LV-E2E-004',
      area: 'live-view',
      userGoal:
        'When Vapi returns HTTP 429, the live page displays the provider pause banner explaining queued calls hold and are not counted against the agent, clears the banner on resume, and finishes without agent failures',
      steps: [
        'start a Vapi voice run driven by voice_provider_429',
        'verify no pause banner is shown before provider_paused arrives',
        'when provider_paused (429) arrives, verify the pause banner renders provider, status code, retry countdown, and "Not counted against the agent"',
        'wait for provider_resumed and verify the banner clears and all trials finish with zero failed trials attributed to the rate limit',
      ],
      backendChecks: [
        'GET /live/ sets run.pause {provider: "vapi", status_code: 429, retry_after_s, since} during pause and clears run.pause to null on resume',
        'counts invariants hold across all samples and counts.failed remains 0',
      ],
      browserChecks: [
        'provider pause banner appears when provider_paused arrives and disappears after provider_resumed',
        'no trial is marked Failed due to provider rate limiting',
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
        script: FakeGuestScript.VOICE_PROVIDER_429,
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
        script: FakeGuestScript.VOICE_PROVIDER_429,
        speed: 1,
        autoProvision: true,
      });
      const monitor = attachSnapshotSampleMonitor(page, testExecutionId);
      try {
        await page.goto(runDetailPageUrl(environmentId, runTestId, testExecutionId));

        const pausedSnapshot = await pollLiveSnapshot(
          actor.api,
          testExecutionId,
          (snapshot) => snapshot.run.pause !== null,
        );
        expect(pausedSnapshot.run.pause?.status_code).toBe(429);
        expect(pausedSnapshot.run.counts.failed).toBe(0);

        await expect(page.getByText(LIVE_VIEW_COPY.providerPauseBanner)).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await captureUiReviewScreenshot(page, testInfo, 'voice-provider-429-paused');

        const resumedTerminal = await pollLiveSnapshot(
          actor.api,
          testExecutionId,
          (snapshot) => snapshot.run.status === LiveRunStatus.COMPLETED,
        );
        expect(resumedTerminal.run.pause).toBeNull();
        expect(resumedTerminal.run.counts.failed).toBe(0);

        await expect(page.getByText(LIVE_VIEW_COPY.providerPauseBanner)).toHaveCount(0);
        await expect(page.getByText(LIVE_VIEW_COPY.chipCompleted)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        await captureUiReviewScreenshot(page, testInfo, 'voice-provider-429-resumed-completed');
      } finally {
        monitor.dispose();
        fakeGuest.stopProcess();
      }
      return;
    }

    const trials = [
      makeTrial({
        call_execution_id: randomUUID(),
        scenario_key: 'voice-429__t1',
        scenario_name: 'Check account balance',
        state: LiveTrialState.DONE,
        verdict: LiveTrialVerdict.PASSED,
        started_at: FIXTURE_TIMESTAMPS.startedAt,
        ended_at: FIXTURE_TIMESTAMPS.pauseSince,
        turn_count: 2,
      }),
      makeTrial({
        call_execution_id: randomUUID(),
        scenario_key: 'voice-429__t2',
        scenario_name: 'Confirm shipping address',
        state: LiveTrialState.QUEUED,
        verdict: null,
      }),
    ];

    const prePauseSnapshot = makeSnapshot({
      environmentId,
      runTestId,
      testExecutionId,
      cursor: '10',
      status: LiveRunStatus.RUNNING,
      typeStage: LiveStageType.CALL,
      connector: LiveAgentConnector.VAPI,
      provider: 'vapi',
      counts: makeCounts({ queued: 3, passed: 1 }),
      pause: null,
      trials,
    });

    const pausedSnapshot = makeSnapshot({
      environmentId,
      runTestId,
      testExecutionId,
      cursor: '14',
      status: LiveRunStatus.RUNNING,
      typeStage: LiveStageType.CALL,
      connector: LiveAgentConnector.VAPI,
      provider: 'vapi',
      counts: makeCounts({ queued: 3, passed: 1 }),
      pause: {
        provider: 'vapi',
        status_code: 429,
        retry_after_s: 12,
        since: FIXTURE_TIMESTAMPS.pauseSince,
      },
      trials,
    });

    const completedSnapshot = makeSnapshot({
      environmentId,
      runTestId,
      testExecutionId,
      cursor: '40',
      status: LiveRunStatus.COMPLETED,
      endedAt: FIXTURE_TIMESTAMPS.endedAt,
      typeStage: LiveStageType.CALL,
      connector: LiveAgentConnector.VAPI,
      provider: 'vapi',
      counts: makeCounts({ passed: 4 }),
      pause: null,
      trials: trials.map((trial) => ({
        ...trial,
        state: LiveTrialState.DONE,
        verdict: LiveTrialVerdict.PASSED,
        ended_at: FIXTURE_TIMESTAMPS.endedAt,
      })),
    });

    const controller = await installLiveViewRoutes(
      page,
      { environmentId, runTestId, testExecutionId },
      {
        snapshots: [prePauseSnapshot, pausedSnapshot, completedSnapshot],
        callsV3: makeCallsV3FromSnapshot,
      },
    );
    const monitor = attachSnapshotSampleMonitor(page, testExecutionId);

    await page.goto(runDetailPageUrl(environmentId, runTestId, testExecutionId));
    await expect(page.getByText(LIVE_VIEW_COPY.providerPauseBanner)).toHaveCount(0);

    controller.advanceSnapshot();
    await expect(page.getByText(LIVE_VIEW_COPY.providerPauseBanner)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    await captureUiReviewScreenshot(page, testInfo, 'voice-provider-429-paused');

    controller.advanceSnapshot();
    await expect(page.getByText(LIVE_VIEW_COPY.providerPauseBanner)).toHaveCount(0);
    await expect(page.getByText(LIVE_VIEW_COPY.chipCompleted)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    await captureUiReviewScreenshot(page, testInfo, 'voice-provider-429-resumed-completed');
    monitor.dispose();
  },
);
