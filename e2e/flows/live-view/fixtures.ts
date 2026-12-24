import {
  FailureDomain,
  LiveAgentConnector,
  LiveListenUnavailableReason,
  LiveRunStatus,
  LiveStageType,
  LiveTrialState,
  LiveTrialVerdict,
  ReadinessLineStatus,
  RunCostNotInTotalStatus,
  RunCostState,
  RunGroupMemberStatus,
  type LiveRunCounts,
  type LiveRunSnapshot,
  type LiveTrialEvidenceResponse,
  type LiveTrialRow,
  type RunCostResponse,
  type RunGroupCreateResponse,
  type RunGroupDetailResponse,
  type RunPlanExtendedResponse,
  type RunResumePlanResponse,
  type RunShareResponse,
  type SharedRunReportResponse,
} from './helpers';

export const FIXTURE_TIMESTAMPS = {
  startedAt: '2026-12-04T10:12:00.000Z',
  lastEventFresh: '2026-12-04T10:15:27.000Z',
  serverNowFresh: '2026-12-04T10:15:30.000Z',
  lastEventStalled: '2026-12-04T10:15:05.000Z',
  serverNowStalled: '2026-12-04T10:15:30.000Z',
  endedAt: '2026-12-04T10:16:00.000Z',
  stopRequestedAt: '2026-12-04T10:14:00.000Z',
  stopConfirmedAt: '2026-12-04T10:14:20.000Z',
  pauseSince: '2026-12-04T10:15:20.000Z',
  shareExpiresAt: '2026-12-18T10:16:00.000Z',
} as const;

export function makeCounts(input: {
  queued?: number;
  running?: number;
  grading?: number;
  passed?: number;
  failed?: number;
  not_scored?: number;
  interrupted?: number;
  not_started?: number;
}): LiveRunCounts {
  const queued = input.queued ?? 0;
  const running = input.running ?? 0;
  const grading = input.grading ?? 0;
  const passed = input.passed ?? 0;
  const failed = input.failed ?? 0;
  const not_scored = input.not_scored ?? 0;
  const interrupted = input.interrupted ?? 0;
  const not_started = input.not_started ?? 0;
  const done = passed + failed + not_scored;
  const total = queued + running + grading + done + interrupted + not_started;
  return {
    total,
    queued,
    running,
    grading,
    done,
    passed,
    failed,
    not_scored,
    interrupted,
    not_started,
  };
}

export function makeTrial(
  overrides: Partial<LiveTrialRow> & Pick<LiveTrialRow, 'call_execution_id' | 'scenario_key' | 'scenario_name'>,
): LiveTrialRow {
  return {
    scenario_id: `sc-${overrides.call_execution_id}`,
    persona_label: 'Returning customer',
    trial_index: 1,
    attempt_number: 1,
    critical: false,
    state: LiveTrialState.QUEUED,
    verdict: null,
    ended_reason: null,
    started_at: null,
    ended_at: null,
    turn_count: 0,
    ...overrides,
  };
}

export interface SnapshotFactoryInput {
  environmentId: string;
  runTestId: string;
  testExecutionId: string;
  cursor?: string;
  serverNow?: string;
  ordinal?: number;
  status?: LiveRunSnapshot['run']['status'];
  startedAt?: string;
  endedAt?: string | null;
  lastEventAt?: string | null;
  typeStage?: LiveRunSnapshot['run']['agent']['type_stage'];
  connector?: LiveRunSnapshot['run']['agent']['connector'];
  provider?: string | null;
  multiAgent?: boolean;
  counts: LiveRunCounts;
  critical?: LiveRunSnapshot['run']['critical'];
  pause?: LiveRunSnapshot['run']['pause'];
  stop?: LiveRunSnapshot['run']['stop'];
  stops?: LiveRunSnapshot['run']['stops'];
  resume?: LiveRunSnapshot['run']['resume'];
  epoch?: LiveRunSnapshot['run']['epoch'];
  group?: LiveRunSnapshot['run']['group'];
  listenLive?: LiveRunSnapshot['run']['listen_live'];
  trials: LiveTrialRow[];
}

