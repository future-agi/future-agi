import { randomUUID } from 'node:crypto';
import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import {
  captureUiReviewScreenshot,
  configureLiveViewViewport,
  FakeGuestScript,
  installLiveViewRoutes,
  LIVE_VIEW_CAPABILITY_KEY,
  LIVE_VIEW_COPY,
  LIVE_VIEW_PATHS,
  LiveAgentConnector,
  LiveRunStatus,
  LiveStageType,
  LiveTrialState,
  LiveTrialVerdict,
  LiveViewExecutionMode,
  liveViewExecutionMode,
  runDetailPageUrl,
  seedLiveViewEnvironment,
  setOrgLiveViewDisabled,
  UI_READY_TIMEOUT_MS,
} from './helpers';
import {
  FIXTURE_TIMESTAMPS,
  makeCallsV3FromSnapshot,
  makeCounts,
  makeSnapshot,
  makeTrial,
} from './fixtures';

test(
  'LV-E2E-017: With simulate.liveView disabled, live endpoints fail closed (404) and RunDetail renders existing production page unchanged',
  {
    tag: ['@flow', '@smoke'],
    annotation: flowAnnotation({
      id: 'LV-E2E-017',
      area: 'live-view',
      userGoal:
        'When the simulate.liveView feature flag is off, every Live View API endpoint returns 404 live_view_disabled and RunDetail renders today\'s production page without Live View UI',
      steps: [
        'verify GET /api/capabilities/ reports simulate.liveView.allowed == false',
        'verify GET /simulate/v3/test-executions/{id}/live/ fails closed with HTTP 404 and code=live_view_disabled',
        'open the run detail page and verify existing RunDetail chrome renders unchanged with zero Live View stalled/pause banners or uncaught page errors',
      ],
      backendChecks: [
        'GET /api/capabilities/ exposes features["simulate.liveView"].allowed == false when flag is off',
        'GET /simulate/v3/test-executions/{id}/live/ returns 404 with code == "live_view_disabled"',
      ],
      browserChecks: [
        'RunDetail renders existing production layout without Live View banners or controls',
        'zero uncaught page errors occur while rendering the flag-off run page',
      ],
    }),
  },
  async ({ page, actor }, testInfo) => {
    test.setTimeout(180_000);
    await configureLiveViewViewport(page);

    const pageErrors: Error[] = [];
    page.on('pageerror', (error) => pageErrors.push(error));

    const environmentId = 'env-voice-support';
    const runTestId = randomUUID();
    const testExecutionId = randomUUID();

    if (liveViewExecutionMode() === LiveViewExecutionMode.STACK) {
      const seeded = seedLiveViewEnvironment({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        script: FakeGuestScript.LEGACY_GUEST_NO_TURNS,
        createRun: true,
        preReplay: true,
      });
      const realEnvId = seeded.environmentId;
      const realRunTestId = seeded.runTestId as string;
      const realExecId = seeded.testExecutionId as string;

      // Disable simulate.liveView on the REAL backend for this test organization (zero browser mocking).
      setOrgLiveViewDisabled(actor.organizationId, true);
      try {
        const capabilities = await actor.api.get<{
          features: Record<string, { allowed: boolean }>;
        }>(LIVE_VIEW_PATHS.capabilities);
        expect(capabilities.features[LIVE_VIEW_CAPABILITY_KEY]?.allowed).toBe(false);

        // Unconditionally verify real backend fail-closed 404 live_view_disabled on /live/ and /live/events/.
        const disabledSnapshotResp = await actor.api.request<{ code?: string }>(
          'get',
          LIVE_VIEW_PATHS.liveSnapshot(realExecId),
        );
        expect(disabledSnapshotResp.status).toBe(404);
        expect(disabledSnapshotResp.body.code).toBe('live_view_disabled');

        const disabledEventsResp = await actor.api.request<{ code?: string }>(
          'get',
          LIVE_VIEW_PATHS.liveEvents(realExecId),
        );
        expect(disabledEventsResp.status).toBe(404);
        expect(disabledEventsResp.body.code).toBe('live_view_disabled');

        let liveSnapshotGets = 0;
        page.on('request', (outgoing) => {
          if (new URL(outgoing.url()).pathname === LIVE_VIEW_PATHS.liveSnapshot(realExecId)) {
            liveSnapshotGets += 1;
          }
        });

        await page.goto(runDetailPageUrl(realEnvId, realRunTestId, realExecId));

        // Wait for REAL loaded legacy RunDetail baseline content before capturing screenshot (no blank shell).
        await expect(page.getByRole('tab', { name: 'Test runs (3)' })).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect(page.getByText('2 / 3', { exact: true })).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        const expandToggle = page.getByRole('checkbox', { name: 'Expand all' });
        if (!(await expandToggle.isChecked())) {
          await page.getByText('Expand all', { exact: true }).click();
        }
        await expect(
          page.getByRole('table').getByText('case-001', { exact: false }).first(),
        ).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        await expect(
          page.getByRole('table').getByText('case-002', { exact: false }).first(),
        ).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });

        // Live-view-only UI controls must stay absent with flag off.
        await expect(page.getByTestId('live-run-header')).toHaveCount(0);
        await expect(page.getByText(LIVE_VIEW_COPY.providerPauseBanner)).toHaveCount(0);
        await expect(page.getByText(LIVE_VIEW_COPY.stalledLine)).toHaveCount(0);
        await expect(page.getByRole('button', { name: LIVE_VIEW_COPY.backToRunningCall })).toHaveCount(0);
        await captureUiReviewScreenshot(page, testInfo, 'flag-off-run-detail');

        expect(liveSnapshotGets).toBe(0);
        expect(pageErrors).toEqual([]);
      } finally {
        setOrgLiveViewDisabled(actor.organizationId, false);
      }
      return;
    }

    const legacySnapshot = makeSnapshot({
      environmentId,
      runTestId,
      testExecutionId,
      status: LiveRunStatus.COMPLETED,
      endedAt: FIXTURE_TIMESTAMPS.endedAt,
      typeStage: LiveStageType.CALL,
      connector: LiveAgentConnector.VAPI,
      provider: 'vapi',
      counts: makeCounts({ passed: 2, failed: 1 }),
      trials: [
        makeTrial({
          call_execution_id: randomUUID(),
          scenario_key: 'flag-off__t1',
          scenario_name: 'Eligible refund request',
          state: LiveTrialState.DONE,
          verdict: LiveTrialVerdict.PASSED,
          started_at: FIXTURE_TIMESTAMPS.startedAt,
          ended_at: FIXTURE_TIMESTAMPS.endedAt,
        }),
      ],
    });

    const controller = await installLiveViewRoutes(
      page,
      { environmentId, runTestId, testExecutionId },
      {
        liveViewAllowed: false,
        snapshots: [legacySnapshot],
        callsV3: makeCallsV3FromSnapshot,
      },
    );

    await page.goto(runDetailPageUrl(environmentId, runTestId, testExecutionId));
    await expect(page.locator('#root')).not.toBeEmpty({ timeout: UI_READY_TIMEOUT_MS });
    await expect(page.getByText(LIVE_VIEW_COPY.providerPauseBanner)).toHaveCount(0);
    await expect(page.getByText(LIVE_VIEW_COPY.stalledLine)).toHaveCount(0);
    await expect(page.getByRole('button', { name: LIVE_VIEW_COPY.backToRunningCall })).toHaveCount(0);
    await captureUiReviewScreenshot(page, testInfo, 'flag-off-run-detail');

    // With the flag off, the client should not poll /live/ at all (and if probed it fails closed with 404).
    expect(controller.counters.snapshotGets).toBe(0);
    expect(pageErrors).toEqual([]);
  },
);
