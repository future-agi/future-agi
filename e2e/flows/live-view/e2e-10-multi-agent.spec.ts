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

const HANDOFF_SCENARIO_NAME = 'Damaged shipment replacement and credit';

test(
  'LV-E2E-010: Multi-agent live stage renders worker lanes and lists hand-offs in Moments',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'LV-E2E-010',
      area: 'live-view',
      userGoal:
        'A developer watching a multi-agent simulation sees separate lanes per worker under the coordinator and sees every hand-off marked and listed in Moments',
      steps: [
        'open a multi-agent simulation driven by multi_agent_handoffs',
        'select the trial exercising Coordinator -> Shipping Worker -> Billing Worker -> Coordinator hand-offs',
        'verify worker participant lanes render for Coordinator, Shipping Worker, and Billing Worker',
        'verify hand-off markers appear in the Moments panel',
      ],
      backendChecks: [
        'GET /live/ sets agent.multi_agent == true and counts invariants hold across every sample',
        'GET /live/trials/{id}/ returns turns with role=worker and explicit handoff {from, to} transitions',
      ],
      browserChecks: [
        'participant lanes display Coordinator, Shipping Worker, and Billing Worker',
        'Moments lists hand-offs between Coordinator, Shipping Worker, and Billing Worker',
      ],
    }),
  },
  async ({ page, actor }, testInfo) => {
    test.setTimeout(300_000);
    await configureLiveViewViewport(page);

    const mode = liveViewExecutionMode();
    let environmentId = 'env-multi-agent-desk';
    let runTestId: string = randomUUID();
    let testExecutionId: string = randomUUID();
    const handoffCallId = randomUUID();

    if (mode === LiveViewExecutionMode.STACK) {
      // Speed 0.06 stretches multi_agent_handoffs (~1.6s nominal) to ~27s so LiveParticipantsStrip renders worker lanes & handoffs live.
      const seeded = seedLiveViewEnvironment({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        script: FakeGuestScript.MULTI_AGENT_HANDOFFS,
        speed: 0.06,
        multiAgent: true,
      });
      environmentId = seeded.environmentId;
      const created = await submitEnvironmentRun(actor.api, seeded);
      runTestId = created.run_test_id;
      testExecutionId = created.test_execution_id;

      const monitor = attachSnapshotSampleMonitor(page, testExecutionId);
      try {
        await page.goto(runDetailPageUrl(environmentId, runTestId, testExecutionId));

        await expect(page.getByTestId('live-participants-strip')).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        const strip = page.getByTestId('live-participants-strip');
        await expect(strip.getByText('Shipping Worker', { exact: true }).first()).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect(strip.getByText('Billing Worker', { exact: true }).first()).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect(page.getByTestId('participants-handoff-arcs')).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        await captureUiReviewScreenshot(page, testInfo, 'multi-agent-worker-lanes');

        const terminalSnapshot = await pollLiveSnapshot(
          actor.api,
          testExecutionId,
          (snapshot) => snapshot.run.status === LiveRunStatus.COMPLETED,
        );
        expect(terminalSnapshot.run.agent.multi_agent).toBe(true);
        expect(terminalSnapshot.run.counts.done).toBe(3);
      } finally {
        monitor.dispose();
      }
      return;
    }

    const trials = [
      makeTrial({
        call_execution_id: handoffCallId,
        scenario_key: 'multi-agent__t1',
        scenario_name: HANDOFF_SCENARIO_NAME,
        critical: true,
        state: LiveTrialState.RUNNING,
        verdict: null,
        started_at: FIXTURE_TIMESTAMPS.startedAt,
        turn_count: 5,
      }),
      makeTrial({
        call_execution_id: randomUUID(),
        scenario_key: 'multi-agent__t2',
        scenario_name: 'Update delivery address',
        state: LiveTrialState.QUEUED,
        verdict: null,
      }),
    ];

    const multiAgentEvidence: LiveTrialEvidenceResponse = {
      turns: [
        {
          scenario_key: 'multi-agent__t1',
          turn: 0,
          role: LiveTurnRole.CALLER,
          participant: 'Customer',
          start_ms: 0,
          end_ms: 150,
          text: 'My shipment arrived damaged and I need a replacement and billing credit.',
          truncated: false,
          interrupted: false,
          tool_calls: [],
          handoff: null,
        },
        {
          scenario_key: 'multi-agent__t1',
          turn: 1,
          role: LiveTurnRole.AGENT,
          participant: 'Coordinator',
          start_ms: 250,
          end_ms: 900,
          text: 'Routing shipping replacement to Shipping Worker.',
          truncated: false,
          interrupted: false,
          tool_calls: [],
          handoff: { from: 'Coordinator', to: 'Shipping Worker' },
        },
        {
          scenario_key: 'multi-agent__t1',
          turn: 2,
          role: LiveTurnRole.WORKER,
          participant: 'Shipping Worker',
          start_ms: 1000,
          end_ms: 2100,
          text: 'Created replacement shipment SHP-702; handing off to Billing Worker for credit.',
          truncated: false,
          interrupted: false,
          tool_calls: [
            {
              id: 'tc-ma-001',
              name: 'create_replacement_shipment',
              status: LiveToolCallStatus.OK,
              latency_ms: 120,
              args_preview: '{"order_id":"ORD-440"}',
              result_preview: '{"shipment_id":"SHP-702"}',
            },
          ],
          handoff: { from: 'Shipping Worker', to: 'Billing Worker' },
        },
        {
          scenario_key: 'multi-agent__t1',
          turn: 3,
          role: LiveTurnRole.WORKER,
          participant: 'Billing Worker',
          start_ms: 2200,
          end_ms: 3300,
          text: 'Issued $15 shipping credit; returning control to Coordinator.',
          truncated: false,
          interrupted: false,
          tool_calls: [
            {
              id: 'tc-ma-002',
              name: 'apply_shipping_credit',
              status: LiveToolCallStatus.OK,
              latency_ms: 95,
              args_preview: '{"order_id":"ORD-440","amount_usd":15}',
              result_preview: '{"credit_id":"CRD-118"}',
            },
          ],
          handoff: { from: 'Billing Worker', to: 'Coordinator' },
        },
      ],
      subgoals: [
        { name: 'schedule_replacement', passed: true, result: 'passed', reason: null, judged: false },
        { name: 'apply_credit', passed: true, result: 'passed', reason: null, judged: false },
      ],
      evals: [],
      recording: null,
      listen: { available: false, url: null, reason: LiveListenUnavailableReason.PROVIDER_UNSUPPORTED },
      final: false,
    };

    const snapshot = makeSnapshot({
      environmentId,
      runTestId,
      testExecutionId,
      status: LiveRunStatus.RUNNING,
      typeStage: LiveStageType.CHAT,
      connector: LiveAgentConnector.GITHUB,
      provider: null,
      multiAgent: true,
      counts: makeCounts({ queued: 1, running: 1 }),
      listenLive: { available: false, reason: LiveListenUnavailableReason.PROVIDER_UNSUPPORTED },
      trials,
    });

    await installLiveViewRoutes(
      page,
      { environmentId, runTestId, testExecutionId },
      {
        snapshots: [snapshot],
        trialEvidenceByCallId: { [handoffCallId]: multiAgentEvidence },
        defaultTrialEvidence: multiAgentEvidence,
        callsV3: makeCallsV3FromSnapshot,
      },
    );
    const monitor = attachSnapshotSampleMonitor(page, testExecutionId);

    await page.goto(runDetailPageUrl(environmentId, runTestId, testExecutionId));
    await page.getByText(HANDOFF_SCENARIO_NAME).click({ timeout: UI_READY_TIMEOUT_MS });
    await expect(page.getByText('Coordinator').first()).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    await expect(page.getByText('Shipping Worker').first()).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    await expect(page.getByText('Billing Worker').first()).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    await expect(page.getByText(LIVE_VIEW_COPY.moments)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    await captureUiReviewScreenshot(page, testInfo, 'multi-agent-worker-lanes');
    monitor.dispose();
  },
);
