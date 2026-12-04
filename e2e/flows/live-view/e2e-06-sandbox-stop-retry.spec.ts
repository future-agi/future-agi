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
        script: FakeGuestScript.SANDBOX_STOP_CLEANUP_OK,
        speed: 4,
        cancelTimeoutSeconds: 60,
        autoProvision: true,
      });
      const monitor = attachSnapshotSampleMonitor(page, testExecutionId);
      try {
        await pollLiveSnapshot(actor.api, testExecutionId, (snapshot) => snapshot.run.counts.done >= 1);
        const executionUrl = runDetailPageUrl(environmentId, runTestId, testExecutionId);
        await page.goto(executionUrl);

        await page.getByRole('button', { name: LIVE_VIEW_COPY.stopButton }).click({ timeout: UI_READY_TIMEOUT_MS });
        await page.getByRole('button', { name: LIVE_VIEW_COPY.stopConfirmAction, exact: true }).click();
        await captureUiReviewScreenshot(page, testInfo, 'sandbox-stop-requested');

        const stoppedSnapshot = await pollLiveSnapshot(
          actor.api,
          testExecutionId,
          (snapshot) => snapshot.run.status === LiveRunStatus.STOPPED,
        );
        expect(stoppedSnapshot.run.stop?.kind).toBe(StopKind.SANDBOX);
        expect(stoppedSnapshot.run.stop?.status).toBe(StopStatus.CONFIRMED);
        expect(stoppedSnapshot.run.stops.length).toBeGreaterThanOrEqual(1);

        const resumePlan = await actor.api.get<RunResumePlanResponse>(
          LIVE_VIEW_PATHS.resumePlan(testExecutionId),
        );
        expect(resumePlan.finished_count).toBe(stoppedSnapshot.run.counts.done);
        expect(resumePlan.unfinished.length).toBe(
          stoppedSnapshot.run.counts.interrupted + stoppedSnapshot.run.counts.not_started,
        );

        await expect(page.getByText(LIVE_VIEW_COPY.sandboxStoppedLine)).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await captureUiReviewScreenshot(page, testInfo, 'sandbox-stop-confirmed');

        await page.getByRole('button', { name: LIVE_VIEW_COPY.runAgain }).click({ timeout: UI_READY_TIMEOUT_MS });
        await page
          .getByRole('menuitem', { name: LIVE_VIEW_COPY.retryInterruptedMenuItem(resumePlan.unfinished.length) })
          .click({ timeout: UI_READY_TIMEOUT_MS });
        await expect(page.getByText(LIVE_VIEW_COPY.retryRestartFromSeed)).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await captureUiReviewScreenshot(page, testInfo, 'sandbox-retry-confirm-dialog');

        const rerunPromise = page.waitForResponse(
          (response) =>
            new URL(response.url()).pathname === LIVE_VIEW_PATHS.rerunCalls(testExecutionId) &&
            response.request().method() === 'POST',
          { timeout: UI_READY_TIMEOUT_MS },
        );
        await page
          .getByRole('button', { name: new RegExp(`Retry\\s+${resumePlan.unfinished.length}`, 'i') })
          .click();
        const rerunResponse = await rerunPromise;
        expect(rerunResponse.status()).toBeLessThan(300);
        expect(rerunResponse.request().postDataJSON()).toMatchObject({
          unfinished_only: true,
        });
        await expect(page).toHaveURL(new RegExp(executionUrl), { timeout: UI_READY_TIMEOUT_MS });
      } finally {
        monitor.dispose();
        fakeGuest.stopProcess();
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
      trials,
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
    await expect(page.getByText(LIVE_VIEW_COPY.sandboxStoppedLine)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    await captureUiReviewScreenshot(page, testInfo, 'sandbox-stop-confirmed');

    await page.getByRole('button', { name: LIVE_VIEW_COPY.runAgain }).click({ timeout: UI_READY_TIMEOUT_MS });
    await page
      .getByRole('menuitem', { name: LIVE_VIEW_COPY.retryInterruptedMenuItem(3) })
      .click({ timeout: UI_READY_TIMEOUT_MS });

    await expect(page.getByText(LIVE_VIEW_COPY.retryRestartFromSeed)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    await expect(page.getByText(LIVE_VIEW_COPY.retryFinishedNotCharged)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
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
    monitor.dispose();
  },
);
