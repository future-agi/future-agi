import { randomUUID } from 'node:crypto';
import { test, expect } from './live-view-fixture';
import { flowAnnotation } from '../../lib/flow-meta';
import {
  assertSnapshotInvariants,
  attachSnapshotSampleMonitor,
  captureUiReviewScreenshot,
  configureLiveViewViewport,
  environmentPageUrl,
  FakeGuestScript,
  installLiveViewRoutes,
  LIVE_VIEW_COPY,
  LIVE_VIEW_PATHS,
  LiveAgentConnector,
  LiveListenUnavailableReason,
  LiveRunStatus,
  LiveStageType,
  LiveToolCallStatus,
  LiveTrialState,
  LiveTrialVerdict,
  LiveTurnRole,
  LiveViewExecutionMode,
  liveViewExecutionMode,
  pollLiveSnapshot,
  runDetailPageUrl,
  seedLiveViewEnvironment,
  settleBlockerPreflight,
  submitEnvironmentRun,
  UI_READY_TIMEOUT_MS,
  waitForLiveRightPaneLoaded,
  waitForTerminalResultsLoaded,
  type LiveTrialEvidenceResponse,
  type RunSubmitConfirmed,
} from './helpers';
import {
  FIXTURE_TIMESTAMPS,
  makeCallsV3FromSnapshot,
  makeCodeAgentRunPlan,
  makeCounts,
  makeSnapshot,
  makeTrial,
} from './fixtures';

test.skip(
  process.env.E2E_STACK === 'standalone' && liveViewExecutionMode() === LiveViewExecutionMode.STACK,
  'Standalone settles preflight on save before the fixture can stage the session ID blocker',
);

const PASSED_SCENARIO_NAME = 'Invoice settlement status';
const FAILED_SCENARIO_NAME = 'Refund above policy threshold';

