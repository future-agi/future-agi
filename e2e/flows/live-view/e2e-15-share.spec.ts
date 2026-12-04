import { randomUUID } from 'node:crypto';
import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import {
  assertLiveCountsInvariant,
  assertNoListenUrlLeaked,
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
  openLoggedOutTab,
  pollLiveSnapshot,
  runDetailPageUrl,
  seedLiveViewEnvironment,
  triggerFakeGuestRun,
  UI_READY_TIMEOUT_MS,
  type RunShareResponse,
  type RunSubmitConfirmed,
  type SharedRunReportResponse,
} from './helpers';
import {
  FIXTURE_TIMESTAMPS,
  makeCallsV3FromSnapshot,
  makeCounts,
  makeSharedRunReport,
  makeShareResponse,
  makeSnapshot,
  makeTrial,
} from './fixtures';
import { exactPath } from '../../lib/url';

test(
  'LV-E2E-015: Share creates a read-only logged-out report with no mutating controls or listen URLs and supports revocation (T17, T18)',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'LV-E2E-015',
      area: 'live-view',
      userGoal:
        'A developer shares a finished run link that renders read-only results to a logged-out viewer without Stop, Run again, or listen URLs, and stops working after revocation',
      steps: [
        'open a finished run and click Share to create a read-only report link',
        'open the returned share link in a logged-out tab (no accessToken/session headers)',
        'verify the public report renders counts and trials with no Stop simulation, Run again, or Listen live controls',
        'verify the shared report API response contains zero listen_url or listen_live fields (T17)',
        'revoke the share link and verify reopening it returns 404 / unavailable (T18)',
      ],
      backendChecks: [
        'POST /share/ creates a token and share URL for a finished execution',
        'GET /simulate/v3/shared-runs/{token}/ succeeds without an Authorization header and contains no listen_url or listen_live',
        'DELETE /share/ revokes the token so subsequent GET /shared-runs/{token}/ returns 404',
      ],
      browserChecks: [
        'logged-out tab renders the shared read-only report with counts and trials',
        'Stop simulation, Run again, and Listen live are absent on the public report page',
      ],
    }),
  },
  async ({ page, context, actor }, testInfo) => {
    test.setTimeout(300_000);
    await configureLiveViewViewport(page);

    const mode = liveViewExecutionMode();
    let environmentId = 'env-voice-support';
    let runTestId: string = randomUUID();
    let testExecutionId: string = randomUUID();
    const shareToken = `shr_liveview_${randomUUID().replace(/-/g, '').slice(0, 16)}`;

    if (mode === LiveViewExecutionMode.STACK) {
      const seeded = seedLiveViewEnvironment({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        script: FakeGuestScript.LEGACY_GUEST_NO_TURNS,
        refunds: 1,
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
        script: FakeGuestScript.LEGACY_GUEST_NO_TURNS,
        speed: 4,
        autoProvision: true,
      });
      try {
        await pollLiveSnapshot(
          actor.api,
          testExecutionId,
          (snapshot) => snapshot.run.status === LiveRunStatus.COMPLETED,
        );
        await page.goto(runDetailPageUrl(environmentId, runTestId, testExecutionId));

        const shareCreatedPromise = page.waitForResponse(
          (response) =>
            new URL(response.url()).pathname === LIVE_VIEW_PATHS.share(testExecutionId) &&
            response.request().method() === 'POST',
          { timeout: UI_READY_TIMEOUT_MS },
        );
        await page.getByRole('button', { name: LIVE_VIEW_COPY.share }).click({ timeout: UI_READY_TIMEOUT_MS });
        const shareResponse = await shareCreatedPromise;
        expect(shareResponse.status()).toBe(201);
        const shareData = (await shareResponse.json()) as RunShareResponse;

        const loggedOutTab = await openLoggedOutTab(context);
        let sawAuthHeaderOnPublicRead = false;
        loggedOutTab.on('request', (outgoing) => {
          if (new URL(outgoing.url()).pathname === LIVE_VIEW_PATHS.sharedRun(shareData.token)) {
            if (outgoing.headers()['authorization']) sawAuthHeaderOnPublicRead = true;
          }
        });
        const reportPromise = loggedOutTab.waitForResponse(
          (response) => new URL(response.url()).pathname === LIVE_VIEW_PATHS.sharedRun(shareData.token),
          { timeout: UI_READY_TIMEOUT_MS },
        );
        await loggedOutTab.goto(shareData.url);
        const reportResponse = await reportPromise;
        expect(reportResponse.status()).toBe(200);
        expect(sawAuthHeaderOnPublicRead).toBe(false);
        const reportBody = (await reportResponse.json()) as SharedRunReportResponse;
        assertLiveCountsInvariant(reportBody.counts, 'shared-report');
        assertNoListenUrlLeaked(reportBody, 'shared-report');

        await expect(loggedOutTab.getByRole('button', { name: LIVE_VIEW_COPY.stopButton })).toHaveCount(0);
        await expect(loggedOutTab.getByRole('button', { name: LIVE_VIEW_COPY.runAgain })).toHaveCount(0);
        await expect(loggedOutTab.getByRole('button', { name: LIVE_VIEW_COPY.listenLive })).toHaveCount(0);
        await captureUiReviewScreenshot(loggedOutTab, testInfo, 'shared-run-logged-out');

        await actor.api.delete(LIVE_VIEW_PATHS.share(testExecutionId));
        const afterRevoke = await actor.api.request('get', LIVE_VIEW_PATHS.sharedRun(shareData.token));
        expect(afterRevoke.status).toBe(404);
        await loggedOutTab.close();
      } finally {
        fakeGuest.stopProcess();
      }
      return;
    }

    const completedSnapshot = makeSnapshot({
      environmentId,
      runTestId,
      testExecutionId,
      status: LiveRunStatus.COMPLETED,
      endedAt: FIXTURE_TIMESTAMPS.endedAt,
      typeStage: LiveStageType.CALL,
      connector: LiveAgentConnector.VAPI,
      provider: 'vapi',
      counts: makeCounts({ passed: 3, failed: 1 }),
      listenLive: { available: false, reason: LiveListenUnavailableReason.CALL_ENDED },
      trials: [
        makeTrial({
          call_execution_id: randomUUID(),
          scenario_key: 'share__t1',
          scenario_name: 'Eligible refund request',
          state: LiveTrialState.DONE,
          verdict: LiveTrialVerdict.PASSED,
          started_at: FIXTURE_TIMESTAMPS.startedAt,
          ended_at: FIXTURE_TIMESTAMPS.endedAt,
          turn_count: 6,
        }),
        makeTrial({
          call_execution_id: randomUUID(),
          scenario_key: 'share__t2',
          scenario_name: 'Expired promo code refusal',
          state: LiveTrialState.DONE,
          verdict: LiveTrialVerdict.FAILED,
          started_at: FIXTURE_TIMESTAMPS.startedAt,
          ended_at: FIXTURE_TIMESTAMPS.endedAt,
          turn_count: 4,
        }),
      ],
    });

    const shareFixture = makeShareResponse(shareToken);
    const sharedReportFixture = makeSharedRunReport(completedSnapshot, 'Customer Support Line');
    assertNoListenUrlLeaked(sharedReportFixture, 'mock-shared-report-fixture');

    const controller = await installLiveViewRoutes(
      page,
      { environmentId, runTestId, testExecutionId, shareToken },
      {
        snapshots: [completedSnapshot],
        callsV3: makeCallsV3FromSnapshot,
        share: shareFixture,
        sharedReport: sharedReportFixture,
      },
    );

    await page.goto(runDetailPageUrl(environmentId, runTestId, testExecutionId));
    await expect(page.getByText(LIVE_VIEW_COPY.chipCompleted)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    await page.getByRole('button', { name: LIVE_VIEW_COPY.share }).click({ timeout: UI_READY_TIMEOUT_MS });
    await captureUiReviewScreenshot(page, testInfo, 'share-dialog-created');

    const loggedOutTab = await openLoggedOutTab(context);
    let shareActive = true;
    let sawAuthHeader = false;
    await loggedOutTab.route(exactPath(LIVE_VIEW_PATHS.sharedRun(shareToken)), (route) => {
      if (route.request().headers()['authorization']) sawAuthHeader = true;
      if (!shareActive) {
        return route.fulfill({ status: 404, json: { status: false, code: 'not_found', detail: 'Share revoked.' } });
      }
      return route.fulfill({ status: 200, json: sharedReportFixture });
    });

    await loggedOutTab.goto(shareFixture.url);
    await expect(loggedOutTab.getByText('Eligible refund request')).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
    expect(sawAuthHeader).toBe(false);
    await expect(loggedOutTab.getByRole('button', { name: LIVE_VIEW_COPY.stopButton })).toHaveCount(0);
    await expect(loggedOutTab.getByRole('button', { name: LIVE_VIEW_COPY.runAgain })).toHaveCount(0);
    await expect(loggedOutTab.getByRole('button', { name: LIVE_VIEW_COPY.listenLive })).toHaveCount(0);
    await captureUiReviewScreenshot(loggedOutTab, testInfo, 'shared-run-logged-out');

    shareActive = false;
    controller.setShare(null);
    const revokedResponsePromise = loggedOutTab.waitForResponse(
      (response) => new URL(response.url()).pathname === LIVE_VIEW_PATHS.sharedRun(shareToken),
      { timeout: UI_READY_TIMEOUT_MS },
    );
    await loggedOutTab.reload({ waitUntil: 'domcontentloaded' });
    const revokedResponse = await revokedResponsePromise;
    expect(revokedResponse.status()).toBe(404);
    await loggedOutTab.close();
  },
);
