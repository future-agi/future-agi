import { randomUUID } from 'node:crypto';
import type { Page } from '@playwright/test';
import { test, expect } from './live-view-fixture';
import { flowAnnotation } from '../../lib/flow-meta';
import {
  attachSnapshotSampleMonitor,
  assertLiveCountsInvariant,
  captureUiReviewScreenshot,
  configureLiveViewViewport,
  environmentPageUrl,
  installLiveViewRoutes,
  LIVE_VIEW_COPY,
  LIVE_VIEW_PATHS,
  LiveAgentConnector,
  LiveRunStatus,
  LiveStageType,
  LiveTrialState,
  LiveTrialVerdict,
  LiveViewExecutionMode,
  liveViewExecutionMode,
  RunGroupMemberStatus,
  runDetailPageUrl,
  seedLiveViewEnvironment,
  FakeGuestScript,
  UI_READY_TIMEOUT_MS,
  waitForLiveRightPaneLoaded,
  type RunGroupCreateResponse,
  type RunGroupDetailResponse,
} from './helpers';
import {
  FIXTURE_TIMESTAMPS,
  makeCallsV3FromSnapshot,
  makeCounts,
  makeRunGroupFixtures,
  makeSnapshot,
  makeTrial,
} from './fixtures';
import { exactPath } from '../../lib/url';

async function pinLoadedScenarioForScreenshot(page: Page): Promise<void> {
  const firstScenarioRow = page.locator('[data-testid^="live-scenario-row-"]').first();
  await expect(firstScenarioRow).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
  await firstScenarioRow.click({ timeout: UI_READY_TIMEOUT_MS });
  await expect(page).toHaveURL(/[?&]trial=/, { timeout: UI_READY_TIMEOUT_MS });
  await waitForLiveRightPaneLoaded(page);
  await expect(page.getByTestId('thread-loading')).toHaveCount(0, {
    timeout: UI_READY_TIMEOUT_MS,
  });
  await expect(page.getByTestId('live-run-view').locator('.MuiSkeleton-root')).toHaveCount(0, {
    timeout: UI_READY_TIMEOUT_MS,
  });
  await expect
    .poll(
      async () => {
        const transcriptText =
          (await page.getByTestId('thread-scroll-container').textContent()) ?? '';
        const trimmed = transcriptText.trim();
        return (
          trimmed.length > 0 &&
          !trimmed.includes('Loading conversation') &&
          !trimmed.includes('Waiting for the first message')
        );
      },
      { timeout: UI_READY_TIMEOUT_MS },
    )
    .toBe(true);
  await waitForLiveRightPaneLoaded(page);
}