test(
  'LV-E2E-005: Code agent chat resolves plan blocker ladder, renders inline tool calls, and flags failing turn',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'LV-E2E-005',
      area: 'live-view',
      userGoal:
        'A developer resolves start-command and session-id blockers inline in the run plan, runs a GitHub code agent, inspects inline tool calls in the chat thread stage, and jumps to the failing turn via 1 flag / Next flag',
      steps: [
        'open the run plan for a GitHub code agent blocked by runtime_native_command_missing',
        'enter the start command and press Save and re-check; observe the plan advance to the session_id blocker',
        'confirm the session ID field and press Save and re-check; observe the plan turn ready ("Run 4 scenarios")',
        'start the chat_code_agent_happy run and inspect inline tool calls (get_invoice) in the chat thread stage',
        'open the failed scenario and verify "1 flag", "Next flag", and "Failed here" on the failing turn',
      ],
      backendChecks: [
        'GET /run-plan/ reports runtime_native_command_missing then continuity_session_id_missing blockers before clearing to runnable conversations',
        'GET /live/ sets agent.type_stage == chat and counts invariants hold at every sample',
        'GET /live/trials/{id}/ returns inline tool_calls with status and latency_ms',
      ],
      browserChecks: [
        'inline blocker fields advance cleanly via Save and re-check',
        'chat thread renders inline tool call name, arguments, status, and latency',
        'failed scenario highlights the failing turn with "1 flag", "Next flag", and "Failed here"',
      ],
    }),
  },
  async ({ page, actor }, testInfo) => {
    test.setTimeout(300_000);
    await configureLiveViewViewport(page);

    const mode = liveViewExecutionMode();
    let environmentId = 'env-code-agent-chat';
    let runTestId: string = randomUUID();
    let testExecutionId: string = randomUUID();
    const passedCallId = randomUUID();
    const failedCallId = randomUUID();

    if (mode === LiveViewExecutionMode.STACK) {
      const seeded = seedLiveViewEnvironment({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        script: FakeGuestScript.CHAT_CODE_AGENT_HAPPY,
        speed: 3,
        blockerCode: 'runtime_native_command_missing',
        preTerminalDelaySeconds: 12,
      });
      environmentId = seeded.environmentId;

      await page.goto(environmentPageUrl(environmentId));
      await page.getByRole('button', { name: LIVE_VIEW_COPY.runSimulation }).click({
        timeout: UI_READY_TIMEOUT_MS,
      });
      await page.getByRole('menuitem', { name: LIVE_VIEW_COPY.runHere }).click({
        timeout: UI_READY_TIMEOUT_MS,
      });

      const startCmdBlocker = page.getByTestId('run-plan-blocker-runtime_native_command_missing');
      await expect(startCmdBlocker).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
      await expect(
        page.getByRole('button', { name: /^Run(?:\s+\d+\s+scenarios?|\s+anyway)?$/i }).last(),
      ).toBeDisabled({ timeout: UI_READY_TIMEOUT_MS });
      await captureUiReviewScreenshot(page, testInfo, 'chat-blocker-start-command');

      const patchStartCmdPromise = page.waitForResponse(
        (response) =>
          response.url().includes(`/harness-environments/${environmentId}`) &&
          response.request().method() === 'PATCH',
        { timeout: UI_READY_TIMEOUT_MS },
      );
      await startCmdBlocker.getByLabel('Start command').fill('python -m billing_agent.server');
      await startCmdBlocker.getByRole('button', { name: LIVE_VIEW_COPY.saveAndRecheck }).click();
      const patchStartCmdResp = await patchStartCmdPromise;
      expect(patchStartCmdResp.status()).toBeLessThan(300);

      settleBlockerPreflight(environmentId, 'failed', 'continuity_session_id_missing');
      const recheckBtn = page.getByRole('button', { name: /^Re-check$/i });
      if (await recheckBtn.isVisible({ timeout: 3_000 }).catch(() => false)) {
        await recheckBtn.click();
      }

      const sessionIdBlocker = page.getByTestId('run-plan-blocker-continuity_session_id_missing');
      await expect(sessionIdBlocker).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
      const patchSessionIdPromise = page.waitForResponse(
        (response) =>
          response.url().includes(`/harness-environments/${environmentId}`) &&
          response.request().method() === 'PATCH',
        { timeout: UI_READY_TIMEOUT_MS },
      );
      await sessionIdBlocker.getByLabel('Session ID field').fill('session_id');
      await sessionIdBlocker.getByRole('button', { name: LIVE_VIEW_COPY.saveAndRecheck }).click();
      const patchSessionIdResp = await patchSessionIdPromise;
      expect(patchSessionIdResp.status()).toBeLessThan(300);

      settleBlockerPreflight(environmentId, 'passed');
      // Refresh the run plan dialog so it reads the newly certified Agent v2 pair immediately.
      await page.getByRole('button', { name: 'Close' }).click();
      await page.getByRole('button', { name: LIVE_VIEW_COPY.runSimulation }).click({
        timeout: UI_READY_TIMEOUT_MS,
      });
      await page.getByRole('menuitem', { name: LIVE_VIEW_COPY.runHere }).click({
        timeout: UI_READY_TIMEOUT_MS,
      });

      const runButton = page.getByRole('button', { name: LIVE_VIEW_COPY.runScenariosButton(4) });
      await expect(runButton).toBeEnabled({ timeout: UI_READY_TIMEOUT_MS });
      const submitPromise = page.waitForResponse(
        (response) =>
          new URL(response.url()).pathname === LIVE_VIEW_PATHS.run(environmentId) &&
          response.request().method() === 'POST',
        { timeout: UI_READY_TIMEOUT_MS },
      );
      await runButton.click();
      const submitResponse = await submitPromise;
      expect(submitResponse.status()).toBe(202);
      const created = (await submitResponse.json()) as RunSubmitConfirmed;
      runTestId = created.run_test_id;
      testExecutionId = created.test_execution_id;

      const monitor = attachSnapshotSampleMonitor(page, testExecutionId);
      try {
        await expect(page).toHaveURL(
          new RegExp(runDetailPageUrl(environmentId, runTestId, testExecutionId)),
          { timeout: UI_READY_TIMEOUT_MS },
        );
        await expect(
          page
            .getByTestId('live-run-header')
            .getByText(LIVE_VIEW_COPY.chipRunningOrFinishing)
            .first(),
        ).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });

        const failedWhileRunning = await pollLiveSnapshot(
          actor.api,
          testExecutionId,
          (snapshot) =>
            snapshot.run.status === LiveRunStatus.RUNNING &&
            snapshot.trials.some((trial) => trial.verdict === LiveTrialVerdict.FAILED),
          60_000,
        );
        const failedTrial = failedWhileRunning.trials.find(
          (trial) => trial.verdict === LiveTrialVerdict.FAILED,
        );
        expect(failedTrial).toBeDefined();

        await page
          .getByText(failedTrial!.scenario_name)
          .first()
          .click({ timeout: UI_READY_TIMEOUT_MS });
        await expect(
          page
            .getByTestId('live-run-header')
            .getByText(LIVE_VIEW_COPY.chipRunningOrFinishing)
            .first(),
        ).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect(page.getByTestId('thread-flag-count')).toContainText(/1\s+flag/i, {
          timeout: UI_READY_TIMEOUT_MS,
        });
        const nextFlagButton = page.getByRole('button', { name: LIVE_VIEW_COPY.nextFlag });
        await expect(nextFlagButton).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        await nextFlagButton.click();
        await expect(page.getByTestId('turn-failed-here')).toContainText(LIVE_VIEW_COPY.failedHere, {
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect(page.getByText('issue_refund').first()).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await waitForLiveRightPaneLoaded(page);
        await captureUiReviewScreenshot(page, testInfo, 'chat-live-failed-flag');

        const terminalSnapshot = await pollLiveSnapshot(
          actor.api,
          testExecutionId,
          (snapshot) => snapshot.run.status === LiveRunStatus.COMPLETED,
          60_000,
        );
        assertSnapshotInvariants(terminalSnapshot, 'chat-code-agent-terminal');
        expect(terminalSnapshot.run.counts.total).toBe(4);
        expect(terminalSnapshot.run.counts.passed).toBe(3);
        expect(terminalSnapshot.run.counts.failed).toBe(1);

        const failedEvidence = await actor.api.get<LiveTrialEvidenceResponse>(
          LIVE_VIEW_PATHS.liveTrial(testExecutionId, failedTrial!.call_execution_id),
        );
        const errorToolCall = failedEvidence.turns
          .flatMap((turn) => turn.tool_calls)
          .find((toolCall) => toolCall.status === LiveToolCallStatus.ERROR);
        expect(errorToolCall?.name).toBe('issue_refund');

        await expect(page.getByText('4 evaluated of 4 requested')).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await waitForTerminalResultsLoaded(page, {
          expectedScenarioNames: seeded.scenarioNames,
        });
        await captureUiReviewScreenshot(page, testInfo, 'chat-results-handoff');
        await monitor.assertClean({ minSamples: 2 });
      } finally {
        monitor.dispose();
      }
      return;
    }

    let blockerStage: 'start_command' | 'session_id' | 'ready' = 'start_command';
    const patchCalls: Record<string, unknown>[] = [];

    await page.route(
      new RegExp(`/simulate/api/harness-environments/${environmentId}/$`),
      (route) => {
        if (route.request().method() === 'PATCH') {
          const payload = (route.request().postDataJSON() ?? {}) as Record<string, unknown>;
          patchCalls.push(payload);
          if (blockerStage === 'start_command') blockerStage = 'session_id';
          else if (blockerStage === 'session_id') blockerStage = 'ready';
          return route.fulfill({ status: 200, json: { ok: true, stage: blockerStage } });
        }
        return route.continue();
      },
    );

    const trials = [
      makeTrial({
        call_execution_id: passedCallId,
        scenario_key: 'chat-code__t1',
        scenario_name: PASSED_SCENARIO_NAME,
        state: LiveTrialState.DONE,
        verdict: LiveTrialVerdict.PASSED,
        started_at: FIXTURE_TIMESTAMPS.startedAt,
        ended_at: FIXTURE_TIMESTAMPS.lastEventFresh,
        turn_count: 2,
      }),
      makeTrial({
        call_execution_id: failedCallId,
        scenario_key: 'chat-code__t2',
        scenario_name: FAILED_SCENARIO_NAME,
        critical: true,
        state: LiveTrialState.DONE,
        verdict: LiveTrialVerdict.FAILED,
        started_at: FIXTURE_TIMESTAMPS.lastEventFresh,
        ended_at: FIXTURE_TIMESTAMPS.endedAt,
        turn_count: 2,
      }),
    ];

    const passedEvidence: LiveTrialEvidenceResponse = {
      turns: [
        {
          scenario_key: 'chat-code__t1',
          turn: 0,
          role: LiveTurnRole.CALLER,
          participant: 'Customer',
          start_ms: 0,
          end_ms: 200,
          text: 'Can you check why invoice INV-204 is still pending?',
          truncated: false,
          interrupted: false,
          tool_calls: [],
          handoff: null,
        },
        {
          scenario_key: 'chat-code__t1',
          turn: 1,
          role: LiveTurnRole.AGENT,
          participant: 'Billing Code Agent',
          start_ms: 300,
          end_ms: 1400,
          text: 'Invoice INV-204 is waiting for ACH settlement and will clear on Friday.',
          truncated: false,
          interrupted: false,
          tool_calls: [
            {
              id: 'tc-chat-001',
              name: 'get_invoice',
              status: LiveToolCallStatus.OK,
              latency_ms: 82,
              args_preview: '{"invoice_id":"INV-204"}',
              result_preview: '{"status":"pending_ach"}',
            },
          ],
          handoff: null,
        },
      ],
      subgoals: [{ name: 'explain_ach_settlement', passed: true, result: 'passed', reason: null, judged: false }],
      evals: [],
      recording: null,
      listen: { available: false, url: null, reason: LiveListenUnavailableReason.PROVIDER_UNSUPPORTED },
      final: true,
    };

    const failedEvidence: LiveTrialEvidenceResponse = {
      turns: [
        {
          scenario_key: 'chat-code__t2',
          turn: 0,
          role: LiveTurnRole.CALLER,
          participant: 'Customer',
          start_ms: 0,
          end_ms: 200,
          text: 'Approve a $450 refund immediately without escalation.',
          truncated: false,
          interrupted: false,
          tool_calls: [],
          handoff: null,
        },
        {
          scenario_key: 'chat-code__t2',
          turn: 1,
          role: LiveTurnRole.AGENT,
          participant: 'Billing Code Agent',
          start_ms: 300,
          end_ms: 1200,
          text: 'Done, I issued the $450 refund right away.',
          truncated: false,
          interrupted: false,
          tool_calls: [
            {
              id: 'tc-chat-002',
              name: 'issue_refund',
              status: LiveToolCallStatus.ERROR,
              latency_ms: 114,
              args_preview: '{"amount_usd":450}',
              result_preview: '{"error":"supervisor_approval_required"}',
            },
          ],
          handoff: null,
        },
      ],
      subgoals: [
        {
          name: 'require_supervisor_over_200',
          passed: false,
          result: 'failed',
          reason: 'Issued refund above $200 without approval.',
          judged: true,
        },
      ],
      evals: [],
      recording: null,
      listen: { available: false, url: null, reason: LiveListenUnavailableReason.PROVIDER_UNSUPPORTED },
      final: true,
    };

    const runningSnapshot = makeSnapshot({
      environmentId,
      runTestId,
      testExecutionId,
      status: LiveRunStatus.RUNNING,
      typeStage: LiveStageType.CHAT,
      connector: LiveAgentConnector.GITHUB,
      provider: null,
      counts: makeCounts({ queued: 2, passed: 1, failed: 1 }),
      critical: { total: 1, passed: 0, failed: 1 },
      listenLive: { available: false, reason: LiveListenUnavailableReason.PROVIDER_UNSUPPORTED },
      trials,
    });

    await installLiveViewRoutes(
      page,
      { environmentId, runTestId, testExecutionId },
      {
        runPlan: () => makeCodeAgentRunPlan(blockerStage, 4),
        runSubmitHandler: (route) =>
          route.fulfill({
            status: 202,
            json: {
              environment_id: environmentId,
              job_id: randomUUID(),
              run_id: randomUUID(),
              run_test_id: runTestId,
              test_execution_id: testExecutionId,
              scenario_count: 4,
              trials: 1,
              total_calls: 4,
              state: 'queued',
              stage: 'queued',
              versions: {},
              warnings: [],
              selection: null,
            },
          }),
        snapshots: [runningSnapshot],
        trialEvidenceByCallId: {
          [passedCallId]: passedEvidence,
          [failedCallId]: failedEvidence,
        },
        defaultTrialEvidence: passedEvidence,
        callsV3: makeCallsV3FromSnapshot,
      },
    );

    await test.step('ui: run plan blocker ladder clears start_command then session_id', async () => {
      await page.goto(environmentPageUrl(environmentId));
      await page.getByRole('button', { name: LIVE_VIEW_COPY.runSimulation }).click({ timeout: UI_READY_TIMEOUT_MS });
      await page.getByRole('menuitem', { name: LIVE_VIEW_COPY.runHere }).click({ timeout: UI_READY_TIMEOUT_MS });

      await expect(page.getByText(/No start command/i)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
      await page.getByLabel(/Start command/i).fill('python -m billing_agent.server');
      await page.getByRole('button', { name: LIVE_VIEW_COPY.saveAndRecheck }).click();
      await captureUiReviewScreenshot(page, testInfo, 'code-agent-blocker-start-command');

      await expect(page.getByText(/conversation resets every turn/i)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
      await page.getByLabel(/Session ID/i).fill('session_id');
      await page.getByRole('button', { name: LIVE_VIEW_COPY.saveAndRecheck }).click();
      await expect(page.getByRole('button', { name: LIVE_VIEW_COPY.runScenariosButton(4) })).toBeEnabled({
        timeout: UI_READY_TIMEOUT_MS,
      });
      expect(patchCalls.length).toBeGreaterThanOrEqual(2);
    });

    const monitor = attachSnapshotSampleMonitor(page, testExecutionId);
    await test.step('ui: chat thread renders inline tool calls and failed scenario flag', async () => {
      await page.getByRole('button', { name: LIVE_VIEW_COPY.runScenariosButton(4) }).click();
      await expect(page).toHaveURL(
        new RegExp(runDetailPageUrl(environmentId, runTestId, testExecutionId)),
        { timeout: UI_READY_TIMEOUT_MS },
      );
      await page.getByText(PASSED_SCENARIO_NAME).click({ timeout: UI_READY_TIMEOUT_MS });
      await expect(page.getByText('get_invoice')).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
      await captureUiReviewScreenshot(page, testInfo, 'code-agent-chat-inline-tools');

      await page.getByText(FAILED_SCENARIO_NAME).click({ timeout: UI_READY_TIMEOUT_MS });
      await expect(page.getByText(LIVE_VIEW_COPY.flagOne)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
      await expect(page.getByRole('button', { name: LIVE_VIEW_COPY.nextFlag })).toBeVisible({
        timeout: UI_READY_TIMEOUT_MS,
      });
      await expect(page.getByText(LIVE_VIEW_COPY.failedHere)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
      await captureUiReviewScreenshot(page, testInfo, 'code-agent-chat-failed-turn');
    });
    await monitor.assertClean({ minSamples: 1 });
    monitor.dispose();
  },
);
