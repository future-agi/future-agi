import { randomUUID } from 'node:crypto';
import { test, expect } from './live-view-fixture';
import { flowAnnotation } from '../../lib/flow-meta';
import {
  assertCostSumsToTotal,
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
  setJobExternalActionTools,
  StopKind,
  StopStatus,
  submitEnvironmentRun,
  updateFakeGuestJobScript,
  UI_READY_TIMEOUT_MS,
  waitForTerminalResultsLoaded,
  inspectRunReceipts,
  type LiveTrialEvidenceResponse,
  type RunCostResponse,
  type RunResumePlanResponse,
  type RunSubmitConfirmed,
} from './helpers';
import {
  FIXTURE_TIMESTAMPS,
  makeCallsV3FromSnapshot,
  makeCounts,
  makeResumePlan,
  makeSnapshot,
  makeTrial,
} from './fixtures';

test(
  'LV-E2E-006: Sandbox stop verifies cleanup finished, and Retry N interrupted resumes unfinished trials in place (D1, T20, T21)',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'LV-E2E-006',
      area: 'live-view',
      userGoal:
        'A developer stops a sandboxed code-agent run, watches cleanup finish, opens Run again -> Retry N interrupted to review unfinished trials and external-action warnings, and resumes in place without re-running or re-charging finished trials',
      steps: [
        'open a running sandboxed code-agent run driven by sandbox_stop_cleanup_ok',
        'click Stop simulation and confirm Stop run; observe "Waiting for the sandbox to be verified gone"',
        'wait for sandbox verification and observe "Stopped: cleanup finished" and unfinished counts',
        'open Run again -> Retry N interrupted and inspect the resume-plan confirm dialog (unfinished list, finished not charged again, external action tool warning)',
        'confirm retry and verify POST /rerun-calls/ with unfinished_only=true resumes the same execution URL while keeping finished trials untouched',
      ],
      backendChecks: [
        'GET /live/ transitions stop.status requested -> confirmed (kind=sandbox) and records stop history in run.stops[]',
        'GET /resume-plan/ returns exact unfinished trials, finished_count, and external_action_tools',
        'POST /rerun-calls/ sends rerun_type=call_and_eval and unfinished_only=true on the same test_execution_id (D1)',
      ],
      browserChecks: [
        'waiting note says "Waiting for the sandbox to be verified gone" before confirmed chip appears',
        'confirmed results show finished trials kept and Run again offers Retry N interrupted',
        'confirm dialog states "These restart from their seed." and warns about external-action tools',
      ],
    }),
  },
  async ({ page, actor }, testInfo) => {
    test.setTimeout(300_000);
    await configureLiveViewViewport(page);

    const mode = liveViewExecutionMode();
    let environmentId = 'env-sandbox-agent';
    let runTestId: string = randomUUID();
    let testExecutionId: string = randomUUID();
    const finishedCallId = randomUUID();

    if (mode === LiveViewExecutionMode.STACK) {
      const seeded = seedLiveViewEnvironment({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        script: FakeGuestScript.SANDBOX_STOP_CLEANUP_OK,
        speed: 4,
        postCancelDelaySeconds: 7,
        externalActionTools: ['send_refund_email'],
        emitUsageReport: true,
        seedPricing: true,
      });
      environmentId = seeded.environmentId;
      const created = await submitEnvironmentRun(actor.api, seeded);
      setJobExternalActionTools(created.job_id, ['send_refund_email']);
      runTestId = created.run_test_id;
      testExecutionId = created.test_execution_id;

      const monitor = attachSnapshotSampleMonitor(page, testExecutionId);
      try {
        await pollLiveSnapshot(
          actor.api,
          testExecutionId,
          (snapshot) =>
            snapshot.run.counts.done >= 1 && snapshot.run.status === LiveRunStatus.RUNNING,
        );
        const executionUrl = runDetailPageUrl(environmentId, runTestId, testExecutionId);
        await page.goto(executionUrl);
        await expect(page.getByText(LIVE_VIEW_COPY.chipRunning).first()).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });

        await page.getByRole('button', { name: LIVE_VIEW_COPY.stopButton }).click({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await page.getByRole('button', { name: LIVE_VIEW_COPY.stopConfirmAction, exact: true }).click();

        await expect(page.getByText(LIVE_VIEW_COPY.sandboxWaitingLine)).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect(page.getByText(LIVE_VIEW_COPY.chipStopped, { exact: true })).toHaveCount(0);
        await captureUiReviewScreenshot(page, testInfo, 'sandbox-stop-requested');

        const stoppedChip = page.getByText(LIVE_VIEW_COPY.chipStopped, { exact: true }).first();
        await expect(stoppedChip).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await stoppedChip.hover();
        await expect(
          page.getByRole('tooltip').filter({ hasText: LIVE_VIEW_COPY.sandboxStoppedLine }).first(),
        ).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await page.mouse.move(0, 0);
        const stoppedSnapshot = await pollLiveSnapshot(
          actor.api,
          testExecutionId,
          (snapshot) => snapshot.run.status === LiveRunStatus.STOPPED,
        );
        assertSnapshotInvariants(stoppedSnapshot, 'sandbox-stop-confirmed');
        expect(stoppedSnapshot.run.stop?.kind).toBe(StopKind.SANDBOX);
        expect(stoppedSnapshot.run.stop?.status).toBe(StopStatus.CONFIRMED);
        expect(stoppedSnapshot.run.counts.done).toBe(1);
        expect(stoppedSnapshot.run.counts.not_started).toBeGreaterThanOrEqual(1);
        expect(stoppedSnapshot.run.counts.interrupted).toBeGreaterThanOrEqual(1);

        const finishedBefore = stoppedSnapshot.trials.find(
          (trial) => trial.state === LiveTrialState.DONE,
        );
        expect(finishedBefore).toBeDefined();
        const finishedEvidenceBefore = await actor.api.get<LiveTrialEvidenceResponse>(
          LIVE_VIEW_PATHS.liveTrial(testExecutionId, finishedBefore!.call_execution_id),
        );
        const billingBefore = inspectRunReceipts(created.job_id);
        const finishedReceiptsBefore = billingBefore.receipts.filter(
          (receipt) => receipt.executionKey === finishedBefore!.scenario_key || receipt.callExecutionId === finishedBefore!.call_execution_id,
        );
        expect(finishedReceiptsBefore).toHaveLength(1);
        const finishedReceiptBefore = finishedReceiptsBefore[0];
        expect(finishedReceiptBefore.attemptNumber).toBe(1);
        expect(finishedReceiptBefore.status).toBe('passed');

        const finishedChargesBefore = billingBefore.usageRecords.filter(
          (record) => record.executionKey === finishedReceiptBefore.executionKey,
        );
        expect(finishedChargesBefore).toHaveLength(1);
        const finishedChargeBefore = finishedChargesBefore[0];
        expect(finishedChargeBefore.attemptNumber).toBe(1);
        expect(finishedChargeBefore.amount).toBe(1000);

        const costBefore = await actor.api.get<RunCostResponse>(
          LIVE_VIEW_PATHS.cost(testExecutionId),
        );
        assertCostSumsToTotal(costBefore);
        expect(costBefore.credits_total).toBeGreaterThan(0);
        const textActionBefore = costBefore.by_action.find((row) => row.action === 'text_call');
        expect(textActionBefore, 'Expected metered text_call action before retry').toBeDefined();
        expect(textActionBefore!.quantity).toBe(1000);
        const meteredHistoryBefore = costBefore.history.filter((entry) => entry.credits > 0 && /\bmetered\b/i.test(entry.event));
        expect(meteredHistoryBefore).toHaveLength(1);
        const attemptOneHistoryEntry = meteredHistoryBefore[0];
        expect(attemptOneHistoryEntry.credits).toBeCloseTo(costBefore.credits_total, 4);

        const resumePlan = await actor.api.get<RunResumePlanResponse>(
          LIVE_VIEW_PATHS.resumePlan(testExecutionId),
        );
        expect(resumePlan.finished_count).toBe(1);
        expect(resumePlan.unfinished.length).toBe(stoppedSnapshot.run.counts.total - 1);
        expect(resumePlan.external_action_tools).toContain('send_refund_email');

        await expect(
          page.getByText(`1 evaluated of ${stoppedSnapshot.run.counts.total} requested`),
        ).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        await waitForTerminalResultsLoaded(page, {
          expectedScenarioNames: [seeded.scenarioNames[0]],
        });
        await captureUiReviewScreenshot(page, testInfo, 'sandbox-stop-confirmed');

        updateFakeGuestJobScript(created.job_id, FakeGuestScript.CHAT_CODE_AGENT_HAPPY, 0.5);

        await page.getByRole('button', { name: LIVE_VIEW_COPY.runAgain }).click({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await page
          .getByRole('menuitem', {
            name: LIVE_VIEW_COPY.retryInterruptedMenuItem(resumePlan.unfinished.length),
          })
          .click({ timeout: UI_READY_TIMEOUT_MS });

        const retryDialog = page.getByRole('dialog');
        await expect(retryDialog).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        await expect(retryDialog.getByText(LIVE_VIEW_COPY.retryRestartFromSeed)).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect(
          retryDialog.getByText("The 1 that finished isn't charged again.", { exact: false }),
        ).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect(retryDialog.getByText('send_refund_email')).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });

        for (const item of resumePlan.unfinished) {
          await expect(retryDialog.getByText(item.scenario_name, { exact: false }).first()).toBeVisible({
            timeout: UI_READY_TIMEOUT_MS,
          });
        }
        await expect(
          retryDialog.getByText(finishedBefore!.scenario_name, { exact: false }),
        ).toHaveCount(0);
        await captureUiReviewScreenshot(page, testInfo, 'sandbox-retry-confirm-dialog');

        const rerunPromise = page.waitForResponse(
          (response) =>
            new URL(response.url()).pathname === LIVE_VIEW_PATHS.rerunCalls(testExecutionId) &&
            response.request().method() === 'POST',
          { timeout: UI_READY_TIMEOUT_MS },
        );
        await retryDialog
          .getByRole('button', { name: new RegExp(`Retry\\s+${resumePlan.unfinished.length}`, 'i') })
          .click();
        const rerunResponse = await rerunPromise;
        expect(rerunResponse.status()).toBeLessThan(300);
        expect(rerunResponse.request().postDataJSON()).toMatchObject({
          unfinished_only: true,
        });
        await expect(page).toHaveURL(new RegExp(executionUrl), { timeout: UI_READY_TIMEOUT_MS });
        await expect(
          page.getByTestId('live-scenario-list').getByText(/Trial 1 · attempt 2/i).first(),
        ).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        await captureUiReviewScreenshot(page, testInfo, 'sandbox-retry-live-attempt-2');

        const completedAfterRetry = await pollLiveSnapshot(
          actor.api,
          testExecutionId,
          (snapshot) =>
            snapshot.run.status === LiveRunStatus.COMPLETED &&
            snapshot.run.counts.done === stoppedSnapshot.run.counts.total,
          120_000,
        );
        assertSnapshotInvariants(completedAfterRetry, 'sandbox-retry-completed');
        expect(completedAfterRetry.run.counts.interrupted).toBe(0);
        expect(completedAfterRetry.run.counts.not_started).toBe(0);
        await expect(page).toHaveURL(new RegExp(executionUrl), { timeout: UI_READY_TIMEOUT_MS });
        await expect(
          page.getByText(
            `${stoppedSnapshot.run.counts.total} evaluated of ${stoppedSnapshot.run.counts.total} requested`,
          ),
        ).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        await waitForTerminalResultsLoaded(page, {
          expectedScenarioNames: seeded.scenarioNames,
        });
        const resultsTableAfterRetry = page.getByRole('table').first();
        await expect(
          resultsTableAfterRetry.getByText(seeded.scenarioNames[1], { exact: false }).first(),
        ).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        await expect(
          resultsTableAfterRetry.getByText(/Trial 1 · attempt 2/i),
        ).toHaveCount(0);
        const retriedTrialAfter = completedAfterRetry.trials.find(
          (trial) => trial.scenario_key !== finishedBefore!.scenario_key,
        );
        expect(retriedTrialAfter?.attempt_number).toBe(2);
        await captureUiReviewScreenshot(page, testInfo, 'sandbox-resumed-completed');

        const finishedAfter = completedAfterRetry.trials.find(
          (trial) => trial.scenario_key === finishedBefore!.scenario_key,
        );
        expect(finishedAfter?.call_execution_id).toBe(finishedBefore!.call_execution_id);
        expect(finishedAfter?.verdict).toBe(finishedBefore!.verdict);
        expect(finishedAfter?.ended_at).toBe(finishedBefore!.ended_at);
        const finishedEvidenceAfter = await actor.api.get<LiveTrialEvidenceResponse>(
          LIVE_VIEW_PATHS.liveTrial(testExecutionId, finishedAfter!.call_execution_id),
        );
        expect(finishedEvidenceAfter.turns).toEqual(finishedEvidenceBefore.turns);

        const billingAfter = inspectRunReceipts(created.job_id);
        const finishedReceiptsAfter = billingAfter.receipts.filter(
          (receipt) => receipt.executionKey === finishedBefore!.scenario_key || receipt.callExecutionId === finishedBefore!.call_execution_id,
        );
        expect(finishedReceiptsAfter).toHaveLength(1);
        expect(finishedReceiptsAfter[0]).toEqual(finishedReceiptBefore);

        const totalTrialCount = stoppedSnapshot.run.counts.total;
        const finishedChargesAfter = billingAfter.usageRecords.filter(
          (record) => record.executionKey === finishedReceiptBefore.executionKey,
        );
        expect(finishedChargesAfter).toHaveLength(1);
        expect(finishedChargesAfter[0]).toEqual(finishedChargeBefore);
        expect(billingAfter.usageRecords).toHaveLength(totalTrialCount);

        const costAfter = await actor.api.get<RunCostResponse>(
          LIVE_VIEW_PATHS.cost(testExecutionId),
        );
        assertCostSumsToTotal(costAfter);
        expect(costAfter.credits_total).toBeCloseTo(
          costBefore.credits_total * totalTrialCount,
          4,
        );
        const textActionAfter = costAfter.by_action.find((row) => row.action === 'text_call');
        expect(textActionAfter, 'Expected metered text_call action after retry').toBeDefined();
        expect(textActionAfter!.quantity).toBe(1000 * totalTrialCount);
        const meteredHistoryAfter = costAfter.history.filter((entry) => entry.credits > 0 && /\bmetered\b/i.test(entry.event));
        expect(meteredHistoryAfter).toHaveLength(2);
        const preservedHistoryEntry = meteredHistoryAfter.find(
          (entry) =>
            entry.at === attemptOneHistoryEntry.at &&
            entry.event === `Attempt 1: ${attemptOneHistoryEntry.event}`,
        );
        expect(
          preservedHistoryEntry,
          'Expected attempt 1 cost history entry to remain untouched',
        ).toBeDefined();
        expect(preservedHistoryEntry!.credits).toBeCloseTo(attemptOneHistoryEntry.credits, 4);
        const retryHistoryEntry = meteredHistoryAfter.find(
          (entry) => entry.event === `Attempt 2: ${totalTrialCount - 1} trials metered`,
        );
        expect(
          retryHistoryEntry,
          'Expected one new cost history entry for the retried trials',
        ).toBeDefined();
        expect(retryHistoryEntry!.credits).toBeCloseTo(
          costBefore.credits_total * (totalTrialCount - 1),
          4,
        );

        await monitor.assertClean({ minSamples: 3 });
      } finally {
        monitor.dispose();
      }
      return;
    }

    const trials = [
      makeTrial({
        call_execution_id: finishedCallId,
        scenario_key: 'sandbox-stop__t1',
        scenario_name: 'Standard refund eligibility',
        state: LiveTrialState.DONE,
        verdict: LiveTrialVerdict.PASSED,
        started_at: FIXTURE_TIMESTAMPS.startedAt,
        ended_at: FIXTURE_TIMESTAMPS.stopRequestedAt,
        turn_count: 2,
      }),
      makeTrial({
        call_execution_id: randomUUID(),
        scenario_key: 'sandbox-stop__t2',
        scenario_name: 'Process international return',
        state: LiveTrialState.RUNNING,
        verdict: null,
      }),
      makeTrial({
        call_execution_id: randomUUID(),
        scenario_key: 'sandbox-stop__t3',
        scenario_name: 'Update billing contact',
        state: LiveTrialState.QUEUED,
        verdict: null,
      }),
      makeTrial({
        call_execution_id: randomUUID(),
        scenario_key: 'sandbox-stop__t4',
        scenario_name: 'Apply loyalty credit',
        state: LiveTrialState.QUEUED,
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

    const requestedStop = {
      status: StopStatus.REQUESTED,
      kind: StopKind.SANDBOX,
      provider: null,
      requested_at: FIXTURE_TIMESTAMPS.stopRequestedAt,
      confirmed_at: null,
      confirmed_by: null,
      reason: 'user_canceled',
      check_window_minutes: null,
      cleanup_grace_minutes: 10,
    };

    const stopRequestedSnapshot = makeSnapshot({
      environmentId,
      runTestId,
      testExecutionId,
      cursor: '20',
      status: LiveRunStatus.STOP_REQUESTED,
      typeStage: LiveStageType.CHAT,
      connector: LiveAgentConnector.GITHUB,
      provider: null,
      counts: makeCounts({ queued: 2, running: 1, passed: 1 }),
      stop: requestedStop,
      stops: [requestedStop],
      listenLive: { available: false, reason: LiveListenUnavailableReason.PROVIDER_UNSUPPORTED },
      trials,
    });

    const confirmedStop = {
      ...requestedStop,
      status: StopStatus.CONFIRMED,
      confirmed_at: FIXTURE_TIMESTAMPS.stopConfirmedAt,
      confirmed_by: 'sandbox_absent',
    };

    const stoppedSnapshot = makeSnapshot({
      environmentId,
      runTestId,
      testExecutionId,
      cursor: '28',
      status: LiveRunStatus.STOPPED,
      endedAt: FIXTURE_TIMESTAMPS.stopConfirmedAt,
      typeStage: LiveStageType.CHAT,
      connector: LiveAgentConnector.GITHUB,
      provider: null,
      counts: makeCounts({ passed: 1, interrupted: 1, not_started: 2 }),
      stop: confirmedStop,
      stops: [confirmedStop],
      resume: { resumable: true, finished: 1, unfinished: 3, history: [] },
      listenLive: { available: false, reason: LiveListenUnavailableReason.PROVIDER_UNSUPPORTED },
      trials: [
        trials[0],
        { ...trials[1], state: LiveTrialState.INTERRUPTED, verdict: null },
        { ...trials[2], state: LiveTrialState.NOT_STARTED, verdict: null },
        { ...trials[3], state: LiveTrialState.NOT_STARTED, verdict: null },
      ],
    });

    const resumedSnapshot = makeSnapshot({
      environmentId,
      runTestId,
      testExecutionId,
      cursor: '34',
      status: LiveRunStatus.RUNNING,
      typeStage: LiveStageType.CHAT,
      connector: LiveAgentConnector.GITHUB,
      provider: null,
      counts: makeCounts({ queued: 2, running: 1, passed: 1 }),
      stop: null,
      stops: [confirmedStop],
      resume: { resumable: false, finished: 1, unfinished: 3, history: [] },
      listenLive: { available: false, reason: LiveListenUnavailableReason.PROVIDER_UNSUPPORTED },
      trials: [
        trials[0],
        { ...trials[1], attempt_number: 2 },
        { ...trials[2], attempt_number: 2 },
        { ...trials[3], attempt_number: 2 },
      ],
    });

    const rerunPayloads: Record<string, unknown>[] = [];
    const resumePlanFixture = makeResumePlan();

    const controller = await installLiveViewRoutes(
      page,
      { environmentId, runTestId, testExecutionId },
      {
        snapshots: [runningSnapshot, stopRequestedSnapshot, stoppedSnapshot, resumedSnapshot],
        callsV3: makeCallsV3FromSnapshot,
        resumePlan: resumePlanFixture,
        rerunCallsHandler: (route) => {
          rerunPayloads.push((route.request().postDataJSON() ?? {}) as Record<string, unknown>);
          controller.setSnapshotIndex(3);
          return route.fulfill({
            status: 202,
            json: { test_execution_id: testExecutionId, status: 'running' },
          });
        },
      },
    );

    const monitor = attachSnapshotSampleMonitor(page, testExecutionId);
    const executionUrl = runDetailPageUrl(environmentId, runTestId, testExecutionId);

    await page.goto(executionUrl);
    await page.getByRole('button', { name: LIVE_VIEW_COPY.stopButton }).click({ timeout: UI_READY_TIMEOUT_MS });
    await page.getByRole('button', { name: LIVE_VIEW_COPY.stopConfirmAction, exact: true }).click();

    await expect(page.getByText(LIVE_VIEW_COPY.sandboxWaitingLine)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    await captureUiReviewScreenshot(page, testInfo, 'sandbox-stop-requested');

    controller.advanceSnapshot();
    const mockStoppedChip = page.getByText(LIVE_VIEW_COPY.chipStopped, { exact: true }).first();
    await expect(mockStoppedChip).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    await mockStoppedChip.hover();
    await expect(
      page.getByRole('tooltip').filter({ hasText: LIVE_VIEW_COPY.sandboxStoppedLine }).first(),
    ).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    await page.mouse.move(0, 0);
    await captureUiReviewScreenshot(page, testInfo, 'sandbox-stop-confirmed');

    await page.getByRole('button', { name: LIVE_VIEW_COPY.runAgain }).click({ timeout: UI_READY_TIMEOUT_MS });
    await page
      .getByRole('menuitem', { name: LIVE_VIEW_COPY.retryInterruptedMenuItem(3) })
      .click({ timeout: UI_READY_TIMEOUT_MS });

    await expect(
      page.getByText('Retry 3 unfinished (1 interrupted, 2 not started)?'),
    ).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    await expect(page.getByText(LIVE_VIEW_COPY.retryRestartFromSeed)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    await expect(
      page.getByText("The 1 that finished isn't charged again.", { exact: false }),
    ).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    await expect(page.getByText('send_refund_email')).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    await captureUiReviewScreenshot(page, testInfo, 'sandbox-retry-confirm-dialog');

    await page.getByRole('button', { name: /Retry\s+3/i }).click();
    await expect.poll(() => rerunPayloads.length).toBe(1);
    expect(rerunPayloads[0]).toMatchObject({
      rerun_type: 'call_and_eval',
      unfinished_only: true,
    });
    await expect(page).toHaveURL(new RegExp(executionUrl), { timeout: UI_READY_TIMEOUT_MS });
    await expect(page.getByText(LIVE_VIEW_COPY.chipRunning)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    await expect(
      page.getByTestId('live-scenario-list').getByText(/Trial 1 · attempt 2/i).first(),
    ).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    await captureUiReviewScreenshot(page, testInfo, 'sandbox-retry-live-attempt-2');
    await monitor.assertClean({ minSamples: 1 });
    monitor.dispose();
  },
);
