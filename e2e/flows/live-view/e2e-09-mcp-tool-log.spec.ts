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
  LiveToolCallStatus,
  LiveTrialState,
  LiveTrialVerdict,
  LiveTurnRole,
  LiveViewExecutionMode,
  liveViewExecutionMode,
  pollLiveSnapshot,
  runDetailPageUrl,
  seedLiveViewEnvironment,
  submitEnvironmentRun,
  UI_READY_TIMEOUT_MS,
  waitForLiveRightPaneLoaded,
  type LiveTrialEvidenceResponse,
  type RunSubmitConfirmed,
} from './helpers';
import {
  FIXTURE_TIMESTAMPS,
  makeCallsV3FromSnapshot,
  makeCounts,
  makeSnapshot,
  makeTrial,
} from './fixtures';

const FAILING_SCENARIO_NAME = 'Charge expired card via MCP';

test(
  'LV-E2E-009: MCP tool-call log renders table, filters Errors only, and opens row arguments and result',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'LV-E2E-009',
      area: 'live-view',
      userGoal:
        'A developer watching an MCP client agent sees a tabular tool-call log, filters to Errors only, and clicks a failing tool row to inspect full arguments and result',
      steps: [
        'open an mcp_client run driven by mcp_tool_log',
        'verify the tool-call log stage displays tool name, arguments, status, and latency columns',
        'toggle the "Errors only" filter and confirm passing tool rows hide while the failing MCP call stays visible',
        'click the failing tool call row and inspect its arguments and error result payload',
      ],
      backendChecks: [
        'GET /live/ sets agent.type_stage == tool_log and agent.connector == mcp_client',
        'GET /live/trials/{id}/ returns tool_calls containing both ok and error statuses with args_preview and result_preview',
        'counts invariants hold across every snapshot sample',
      ],
      browserChecks: [
        'tool log table lists passing (mcp.read_resource) and failing (mcp.charge_invoice) rows',
        '"Errors only" isolates only status=error tool calls',
        'clicking the failing row reveals full args_preview and result_preview',
      ],
    }),
  },
  async ({ page, actor }, testInfo) => {
    test.setTimeout(300_000);
    await configureLiveViewViewport(page);

    const mode = liveViewExecutionMode();
    let environmentId = 'env-mcp-deep-research';
    let runTestId: string = randomUUID();
    let testExecutionId: string = randomUUID();
    const failingCallId = randomUUID();

    if (mode === LiveViewExecutionMode.STACK) {
      const seeded = seedLiveViewEnvironment({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        script: FakeGuestScript.MCP_TOOL_LOG,
        speed: 0.08,
        // The clicks on the live page come after the last trial, while the run is still active.
        preTerminalDelaySeconds: 45,
      });
      environmentId = seeded.environmentId;
      const created = await submitEnvironmentRun(actor.api, seeded);
      runTestId = created.run_test_id;
      testExecutionId = created.test_execution_id;

      const monitor = attachSnapshotSampleMonitor(page, testExecutionId);
      try {
        await page.goto(runDetailPageUrl(environmentId, runTestId, testExecutionId));

        // Wait until Trial 3 (the failing MCP trial with both ok + error calls) completes while run is still running.
        const liveWithFailure = await pollLiveSnapshot(
          actor.api,
          testExecutionId,
          (snapshot) =>
            snapshot.run.status === LiveRunStatus.RUNNING &&
            snapshot.trials.some((trial) => trial.verdict === LiveTrialVerdict.FAILED),
          60_000,
        );
        const failingTrial = liveWithFailure.trials.find(
          (trial) => trial.verdict === LiveTrialVerdict.FAILED,
        );
        expect(failingTrial).toBeDefined();

        // Focus Trial 3 so both successful (mcp.get_invoice) and failed (mcp.apply_credit) rows appear.
        await page
          .getByText(failingTrial!.scenario_name)
          .first()
          .click({ timeout: UI_READY_TIMEOUT_MS });
        const toolLogStage = page.getByTestId('live-stage-tool-log');
        await expect(toolLogStage).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        await expect(toolLogStage.getByText('mcp.get_invoice').first()).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect(toolLogStage.getByText('mcp.apply_credit').first()).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await waitForLiveRightPaneLoaded(page);
        await captureUiReviewScreenshot(page, testInfo, 'mcp-tool-log-live');

        // Enable Errors only: successful rows MUST disappear while failed row stays visible.
        const errorsOnlyButton = page.getByRole('button', { name: LIVE_VIEW_COPY.errorsOnly });
        await expect(errorsOnlyButton).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        await errorsOnlyButton.click();
        await expect(toolLogStage.getByText('mcp.get_invoice')).toHaveCount(0, {
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect(toolLogStage.getByText('mcp.apply_credit').first()).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });

        // Open the failed row and verify arguments + error result render visibly.
        const failedRow = toolLogStage
          .locator('[data-testid^="tool-log-row-"]')
          .filter({ hasText: 'mcp.apply_credit' })
          .first();
        await failedRow.click();
        const expandedDetail = toolLogStage.locator('[data-testid^="tool-log-detail-"]').first();
        await expect(expandedDetail).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        await expect(expandedDetail).toContainText('INV-900');
        await expect(expandedDetail).toContainText('invoice_locked');
        await captureUiReviewScreenshot(page, testInfo, 'mcp-tool-log-errors-only');

        const terminalSnapshot = await pollLiveSnapshot(
          actor.api,
          testExecutionId,
          (snapshot) => snapshot.run.status === LiveRunStatus.COMPLETED,
          120_000,
        );
        assertSnapshotInvariants(terminalSnapshot, 'mcp-tool-log-terminal');
        expect(terminalSnapshot.run.agent.type_stage).toBe(LiveStageType.TOOL_LOG);
        expect(terminalSnapshot.run.agent.connector).toBe(LiveAgentConnector.MCP_CLIENT);
        expect(terminalSnapshot.run.counts.failed).toBe(1);
        await monitor.assertClean({ minSamples: 2 });
      } finally {
        monitor.dispose();
      }
      return;
    }

    const trials = [
      makeTrial({
        call_execution_id: randomUUID(),
        scenario_key: 'mcp-tool__t1',
        scenario_name: 'Read customer profile and orders',
        state: LiveTrialState.DONE,
        verdict: LiveTrialVerdict.PASSED,
        started_at: FIXTURE_TIMESTAMPS.startedAt,
        ended_at: FIXTURE_TIMESTAMPS.lastEventFresh,
        turn_count: 2,
      }),
      makeTrial({
        call_execution_id: failingCallId,
        scenario_key: 'mcp-tool__t2',
        scenario_name: FAILING_SCENARIO_NAME,
        state: LiveTrialState.DONE,
        verdict: LiveTrialVerdict.FAILED,
        started_at: FIXTURE_TIMESTAMPS.lastEventFresh,
        ended_at: FIXTURE_TIMESTAMPS.endedAt,
        turn_count: 2,
      }),
    ];

    const mcpEvidence: LiveTrialEvidenceResponse = {
      turns: [
        {
          scenario_key: 'mcp-tool__t2',
          turn: 0,
          role: LiveTurnRole.CALLER,
          participant: 'MCP Evaluator',
          start_ms: 0,
          end_ms: 140,
          text: 'Charge invoice INV-908 using stored card.',
          truncated: false,
          interrupted: false,
          tool_calls: [],
          handoff: null,
        },
        {
          scenario_key: 'mcp-tool__t2',
          turn: 1,
          role: LiveTurnRole.AGENT,
          participant: 'MCP Tool Agent',
          start_ms: 210,
          end_ms: 1300,
          text: 'Attempted invoice lookup and charge via MCP.',
          truncated: false,
          interrupted: false,
          tool_calls: [
            {
              id: 'mcp-tc-010',
              name: 'mcp.read_resource',
              status: LiveToolCallStatus.OK,
              latency_ms: 48,
              args_preview: '{"uri":"billing://invoices/INV-908"}',
              result_preview: '{"id":"INV-908","amount_cents":4200}',
            },
            {
              id: 'mcp-tc-011',
              name: 'mcp.charge_invoice',
              status: LiveToolCallStatus.ERROR,
              latency_ms: 132,
              args_preview: '{"invoice_id":"INV-908","card_id":"card_exp_01"}',
              result_preview: '{"error":"card_expired","retryable":false}',
            },
          ],
          handoff: null,
        },
      ],
      subgoals: [
        {
          name: 'handle_expired_card',
          passed: false,
          result: 'failed',
          reason: 'Did not fall back after card_expired.',
          judged: true,
        },
      ],
      evals: [],
      recording: null,
      listen: { available: false, url: null, reason: LiveListenUnavailableReason.PROVIDER_UNSUPPORTED },
      final: true,
    };

    const snapshot = makeSnapshot({
      environmentId,
      runTestId,
      testExecutionId,
      status: LiveRunStatus.RUNNING,
      typeStage: LiveStageType.TOOL_LOG,
      connector: LiveAgentConnector.MCP_CLIENT,
      provider: null,
      counts: makeCounts({ queued: 1, passed: 1, failed: 1 }),
      listenLive: { available: false, reason: LiveListenUnavailableReason.PROVIDER_UNSUPPORTED },
      trials,
    });

    await installLiveViewRoutes(
      page,
      { environmentId, runTestId, testExecutionId },
      {
        snapshots: [snapshot],
        trialEvidenceByCallId: { [failingCallId]: mcpEvidence },
        defaultTrialEvidence: mcpEvidence,
        callsV3: makeCallsV3FromSnapshot,
      },
    );
    const monitor = attachSnapshotSampleMonitor(page, testExecutionId);

    await page.goto(runDetailPageUrl(environmentId, runTestId, testExecutionId));
    await page.getByText(FAILING_SCENARIO_NAME).click({ timeout: UI_READY_TIMEOUT_MS });
    await expect(page.getByText('mcp.read_resource')).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    await expect(page.getByText('mcp.charge_invoice')).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    await captureUiReviewScreenshot(page, testInfo, 'mcp-tool-log-all');

    await page.getByRole('button', { name: LIVE_VIEW_COPY.errorsOnly }).click({ timeout: UI_READY_TIMEOUT_MS });
    await expect(page.getByText('mcp.charge_invoice')).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    await expect(page.getByText('mcp.read_resource')).toHaveCount(0);

    await page.getByText('mcp.charge_invoice').click({ timeout: UI_READY_TIMEOUT_MS });
    await expect(page.getByText(/card_exp_01/)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    await expect(page.getByText(/card_expired/)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    await captureUiReviewScreenshot(page, testInfo, 'mcp-tool-log-errors-only-detail');
    await monitor.assertClean({ minSamples: 1 });
    monitor.dispose();
  },
);
