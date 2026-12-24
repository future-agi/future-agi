import { randomUUID } from 'node:crypto';
import { test, expect } from './live-view-fixture';
import { flowAnnotation } from '../../lib/flow-meta';
import {
  assertLiveCountsInvariant,
  assertNoListenUrlLeaked,
  attachLiveT17BrowserAudit,
  captureUiReviewScreenshot,
  configureLiveViewViewport,
  FakeGuestScript,
  inspectT17Leaks,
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
  submitEnvironmentRun,
  UI_READY_TIMEOUT_MS,
  type LiveRunEventsResponse,
  type LiveTrialEvidenceResponse,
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
      const listenSentinel = `wss://monitor.vapi.ai/listen/e2e-t17-${randomUUID().replace(/-/g, '').slice(0, 12)}`;
      const seeded = seedLiveViewEnvironment({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        script: FakeGuestScript.VOICE_PROVIDER_429,
        speed: 0.15,
        trialActiveDelaySeconds: 15,
        trialActiveDelayRef: 0,
        listenUrlSentinel: listenSentinel,
      });
      environmentId = seeded.environmentId;
      const created = await submitEnvironmentRun(actor.api, seeded);
      runTestId = created.run_test_id;
      testExecutionId = created.test_execution_id;

      const liveBrowserAudit = attachLiveT17BrowserAudit(page, {
        executionId: testExecutionId,
        sentinel: listenSentinel,
        allowAuthorizedTrialPath: true,
      });
      try {
        // Wait until the live Vapi call has an active listen capability URL.
        let activeTrialId = '';
        await expect
          .poll(
            async () => {
              const snapshot = await actor.api.get<{
                run: { status: string; listen_live: { available: boolean } };
                trials: Array<{ call_execution_id: string; state: string }>;
              }>(LIVE_VIEW_PATHS.liveSnapshot(testExecutionId));
              const runningTrial =
                snapshot.trials.find((trial) => trial.state === LiveTrialState.RUNNING) ??
                snapshot.trials[0];
              if (!runningTrial) return false;
              const evidence = await actor.api.get<LiveTrialEvidenceResponse>(
                LIVE_VIEW_PATHS.liveTrial(testExecutionId, runningTrial.call_execution_id),
              );
              if (evidence.listen.available && evidence.listen.url === listenSentinel) {
                activeTrialId = runningTrial.call_execution_id;
                return true;
              }
              return false;
            },
            { timeout: 60_000, intervals: [250, 500] },
          )
          .toBe(true);

        // Intercept the synthetic Vapi listen capability WS so clicking Listen live connects cleanly
        // without external network failures logging the sentinel URL to the browser console.
        let listenWsConnections = 0;
        await page.routeWebSocket(listenSentinel, (ws) => {
          listenWsConnections += 1;
          ws.onClose(() => {});
        });

        // Open the live page WHILE the call is actively live, click Listen live, and audit live DOM,
        // console, storage, HTTP response bodies, and /ws/simulate/runs/ WebSocket frames.
        await page.goto(runDetailPageUrl(environmentId, runTestId, testExecutionId));
        await expect(page.getByTestId('live-call-player')).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        const listenLiveButton = page.getByTestId('call-listen-live-button');
        await expect(listenLiveButton).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        await expect(listenLiveButton).toBeEnabled({ timeout: UI_READY_TIMEOUT_MS });
        await listenLiveButton.click();
        await expect
          .poll(() => listenWsConnections, { timeout: UI_READY_TIMEOUT_MS })
          .toBeGreaterThanOrEqual(1);
        await expect
          .poll(() => liveBrowserAudit.getCapturedCounts().authorizedTrialResponses, {
            timeout: UI_READY_TIMEOUT_MS,
          })
          .toBeGreaterThan(0);
        await expect
          .poll(() => liveBrowserAudit.getCapturedCounts().wsFrames, {
            timeout: UI_READY_TIMEOUT_MS,
          })
          .toBeGreaterThan(0);

        const liveDomAudit = await liveBrowserAudit.assertNoBrowserLeaks('actively-live-run-page');
        expect(liveDomAudit.domBytes).toBeGreaterThan(0);
        expect(liveDomAudit.responsesChecked).toBeGreaterThan(0);
        expect(liveDomAudit.authorizedTrialResponsesChecked).toBeGreaterThan(0);
        expect(liveDomAudit.wsFramesChecked).toBeGreaterThan(0);

        // T17 active audit: authorized member got sentinel; anonymous & cross-org nonmember MUST be denied; DB & logs MUST have zero leaks.
        const liveAudit = inspectT17Leaks({
          executionId: testExecutionId,
          trialId: activeTrialId,
          sentinel: listenSentinel,
          requireWorkerLog: false,
        });
        expect(liveAudit.anonymousStatus).toBe(401);
        expect(liveAudit.anonymousContainsSentinel).toBe(false);
        expect([403, 404]).toContain(liveAudit.crossOrgStatus);
        expect(liveAudit.crossOrgContainsSentinel).toBe(false);
        expect(liveAudit.persistedEventsCount).toBeGreaterThan(0);
        expect(liveAudit.leakedEventIds).toEqual([]);
        expect(liveAudit.eventFindings).toEqual([]);
        expect(liveAudit.logFileChecked).toBe(true);
        expect(liveAudit.logBytes).toBeGreaterThan(0);
        expect(liveAudit.logLeaks).toBe(0);
        expect(liveAudit.logFindings).toEqual([]);
        if (liveAudit.workerLogChecked) {
          expect(liveAudit.workerLogBytes).toBeGreaterThan(0);
          expect(liveAudit.workerLogLeaks).toBe(0);
          expect(liveAudit.workerLogFindings).toEqual([]);
        }

        // Wait for completion, then inspect every page of GET /live/events/ for T17 compliance.
        await pollLiveSnapshot(
          actor.api,
          testExecutionId,
          (snapshot) => snapshot.run.status === LiveRunStatus.COMPLETED,
          120_000,
        );

        let cursor: string | null = null;
        let eventPagesChecked = 0;
        while (eventPagesChecked < 20) {
          const eventsUrl: string = cursor
            ? `${LIVE_VIEW_PATHS.liveEvents(testExecutionId)}?after=${encodeURIComponent(cursor)}`
            : LIVE_VIEW_PATHS.liveEvents(testExecutionId);
          const eventsPage: LiveRunEventsResponse =
            await actor.api.get<LiveRunEventsResponse>(eventsUrl);
          assertNoListenUrlLeaked(eventsPage, `live-events-page-${eventPagesChecked + 1}`, [
            listenSentinel,
          ]);
          eventPagesChecked += 1;
          if (!eventsPage.has_more || !eventsPage.cursor || eventsPage.cursor === cursor) {
            break;
          }
          cursor = eventsPage.cursor;
        }
        expect(eventPagesChecked).toBeGreaterThanOrEqual(1);

        const requireWorkerLog = Boolean(
          process.env.LIVE_VIEW_WORKER_LOG_PATH || !process.env.LIVE_VIEW_BACKEND_PYTHON,
        );
        const postAudit = inspectT17Leaks({
          executionId: testExecutionId,
          trialId: activeTrialId,
          sentinel: listenSentinel,
          requireWorkerLog,
        });
        expect(postAudit.leakedEventIds).toEqual([]);
        expect(postAudit.eventFindings).toEqual([]);
        expect(postAudit.logFileChecked).toBe(true);
        expect(postAudit.logBytes).toBeGreaterThan(0);
        expect(postAudit.logLeaks).toBe(0);
        expect(postAudit.logFindings).toEqual([]);
        if (requireWorkerLog || postAudit.workerLogChecked) {
          expect(postAudit.workerLogChecked).toBe(true);
          expect(postAudit.workerLogBytes).toBeGreaterThan(0);
          expect(postAudit.workerLogLeaks).toBe(0);
          expect(postAudit.workerLogFindings).toEqual([]);
        }

        const postDomAudit = await liveBrowserAudit.assertNoBrowserLeaks('post-completion-run-page');
        expect(postDomAudit.authorizedTrialResponsesChecked).toBeGreaterThan(0);
        expect(postDomAudit.wsFramesChecked).toBeGreaterThan(0);
        await page.goto(runDetailPageUrl(environmentId, runTestId, testExecutionId));
        await page.getByRole('button', { name: LIVE_VIEW_COPY.share }).click({
          timeout: UI_READY_TIMEOUT_MS,
        });
        const shareCreatedPromise = page.waitForResponse(
          (response) =>
            new URL(response.url()).pathname === LIVE_VIEW_PATHS.share(testExecutionId) &&
            response.request().method() === 'POST',
          { timeout: UI_READY_TIMEOUT_MS },
        );
        await page.getByRole('button', { name: LIVE_VIEW_COPY.createShareLink }).click({
          timeout: UI_READY_TIMEOUT_MS,
        });
        const shareResponse = await shareCreatedPromise;
        expect(shareResponse.status()).toBe(201);
        const shareData = (await shareResponse.json()) as RunShareResponse;
        await expect(page.getByRole('button', { name: LIVE_VIEW_COPY.revokeShareLink })).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await captureUiReviewScreenshot(page, testInfo, 'share-dialog-created');

        const loggedOutTab = await openLoggedOutTab(context);
        const publicBrowserAudit = attachLiveT17BrowserAudit(loggedOutTab, {
          executionId: testExecutionId,
          sentinel: listenSentinel,
          allowAuthorizedTrialPath: false,
        });
        try {
          let sawAuthHeaderOnPublicRead = false;
          loggedOutTab.on('request', (outgoing) => {
            if (new URL(outgoing.url()).pathname === LIVE_VIEW_PATHS.sharedRun(shareData.token)) {
              if (outgoing.headers()['authorization']) sawAuthHeaderOnPublicRead = true;
            }
          });
          const reportPromise = loggedOutTab.waitForResponse(
            (response) =>
              new URL(response.url()).pathname === LIVE_VIEW_PATHS.sharedRun(shareData.token),
            { timeout: UI_READY_TIMEOUT_MS },
          );
          const sharePath = shareData.url.startsWith('http')
            ? new URL(shareData.url).pathname
            : shareData.url;
          await loggedOutTab.goto(sharePath);
          const reportResponse = await reportPromise;
          expect(reportResponse.status()).toBe(200);
          expect(sawAuthHeaderOnPublicRead).toBe(false);
          const reportBody = (await reportResponse.json()) as SharedRunReportResponse;
          assertLiveCountsInvariant(reportBody.counts, 'shared-report');
          assertNoListenUrlLeaked(reportBody, 'shared-report', [listenSentinel]);

          await expect(loggedOutTab.getByText('Scenario 01', { exact: false }).first()).toBeVisible({
            timeout: UI_READY_TIMEOUT_MS,
          });
          await expect(loggedOutTab.getByRole('button', { name: LIVE_VIEW_COPY.stopButton })).toHaveCount(0);
          await expect(loggedOutTab.getByRole('button', { name: LIVE_VIEW_COPY.runAgain })).toHaveCount(0);
          await expect(loggedOutTab.getByRole('button', { name: LIVE_VIEW_COPY.listenLive })).toHaveCount(0);
          const publicDomAudit = await publicBrowserAudit.assertNoBrowserLeaks('public-shared-report');
          expect(publicDomAudit.domBytes).toBeGreaterThan(0);
          expect(publicDomAudit.responsesChecked).toBeGreaterThan(0);
          await captureUiReviewScreenshot(loggedOutTab, testInfo, 'shared-run-logged-out');

          await actor.api.delete(LIVE_VIEW_PATHS.share(testExecutionId));

          const afterRevoke = await actor.api.request('get', LIVE_VIEW_PATHS.sharedRun(shareData.token));
          expect(afterRevoke.status).toBe(404);
          await loggedOutTab.reload({ waitUntil: 'domcontentloaded' });
          await expect(loggedOutTab.getByText(LIVE_VIEW_COPY.sharedRunNotFound)).toBeVisible({
            timeout: UI_READY_TIMEOUT_MS,
          });
          await captureUiReviewScreenshot(loggedOutTab, testInfo, 'shared-run-revoked-404');
        } finally {
          publicBrowserAudit.dispose();
          await loggedOutTab.close();
        }
      } finally {
        liveBrowserAudit.dispose();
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
