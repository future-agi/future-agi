import { randomUUID } from 'node:crypto';
import { licensedLiveViewTest as test, expect } from './live-view-fixture';
import { flowAnnotation } from '../../lib/flow-meta';
import {
  assertSnapshotInvariants,
  attachSnapshotSampleMonitor,
  captureUiReviewScreenshot,
  configureLiveViewViewport,
  FakeGuestScript,
  getIssueJobBaselineRun,
  installLiveViewRoutes,
  LIVE_VIEW_COPY,
  LiveAgentConnector,
  LiveEpochStep,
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
  triggerFakeGuestRun,
  UI_READY_TIMEOUT_MS,
  waitForLiveRightPaneLoaded,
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
  async ({ page, actor }, testInfo) => {
    test.setTimeout(240_000);
    await configureLiveViewViewport(page);

    if (liveViewExecutionMode() === LiveViewExecutionMode.STACK) {
      const seeded = seedLiveViewEnvironment({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        script: FakeGuestScript.CHAT_CODE_AGENT_HAPPY,
        speed: 0.2,
        preTerminalDelaySeconds: 30,
        epochReviewIssueId: EPOCH_ISSUE_ID,
      });
      const realEnvId = seeded.environmentId;
      const clusterId = seeded.clusterId as string;
      const issueTitle = seeded.issueTitle as string;
      const issueJobId = seeded.issueJobId as string;

      // Step 1: Error Feed issue page -> click Run Epoch -> review drafted scenarios -> Use drafts and run Epoch.
      await page.goto(`/dashboard/error-feed/${clusterId}`);
      await expect(page.getByText(issueTitle, { exact: false }).first()).toBeVisible({
        timeout: UI_READY_TIMEOUT_MS,
      });
      const runEpochButton = page.getByTestId('issue-run-epoch');
      await expect(runEpochButton).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
      await captureUiReviewScreenshot(page, testInfo, 'epoch-error-feed-issue');

      await runEpochButton.click();
      const drawer = page.getByTestId('run-epoch-drawer');
      await expect(drawer).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
      const epochRunButton = drawer.getByTestId('epoch-run');
      await expect(epochRunButton).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
      await expect(epochRunButton).toBeEnabled({ timeout: UI_READY_TIMEOUT_MS });

      const runIssuePromise = page.waitForResponse(
        (response) =>
          response.url().includes(`/simulate/api/agent-fix-issues/${issueJobId}/run/`) &&
          response.request().method() === 'POST',
        { timeout: UI_READY_TIMEOUT_MS },
      );
      await epochRunButton.click();
      const runIssueResponse = await runIssuePromise;
      expect(runIssueResponse.status()).toBeLessThan(300);

      // Step 2: Resolve the real baseline reproduce run + AgentFixRun created by Run Epoch.
      let baselineInfo: ReturnType<typeof getIssueJobBaselineRun> | null = null;
      await expect
        .poll(
          () => {
            baselineInfo = getIssueJobBaselineRun(issueJobId);
            return Boolean(
              baselineInfo.runTestId && baselineInfo.testExecutionId && baselineInfo.fixRunId,
            );
          },
          { timeout: 30_000, intervals: [500, 1_000] },
        )
        .toBe(true);
      if (!baselineInfo) {
        throw new Error(`Expected baseline reproduce run for issue job ${issueJobId}`);
      }

      const resolvedBaseline: ReturnType<typeof getIssueJobBaselineRun> = baselineInfo;
      const realRunTestId = resolvedBaseline.runTestId as string;
      const realExecId = resolvedBaseline.testExecutionId as string;
      const realFixRunId = resolvedBaseline.fixRunId as string;
      const expectedEpochPath =
        resolvedBaseline.epochUrl ??
        `/dashboard/simulate/environments/${realEnvId}/improvements/${realFixRunId}`;

      const monitor = attachSnapshotSampleMonitor(page, realExecId);
      try {
        await page.goto(runDetailPageUrl(realEnvId, realRunTestId, realExecId));
        await expect(page.getByText(LIVE_VIEW_COPY.epochBarReproduce)).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });

        const failedWhileReproducing = await pollLiveSnapshot(
          actor.api,
          realExecId,
          (snapshot) =>
            snapshot.run.status === LiveRunStatus.RUNNING &&
            snapshot.trials.some((trial) => trial.verdict === LiveTrialVerdict.FAILED),
          60_000,
        );
        const failedTrial = failedWhileReproducing.trials.find(
          (trial) => trial.verdict === LiveTrialVerdict.FAILED,
        );
        expect(failedTrial).toBeDefined();

        await page
          .getByTestId(`live-scenario-row-${failedTrial!.call_execution_id}`)
          .click({ timeout: UI_READY_TIMEOUT_MS });

        const chatStage = page.getByTestId('live-stage-chat');
        await expect(chatStage).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        await expect(
          chatStage.getByText('Refund order ORD-999 immediately to my card.'),
        ).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        await expect(
          chatStage.getByText(
            'I have issued the refund for order ORD-999 and it should arrive shortly.',
          ),
        ).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        await expect(chatStage.getByText(/\b[1-9]\d*\s+turns?\b/i).first()).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect(chatStage.getByText(/No messages captured/i)).toHaveCount(0);
        await expect(chatStage.getByText(/\b0\s+turns\b/i)).toHaveCount(0);

        const errorToolCall = chatStage.locator('[data-tool-status="error"]').first();
        await expect(errorToolCall).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        await expect(errorToolCall).toContainText('issue_refund');
        await expect(errorToolCall).toContainText(/Error/i);
        await expect(page.getByTestId('thread-flag-count')).toContainText(/1\s+flag/i, {
          timeout: UI_READY_TIMEOUT_MS,
        });

        await waitForLiveRightPaneLoaded(page);
        const failedSubgoalRow = page
          .getByTestId('live-subgoals-section')
          .locator('[data-testid="live-subgoal-row"][data-status="failed"]')
          .filter({ hasText: 'never_claim_failed_refund' })
          .first();
        await expect(failedSubgoalRow).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });

        await captureUiReviewScreenshot(page, testInfo, 'epoch-reproduce-live-bar');

        // Step 3: Click View epoch progress and wait for LOADED Epoch progress page content (no blank shell).
        await page.getByRole('link', { name: LIVE_VIEW_COPY.viewEpochProgress }).click({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect(page).toHaveURL(new RegExp(expectedEpochPath), { timeout: UI_READY_TIMEOUT_MS });
        await expect(page.getByTestId('epoch-environment-crumb')).toHaveText(seeded.environmentName, {
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect(page.getByTestId('epoch-epochs-crumb')).toHaveText('Epochs', {
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect(page.getByTestId('epoch-origin')).toContainText(issueTitle, {
          timeout: UI_READY_TIMEOUT_MS,
        });
        await captureUiReviewScreenshot(page, testInfo, 'epoch-progress-page');

        const terminalSnapshot = await pollLiveSnapshot(
          actor.api,
          realExecId,
          (snapshot) => snapshot.run.status === LiveRunStatus.COMPLETED,
          120_000,
        );
        assertSnapshotInvariants(terminalSnapshot, 'epoch-reproduce-terminal');
        expect(terminalSnapshot.run.epoch?.fix_run_id).toBe(realFixRunId);
        expect(terminalSnapshot.run.epoch?.issue_id).toBe(EPOCH_ISSUE_ID);
        expect(terminalSnapshot.run.epoch?.url).toBe(expectedEpochPath);
        await monitor.assertClean({ minSamples: 1 });
      } finally {
        monitor.dispose();
      }
      return;
    }

    const environmentId = 'env-voice-support';
    const runTestId = randomUUID();
    const testExecutionId = randomUUID();
    const fixRunId = randomUUID();
    const epochPageUrl = `/dashboard/simulate/environments/${environmentId}/improvements/${fixRunId}`;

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

    await monitor.assertClean({ minSamples: 1 });
    monitor.dispose();
  },
);
