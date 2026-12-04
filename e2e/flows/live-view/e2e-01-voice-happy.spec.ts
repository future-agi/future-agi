import { randomUUID } from 'node:crypto';
import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import {
  attachSnapshotSampleMonitor,
  assertCostSumsToTotal,
  assertNoListenUrlLeaked,
  assertSnapshotInvariants,
  blockLiveViewWebSocket,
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
  LiveViewEventType,
  LiveViewExecutionMode,
  liveViewExecutionMode,
  pollLiveSnapshot,
  RunCostState,
  runDetailPageUrl,
  seedLiveViewEnvironment,
  UI_READY_TIMEOUT_MS,
  type LiveRunEventsResponse,
  type LiveRunSnapshot,
  type LiveTrialEvidenceResponse,
  type RunCostResponse,
  type RunSubmitConfirmed,
} from './helpers';
import {
  FIXTURE_TIMESTAMPS,
  makeCallsV3FromSnapshot,
  makeCounts,
  makeProvisionalCost,
  makeSnapshot,
  makeTrial,
  makeVoiceRunPlan,
} from './fixtures';

const SCENARIO_COUNT = 52;
const FINISHED_SCENARIO_NAME = 'Eligible refund request';
const RUNNING_SCENARIO_NAME = 'Cancel annual subscription';