export function makeSnapshot(input: SnapshotFactoryInput): LiveRunSnapshot {
  return {
    cursor: input.cursor ?? '10',
    server_now: input.serverNow ?? FIXTURE_TIMESTAMPS.serverNowFresh,
    run: {
      test_execution_id: input.testExecutionId,
      run_test_id: input.runTestId,
      environment_id: input.environmentId,
      ordinal: input.ordinal ?? 3,
      status: input.status ?? LiveRunStatus.RUNNING,
      started_at: input.startedAt ?? FIXTURE_TIMESTAMPS.startedAt,
      ended_at: input.endedAt ?? null,
      last_event_at:
        input.lastEventAt === undefined ? FIXTURE_TIMESTAMPS.lastEventFresh : input.lastEventAt,
      agent: {
        type_stage: input.typeStage ?? LiveStageType.CALL,
        connector: input.connector ?? LiveAgentConnector.VAPI,
        provider: input.provider === undefined ? 'vapi' : input.provider,
        multi_agent: input.multiAgent ?? false,
      },
      versions: {
        agent_label: 'v4',
        environment_label: 'v2',
        suite_label: 'v7',
      },
      counts: input.counts,
      critical: input.critical ?? { total: 1, passed: 0, failed: 0 },
      pause: input.pause ?? null,
      stop: input.stop ?? null,
      stops: input.stops ?? (input.stop ? [input.stop] : []),
      resume: input.resume ?? {
        resumable: false,
        finished: null,
        unfinished: null,
        history: [],
      },
      epoch: input.epoch ?? null,
      group: input.group ?? null,
      listen_live: input.listenLive ?? {
        available: false,
        reason: LiveListenUnavailableReason.NOT_CONNECTED,
      },
    },
    trials: input.trials,
  };
}

export function makeCallsV3FromSnapshot(snapshot: LiveRunSnapshot): Record<string, unknown> {
  const counts = snapshot.run.counts;
  const finishedTrials = snapshot.trials.filter((trial) => trial.state === LiveTrialState.DONE);
  const evaluated = counts.passed + counts.failed;
  const passRate = evaluated > 0 ? Math.round((counts.passed / evaluated) * 100) : 0;
  return {
    count: finishedTrials.length,
    results: finishedTrials.map((trial) => ({
      id: trial.call_execution_id,
      scenario_id: trial.scenario_id,
      scenario: trial.scenario_name,
      source_scenario_key: trial.scenario_key,
      scenario_key: trial.scenario_key,
      scenario_name: trial.scenario_name,
      persona_label: trial.persona_label,
      trial_index: trial.trial_index,
      attempt_number: trial.attempt_number ?? 1,
      outcome: trial.verdict ?? LiveTrialVerdict.UNMEASURED,
      status: 'completed',
      ended_reason: trial.ended_reason,
    })),
    groups: [],
    status_counts: {
      passed: counts.passed,
      failed: counts.failed,
      cancelled: counts.interrupted,
      error: counts.not_scored,
    },
    summary: {
      total: counts.total,
      evaluated,
      outcomes: {
        passed: counts.passed,
        failed: counts.failed,
        unmeasured: counts.not_scored,
        interrupted: counts.interrupted,
        not_started: counts.not_started,
      },
      pass_rate: passRate,
    },
    execution: {
      id: snapshot.run.test_execution_id,
      ordinal: snapshot.run.ordinal,
      status: snapshot.run.status,
      agent_version: snapshot.run.versions.agent_label,
      started_at: snapshot.run.started_at,
      ended_at: snapshot.run.ended_at,
      stop: snapshot.run.stop,
      stops: snapshot.run.stops,
      resume: snapshot.run.resume,
      fix_run: snapshot.run.epoch ? { id: snapshot.run.epoch.fix_run_id } : null,
      connected_calls: finishedTrials.length,
      summary: {
        total: counts.total,
        outcomes: { passed: counts.passed, failed: counts.failed },
        pass_rate: passRate,
      },
    },
  };
}

export function makeVoiceRunPlan(scenarioCount = 52, trials = 1): RunPlanExtendedResponse {
  return {
    conversations: scenarioCount * trials,
    scenario_count: scenarioCount,
    runnable_count: scenarioCount,
    trials,
    readiness_lines: [
      {
        check: 'start',
        status: ReadinessLineStatus.SUPPORTED,
        detail: 'Agent starts and connects via Vapi.',
      },
      {
        check: 'cancel',
        status: ReadinessLineStatus.PARTIAL,
        detail: 'Run can be stopped: Vapi confirms every active call ended.',
      },
    ],
    blockers: [],
  };
}

