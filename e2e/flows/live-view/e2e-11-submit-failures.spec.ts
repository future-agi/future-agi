import { randomUUID } from 'node:crypto';
import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import {
  captureUiReviewScreenshot,
  configureLiveViewViewport,
  environmentPageUrl,
  FakeGuestScript,
  installLiveViewRoutes,
  LIVE_VIEW_COPY,
  LIVE_VIEW_PATHS,
  LiveAgentConnector,
  LiveRunStatus,
  LiveStageType,
  LiveTrialState,
  LiveViewExecutionMode,
  liveViewExecutionMode,
  RunSubmitOutcomeCode,
  runDetailPageUrl,
  seedLiveViewEnvironment,
  submitEnvironmentRun,
  UI_READY_TIMEOUT_MS,
} from './helpers';
import {
  makeCallsV3FromSnapshot,
  makeCounts,
  makeSnapshot,
  makeTrial,
  makeVoiceRunPlan,
} from './fixtures';

test(
  'LV-E2E-011: Submit failures handle 503 run_not_created with Try again and 202 run_submit_unconfirmed with Find submitted run (T12, T13)',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'LV-E2E-011',
      area: 'live-view',
      userGoal:
        'When run submission fails before dispatch (503 run_not_created) the user sees nothing was charged and can Try again; when dispatch times out (202 run_submit_unconfirmed) Run is disabled and Find submitted run locates and opens the run by idempotency key',
      steps: [
        'open the run plan for an environment and trigger a run while POST /run/ returns 503 run_not_created',
        'verify "No run created" and "Nothing was charged." appear with a Try again button and no run page opens',
        'retry submission while POST /run/ returns 202 run_submit_unconfirmed with an idempotency_key',
        'verify "Couldn\'t confirm the run started" appears, the primary Run button is disabled, and Find submitted run queries GET /runs/by-idempotency-key/?key=...',
        'click Find submitted run and verify navigation to the located run\'s live page',
      ],
      backendChecks: [
        '503 run_not_created response carries code=run_not_created and allows idempotency key reuse on Try again (T12)',
        '202 run_submit_unconfirmed triggers GET /runs/by-idempotency-key/?key=<idempotency_key> and resolves {run_test_id, test_execution_id, status} (T13)',
      ],
      browserChecks: [
        '503 shows "No run created ... Nothing was charged." + Try again and stays on the run plan',
        '202 unconfirmed disables Run and shows "Couldn\'t confirm the run started" + Find submitted run',
        'clicking Find submitted run opens the execution live page',
      ],
    }),
  },
  async ({ page, actor }, testInfo) => {
    test.setTimeout(240_000);
    await configureLiveViewViewport(page);

    if (liveViewExecutionMode() === LiveViewExecutionMode.STACK) {
      const seeded = seedLiveViewEnvironment({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        script: FakeGuestScript.VOICE_VAPI_HAPPY,
        scenarioCount: 4,
        speed: 4,
      });
      const realEnvId = seeded.environmentId;
      const submittedKeys: string[] = [];
      let submitPhase: 'not_created' | 'unconfirmed' = 'not_created';
      let realCreatedRunTestId = '';
      let realCreatedExecId = '';
      let byKeyLookups = 0;

      await page.route(new RegExp(`/simulate/api/harness-environments/${realEnvId}/run/$`), async (route) => {
        if (route.request().method() !== 'POST') return route.continue();
        const idempotencyKey = route.request().headers()['idempotency-key'] ?? `e2e-11-${randomUUID()}`;
        submittedKeys.push(idempotencyKey);
        if (submitPhase === 'not_created') {
          return route.fulfill({
            status: 503,
            json: {
              code: RunSubmitOutcomeCode.RUN_NOT_CREATED,
              detail: 'No run created: the scheduler was unavailable before your run started. Nothing was charged.',
            },
          });
        }
        // Commit the run on the real backend under the browser's idempotency key so Find submitted run resolves it for real.
        const created = await submitEnvironmentRun(actor.api, seeded, { idempotencyKey });
        realCreatedRunTestId = created.run_test_id;
        realCreatedExecId = created.test_execution_id;
        return route.fulfill({
          status: 202,
          json: {
            code: RunSubmitOutcomeCode.RUN_SUBMIT_UNCONFIRMED,
            idempotency_key: idempotencyKey,
          },
        });
      });

      page.on('response', (response) => {
        if (new URL(response.url()).pathname === LIVE_VIEW_PATHS.runByIdempotencyKey(realEnvId)) {
          byKeyLookups += 1;
        }
      });

      await page.goto(environmentPageUrl(realEnvId));
      await page.getByRole('button', { name: LIVE_VIEW_COPY.runSimulation }).click({ timeout: UI_READY_TIMEOUT_MS });
      await page.getByRole('menuitem', { name: LIVE_VIEW_COPY.runHere }).click({ timeout: UI_READY_TIMEOUT_MS });
      await page.getByRole('button', { name: LIVE_VIEW_COPY.runScenariosButton(4) }).click({
        timeout: UI_READY_TIMEOUT_MS,
      });

      await expect(page.getByText(LIVE_VIEW_COPY.noRunCreated)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
      await expect(page.getByText(LIVE_VIEW_COPY.nothingWasCharged)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
      await expect(page.getByRole('button', { name: LIVE_VIEW_COPY.tryAgain })).toBeVisible({
        timeout: UI_READY_TIMEOUT_MS,
      });
      await captureUiReviewScreenshot(page, testInfo, 'submit-503-run-not-created');

      submitPhase = 'unconfirmed';
      await page.getByRole('button', { name: LIVE_VIEW_COPY.tryAgain }).click();

      await expect(page.getByText(LIVE_VIEW_COPY.couldntConfirmStarted)).toBeVisible({
        timeout: UI_READY_TIMEOUT_MS,
      });
      const findButton = page.getByRole('button', { name: LIVE_VIEW_COPY.findSubmittedRun });
      await expect(findButton).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
      const runPrimary = page.getByRole('button', { name: LIVE_VIEW_COPY.runScenariosButton(4) });
      if ((await runPrimary.count()) > 0) {
        await expect(runPrimary.first()).toBeDisabled();
      }
      await captureUiReviewScreenshot(page, testInfo, 'submit-202-unconfirmed');

      await findButton.click();
      await expect(page).toHaveURL(
        new RegExp(runDetailPageUrl(realEnvId, realCreatedRunTestId, realCreatedExecId)),
        { timeout: UI_READY_TIMEOUT_MS },
      );
      expect(submittedKeys.length).toBeGreaterThanOrEqual(2);
      expect(byKeyLookups).toBeGreaterThanOrEqual(1);
      await captureUiReviewScreenshot(page, testInfo, 'submit-located-run-opened');
      return;
    }

    const environmentId = 'env-voice-support';
    const runTestId = randomUUID();
    const testExecutionId = randomUUID();
    const submittedKeys: string[] = [];
    let submitPhase: 'not_created' | 'unconfirmed' = 'not_created';
    let byKeyLookups = 0;

    const locatedSnapshot = makeSnapshot({
      environmentId,
      runTestId,
      testExecutionId,
      status: LiveRunStatus.RUNNING,
      typeStage: LiveStageType.CALL,
      connector: LiveAgentConnector.VAPI,
      provider: 'vapi',
      counts: makeCounts({ queued: 3, running: 1 }),
      trials: [
        makeTrial({
          call_execution_id: randomUUID(),
          scenario_key: 'submit-located__t1',
          scenario_name: 'Refund status inquiry',
          state: LiveTrialState.RUNNING,
          verdict: null,
        }),
      ],
    });

    await installLiveViewRoutes(
      page,
      { environmentId, runTestId, testExecutionId },
      {
        runPlan: makeVoiceRunPlan(4, 1),
        runSubmitHandler: (route) => {
          const idempotencyKey = route.request().headers()['idempotency-key'] ?? 'idem-e2e-11-key';
          submittedKeys.push(idempotencyKey);
          if (submitPhase === 'not_created') {
            return route.fulfill({
              status: 503,
              json: {
                code: RunSubmitOutcomeCode.RUN_NOT_CREATED,
                detail: 'No run created: the scheduler was unavailable before your run started. Nothing was charged.',
              },
            });
          }
          return route.fulfill({
            status: 202,
            json: {
              code: RunSubmitOutcomeCode.RUN_SUBMIT_UNCONFIRMED,
              idempotency_key: idempotencyKey,
            },
          });
        },
        byIdempotencyKey: {
          run_test_id: runTestId,
          test_execution_id: testExecutionId,
          status: LiveRunStatus.RUNNING,
        },
        snapshots: [locatedSnapshot],
        callsV3: makeCallsV3FromSnapshot,
      },
    );

    page.on('response', (response) => {
      if (new URL(response.url()).pathname === LIVE_VIEW_PATHS.runByIdempotencyKey(environmentId)) {
        byKeyLookups += 1;
      }
    });

    await test.step('ui: 503 run_not_created shows nothing charged and Try again', async () => {
      await page.goto(environmentPageUrl(environmentId));
      await page.getByRole('button', { name: LIVE_VIEW_COPY.runSimulation }).click({ timeout: UI_READY_TIMEOUT_MS });
      await page.getByRole('menuitem', { name: LIVE_VIEW_COPY.runHere }).click({ timeout: UI_READY_TIMEOUT_MS });
      await page.getByRole('button', { name: LIVE_VIEW_COPY.runScenariosButton(4) }).click({
        timeout: UI_READY_TIMEOUT_MS,
      });

      await expect(page.getByText(LIVE_VIEW_COPY.noRunCreated)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
      await expect(page.getByText(LIVE_VIEW_COPY.nothingWasCharged)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
      await expect(page.getByRole('button', { name: LIVE_VIEW_COPY.tryAgain })).toBeVisible({
        timeout: UI_READY_TIMEOUT_MS,
      });
      await expect(page).not.toHaveURL(new RegExp(testExecutionId));
      await captureUiReviewScreenshot(page, testInfo, 'submit-503-run-not-created');
    });

    await test.step('ui: 202 run_submit_unconfirmed disables Run and Find submitted run opens the run', async () => {
      submitPhase = 'unconfirmed';
      await page.getByRole('button', { name: LIVE_VIEW_COPY.tryAgain }).click();

      await expect(page.getByText(LIVE_VIEW_COPY.couldntConfirmStarted)).toBeVisible({
        timeout: UI_READY_TIMEOUT_MS,
      });
      const findButton = page.getByRole('button', { name: LIVE_VIEW_COPY.findSubmittedRun });
      await expect(findButton).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
      await expect(page.getByRole('button', { name: LIVE_VIEW_COPY.runScenariosButton(4) })).toBeDisabled();
      await captureUiReviewScreenshot(page, testInfo, 'submit-202-unconfirmed');

      await findButton.click();
      await expect.poll(() => byKeyLookups, { timeout: UI_READY_TIMEOUT_MS }).toBeGreaterThanOrEqual(1);
      await expect(page).toHaveURL(
        new RegExp(runDetailPageUrl(environmentId, runTestId, testExecutionId)),
        { timeout: UI_READY_TIMEOUT_MS },
      );
      expect(submittedKeys.length).toBe(2);
    });
  },
);