test(
  'LV-E2E-001: Voice happy path plays turns live, survives mid-run reload and WS block, and hands off to results with Cost drawer',
  {
    tag: ['@flow', '@smoke'],
    annotation: flowAnnotation({
      id: 'LV-E2E-001',
      area: 'live-view',
      userGoal:
        'A developer starts a Vapi voice simulation from the run plan, watches turns stream live with coherent header counts, inspects a finished call mid-run, reloads without losing running state, and inspects provisional cost in the Cost drawer after in-place hand-off to results',
      steps: [
        'open the voice environment and open Run simulation -> Run here to inspect the run plan (conversations = scenarios x trials, button "Run 52 scenarios")',
        'start the run and verify the live page opens immediately on its dedicated execution URL',
        'observe turns streaming into the call player while trials transition queued -> running -> grading -> done and header counts satisfy invariants on every sample',
        'open a finished call mid-run (updating ?trial=) and return via "Back to the running call"',
        'reload mid-run and confirm the same execution stays running (T8), including when the live WebSocket is blocked and polling fallback takes over (T7)',
        'wait for terminal completion, verify in-place hand-off to results on the same URL, and open the Cost drawer from the provisional credits header button',
      ],
      backendChecks: [
        'every GET /live/ snapshot satisfies done == passed + failed + not_scored and total == queued + running + grading + done + interrupted + not_started',
        'GET /live/events/ excludes log events and never leaks call_monitor.listen_url (T17)',
        'GET /cost/ by_action credits sum to credits_total with state provisional',
      ],
      browserChecks: [
        'live page opens immediately with Running chip and three-column layout at 1400x875',
        'mid-run reload preserves the same URL and Running status instead of marking the run completed',
        'results replace the live view in place on completion and the Cost drawer displays by-action breakdown and Vapi minutes not in total',
      ],
    }),
  },
  async ({ page, actor }, testInfo) => {
    test.setTimeout(360_000);
    await configureLiveViewViewport(page);

    const mode = liveViewExecutionMode();
    let environmentId = 'env-voice-support';
    let runTestId: string = randomUUID();
    let testExecutionId: string = randomUUID();
    const passedCallId = randomUUID();
    const runningCallId = randomUUID();
    const queuedCallId = randomUUID();

    if (mode === LiveViewExecutionMode.STACK) {
      const seeded = seedLiveViewEnvironment({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        script: FakeGuestScript.VOICE_VAPI_HAPPY,
        speed: 0.25,
      });
      environmentId = seeded.environmentId;

      const planOneTrial = await actor.api.get<{ conversations: number; runnable: boolean }>(
        `${LIVE_VIEW_PATHS.runPlan(environmentId)}?trials=1`,
      );
      expect(planOneTrial.runnable).toBe(true);
      expect(planOneTrial.conversations).toBe(SCENARIO_COUNT);
      const planTwoTrials = await actor.api.get<{ conversations: number; runnable: boolean }>(
        `${LIVE_VIEW_PATHS.runPlan(environmentId)}?trials=2`,
      );
      expect(planTwoTrials.conversations).toBe(SCENARIO_COUNT * 2);

      await page.goto(environmentPageUrl(environmentId));
      await page.getByRole('button', { name: LIVE_VIEW_COPY.runSimulation }).click({ timeout: UI_READY_TIMEOUT_MS });
      await page.getByRole('menuitem', { name: LIVE_VIEW_COPY.runHere }).click({ timeout: UI_READY_TIMEOUT_MS });

      const conversationsLine = page.getByTestId('run-plan-conversations');
      await expect(conversationsLine).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
      await expect(conversationsLine).toContainText(`1 × ${SCENARIO_COUNT} scenarios = ${SCENARIO_COUNT} conversations`);
      await captureUiReviewScreenshot(page, testInfo, 'voice-run-plan');

      let wsFramesReceived = 0;
      let wsConnected = false;
      page.on('websocket', (websocket) => {
        if (websocket.url().includes('/ws/simulate/runs/')) {
          wsConnected = true;
          websocket.on('framereceived', () => {
            wsFramesReceived += 1;
          });
        }
      });

      const submitResponsePromise = page.waitForResponse(
        (response) =>
          new URL(response.url()).pathname === LIVE_VIEW_PATHS.run(environmentId) &&
          response.request().method() === 'POST',
        { timeout: UI_READY_TIMEOUT_MS },
      );
      await page
        .getByRole('button', { name: LIVE_VIEW_COPY.runScenariosButton(SCENARIO_COUNT) })
        .click({ timeout: UI_READY_TIMEOUT_MS });
      const submitResponse = await submitResponsePromise;
      expect(submitResponse.status()).toBe(202);
      const created = (await submitResponse.json()) as RunSubmitConfirmed;
      runTestId = created.run_test_id;
      testExecutionId = created.test_execution_id;

      const monitor = attachSnapshotSampleMonitor(page, testExecutionId);
      const trialCacheControls: string[] = [];
      page.on('response', (response) => {
        if (
          response.url().includes(`/simulate/v3/test-executions/${testExecutionId}/live/trials/`) &&
          response.status() === 200
        ) {
          trialCacheControls.push(response.headers()['cache-control'] ?? '');
        }
      });

      try {
        const expectedExecutionUrl = runDetailPageUrl(environmentId, runTestId, testExecutionId);
        await expect(page).toHaveURL(new RegExp(expectedExecutionUrl), {
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect(page.getByText(LIVE_VIEW_COPY.chipRunning).first()).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });

        await expect
          .poll(() => wsConnected && wsFramesReceived > 0, { timeout: 30_000 })
          .toBe(true);

        await expect(page.getByTestId('live-call-player')).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect
          .poll(
            async () =>
              (await page.locator('[data-testid^="call-transcript-turn-"]').count()) +
              (await page.getByTestId('call-active-utterance').count()),
            { timeout: 30_000 },
          )
          .toBeGreaterThanOrEqual(1);

        const liveSnapshot = await pollLiveSnapshot(
          actor.api,
          testExecutionId,
          (snapshot) =>
            snapshot.run.status === LiveRunStatus.RUNNING &&
            snapshot.run.counts.done >= 1 &&
            (snapshot.run.counts.queued > 0 || snapshot.run.counts.running > 0),
          60_000,
        );

        const headerSummary = page.getByTestId('live-header-summary');
        await expect(headerSummary).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        const headerText = (await headerSummary.textContent()) ?? '';
        const countMatch = headerText.match(
          /(\d+)(?:\s+of\s+|\/)(\d+)\s+done\s*·\s*(\d+)\s+passed\s*·\s*(\d+)\s+failed\s*·\s*(\d+)\s+not scored/i,
        );
        expect(countMatch, `Unexpected header summary text: ${headerText}`).not.toBeNull();
        if (countMatch) {
          const renderedDone = Number(countMatch[1]);
          const renderedTotal = Number(countMatch[2]);
          const renderedPassed = Number(countMatch[3]);
          const renderedFailed = Number(countMatch[4]);
          const renderedNotScored = Number(countMatch[5]);
          expect(renderedTotal).toBe(SCENARIO_COUNT);
          expect(renderedDone).toBe(renderedPassed + renderedFailed + renderedNotScored);
        }
        await captureUiReviewScreenshot(page, testInfo, 'voice-live-running');

        const finishedTrial = liveSnapshot.trials.find((trial) => trial.state === LiveTrialState.DONE);
        expect(finishedTrial, 'Expected at least one finished trial while run is active').toBeDefined();
        await page
          .getByText(finishedTrial!.scenario_name)
          .first()
          .click({ timeout: UI_READY_TIMEOUT_MS });
        await expect(page).toHaveURL(new RegExp(`[?&]trial=${finishedTrial!.call_execution_id}`), {
          timeout: UI_READY_TIMEOUT_MS,
        });
        const backToRunningButton = page.getByRole('button', {
          name: LIVE_VIEW_COPY.backToRunningCall,
        });
        await expect(backToRunningButton).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        await backToRunningButton.click();
        await expect(page).not.toHaveURL(new RegExp(`[?&]trial=${finishedTrial!.call_execution_id}`), {
          timeout: UI_READY_TIMEOUT_MS,
        });

        await page.reload({ waitUntil: 'domcontentloaded' });
        await expect(page).toHaveURL(new RegExp(expectedExecutionUrl), {
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect(page.getByText(LIVE_VIEW_COPY.chipRunning).first()).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await captureUiReviewScreenshot(page, testInfo, 'voice-post-reload-running');

        const wsBlock = await blockLiveViewWebSocket(page, testExecutionId);
        const samplesBeforeWsBlock = monitor.samples.length;
        const doneBeforeWsBlock = monitor.samples.at(-1)?.run.counts.done ?? 0;
        await page.reload({ waitUntil: 'domcontentloaded' });
        await expect
          .poll(() => wsBlock.getBlockedAttempts(), { timeout: 20_000 })
          .toBeGreaterThanOrEqual(1);

        await expect
          .poll(
            () => {
              const latest = monitor.samples.at(-1);
              return (
                monitor.samples.length > samplesBeforeWsBlock &&
                latest !== undefined &&
                (latest.run.counts.done > doneBeforeWsBlock ||
                  latest.run.status === LiveRunStatus.COMPLETED)
              );
            },
            { timeout: 120_000, intervals: [1_000, 2_000] },
          )
          .toBe(true);

        await expect(page.getByText(new RegExp(`(?:${SCENARIO_COUNT - 1}|${SCENARIO_COUNT}) evaluated of ${SCENARIO_COUNT} requested`))).toBeVisible({
          timeout: 180_000,
        });
        await expect(page).toHaveURL(new RegExp(expectedExecutionUrl), {
          timeout: UI_READY_TIMEOUT_MS,
        });

        const observedStates = new Set<string>();
        const observedVerdicts = new Set<string>();
        for (const sample of monitor.samples) {
          for (const trial of sample.trials) {
            observedStates.add(trial.state);
            if (trial.verdict) observedVerdicts.add(trial.verdict);
          }
        }
        expect(observedStates.has(LiveTrialState.DONE)).toBe(true);
        expect(
          observedStates.has(LiveTrialState.QUEUED) ||
            observedStates.has(LiveTrialState.RUNNING) ||
            observedStates.has(LiveTrialState.GRADING),
        ).toBe(true);
        expect(observedVerdicts.has(LiveTrialVerdict.PASSED)).toBe(true);
        expect(observedVerdicts.has(LiveTrialVerdict.FAILED)).toBe(true);

        const terminalSnapshot = await pollLiveSnapshot(
          actor.api,
          testExecutionId,
          (snapshot) => snapshot.run.status === LiveRunStatus.COMPLETED,
          60_000,
        );
        assertSnapshotInvariants(terminalSnapshot, 'voice-happy-terminal');
        expect(terminalSnapshot.run.counts.total).toBe(SCENARIO_COUNT);
        expect(terminalSnapshot.run.counts.done + terminalSnapshot.run.counts.interrupted).toBe(SCENARIO_COUNT);
        expect(terminalSnapshot.run.counts.done).toBeGreaterThanOrEqual(SCENARIO_COUNT - 1);

        const eventsResponse = await actor.api.get<LiveRunEventsResponse>(
          LIVE_VIEW_PATHS.liveEvents(testExecutionId),
        );
        assertNoListenUrlLeaked(eventsResponse, 'voice-happy-events');
        expect(eventsResponse.events.every((eventItem) => String(eventItem.type) !== 'log')).toBe(true);

        const firstTrialId = terminalSnapshot.trials[0]?.call_execution_id;
        expect(firstTrialId).toBeTruthy();
        const trialEvidence = await actor.api.get<LiveTrialEvidenceResponse>(
          LIVE_VIEW_PATHS.liveTrial(testExecutionId, firstTrialId!),
        );
        expect(trialEvidence.turns.length).toBeGreaterThan(0);

        const costPayload = await actor.api.get<RunCostResponse>(LIVE_VIEW_PATHS.cost(testExecutionId));
        assertCostSumsToTotal(costPayload);
        expect(costPayload.state).toBe(RunCostState.PROVISIONAL);

        const costButton = page.getByTestId('run-results-cost-button');
        await expect(costButton).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        await expect(costButton).toContainText(new RegExp(LIVE_VIEW_COPY.creditsProvisional, 'i'));
        await captureUiReviewScreenshot(page, testInfo, 'voice-results-handoff');

        await costButton.click();
        await expect(page.getByTestId('run-cost-drawer')).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        await expect(page.getByTestId('run-cost-drawer-summary')).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        await expect(page.getByTestId('run-cost-drawer-total')).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        await expect(page.getByTestId('run-cost-state-badge')).toContainText(/provisional/i);
        await expect(page.getByTestId('run-cost-final-reason')).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect(page.getByTestId('run-cost-by-action')).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        if (costPayload.by_action.length > 0) {
          await expect(page.getByTestId('run-cost-by-action-total')).toBeVisible({
            timeout: UI_READY_TIMEOUT_MS,
          });
        } else {
          await expect(page.getByTestId('run-cost-by-action')).toContainText(/No metered actions/i);
        }
        if (costPayload.not_in_total.length > 0) {
          await expect(page.getByTestId('run-cost-not-in-total')).toBeVisible({
            timeout: UI_READY_TIMEOUT_MS,
          });
        }
        await captureUiReviewScreenshot(page, testInfo, 'voice-cost-drawer');

        for (const cacheControl of trialCacheControls) {
          expect(cacheControl.toLowerCase()).toContain('no-store');
        }
        await monitor.assertClean({ minSamples: 3 });
      } finally {
        monitor.dispose();
      }
      return;
    }

    const trialsRunning = [
      makeTrial({
        call_execution_id: passedCallId,
        scenario_key: 'billing-refund-eligible__t1',
        scenario_name: FINISHED_SCENARIO_NAME,
        critical: true,
        state: LiveTrialState.DONE,
        verdict: LiveTrialVerdict.PASSED,
        started_at: FIXTURE_TIMESTAMPS.startedAt,
        ended_at: FIXTURE_TIMESTAMPS.lastEventFresh,
        turn_count: 4,
      }),
      makeTrial({
        call_execution_id: runningCallId,
        scenario_key: 'cancel-subscription__t1',
        scenario_name: RUNNING_SCENARIO_NAME,
        critical: true,
        state: LiveTrialState.RUNNING,
        verdict: null,
        started_at: FIXTURE_TIMESTAMPS.lastEventFresh,
        turn_count: 2,
      }),
      makeTrial({
        call_execution_id: queuedCallId,
        scenario_key: 'address-change__t1',
        scenario_name: 'Update shipping address',
        state: LiveTrialState.QUEUED,
        verdict: null,
      }),
    ];

    const snapshotRunning: LiveRunSnapshot = makeSnapshot({
      environmentId,
      runTestId,
      testExecutionId,
      cursor: '18',
      status: LiveRunStatus.RUNNING,
      typeStage: LiveStageType.CALL,
      connector: LiveAgentConnector.VAPI,
      provider: 'vapi',
      counts: makeCounts({ queued: 49, running: 1, grading: 1, passed: 1 }),
      critical: { total: 2, passed: 1, failed: 0 },
      listenLive: { available: true, reason: null },
      trials: trialsRunning,
    });

    const snapshotCompleted: LiveRunSnapshot = makeSnapshot({
      environmentId,
      runTestId,
      testExecutionId,
      cursor: '90',
      status: LiveRunStatus.COMPLETED,
      endedAt: FIXTURE_TIMESTAMPS.endedAt,
      typeStage: LiveStageType.CALL,
      connector: LiveAgentConnector.VAPI,
      provider: 'vapi',
      counts: makeCounts({ passed: 45, failed: 6, not_scored: 1 }),
      critical: { total: 2, passed: 2, failed: 0 },
      listenLive: { available: false, reason: LiveListenUnavailableReason.CALL_ENDED },
      trials: trialsRunning.map((trial) => ({
        ...trial,
        state: LiveTrialState.DONE,
        verdict: LiveTrialVerdict.PASSED,
        ended_at: FIXTURE_TIMESTAMPS.endedAt,
        turn_count: Math.max(trial.turn_count, 4),
      })),
    });

    const liveEvidence: LiveTrialEvidenceResponse = {
      turns: [
        {
          scenario_key: 'cancel-subscription__t1',
          turn: 0,
          role: LiveTurnRole.AGENT,
          participant: 'Support Agent',
          start_ms: 0,
          end_ms: 2100,
          text: 'Thanks for calling Customer Support. How can I help you today?',
          truncated: false,
          interrupted: false,
          tool_calls: [],
          handoff: null,
        },
        {
          scenario_key: 'cancel-subscription__t1',
          turn: 1,
          role: LiveTurnRole.CALLER,
          participant: 'Caller',
          start_ms: 2300,
          end_ms: 4800,
          text: 'I need to cancel my annual subscription before renewal.',
          truncated: false,
          interrupted: false,
          tool_calls: [
            {
              id: 'tc-voice-1',
              name: 'lookup_subscription',
              status: LiveToolCallStatus.OK,
              latency_ms: 140,
              args_preview: '{"account_id":"acct_102"}',
              result_preview: '{"plan":"annual","eligible":true}',
            },
          ],
          handoff: null,
        },
      ],
      subgoals: [{ name: 'verify_account', passed: true, result: 'passed', reason: null, judged: false }],
      evals: [],
      recording: null,
      listen: { available: true, url: 'wss://monitor.vapi.example/calls/call_991/listen?sig=redacted-in-events' },
      final: false,
    };

    const finalEvidence: LiveTrialEvidenceResponse = {
      ...liveEvidence,
      recording: {
        combined_url: 'https://storage.example/recordings/combined.mp4',
        stereo_url: null,
        customer_url: null,
        assistant_url: null,
        duration_ms: 48_000,
      },
      listen: { available: false, url: null, reason: LiveListenUnavailableReason.CALL_ENDED },
      final: true,
    };

    const costFixture = makeProvisionalCost();
    assertCostSumsToTotal(costFixture);

    const controller = await installLiveViewRoutes(
      page,
      { environmentId, runTestId, testExecutionId },
      {
        runPlan: makeVoiceRunPlan(SCENARIO_COUNT, 1),
        snapshots: [snapshotRunning, snapshotCompleted],
        events: [
          {
            seq: 17,
            type: LiveViewEventType.CALL_MONITOR,
            at: FIXTURE_TIMESTAMPS.lastEventFresh,
            scenario_key: 'cancel-subscription__t1',
            payload: {
              scenario_key: 'cancel-subscription__t1',
              provider: 'vapi',
              expires_at: FIXTURE_TIMESTAMPS.endedAt,
              redacted: true,
            },
          },
          {
            seq: 18,
            type: LiveViewEventType.SCENARIO_TURN,
            at: FIXTURE_TIMESTAMPS.lastEventFresh,
            scenario_key: 'cancel-subscription__t1',
            payload: liveEvidence.turns[1] as unknown as Record<string, unknown>,
          },
        ],
        trialEvidenceByCallId: {
          [passedCallId]: finalEvidence,
          [runningCallId]: liveEvidence,
        },
        defaultTrialEvidence: liveEvidence,
        callsV3: makeCallsV3FromSnapshot,
        cost: costFixture,
      },
    );

    const monitor = attachSnapshotSampleMonitor(page, testExecutionId);
    await blockLiveViewWebSocket(page, testExecutionId);

    const targetUrl = runDetailPageUrl(environmentId, runTestId, testExecutionId);
    await test.step('ui: live page opens on its dedicated URL and renders streaming turns', async () => {
      await page.goto(targetUrl);
      await expect(page).toHaveURL(new RegExp(targetUrl), { timeout: UI_READY_TIMEOUT_MS });
      await expect(page.getByText(LIVE_VIEW_COPY.chipRunning).first()).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
      await expect(page.getByText('1/52 done')).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
      await captureUiReviewScreenshot(page, testInfo, 'voice-live-running');
    });

    await test.step('ui: open a finished call mid-run and return to the running call', async () => {
      await page.getByText(FINISHED_SCENARIO_NAME).click({ timeout: UI_READY_TIMEOUT_MS });
      await expect(page).toHaveURL(new RegExp(`trial=${passedCallId}`), { timeout: UI_READY_TIMEOUT_MS });
      await captureUiReviewScreenshot(page, testInfo, 'voice-midrun-finished-call');
      await page.getByRole('button', { name: LIVE_VIEW_COPY.backToRunningCall }).click({ timeout: UI_READY_TIMEOUT_MS });
    });

    await test.step('ui: mid-run reload keeps the same run running (T8) via polling fallback (T7)', async () => {
      await page.reload({ waitUntil: 'domcontentloaded' });
      await expect(page).toHaveURL(new RegExp(targetUrl), { timeout: UI_READY_TIMEOUT_MS });
      await expect(page.getByText(LIVE_VIEW_COPY.chipRunning).first()).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
      expect(controller.counters.snapshotGets).toBeGreaterThanOrEqual(2);
    });

    await test.step('ui: run completes and hands off in place to results with Cost drawer', async () => {
      controller.advanceSnapshot();
      await expect(page.getByText(LIVE_VIEW_COPY.chipCompleted).first()).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
      await expect(page).toHaveURL(new RegExp(targetUrl), { timeout: UI_READY_TIMEOUT_MS });
      await page.getByRole('button', { name: LIVE_VIEW_COPY.creditsProvisional }).click({ timeout: UI_READY_TIMEOUT_MS });
      await expect(page.getByText(/Vapi call minutes/i)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
      await captureUiReviewScreenshot(page, testInfo, 'voice-results-cost-drawer');
    });

    expect(monitor.samples.length).toBeGreaterThan(0);
    await monitor.assertClean({ minSamples: 1 });
    monitor.dispose();
  },
);
