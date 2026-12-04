import { randomUUID } from 'node:crypto';
import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import {
  attachSnapshotSampleMonitor,
  captureUiReviewScreenshot,
  configureLiveViewViewport,
  installLiveViewRoutes,
  LIVE_VIEW_COPY,
  LiveAgentConnector,
  LiveEpochStep,
  LiveListenUnavailableReason,
  LiveRunStatus,
  LiveStageType,
  LiveTrialState,
  LiveTrialVerdict,
  runDetailPageUrl,
  UI_READY_TIMEOUT_MS,
} from './helpers';
import {
  FIXTURE_TIMESTAMPS,
  makeCallsV3FromSnapshot,
  makeCounts,
  makeSnapshot,
  makeTrial,
} from './fixtures';

const EPOCH_ISSUE_ID = 'ISS-4603';

test(
  'LV-E2E-016: Epoch reproduce plays on the live page with the Epoch bar and hands off to the Epoch page',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'LV-E2E-016',
      area: 'live-view',
      userGoal:
        'When an Epoch reproduce step starts from an Error Feed issue, the live page shows the Epoch bar ("Epoch for ISS-... · step 1, reproduce on today\'s agent · View epoch progress") and hands off to the Epoch progress page',
      steps: [
        'open the Error Feed issue and review drafted reproduce scenarios through Run Epoch -> Use drafts',
        'open the reproduce execution on the live page with run.epoch linked to the fix_run',
        'verify the Epoch bar displays the issue ID, "step 1, reproduce on today\'s agent", and "View epoch progress" link',
        'wait for the reproduce run to finish and verify hand-off / navigation to the Epoch page URL',
      ],
      backendChecks: [
        'GET /live/ returns run.epoch {fix_run_id, issue_id, step: "reproduce", url}',
        'counts invariants hold across running and completed snapshots of the reproduce step',
      ],
      browserChecks: [
        'Epoch bar stays visible while reproducing and displays "View epoch progress"',
        'clicking View epoch progress (or hand-off) opens the Epoch progress page URL',
      ],
    }),
  },
  async ({ page }, testInfo) => {
    test.setTimeout(240_000);
    await configureLiveViewViewport(page);

    const environmentId = 'env-voice-support';
    const runTestId = randomUUID();
    const testExecutionId = randomUUID();
    const fixRunId = randomUUID();
    const epochPageUrl = `/dashboard/simulate/environments/${environmentId}/epochs/${fixRunId}`;

    const epochContext = {
      fix_run_id: fixRunId,
      issue_id: EPOCH_ISSUE_ID,
      step: LiveEpochStep.REPRODUCE,
      url: epochPageUrl,
    };

    const trials = [
      makeTrial({
        call_execution_id: randomUUID(),
        scenario_key: 'epoch-draft__t1',
        scenario_name: 'Drafted refund threshold failure #1',
        critical: true,
        state: LiveTrialState.DONE,
        verdict: LiveTrialVerdict.FAILED,
        started_at: FIXTURE_TIMESTAMPS.startedAt,
        ended_at: FIXTURE_TIMESTAMPS.lastEventFresh,
        turn_count: 4,
      }),
      makeTrial({
        call_execution_id: randomUUID(),
        scenario_key: 'epoch-draft__t2',
        scenario_name: 'Drafted refund threshold failure #2',
        critical: true,
        state: LiveTrialState.RUNNING,
        verdict: null,
        started_at: FIXTURE_TIMESTAMPS.lastEventFresh,
        turn_count: 2,
      }),
    ];

    const reproducingSnapshot = makeSnapshot({
      environmentId,
      runTestId,
      testExecutionId,
      status: LiveRunStatus.RUNNING,
      typeStage: LiveStageType.CALL,
      connector: LiveAgentConnector.VAPI,
      provider: 'vapi',
      counts: makeCounts({ queued: 3, running: 1, failed: 1 }),
      critical: { total: 2, passed: 0, failed: 1 },
      epoch: epochContext,
      trials,
    });

    const reproducedSnapshot = makeSnapshot({
      environmentId,
      runTestId,
      testExecutionId,
      cursor: '42',
      status: LiveRunStatus.COMPLETED,
      endedAt: FIXTURE_TIMESTAMPS.endedAt,
      typeStage: LiveStageType.CALL,
      connector: LiveAgentConnector.VAPI,
      provider: 'vapi',
      counts: makeCounts({ passed: 2, failed: 3 }),
      critical: { total: 2, passed: 0, failed: 2 },
      epoch: epochContext,
      listenLive: { available: false, reason: LiveListenUnavailableReason.CALL_ENDED },
      trials: [
        trials[0],
        {
          ...trials[1],
          state: LiveTrialState.DONE,
          verdict: LiveTrialVerdict.FAILED,
          ended_at: FIXTURE_TIMESTAMPS.endedAt,
        },
      ],
    });

    const controller = await installLiveViewRoutes(
      page,
      { environmentId, runTestId, testExecutionId },
      {
        snapshots: [reproducingSnapshot, reproducedSnapshot],
        callsV3: makeCallsV3FromSnapshot,
      },
    );

    await page.route(new RegExp(`/simulate/fix-runs/${fixRunId}/$`), (route) =>
      route.fulfill({
        status: 200,
        json: {
          id: fixRunId,
          issue_id: EPOCH_ISSUE_ID,
          status: 'running',
          step: LiveEpochStep.DIAGNOSE,
          reproduce_execution_id: testExecutionId,
        },
      }),
    );

    const monitor = attachSnapshotSampleMonitor(page, testExecutionId);

    await test.step('ui: live page displays Epoch reproduce bar while running', async () => {
      await page.goto(runDetailPageUrl(environmentId, runTestId, testExecutionId));
      await expect(page.getByText(LIVE_VIEW_COPY.epochBarReproduce)).toBeVisible({
        timeout: UI_READY_TIMEOUT_MS,
      });
      await expect(page.getByText(new RegExp(EPOCH_ISSUE_ID))).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
      await captureUiReviewScreenshot(page, testInfo, 'epoch-reproduce-live');
    });

    await test.step('ui: reproduce finishes and hands off to the Epoch page', async () => {
      controller.advanceSnapshot();
      const viewEpochLink = page.getByRole('link', { name: LIVE_VIEW_COPY.viewEpochProgress });
      await expect(viewEpochLink).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
      await viewEpochLink.click();
      await expect(page).toHaveURL(new RegExp(epochPageUrl), { timeout: UI_READY_TIMEOUT_MS });
      await captureUiReviewScreenshot(page, testInfo, 'epoch-handoff-page');
    });

    monitor.dispose();
  },
);
