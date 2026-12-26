import { randomUUID } from 'node:crypto';
import { test, expect } from './live-view-fixture';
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
  waitForTerminalResultsLoaded,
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
// voice_vapi_happy.yaml deterministically exercises all 4 trial outcome buckets across 52 trials:
// 44 passed, 6 failed, 1 inconclusive (not_scored), and Trial 3 errored (simulator_stalled -> interrupted).
const VOICE_VAPI_HAPPY_EXPECTED_COUNTS = {
  total: SCENARIO_COUNT,
  queued: 0,
  running: 0,
  grading: 0,
  done: 51,
  passed: 44,
  failed: 6,
  not_scored: 1,
  interrupted: 1,
  not_started: 0,
} as const;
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
    // A passing run on a CI runner takes about 5.5 minutes, about 4 of them the fake voice call
    // and its results, so a 6 minute limit left too little room for a slower runner.
    test.setTimeout(480_000);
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
        trialGradingDelaySeconds: 45,
        trialGradingDelayRef: 1,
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
      const runScenariosButton = page.getByRole('button', {
        name: LIVE_VIEW_COPY.runScenariosButton(SCENARIO_COUNT),
      });
      await expect(runScenariosButton).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
      await expect(runScenariosButton).toBeEnabled({ timeout: UI_READY_TIMEOUT_MS });
      await expect(page.getByText(/A chat connection carries no audio/i)).toHaveCount(0);
      await captureUiReviewScreenshot(page, testInfo, 'voice-run-plan');

      let wsFramesReceived = 0;
      let wsBlockInstalled = false;
      let wsFramesAfterBlock = 0;
      const openLiveSockets = new Set<{ isClosed: () => boolean }>();
      let wsConnected = false;
      const syncWsConnected = () => {
        for (const socket of Array.from(openLiveSockets)) {
          if (socket.isClosed()) openLiveSockets.delete(socket);
        }
        wsConnected = openLiveSockets.size > 0;
      };
      const inFlightLiveHttpRequests = new Set<unknown>();
      let httpLiveOrEventsResponses = 0;
      const wsGradingFramesByScenarioKey = new Map<
        string,
        {
          seq: number;
          scenarioKey: string;
          httpResponsesAtReceive: number;
          inFlightAtReceive: number;
        }
      >();
      page.on('framenavigated', (frame) => {
        if (frame === page.mainFrame()) {
          openLiveSockets.clear();
          wsConnected = false;
        }
      });
      page.on('websocket', (websocket) => {
        if (websocket.url().includes('/ws/simulate/runs/')) {
          const openedAfterBlock = wsBlockInstalled;
          const markClosed = () => {
            openLiveSockets.delete(websocket);
            syncWsConnected();
          };
          websocket.on('close', markClosed);
          websocket.on('socketerror', markClosed);
          websocket.on('framereceived', (frame) => {
            if (!websocket.isClosed()) {
              openLiveSockets.add(websocket);
              syncWsConnected();
            }
            if (openedAfterBlock) {
              wsFramesAfterBlock += 1;
            }
            wsFramesReceived += 1;
            if (typeof frame.payload === 'string') {
              try {
                const parsed = JSON.parse(frame.payload) as {
                  type?: string;
                  seq?: number;
                  event?: { type?: string; scenario_key?: string; payload?: { scenario_key?: string } };
                };
                if (
                  parsed.type === 'event' &&
                  typeof parsed.seq === 'number' &&
                  parsed.event?.type === 'scenario_grading'
                ) {
                  const scenarioKey =
                    parsed.event.scenario_key ?? parsed.event.payload?.scenario_key ?? '';
                  if (scenarioKey && !wsGradingFramesByScenarioKey.has(scenarioKey)) {
                    wsGradingFramesByScenarioKey.set(scenarioKey, {
                      seq: parsed.seq,
                      scenarioKey,
                      httpResponsesAtReceive: httpLiveOrEventsResponses,
                      inFlightAtReceive: inFlightLiveHttpRequests.size,
                    });
                  }
                }
              } catch {
                // ignore non-JSON frames
              }
            }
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
      const liveHttpPathnames = new Set([
        LIVE_VIEW_PATHS.liveSnapshot(testExecutionId),
        LIVE_VIEW_PATHS.liveEvents(testExecutionId),
      ]);
      const isLiveSnapshotOrEventsUrl = (url: string): boolean => {
        try {
          return liveHttpPathnames.has(new URL(url).pathname);
        } catch {
          return false;
        }
      };
      page.on('request', (request) => {
        if (isLiveSnapshotOrEventsUrl(request.url())) {
          inFlightLiveHttpRequests.add(request);
        }
      });
      page.on('requestfinished', (request) => {
        inFlightLiveHttpRequests.delete(request);
      });
      page.on('requestfailed', (request) => {
        inFlightLiveHttpRequests.delete(request);
      });
      const trialCacheControls: string[] = [];
      page.on('response', (response) => {
        if (isLiveSnapshotOrEventsUrl(response.url())) {
          httpLiveOrEventsResponses += 1;
        }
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

        const parseHeaderCounts = async () => {
          const text = (await page.getByTestId('live-header-summary').textContent()) ?? '';
          const match = text.match(
            /(\d+)(?:\s+of\s+|\/)(\d+)\s+done\s*·\s*(\d+)\s+passed\s*·\s*(\d+)\s+failed\s*·\s*(\d+)\s+not scored/i,
          );
          if (!match) return null;
          return {
            done: Number(match[1]),
            total: Number(match[2]),
            passed: Number(match[3]),
            failed: Number(match[4]),
            notScored: Number(match[5]),
            raw: text,
          };
        };

        const headerSummary = page.getByTestId('live-header-summary');
        await expect(headerSummary).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        const initialHeader = await parseHeaderCounts();
        expect(initialHeader, 'Expected parseable initial live header summary').not.toBeNull();
        expect(initialHeader!.total).toBe(SCENARIO_COUNT);

        await expect(page.getByTestId('live-call-player')).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect
          .poll(
            async () =>
              wsConnected &&
              (await page.locator('[data-testid^="call-transcript-turn-"]').count()) +
                (await page.getByTestId('call-active-utterance').count()) >=
                1,
            { timeout: 30_000 },
          )
          .toBe(true);

        // Prove that the specific target trial row (trial_ref=1) transitions from non-Grading to Grading
        // purely from its live WS scenario_grading frame with ZERO pending or new /live/ or /live/events/ HTTP responses.
        await expect
          .poll(() => wsConnected && inFlightLiveHttpRequests.size === 0, {
            timeout: 15_000,
            intervals: [100, 200],
          })
          .toBe(true);

        const preGradingSnapshot = await actor.api.get<LiveRunSnapshot>(
          LIVE_VIEW_PATHS.liveSnapshot(testExecutionId),
        );
        assertSnapshotInvariants(preGradingSnapshot, 'voice-happy-pre-grading');
        const targetGradingTrial = preGradingSnapshot.trials[1];
        expect(
          targetGradingTrial,
          'Expected trial ref 1 to exist in initial live snapshot',
        ).toBeDefined();
        expect(targetGradingTrial.state).not.toBe(LiveTrialState.GRADING);
        expect(targetGradingTrial.state).not.toBe(LiveTrialState.DONE);

        const targetTrialRow = page.getByTestId(
          `live-scenario-row-${targetGradingTrial.call_execution_id}`,
        );
        const liveHttpRoutePredicate = (url: URL) => isLiveSnapshotOrEventsUrl(url.toString());
        const blockLiveHttpHandler = async (route: { abort: (code?: string) => Promise<void> }) => {
          await route.abort('blockedbyclient');
        };
        await page.route(liveHttpRoutePredicate, blockLiveHttpHandler);

        let capturedGradingFrame: {
          seq: number;
          scenarioKey: string;
          httpResponsesAtReceive: number;
          inFlightAtReceive: number;
        };
        try {
          await expect
            .poll(() => inFlightLiveHttpRequests.size, { timeout: 5_000, intervals: [50, 100] })
            .toBe(0);
          const httpResponsesBeforeWsWindow = httpLiveOrEventsResponses;

          expect(
            wsGradingFramesByScenarioKey.has(targetGradingTrial.scenario_key),
            'Expected target trial WS scenario_grading frame not to have arrived before pre-state check',
          ).toBe(false);
          await expect(targetTrialRow).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
          const preGradingRowState = await targetTrialRow.getAttribute('data-trial-state');
          expect(preGradingRowState).not.toBe(LiveTrialState.GRADING);
          expect([LiveTrialState.QUEUED, LiveTrialState.RUNNING]).toContain(preGradingRowState);
          await expect(targetTrialRow.getByText(/^Grading$/i)).toHaveCount(0);

          await expect
            .poll(() => wsGradingFramesByScenarioKey.has(targetGradingTrial.scenario_key), {
              timeout: 45_000,
              intervals: [100, 200],
            })
            .toBe(true);
          capturedGradingFrame = wsGradingFramesByScenarioKey.get(
            targetGradingTrial.scenario_key,
          )!;
          expect(wsConnected).toBe(true);
          expect(capturedGradingFrame.seq).toBeGreaterThan(0);
          expect(capturedGradingFrame.inFlightAtReceive).toBe(0);
          expect(capturedGradingFrame.httpResponsesAtReceive).toBe(httpResponsesBeforeWsWindow);

          await expect(targetTrialRow).toHaveAttribute(
            'data-trial-state',
            LiveTrialState.GRADING,
            { timeout: 5_000 },
          );
          await expect(targetTrialRow.getByText(/^Grading$/i)).toBeVisible({
            timeout: 5_000,
          });
          expect(
            httpLiveOrEventsResponses,
            'Expected target trial row Grading transition with zero /live/ or /live/events/ HTTP responses during window',
          ).toBe(httpResponsesBeforeWsWindow);
          expect(
            inFlightLiveHttpRequests.size,
            'Expected zero in-flight /live/ or /live/events/ HTTP requests during WS transition window',
          ).toBe(0);
          expect(wsConnected).toBe(true);
        } finally {
          await page.unroute(liveHttpRoutePredicate, blockLiveHttpHandler);
        }

        // Confirm the backend snapshot genuinely reports state=grading for that exact trial while held in grading.
        const gradingSnapshot = await actor.api.get<LiveRunSnapshot>(
          LIVE_VIEW_PATHS.liveSnapshot(testExecutionId),
        );
        assertSnapshotInvariants(gradingSnapshot, 'voice-happy-grading-held');
        expect(gradingSnapshot.run.counts.done).toBeGreaterThanOrEqual(1);
        expect(gradingSnapshot.run.counts.grading).toBeGreaterThanOrEqual(1);
        const gradingTrial = gradingSnapshot.trials.find(
          (trial) =>
            trial.call_execution_id === targetGradingTrial.call_execution_id &&
            trial.scenario_key === capturedGradingFrame.scenarioKey &&
            trial.state === LiveTrialState.GRADING,
        );
        expect(gradingTrial, 'Expected backend snapshot trial in grading state').toBeDefined();
        const midRunCostPayload = await actor.api.get<RunCostResponse>(
          LIVE_VIEW_PATHS.cost(testExecutionId),
        );
        assertCostSumsToTotal(midRunCostPayload);
        expect(midRunCostPayload.state).toBe(RunCostState.PROVISIONAL);
        await captureUiReviewScreenshot(page, testInfo, 'voice-live-running');

        // T8 reload while Trial 1 is still held in grading so browser GET /live/ directly records grading + Running stays active.
        await page.reload({ waitUntil: 'domcontentloaded' });
        await expect(page).toHaveURL(new RegExp(expectedExecutionUrl), {
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect(page.getByText(LIVE_VIEW_COPY.chipRunning).first()).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect(targetTrialRow).toHaveAttribute(
          'data-trial-state',
          LiveTrialState.GRADING,
          { timeout: UI_READY_TIMEOUT_MS },
        );
        await expect(targetTrialRow.getByText(/^Grading$/i)).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });

        // Verify rendered header counts show real non-zero progress matching an observed snapshot.
        let verifiedFirstHeader: NonNullable<Awaited<ReturnType<typeof parseHeaderCounts>>> | null =
          null;
        await expect
          .poll(
            async () => {
              const parsed = await parseHeaderCounts();
              if (!parsed || parsed.done < 1) return false;
              const matchesObserved = monitor.samples.some(
                (sample) =>
                  sample.run.counts.total === parsed.total &&
                  sample.run.counts.done === parsed.done &&
                  sample.run.counts.passed === parsed.passed &&
                  sample.run.counts.failed === parsed.failed &&
                  sample.run.counts.not_scored === parsed.notScored,
              );
              if (matchesObserved) {
                verifiedFirstHeader = parsed;
                return true;
              }
              return false;
            },
            { timeout: 45_000, intervals: [500, 1_000] },
          )
          .toBe(true);
        expect(verifiedFirstHeader!.total).toBe(SCENARIO_COUNT);
        expect(verifiedFirstHeader!.done).toBe(
          verifiedFirstHeader!.passed +
            verifiedFirstHeader!.failed +
            verifiedFirstHeader!.notScored,
        );
        await captureUiReviewScreenshot(page, testInfo, 'voice-post-reload-running');

        const finishedTrial = gradingSnapshot.trials.find(
          (trial) => trial.state === LiveTrialState.DONE,
        );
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

        // T7: block WebSocket BEFORE reload, confirm zero new WS frames, and require >= 2 advancing periodic browser /live/ polls + advancing UI header counts.
        const wsBlock = await blockLiveViewWebSocket(page, testExecutionId);
        wsBlockInstalled = true;
        const samplesBeforeWsBlock = monitor.samples.length;
        await page.reload({ waitUntil: 'domcontentloaded' });
        const wsFramesAfterReloadCommit = wsFramesReceived;
        await expect(page.getByText(LIVE_VIEW_COPY.chipRunning).first()).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect
          .poll(() => wsBlock.getBlockedAttempts(), { timeout: 20_000 })
          .toBeGreaterThanOrEqual(1);
        await expect
          .poll(() => monitor.samples.length > samplesBeforeWsBlock, { timeout: 20_000 })
          .toBe(true);

        const initialBlockedReloadSample = monitor.samples[samplesBeforeWsBlock];
        const renderedAtBlockedReload = await parseHeaderCounts();
        expect(renderedAtBlockedReload).not.toBeNull();
        const baselineBlockedDone = initialBlockedReloadSample.run.counts.done;
        const baselineRenderedDone = renderedAtBlockedReload!.done;

        let verifiedSecondHeader: NonNullable<Awaited<ReturnType<typeof parseHeaderCounts>>> | null =
          null;
        await expect
          .poll(
            async () => {
              const periodicPolls = monitor.samples.slice(samplesBeforeWsBlock + 1);
              const distinctAdvancingDones = new Set(
                periodicPolls
                  .map((sample) => sample.run.counts.done)
                  .filter((doneCount) => doneCount > baselineBlockedDone),
              );
              const parsedHeader = await parseHeaderCounts();
              if (
                periodicPolls.length >= 2 &&
                distinctAdvancingDones.size >= 2 &&
                parsedHeader !== null &&
                parsedHeader.done > baselineRenderedDone
              ) {
                const matchesObserved = periodicPolls.some(
                  (sample) =>
                    sample.run.counts.done === parsedHeader.done &&
                    sample.run.counts.passed === parsedHeader.passed &&
                    sample.run.counts.failed === parsedHeader.failed &&
                    sample.run.counts.not_scored === parsedHeader.notScored,
                );
                if (matchesObserved) {
                  verifiedSecondHeader = parsedHeader;
                  return true;
                }
              }
              return false;
            },
            { timeout: 120_000, intervals: [1_000, 2_000] },
          )
          .toBe(true);
        expect(wsConnected).toBe(false);
        expect(wsFramesAfterBlock).toBe(0);
        expect(wsFramesReceived).toBe(wsFramesAfterReloadCommit);
        expect(verifiedSecondHeader!.done).toBeGreaterThan(baselineRenderedDone);

        const evaluatedSummary = page.getByTestId('run-results-evaluated-requested');
        // The count shows only once the whole call has run and been scored: over 2 minutes of
        // waiting here in a passing CI run.
        await expect(evaluatedSummary).toHaveText(
          `${VOICE_VAPI_HAPPY_EXPECTED_COUNTS.done} evaluated of ${SCENARIO_COUNT} requested`,
          { timeout: 240_000 },
        );
        await expect(page).toHaveURL(new RegExp(expectedExecutionUrl), {
          timeout: UI_READY_TIMEOUT_MS,
        });

        // Require every expected lifecycle state (queued, running, grading, done) and both verdicts to be observed.
        const observedStates = new Set<string>();
        const observedVerdicts = new Set<string>();
        for (const sample of monitor.samples) {
          for (const trial of sample.trials) {
            observedStates.add(trial.state);
            if (trial.verdict) observedVerdicts.add(trial.verdict);
          }
        }
        expect(observedStates.has(LiveTrialState.QUEUED)).toBe(true);
        expect(observedStates.has(LiveTrialState.RUNNING)).toBe(true);
        expect(observedStates.has(LiveTrialState.GRADING)).toBe(true);
        expect(observedStates.has(LiveTrialState.DONE)).toBe(true);
        expect(observedVerdicts.has(LiveTrialVerdict.PASSED)).toBe(true);
        expect(observedVerdicts.has(LiveTrialVerdict.FAILED)).toBe(true);

        const terminalSnapshot = await pollLiveSnapshot(
          actor.api,
          testExecutionId,
          (snapshot) => snapshot.run.status === LiveRunStatus.COMPLETED,
          60_000,
        );
        assertSnapshotInvariants(terminalSnapshot, 'voice-happy-terminal');
        expect(terminalSnapshot.run.counts).toEqual(VOICE_VAPI_HAPPY_EXPECTED_COUNTS);
        // Verify Trial 3 is the exact intentional simulator_stalled trial and all other 51 trials completed cleanly.
        expect(terminalSnapshot.trials).toHaveLength(SCENARIO_COUNT);
        expect(terminalSnapshot.trials[3].state).toBe(LiveTrialState.INTERRUPTED);
        expect(terminalSnapshot.trials[3].verdict).toBeNull();
        const nonInterruptedTrials = terminalSnapshot.trials.filter((_, idx) => idx !== 3);
        expect(nonInterruptedTrials.every((trial) => trial.state === LiveTrialState.DONE)).toBe(
          true,
        );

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
        expect([RunCostState.PROVISIONAL, RunCostState.FINAL]).toContain(costPayload.state);

        const costButton = page.getByTestId('run-results-cost-button');
        await expect(costButton).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        await expect(costButton).toContainText(LIVE_VIEW_COPY.creditsAnyState);
        const buttonIsFinal = /final/i.test((await costButton.textContent()) ?? '');
        await waitForTerminalResultsLoaded(page, { expandAll: false });
        await captureUiReviewScreenshot(page, testInfo, 'voice-results-handoff');

        await costButton.click();
        await expect(page.getByTestId('run-cost-drawer')).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        await expect(page.getByTestId('run-cost-drawer-summary')).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        await expect(page.getByTestId('run-cost-drawer-total')).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        await expect(page.getByTestId('run-cost-state-badge')).toContainText(
          buttonIsFinal ? /final/i : /provisional|final/i,
          { timeout: UI_READY_TIMEOUT_MS },
        );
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
      await expect(page.getByTestId('run-results-status-chip')).toHaveText(LIVE_VIEW_COPY.chipCompleted, {
        timeout: UI_READY_TIMEOUT_MS,
      });
      await expect(page.getByTestId('run-results-evaluated-requested')).toHaveText(
        `${SCENARIO_COUNT} evaluated of ${SCENARIO_COUNT} requested`,
        { timeout: UI_READY_TIMEOUT_MS },
      );
      expect(snapshotCompleted.run.counts.done).toBe(SCENARIO_COUNT);
      expect(snapshotCompleted.run.counts.interrupted).toBe(0);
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