test(
  'LV-E2E-014: Run in more environments creates a Run Group, shows group bar on both live pages, and surfaces partial failure (T19)',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'LV-E2E-014',
      area: 'live-view',
      userGoal:
        'A developer starts one run across two environments via Run in more environments, navigates between both live pages using the group bar, and sees partial member failures surfaced without blocking healthy members',
      steps: [
        'open Run simulation -> Run in more environments and verify the picker requires at least one environment ("Pick at least one")',
        'select two environments and submit POST /simulate/api/run-groups/',
        'verify the group bar renders above the scenarios on member 1\'s live page with both members visible',
        'switch to member 2 via the group bar and verify member 2\'s live page displays the group bar with position 2 of 2',
        'verify group member summaries uphold counts invariants and report partial member errors without hiding failures (T19)',
      ],
      backendChecks: [
        'POST /simulate/api/run-groups/ returns group_id and per-environment run entries (queued or failed with error)',
        'GET /simulate/api/run-groups/{id}/ returns member_count=2 and counts satisfying counts invariants for every active member',
      ],
      browserChecks: [
        '"Pick at least one" guards empty environment selection',
        'group bar renders on both member live pages and switches cleanly between members',
      ],
    }),
  },
  async ({ page, actor }, testInfo) => {
    test.setTimeout(300_000);
    await configureLiveViewViewport(page);

    const mode = liveViewExecutionMode();
    if (mode === LiveViewExecutionMode.STACK) {
      const firstEnv = seedLiveViewEnvironment({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        script: FakeGuestScript.CHAT_CODE_AGENT_HAPPY,
        scenarioCount: 4,
        speed: 1,
        preTerminalDelaySeconds: 18,
        name: 'Run Group Billing Env A',
      });
      const secondEnv = seedLiveViewEnvironment({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        script: FakeGuestScript.CHAT_CODE_AGENT_HAPPY,
        scenarioCount: 4,
        speed: 1,
        preTerminalDelaySeconds: 18,
        name: 'Run Group Billing Env B',
        agentDefinitionId: firstEnv.agentDefinitionId,
      });
      const blockedEnv = seedLiveViewEnvironment({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        script: FakeGuestScript.CHAT_CODE_AGENT_HAPPY,
        scenarioCount: 4,
        name: 'Run Group Blocked Env C',
        agentDefinitionId: firstEnv.agentDefinitionId,
        unproved: true,
      });

      await page.goto(environmentPageUrl(firstEnv.environmentId));
      await page.getByRole('button', { name: LIVE_VIEW_COPY.runSimulation }).click({
        timeout: UI_READY_TIMEOUT_MS,
      });
      await page.getByRole('menuitem', { name: LIVE_VIEW_COPY.runInMoreEnvironments }).click({
        timeout: UI_READY_TIMEOUT_MS,
      });

      const pickerDialog = page.getByRole('dialog');
      await expect(pickerDialog).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
      await expect(pickerDialog.getByText(/Loading environments/i)).toBeHidden({
        timeout: UI_READY_TIMEOUT_MS,
      });
      await expect(pickerDialog.getByText(secondEnv.environmentName, { exact: false }).first()).toBeVisible({
        timeout: UI_READY_TIMEOUT_MS,
      });
      await expect(pickerDialog.getByText(blockedEnv.environmentName, { exact: false }).first()).toBeVisible({
        timeout: UI_READY_TIMEOUT_MS,
      });
      await expect(pickerDialog.getByText(LIVE_VIEW_COPY.pickAtLeastOne)).toBeVisible({
        timeout: UI_READY_TIMEOUT_MS,
      });
      await page.mouse.move(0, 0);
      await captureUiReviewScreenshot(page, testInfo, 'run-group-picker-zero-selected');

      // Select BOTH the healthy second environment AND the blocked third environment through the real picker UI.
      await pickerDialog.getByText(secondEnv.environmentName, { exact: false }).first().click({
        timeout: UI_READY_TIMEOUT_MS,
      });
      await pickerDialog.getByText(blockedEnv.environmentName, { exact: false }).first().click({
        timeout: UI_READY_TIMEOUT_MS,
      });
      await expect(pickerDialog.getByTestId('run-group-selection-summary')).toBeVisible({
        timeout: UI_READY_TIMEOUT_MS,
      });

      const groupPostPromise = page.waitForResponse(
        (response) =>
          new URL(response.url()).pathname === LIVE_VIEW_PATHS.runGroups &&
          response.request().method() === 'POST',
        { timeout: UI_READY_TIMEOUT_MS },
      );
      await pickerDialog
        .getByRole('button', { name: /^Run in 3$/i })
        .click({ timeout: UI_READY_TIMEOUT_MS });
      const groupPostResponse = await groupPostPromise;
      expect(groupPostResponse.status()).toBe(202);
      const createdGroup = (await groupPostResponse.json()) as RunGroupCreateResponse;
      expect(createdGroup.runs).toHaveLength(3);

      const healthyMembers = createdGroup.runs.filter(
        (member) =>
          member.status === RunGroupMemberStatus.QUEUED &&
          member.run_test_id !== null &&
          member.test_execution_id !== null,
      );
      const failedMembers = createdGroup.runs.filter(
        (member) => member.status === RunGroupMemberStatus.FAILED,
      );
      expect(healthyMembers).toHaveLength(2);
      expect(failedMembers).toHaveLength(1);
      expect(failedMembers[0].environment_id).toBe(blockedEnv.environmentId);

      const groupDetail = await actor.api.get<RunGroupDetailResponse>(
        LIVE_VIEW_PATHS.runGroupDetail(createdGroup.group_id),
      );
      expect(groupDetail.member_count).toBe(3);
      for (const member of groupDetail.members) {
        if (member.counts) {
          assertLiveCountsInvariant(member.counts, `group-member-${member.position}`);
        }
      }

      const firstMemberExecId = healthyMembers[0].test_execution_id as string;
      const secondMemberExecId = healthyMembers[1].test_execution_id as string;
      const monitorFirst = attachSnapshotSampleMonitor(page, firstMemberExecId);
      const monitorSecond = attachSnapshotSampleMonitor(page, secondMemberExecId);
      try {
        // Dialog navigates directly to the first started run; verify group bar + partial failure alert on member 1.
        const firstMemberUrl = runDetailPageUrl(
          healthyMembers[0].environment_id,
          healthyMembers[0].run_test_id as string,
          firstMemberExecId,
        );
        await expect(page).toHaveURL(new RegExp(firstMemberUrl), { timeout: UI_READY_TIMEOUT_MS });
        const groupBar1 = page.getByRole('region', { name: LIVE_VIEW_COPY.runGroupRegion });
        await expect(groupBar1).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        await expect(groupBar1).toContainText(LIVE_VIEW_COPY.runGroupBarTitle(3));
        await expect(groupBar1).toContainText(/1 failed to start/i);
        await expect(groupBar1).toContainText(firstEnv.environmentName);
        await expect(groupBar1).toContainText(secondEnv.environmentName);
        await expect(groupBar1).toContainText(blockedEnv.environmentName);
        await expect(groupBar1.getByRole('alert')).toContainText(blockedEnv.environmentName);
        await pinLoadedScenarioForScreenshot(page);
        await captureUiReviewScreenshot(page, testInfo, 'run-group-member-1');

        // Switch to healthy member 2 directly through the group bar link and verify group bar on member 2.
        const secondMemberUrl = runDetailPageUrl(
          healthyMembers[1].environment_id,
          healthyMembers[1].run_test_id as string,
          secondMemberExecId,
        );
        await groupBar1.getByRole('link', { name: new RegExp(secondEnv.environmentName) }).click({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect(page).toHaveURL(new RegExp(secondMemberUrl), { timeout: UI_READY_TIMEOUT_MS });
        const groupBar2 = page.getByRole('region', { name: LIVE_VIEW_COPY.runGroupRegion });
        await expect(groupBar2).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
        await expect(groupBar2).toContainText(LIVE_VIEW_COPY.runGroupBarTitle(3));
        await expect(groupBar2).toContainText(firstEnv.environmentName);
        await expect(groupBar2).toContainText(secondEnv.environmentName);
        await expect(groupBar2).toContainText(/Failed to start/i);
        await pinLoadedScenarioForScreenshot(page);
        await captureUiReviewScreenshot(page, testInfo, 'run-group-member-2');
        await monitorFirst.assertClean({ minSamples: 1 });
        await monitorSecond.assertClean({ minSamples: 1 });
      } finally {
        monitorFirst.dispose();
        monitorSecond.dispose();
      }
      return;
    }

    const groupId = randomUUID();
    const firstEnvironmentId = 'env-voice-support';
    const secondEnvironmentId = 'env-billing-desk';
    const firstRunTestId = randomUUID();
    const firstExecutionId = randomUUID();
    const secondRunTestId = randomUUID();
    const secondExecutionId = randomUUID();

    const { createResponse, detailResponse } = makeRunGroupFixtures({
      groupId,
      firstEnvironmentId,
      firstRunTestId,
      firstExecutionId,
      secondEnvironmentId,
      secondRunTestId,
      secondExecutionId,
    });
    const partialFixtures = makeRunGroupFixtures({
      groupId: randomUUID(),
      firstEnvironmentId,
      firstRunTestId,
      firstExecutionId,
      secondEnvironmentId,
      secondRunTestId,
      secondExecutionId,
      partialSecondFailure: true,
    });
    expect(partialFixtures.createResponse.runs[1].status).toBe(RunGroupMemberStatus.FAILED);
    expect(partialFixtures.createResponse.runs[1].error?.code).toBe('environment_not_ready');
    for (const member of detailResponse.members) {
      if (member.counts) assertLiveCountsInvariant(member.counts, `mock-group-member-${member.position}`);
    }

    const firstSnapshot = makeSnapshot({
      environmentId: firstEnvironmentId,
      runTestId: firstRunTestId,
      testExecutionId: firstExecutionId,
      status: LiveRunStatus.RUNNING,
      typeStage: LiveStageType.CALL,
      connector: LiveAgentConnector.VAPI,
      provider: 'vapi',
      counts: makeCounts({ queued: 1, running: 1, passed: 2 }),
      group: { id: groupId, member_count: 2, position: 1 },
      trials: [
        makeTrial({
          call_execution_id: randomUUID(),
          scenario_key: 'group-m1__t1',
          scenario_name: 'Customer support refund',
          state: LiveTrialState.DONE,
          verdict: LiveTrialVerdict.PASSED,
          started_at: FIXTURE_TIMESTAMPS.startedAt,
          ended_at: FIXTURE_TIMESTAMPS.lastEventFresh,
        }),
      ],
    });

    const secondSnapshot = makeSnapshot({
      environmentId: secondEnvironmentId,
      runTestId: secondRunTestId,
      testExecutionId: secondExecutionId,
      status: LiveRunStatus.RUNNING,
      typeStage: LiveStageType.CHAT,
      connector: LiveAgentConnector.GITHUB,
      provider: null,
      counts: makeCounts({ queued: 2, running: 1, passed: 1 }),
      group: { id: groupId, member_count: 2, position: 2 },
      trials: [
        makeTrial({
          call_execution_id: randomUUID(),
          scenario_key: 'group-m2__t1',
          scenario_name: 'Billing desk invoice adjustment',
          state: LiveTrialState.RUNNING,
          verdict: null,
          started_at: FIXTURE_TIMESTAMPS.startedAt,
        }),
      ],
    });

    const controller = await installLiveViewRoutes(
      page,
      {
        environmentId: firstEnvironmentId,
        runTestId: firstRunTestId,
        testExecutionId: firstExecutionId,
        groupId,
      },
      {
        snapshots: [firstSnapshot],
        callsV3: makeCallsV3FromSnapshot,
        runGroupCreate: createResponse,
        runGroupDetail: detailResponse,
      },
    );

    await page.route(exactPath(LIVE_VIEW_PATHS.liveSnapshot(secondExecutionId)), (route) =>
      route.fulfill({ status: 200, json: secondSnapshot }),
    );
    await page.route(
      new RegExp(`${LIVE_VIEW_PATHS.callsV3(secondExecutionId).replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}(\\?.*)?$`),
      (route) => route.fulfill({ status: 200, json: makeCallsV3FromSnapshot(secondSnapshot) }),
    );

    const monitorFirst = attachSnapshotSampleMonitor(page, firstExecutionId);
    const monitorSecond = attachSnapshotSampleMonitor(page, secondExecutionId);

    await test.step('ui: open Run in more environments picker and verify empty selection guard', async () => {
      await page.goto(environmentPageUrl(firstEnvironmentId));
      await page.getByRole('button', { name: LIVE_VIEW_COPY.runSimulation }).click({ timeout: UI_READY_TIMEOUT_MS });
      await page
        .getByRole('menuitem', { name: LIVE_VIEW_COPY.runInMoreEnvironments })
        .click({ timeout: UI_READY_TIMEOUT_MS });
      await expect(page.getByText(/Loading environments/i)).toBeHidden({
        timeout: UI_READY_TIMEOUT_MS,
      });
      await expect(page.getByText(LIVE_VIEW_COPY.pickAtLeastOne)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
      await page.mouse.move(0, 0);
      await captureUiReviewScreenshot(page, testInfo, 'run-group-picker');
    });

    await test.step('ui: both member live pages render the shared group bar', async () => {
      await page.goto(runDetailPageUrl(firstEnvironmentId, firstRunTestId, firstExecutionId));
      await expect(page.getByText(/Customer Support Line/i)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
      await expect(page.getByText(/Billing Desk/i)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
      await captureUiReviewScreenshot(page, testInfo, 'run-group-member-1');

      await page.goto(runDetailPageUrl(secondEnvironmentId, secondRunTestId, secondExecutionId));
      await expect(page.getByText(/Billing Desk/i)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
      await expect(page.getByText(/Customer Support Line/i)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
      await captureUiReviewScreenshot(page, testInfo, 'run-group-member-2');
    });

    expect(controller.counters.snapshotGets).toBeGreaterThanOrEqual(1);
    await monitorFirst.assertClean({ minSamples: 1 });
    await monitorSecond.assertClean({ minSamples: 1 });
    monitorFirst.dispose();
    monitorSecond.dispose();
  },
);
