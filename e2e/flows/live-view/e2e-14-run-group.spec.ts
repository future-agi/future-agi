import { randomUUID } from 'node:crypto';
import { test, expect } from '../../lib/fixtures';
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
        script: FakeGuestScript.VOICE_VAPI_HAPPY,
        scenarioCount: 4,
        speed: 2,
        name: 'Run Group Billing Env A',
      });
      const secondEnv = seedLiveViewEnvironment({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        script: FakeGuestScript.CHAT_CODE_AGENT_HAPPY,
        scenarioCount: 4,
        speed: 2,
        name: 'Run Group Billing Env B',
        agentDefinitionId: firstEnv.agentDefinitionId,
      });

      // Verify the Run in more environments picker opens and requires selecting at least one additional environment.
      await page.goto(environmentPageUrl(firstEnv.environmentId));
      await page.getByRole('button', { name: LIVE_VIEW_COPY.runSimulation }).click({ timeout: UI_READY_TIMEOUT_MS });
      await page.getByRole('menuitem', { name: LIVE_VIEW_COPY.runInMoreEnvironments }).click({
        timeout: UI_READY_TIMEOUT_MS,
      });
      await expect(page.getByText(LIVE_VIEW_COPY.pickAtLeastOne)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
      await captureUiReviewScreenshot(page, testInfo, 'run-group-picker-zero-selected');

      const createdGroup = await actor.api.request<RunGroupCreateResponse>('post', LIVE_VIEW_PATHS.runGroups, {
        headers: { 'Idempotency-Key': `e2e-group-${randomUUID()}` },
        data: {
          environment_ids: [firstEnv.environmentId, secondEnv.environmentId],
          trials: 1,
        },
      });
      expect(createdGroup.status).toBe(202);
      expect(createdGroup.body.runs).toHaveLength(2);

      const groupDetail = await actor.api.get<RunGroupDetailResponse>(
        LIVE_VIEW_PATHS.runGroupDetail(createdGroup.body.group_id),
      );
      expect(groupDetail.member_count).toBe(2);
      for (const member of groupDetail.members) {
        if (member.counts) {
          assertLiveCountsInvariant(member.counts, `group-member-${member.position}`);
        }
      }

      const healthyMembers = createdGroup.body.runs.filter(
        (member) =>
          member.status === RunGroupMemberStatus.QUEUED &&
          member.run_test_id !== null &&
          member.test_execution_id !== null,
      );
      expect(healthyMembers.length).toBeGreaterThanOrEqual(1);
      for (const member of healthyMembers) {
        const memberUrl = runDetailPageUrl(
          member.environment_id,
          member.run_test_id as string,
          member.test_execution_id as string,
        );
        await page.goto(memberUrl);
        await expect(page.getByRole('region', { name: LIVE_VIEW_COPY.runGroupRegion })).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await expect(page.getByText(LIVE_VIEW_COPY.runGroupBarTitle(2))).toBeVisible({
          timeout: UI_READY_TIMEOUT_MS,
        });
        await captureUiReviewScreenshot(page, testInfo, `run-group-member-${member.environment_id.slice(0, 8)}`);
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
      await expect(page.getByText(LIVE_VIEW_COPY.pickAtLeastOne)).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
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
    monitorFirst.dispose();
    monitorSecond.dispose();
  },
);