export function makeCodeAgentRunPlan(
  blockerStage: 'start_command' | 'session_id' | 'ready',
  scenarioCount = 4,
): RunPlanExtendedResponse {
  if (blockerStage === 'start_command') {
    return {
      conversations: 0,
      scenario_count: scenarioCount,
      runnable_count: 0,
      trials: 1,
      readiness_lines: [
        {
          check: 'start',
          status: ReadinessLineStatus.BLOCKED,
          detail: 'No start command configured for repository agent.',
        },
      ],
      blockers: [
        {
          code: 'runtime_native_command_missing',
          field: 'start_command',
          message: 'No start command found for this repository agent.',
          fix: 'Provide the command that starts the agent HTTP server.',
        },
      ],
    };
  }
  if (blockerStage === 'session_id') {
    return {
      conversations: 0,
      scenario_count: scenarioCount,
      runnable_count: 0,
      trials: 1,
      readiness_lines: [
        {
          check: 'continuity',
          status: ReadinessLineStatus.BLOCKED,
          detail: 'The conversation resets every turn without a session identifier.',
        },
      ],
      blockers: [
        {
          code: 'continuity_session_id_missing',
          field: 'session_id',
          message: 'The conversation resets every turn: missing session ID field.',
          fix: 'Specify the request field carrying the session ID (e.g. session_id).',
        },
      ],
    };
  }
  return {
    conversations: scenarioCount,
    scenario_count: scenarioCount,
    runnable_count: scenarioCount,
    trials: 1,
    readiness_lines: [
      {
        check: 'start',
        status: ReadinessLineStatus.SUPPORTED,
        detail: 'Repository agent starts and passes continuity check.',
      },
      {
        check: 'cancel',
        status: ReadinessLineStatus.SUPPORTED,
        detail: 'Run can be stopped: sandbox teardown verified.',
      },
    ],
    blockers: [],
  };
}

export function makeProvisionalCost(overrides?: Partial<RunCostResponse>): RunCostResponse {
  return {
    credits_total: 14.5,
    state: RunCostState.PROVISIONAL,
    final_reason: 'Waiting for usage seal after provider billing settles.',
    by_action: [
      {
        action: 'voice_call',
        quantity: 52,
        unit: 'minutes',
        rate: 0.25,
        credits: 13.0,
        share: 0.8966,
      },
      {
        action: 'grading',
        quantity: 52,
        unit: 'trials',
        rate: 0.0288,
        credits: 1.5,
        share: 0.1034,
      },
    ],
    not_in_total: [
      {
        item: 'Vapi call minutes (customer account)',
        status: RunCostNotInTotalStatus.BILLED_BY_PROVIDER,
        amount: 52.0,
        currency: 'USD',
      },
    ],
    history: [
      {
        at: FIXTURE_TIMESTAMPS.endedAt,
        event: '52 trials metered',
        credits: 14.5,
      },
    ],
    ...overrides,
  };
}

export function makeResumePlan(overrides?: Partial<RunResumePlanResponse>): RunResumePlanResponse {
  return {
    unfinished: [
      {
        scenario_key: 'sandbox-stop__t2',
        scenario_name: 'Process international return',
        trial_index: 1,
      },
      {
        scenario_key: 'sandbox-stop__t3',
        scenario_name: 'Update billing contact',
        trial_index: 1,
      },
      {
        scenario_key: 'sandbox-stop__t4',
        scenario_name: 'Apply loyalty credit',
        trial_index: 1,
      },
    ],
    finished_count: 1,
    external_action_tools: ['send_refund_email'],
    ...overrides,
  };
}

export function makeShareResponse(token: string): RunShareResponse {
  return {
    token,
    url: `/shared/runs/${token}`,
    expires_at: FIXTURE_TIMESTAMPS.shareExpiresAt,
    created_at: FIXTURE_TIMESTAMPS.endedAt,
  };
}

