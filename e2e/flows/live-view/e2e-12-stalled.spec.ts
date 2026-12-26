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
  LiveTrialState,
  LiveTrialVerdict,
  LiveViewExecutionMode,
  liveViewExecutionMode,
  pollLiveSnapshot,
  runDetailPageUrl,
  seedLiveViewEnvironment,
  submitEnvironmentRun,
  UI_READY_TIMEOUT_MS,
  waitForLiveRightPaneLoaded,
  waitForTerminalResultsLoaded,
  type LiveRunSnapshot,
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
  'LV-E2E-012: Stalled guest triggers "No heartbeat for Ns" after 15 s and clears when events resume (T15)',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'LV-E2E-012',
      area: 'live-view',
      userGoal:
        'When a running guest emits no events for more than 15 seconds, the live header displays a ticking stalled notice based on last_event_at and clears it once guest events resume',
      steps: [
        'open a running simulation driven by stalled_guest',
        'verify no stalled notice appears while server_now - last_event_at <= 15 s',
        'when guest silence exceeds 15 s (without platform polls masking liveness), verify "No heartbeat for Ns — the run may be stalled" appears',
        'when guest events resume, verify the stalled line disappears and the run completes cleanly',
      ],
      backendChecks: [
        'GET /live/ keeps last_event_at frozen during guest silence (ignoring 15 s platform polls, T3)',
        'last_event_at advances when guest events resume and counts invariants hold on every sample',
      ],
      browserChecks: [
        '"No heartbeat for Ns — the run may be stalled" renders once server_now - last_event_at > 15 s',
        'stalled line disappears immediately after guest events resume',
      ],
    }),
  },
  async ({ page, actor }, testInfo) => {
    test.setTimeout(300_000);
    await configureLiveViewViewport(page);

    const mode = liveViewExecutionMode();
    let environmentId = 'env-stalled-guest';
    let runTestId: string = randomUUID();
    let testExecutionId: string = randomUUID();

    if (mode === LiveViewExecutionMode.STACK) {
      const seeded = seedLiveViewEnvironment({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        script: FakeGuestScript.STALLED_GUEST,
        speed: 1,
        preTerminalDelaySeconds: 10,
        // Keep trial 0 alive with heartbeats while the browser navigates and hydrates
        // so the stall window starts after live-run-header is visible, not during cold load.
        // The guest goes quiet a few seconds after submit plus this delay, and the header has
        // to show within about 13 s of that. A CI runner can take 30 s to show it.
        trialActiveDelaySeconds: 35,
        trialActiveDelayRef: 0,
      });
      environmentId = seeded.environmentId;
      const created = await submitEnvironmentRun(actor.api, seeded);
      runTestId = created.run_test_id;
      testExecutionId = created.test_execution_id;

      const monitor = attachSnapshotSampleMonitor(page, testExecutionId);
      try {
        await page.goto(runDetailPageUrl(environmentId, runTestId, testExecutionId));
        await expect(
          page
            .getByTestId('live-run-header')
            .getByText(LIVE_VIEW_COPY.chipRunningOrFinishing)
            .first(),
        ).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });

        // Assert stalled banner is absent while heartbeat age is below the 15-second threshold.
        const freshSnapshot = await actor.api.get<LiveRunSnapshot>(
          LIVE_VIEW_PATHS.liveSnapshot(testExecutionId),
        );
        assertSnapshotInvariants(freshSnapshot, 'stalled-fresh-before-threshold');
        expect(freshSnapshot.run.status).toBe(LiveRunStatus.RUNNING);
        const freshLastEventMs = Date.parse(freshSnapshot.run.last_event_at ?? '');
        expect(Number.isFinite(freshLastEventMs)).toBe(true);
        expect(Date.now() - freshLastEventMs).toBeLessThan(14_000);

        const stalledLocator = page.getByText(LIVE_VIEW_COPY.stalledLine);
        await expect(stalledLocator).toHaveCount(0);

        // The guest can still be heartbeating when the page arrives, so keep checking until its
        // latest event is 13 s old. The snapshot is read here: the page need not poll /live/
        // while its socket is delivering.
        let lastEventMs = freshLastEventMs;
        const checkedAfterEventMs: number[] = [];
        const quietDeadlineMs = Date.now() + 90_000;
        while (Date.now() - lastEventMs < 13_000) {
          expect(Date.now(), 'the guest never stayed quiet for 13 s').toBeLessThan(quietDeadlineMs);
          if (Date.now() - lastEventMs < 13_500) {
            expect(await stalledLocator.count()).toBe(0);
            checkedAfterEventMs.push(lastEventMs);
          }
          await page.waitForTimeout(1_000);
          const snapshot = await actor.api.get<LiveRunSnapshot>(
            LIVE_VIEW_PATHS.liveSnapshot(testExecutionId),
          );
          lastEventMs = Math.max(lastEventMs, Date.parse(snapshot.run.last_event_at ?? ''));
        }
        // Only checks made after the guest's last event saw real silence.
        expect(checkedAfterEventMs.filter((ms) => ms === lastEventMs).length).toBeGreaterThanOrEqual(2);

        await expect(stalledLocator).toBeVisible({ timeout: 60_000 });
        const stalledText = (await stalledLocator.first().textContent()) ?? '';
        const stalledSecondsMatch = stalledText.match(/No heartbeat for\s+(\d+)s/i);
        expect(stalledSecondsMatch, `Unexpected stalled banner copy: ${stalledText}`).not.toBeNull();
        expect(Number(stalledSecondsMatch![1])).toBeGreaterThanOrEqual(15);
        const snapshotAgeMs = (snapshot: LiveRunSnapshot): number => {
          const lastMs = Date.parse(snapshot.run.last_event_at ?? '');
          const nowMs = Date.parse(snapshot.server_now ?? '') || Date.now();
          return nowMs - lastMs;
        };
        const stalledSample =
          monitor.samples.find((sample) => snapshotAgeMs(sample) >= 14_500) ??
          (await pollLiveSnapshot(
            actor.api,
            testExecutionId,
            (snapshot) => snapshotAgeMs(snapshot) >= 14_500,
            15_000,
          ));
        expect(snapshotAgeMs(stalledSample)).toBeGreaterThanOrEqual(14_500);
        await waitForLiveRightPaneLoaded(page);
        await captureUiReviewScreenshot(page, testInfo, 'stalled-no-heartbeat');

        await expect(stalledLocator).toHaveCount(0, {
          timeout: 60_000,
        });
        await expect(
          page
            .getByTestId('live-run-header')
            .getByText(LIVE_VIEW_COPY.chipRunningOrFinishing)
            .first(),
        ).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        const recoveredSnapshot = await actor.api.get<LiveRunSnapshot>(
          LIVE_VIEW_PATHS.liveSnapshot(testExecutionId),
        );
        assertSnapshotInvariants(recoveredSnapshot, 'stalled-recovered-running');
        expect(recoveredSnapshot.run.status).toBe(LiveRunStatus.RUNNING);
        await waitForLiveRightPaneLoaded(page);
        await captureUiReviewScreenshot(page, testInfo, 'stalled-recovered-running');

        const terminalSnapshot = await pollLiveSnapshot(
          actor.api,
          testExecutionId,
          (snapshot) => snapshot.run.status === LiveRunStatus.COMPLETED,
          60_000,
        );
        assertSnapshotInvariants(terminalSnapshot, 'stalled-terminal');
        await expect(page.getByText(LIVE_VIEW_COPY.chipCompleted).first()).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await waitForTerminalResultsLoaded(page, {
          expectedScenarioNames: seeded.scenarioNames,
        });
        await captureUiReviewScreenshot(page, testInfo, 'stalled-resumed-completed');
        await monitor.assertClean({ minSamples: 3 });
      } finally {
        monitor.dispose();
      }
      return;
    }

    const trials = [
      makeTrial({
        call_execution_id: randomUUID(),
        scenario_key: 'stalled__t1',
        scenario_name: 'Long-running order reconciliation',
        state: LiveTrialState.RUNNING,
        verdict: null,
        started_at: FIXTURE_TIMESTAMPS.startedAt,
        turn_count: 1,
      }),
    ];

    const healthySnapshot = makeSnapshot({
      environmentId,
      runTestId,
      testExecutionId,
      cursor: '8',
      status: LiveRunStatus.RUNNING,
      serverNow: FIXTURE_TIMESTAMPS.serverNowFresh,
      lastEventAt: FIXTURE_TIMESTAMPS.lastEventFresh,
      typeStage: LiveStageType.CHAT,
      connector: LiveAgentConnector.GITHUB,
      provider: null,
      counts: makeCounts({ running: 1 }),
      listenLive: { available: false, reason: LiveListenUnavailableReason.PROVIDER_UNSUPPORTED },
      trials,
    });

    const stalledSnapshot = makeSnapshot({
      environmentId,
      runTestId,
      testExecutionId,
      cursor: '8',
      status: LiveRunStatus.RUNNING,
      serverNow: FIXTURE_TIMESTAMPS.serverNowStalled,
      lastEventAt: FIXTURE_TIMESTAMPS.lastEventStalled,
      typeStage: LiveStageType.CHAT,
      connector: LiveAgentConnector.GITHUB,
      provider: null,
      counts: makeCounts({ running: 1 }),
      listenLive: { available: false, reason: LiveListenUnavailableReason.PROVIDER_UNSUPPORTED },
      trials,
    });

    const resumedSnapshot = makeSnapshot({
      environmentId,
      runTestId,
      testExecutionId,
      cursor: '14',
      status: LiveRunStatus.RUNNING,
      serverNow: FIXTURE_TIMESTAMPS.endedAt,
      lastEventAt: '2026-12-04T10:15:58.000Z',
      typeStage: LiveStageType.CHAT,
      connector: LiveAgentConnector.GITHUB,
      provider: null,
      counts: makeCounts({ passed: 1 }),
      listenLive: { available: false, reason: LiveListenUnavailableReason.PROVIDER_UNSUPPORTED },
      trials: [
        {
          ...trials[0],
          state: LiveTrialState.DONE,
          verdict: LiveTrialVerdict.PASSED,
          ended_at: FIXTURE_TIMESTAMPS.endedAt,
        },
      ],
    });

    const controller = await installLiveViewRoutes(
      page,
      { environmentId, runTestId, testExecutionId },
      {
        snapshots: [healthySnapshot, stalledSnapshot, resumedSnapshot],
        callsV3: makeCallsV3FromSnapshot,
      },
    );
    const monitor = attachSnapshotSampleMonitor(page, testExecutionId);

    await page.goto(runDetailPageUrl(environmentId, runTestId, testExecutionId));
    await expect(page.getByText(LIVE_VIEW_COPY.stalledLine)).toHaveCount(0);

    controller.advanceSnapshot();
    await expect(page.getByText(LIVE_VIEW_COPY.stalledLine)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    await captureUiReviewScreenshot(page, testInfo, 'stalled-no-heartbeat');

    controller.advanceSnapshot();
    await expect(page.getByText(LIVE_VIEW_COPY.stalledLine)).toHaveCount(0);
    await captureUiReviewScreenshot(page, testInfo, 'stalled-cleared');
    await monitor.assertClean({ minSamples: 1 });
    monitor.dispose();
  },
);