export function makeSharedRunReport(
  snapshot: LiveRunSnapshot,
  environmentName = 'Customer Support Line',
): SharedRunReportResponse {
  return {
    test_execution_id: snapshot.run.test_execution_id,
    environment_name: environmentName,
    ordinal: snapshot.run.ordinal,
    status: snapshot.run.status,
    started_at: snapshot.run.started_at,
    ended_at: snapshot.run.ended_at ?? FIXTURE_TIMESTAMPS.endedAt,
    versions: snapshot.run.versions,
    counts: snapshot.run.counts,
    critical: snapshot.run.critical,
    stops: snapshot.run.stops,
    trials: snapshot.trials,
    shared_at: FIXTURE_TIMESTAMPS.endedAt,
    expires_at: FIXTURE_TIMESTAMPS.shareExpiresAt,
  };
}

export function makeRunGroupFixtures(options: {
  groupId: string;
  firstEnvironmentId: string;
  firstRunTestId: string;
  firstExecutionId: string;
  secondEnvironmentId: string;
  secondRunTestId: string;
  secondExecutionId: string;
  partialSecondFailure?: boolean;
}): { createResponse: RunGroupCreateResponse; detailResponse: RunGroupDetailResponse } {
  const partialFailure = options.partialSecondFailure ?? false;
  const firstCounts = makeCounts({ queued: 1, running: 1, passed: 2 });
  const secondCounts = makeCounts({ queued: 2, running: 1, passed: 1 });
  return {
    createResponse: {
      group_id: options.groupId,
      runs: [
        {
          environment_id: options.firstEnvironmentId,
          run_test_id: options.firstRunTestId,
          test_execution_id: options.firstExecutionId,
          status: RunGroupMemberStatus.QUEUED,
          error: null,
        },
        partialFailure
          ? {
              environment_id: options.secondEnvironmentId,
              run_test_id: null,
              test_execution_id: null,
              status: RunGroupMemberStatus.FAILED,
              error: {
                code: 'environment_not_ready',
                message: 'Second environment has an unresolved start blocker.',
              },
            }
          : {
              environment_id: options.secondEnvironmentId,
              run_test_id: options.secondRunTestId,
              test_execution_id: options.secondExecutionId,
              status: RunGroupMemberStatus.QUEUED,
              error: null,
            },
      ],
    },
    detailResponse: {
      group_id: options.groupId,
      created_at: FIXTURE_TIMESTAMPS.startedAt,
      member_count: 2,
      members: [
        {
          environment_id: options.firstEnvironmentId,
          environment_name: 'Customer Support Line',
          position: 1,
          run_test_id: options.firstRunTestId,
          test_execution_id: options.firstExecutionId,
          status: LiveRunStatus.RUNNING,
          counts: firstCounts,
          error: null,
        },
        partialFailure
          ? {
              environment_id: options.secondEnvironmentId,
              environment_name: 'Billing Desk',
              position: 2,
              run_test_id: null,
              test_execution_id: null,
              status: RunGroupMemberStatus.FAILED,
              counts: null,
              error: {
                code: 'environment_not_ready',
                message: 'Second environment has an unresolved start blocker.',
              },
            }
          : {
              environment_id: options.secondEnvironmentId,
              environment_name: 'Billing Desk',
              position: 2,
              run_test_id: options.secondRunTestId,
              test_execution_id: options.secondExecutionId,
              status: LiveRunStatus.RUNNING,
              counts: secondCounts,
              error: null,
            },
      ],
    },
  };
}

export function makeInfraEndedReason() {
  return {
    code: 'agent_not_ready_in_time',
    domain: FailureDomain.INFRASTRUCTURE,
    text: "Didn't start — the environment wasn't ready",
  };
}

export function makeEmptyFinalTrialEvidence(): LiveTrialEvidenceResponse {
  return {
    turns: [],
    subgoals: [
      {
        name: 'answer_faq',
        passed: true,
        result: 'passed',
        reason: null,
        judged: false,
      },
    ],
    evals: [
      {
        id: 'eval-legacy-1',
        name: 'task_completion',
        kind: 'checkpoint',
        score: null,
        passed: true,
        reason: null,
        status: 'succeeded',
        required: true,
      },
    ],
    recording: null,
    listen: {
      available: false,
      url: null,
      reason: LiveListenUnavailableReason.PROVIDER_UNSUPPORTED,
    },
    final: true,
  };
}
