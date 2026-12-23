import { execFileSync, spawn, type ChildProcess } from 'node:child_process';
import { mkdirSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import type { BrowserContext, Page, Response, Route, TestInfo, WebSocket } from '@playwright/test';
import { expect } from '../../lib/fixtures';
import type { ApiClient } from '../../lib/api-client';
import { E2E } from '../../lib/env';
import { resolveBackendContainer, runSeedScript, seedSuffix } from '../../lib/simulate-seed';
import {
  auditBrowserT17Capture,
  createSnapshotMonitorController,
  validateLiveCountsInvariant,
  validateNoCapabilityLeakInText,
  validateNoListenUrlLeaked,
  validateSnapshotInvariants,
} from './snapshot-invariants.mjs';
import { exactPath } from '../../lib/url';

export const LIVE_VIEW_VIEWPORT = { width: 1400, height: 875 } as const;
export const UI_READY_TIMEOUT_MS = 60_000;
export const LIVE_POLL_TIMEOUT_MS = 90_000;
export const POLLING_FALLBACK_INTERVAL_MS = 3_000;

export const LIVE_VIEW_CAPABILITY_KEY = 'simulate.liveView' as const;

export const LiveRunStatus = {
  QUEUED: 'queued',
  RUNNING: 'running',
  STOP_REQUESTED: 'stop_requested',
  STOPPED: 'stopped',
  STOP_UNCONFIRMED: 'stop_unconfirmed',
  CLEANUP_FAILED: 'cleanup_failed',
  COMPLETED: 'completed',
  FAILED: 'failed',
  INTERRUPTED: 'interrupted',
} as const;
export type LiveRunStatusValue = (typeof LiveRunStatus)[keyof typeof LiveRunStatus];

export const TERMINAL_LIVE_RUN_STATUSES: ReadonlySet<LiveRunStatusValue> = new Set([
  LiveRunStatus.STOPPED,
  LiveRunStatus.STOP_UNCONFIRMED,
  LiveRunStatus.CLEANUP_FAILED,
  LiveRunStatus.COMPLETED,
  LiveRunStatus.FAILED,
  LiveRunStatus.INTERRUPTED,
]);

export const LiveStageType = {
  CALL: 'call',
  CHAT: 'chat',
  TOOL_LOG: 'tool_log',
} as const;
export type LiveStageTypeValue = (typeof LiveStageType)[keyof typeof LiveStageType];

export const LiveAgentConnector = {
  LIVEKIT: 'livekit',
  VAPI: 'vapi',
  RETELL: 'retell',
  RETELL_CHAT: 'retell_chat',
  PHONE: 'phone',
  AUTO: 'auto',
  HOSTED_AGENT: 'hosted_agent',
  MCP_CLIENT: 'mcp_client',
  REMOTE: 'remote',
  GITHUB: 'github',
  ARCHIVE: 'archive',
} as const;
export type LiveAgentConnectorValue = (typeof LiveAgentConnector)[keyof typeof LiveAgentConnector];

export const LiveTrialState = {
  QUEUED: 'queued',
  RUNNING: 'running',
  GRADING: 'grading',
  DONE: 'done',
  INTERRUPTED: 'interrupted',
  NOT_STARTED: 'not_started',
} as const;
export type LiveTrialStateValue = (typeof LiveTrialState)[keyof typeof LiveTrialState];

export const LiveTrialVerdict = {
  PASSED: 'passed',
  FAILED: 'failed',
  UNMEASURED: 'unmeasured',
} as const;
export type LiveTrialVerdictValue = (typeof LiveTrialVerdict)[keyof typeof LiveTrialVerdict];

export const LiveTurnRole = {
  CALLER: 'caller',
  AGENT: 'agent',
  WORKER: 'worker',
  SYSTEM: 'system',
} as const;
export type LiveTurnRoleValue = (typeof LiveTurnRole)[keyof typeof LiveTurnRole];

export const LiveToolCallStatus = {
  PENDING: 'pending',
  OK: 'ok',
  ERROR: 'error',
} as const;
export type LiveToolCallStatusValue = (typeof LiveToolCallStatus)[keyof typeof LiveToolCallStatus];

export const LiveViewEventType = {
  STAGE_CHANGED: 'stage_changed',
  PARALLELISM_DEGRADED: 'parallelism_degraded',
  WORLD_UNHEALTHY: 'world_unhealthy',
  SCENARIO_STARTED: 'scenario_started',
  SCENARIO_RETRIED: 'scenario_retried',
  CALL_CONNECTED: 'call_connected',
  HEARTBEAT: 'heartbeat',
  SCENARIO_TURN: 'scenario_turn',
  SCENARIO_GRADING: 'scenario_grading',
  PROVIDER_PAUSED: 'provider_paused',
  PROVIDER_RESUMED: 'provider_resumed',
  CALL_MONITOR: 'call_monitor',
  TERMINAL: 'terminal',
} as const;
export type LiveViewEventTypeValue = (typeof LiveViewEventType)[keyof typeof LiveViewEventType];

export const LiveListenUnavailableReason = {
  PROVIDER_UNSUPPORTED: 'provider_unsupported',
  NOT_CONNECTED: 'not_connected',
  CALL_ENDED: 'call_ended',
  EXPIRED: 'expired',
  UNAVAILABLE: 'unavailable',
} as const;
export type LiveListenUnavailableReasonValue =
  (typeof LiveListenUnavailableReason)[keyof typeof LiveListenUnavailableReason];

export const LiveEpochStep = {
  VARIATIONS: 'variations',
  REPRODUCE: 'reproduce',
  DIAGNOSE: 'diagnose',
  SEARCH: 'search',
  VERIFY: 'verify',
} as const;
export type LiveEpochStepValue = (typeof LiveEpochStep)[keyof typeof LiveEpochStep];

export const RunSubmitOutcomeCode = {
  RUN_NOT_CREATED: 'run_not_created',
  RUN_SUBMIT_UNCONFIRMED: 'run_submit_unconfirmed',
} as const;
export type RunSubmitOutcomeCodeValue =
  (typeof RunSubmitOutcomeCode)[keyof typeof RunSubmitOutcomeCode];

export const RunCostState = {
  PROVISIONAL: 'provisional',
  FINAL: 'final',
} as const;
export type RunCostStateValue = (typeof RunCostState)[keyof typeof RunCostState];

export const RunCostNotInTotalStatus = {
  BILLED_BY_PROVIDER: 'billed_by_provider',
  CUSTOMER_HOSTED: 'customer_hosted',
  PENDING: 'pending',
  NOT_CHARGED: 'not_charged',
} as const;
export type RunCostNotInTotalStatusValue =
  (typeof RunCostNotInTotalStatus)[keyof typeof RunCostNotInTotalStatus];

export const RunGroupMemberStatus = {
  QUEUED: 'queued',
  FAILED: 'failed',
} as const;
export type RunGroupMemberStatusValue =
  (typeof RunGroupMemberStatus)[keyof typeof RunGroupMemberStatus];

export const ReadinessLineStatus = {
  SUPPORTED: 'supported',
  PARTIAL: 'partial',
  BLOCKED: 'blocked',
  UNAVAILABLE: 'unavailable',
  UNTESTED: 'untested',
  STALE: 'stale',
} as const;
export type ReadinessLineStatusValue =
  (typeof ReadinessLineStatus)[keyof typeof ReadinessLineStatus];

export const FailureDomain = {
  AGENT: 'agent',
  SIMULATOR: 'simulator',
  ENVIRONMENT: 'environment',
  CONNECTIVITY: 'connectivity',
  INFRASTRUCTURE: 'infrastructure',
  GRADING: 'grading',
  PLATFORM_SYNC: 'platform_sync',
  ARTIFACT: 'artifact',
} as const;
export type FailureDomainValue = (typeof FailureDomain)[keyof typeof FailureDomain];

export const StopStatus = {
  REQUESTED: 'requested',
  CONFIRMED: 'confirmed',
  UNCONFIRMED: 'unconfirmed',
  CLEANUP_FAILED: 'cleanup_failed',
} as const;
export type StopStatusValue = (typeof StopStatus)[keyof typeof StopStatus];

export const StopKind = {
  PROVIDER: 'provider',
  SANDBOX: 'sandbox',
  ENDPOINT: 'endpoint',
} as const;
export type StopKindValue = (typeof StopKind)[keyof typeof StopKind];

export const FakeGuestScript = {
  VOICE_VAPI_HAPPY: 'voice_vapi_happy',
  VOICE_STOP_CONFIRMED: 'voice_stop_confirmed',
  VOICE_STOP_UNCONFIRMED: 'voice_stop_unconfirmed',
  VOICE_PROVIDER_429: 'voice_provider_429',
  CHAT_CODE_AGENT_HAPPY: 'chat_code_agent_happy',
  SANDBOX_STOP_CLEANUP_OK: 'sandbox_stop_cleanup_ok',
  SANDBOX_STOP_CLEANUP_FAILED: 'sandbox_stop_cleanup_failed',
  ENDPOINT_STOP_NEVER_CONFIRMED: 'endpoint_stop_never_confirmed',
  MCP_TOOL_LOG: 'mcp_tool_log',
  MULTI_AGENT_HANDOFFS: 'multi_agent_handoffs',
  STALLED_GUEST: 'stalled_guest',
  LEGACY_GUEST_NO_TURNS: 'legacy_guest_no_turns',
  INFRA_FAILURES: 'infra_failures',
} as const;
export type FakeGuestScriptName = (typeof FakeGuestScript)[keyof typeof FakeGuestScript];

export const LiveViewExecutionMode = {
  STACK: 'stack',
  MOCK: 'mock',
} as const;
export type LiveViewExecutionModeValue =
  (typeof LiveViewExecutionMode)[keyof typeof LiveViewExecutionMode];

export interface LiveRunCounts {
  total: number;
  queued: number;
  running: number;
  grading: number;
  done: number;
  passed: number;
  failed: number;
  not_scored: number;
  interrupted: number;
  not_started: number;
}

export interface LiveRunCriticalCounts {
  total: number;
  passed: number;
  failed: number;
}

export interface LiveRunStop {
  status: StopStatusValue;
  kind: StopKindValue;
  provider: string | null;
  requested_at: string;
  confirmed_at: string | null;
  confirmed_by: string | null;
  reason: string | null;
  check_window_minutes: number | null;
  cleanup_grace_minutes: number | null;
}

export interface LiveRunPause {
  provider: string;
  status_code: 429 | 503;
  retry_after_s: number;
  since: string;
}

export interface LiveRunResume {
  resumable: boolean;
  finished: number | null;
  unfinished: number | null;
  history: unknown[];
}

export interface LiveRunEpoch {
  fix_run_id: string;
  issue_id: string;
  step: LiveEpochStepValue;
  url: string;
}

export interface LiveRunGroupRef {
  id: string;
  member_count: number;
  position: number;
}

export interface LiveListenLive {
  available: boolean;
  reason: LiveListenUnavailableReasonValue | null;
}

export interface LiveTrialEndedReason {
  code: string;
  domain: FailureDomainValue;
  text: string;
}

export interface LiveTrialRow {
  call_execution_id: string;
  scenario_id: string;
  scenario_key: string;
  scenario_name: string;
  persona_label: string;
  trial_index: number;
  attempt_number?: number;
  critical: boolean;
  state: LiveTrialStateValue;
  verdict: LiveTrialVerdictValue | null;
  ended_reason: LiveTrialEndedReason | null;
  started_at: string | null;
  ended_at: string | null;
  turn_count: number;
}

export interface LiveRunSnapshot {
  cursor: string;
  server_now: string;
  run: {
    test_execution_id: string;
    run_test_id: string;
    environment_id: string;
    ordinal: number;
    status: LiveRunStatusValue;
    started_at: string;
    ended_at: string | null;
    last_event_at: string | null;
    agent: {
      type_stage: LiveStageTypeValue;
      connector: LiveAgentConnectorValue;
      provider: string | null;
      multi_agent: boolean;
    };
    versions: {
      agent_label: string;
      environment_label: string;
      suite_label: string;
    };
    counts: LiveRunCounts;
    critical: LiveRunCriticalCounts;
    pause: LiveRunPause | null;
    stop: LiveRunStop | null;
    stops: LiveRunStop[];
    resume: LiveRunResume;
    epoch: LiveRunEpoch | null;
    group: LiveRunGroupRef | null;
    listen_live: LiveListenLive;
  };
  trials: LiveTrialRow[];
}

export interface LiveEventItem {
  seq: number;
  type: LiveViewEventTypeValue;
  at: string;
  scenario_key: string | null;
  payload: Record<string, unknown>;
}

export interface LiveRunEventsResponse {
  events: LiveEventItem[];
  cursor: string;
  has_more: boolean;
}

export interface LiveToolCall {
  id: string;
  name: string;
  status: LiveToolCallStatusValue;
  latency_ms: number | null;
  args_preview: string;
  result_preview: string;
}

export interface LiveTurnPayload {
  scenario_key: string;
  turn: number;
  role: LiveTurnRoleValue;
  participant: string;
  start_ms: number;
  end_ms: number | null;
  text: string;
  truncated: boolean;
  interrupted: boolean;
  tool_calls: LiveToolCall[];
  handoff: { from: string; to: string } | null;
}

export interface LiveTrialSubgoal {
  name: string;
  passed: boolean;
  result: string;
  reason: string | null;
  judged: boolean;
}

export interface LiveTrialEval {
  id: string;
  name: string;
  kind: string;
  score: number | null;
  passed: boolean | null;
  reason: string | null;
  status: string;
  required: boolean;
}

export interface LiveTrialRecording {
  combined_url: string | null;
  stereo_url: string | null;
  customer_url: string | null;
  assistant_url: string | null;
  duration_ms: number | null;
}

export interface LiveTrialEvidenceResponse {
  turns: LiveTurnPayload[];
  subgoals: LiveTrialSubgoal[];
  evals: LiveTrialEval[];
  recording: LiveTrialRecording | null;
  listen: {
    available: boolean;
    url: string | null;
    reason?: LiveListenUnavailableReasonValue | null;
  };
  final: boolean;
}

export interface RunSubmitConfirmed {
  environment_id: string;
  job_id: string;
  run_id: string;
  run_test_id: string;
  test_execution_id: string;
  scenario_count: number;
  trials: number;
  total_calls: number;
  state: string;
  stage: string;
  versions: Record<string, unknown>;
  warnings: unknown[];
  selection: unknown;
}

// The unconfirmed 202 is the full created-run body plus code and idempotency_key.
export interface RunSubmitUnconfirmed extends RunSubmitConfirmed {
  code: typeof RunSubmitOutcomeCode.RUN_SUBMIT_UNCONFIRMED;
  idempotency_key: string;
}

export interface RunNotCreatedError {
  code: typeof RunSubmitOutcomeCode.RUN_NOT_CREATED;
  detail: string;
}

export interface RunByIdempotencyKeyResponse {
  run_test_id: string;
  test_execution_id: string;
  status: LiveRunStatusValue;
}

export interface RunResumePlanResponse {
  unfinished: {
    scenario_key?: string;
    scenario_name: string;
    trial_index: number;
  }[];
  finished_count: number;
  external_action_tools: string[];
}

export interface RunCostActionRow {
  action: string;
  quantity: number;
  unit: string;
  rate: number;
  credits: number;
  share: number;
}

export interface RunCostNotInTotalRow {
  item: string;
  status: RunCostNotInTotalStatusValue;
  amount: number | null;
  currency: string | null;
}

export interface RunCostHistoryRow {
  at: string;
  event: string;
  credits: number;
}

export interface RunCostResponse {
  credits_total: number;
  state: RunCostStateValue;
  final_reason: string | null;
  by_action: RunCostActionRow[];
  not_in_total: RunCostNotInTotalRow[];
  history: RunCostHistoryRow[];
}

export interface RunGroupCreateResponse {
  group_id: string;
  runs: {
    environment_id: string;
    run_test_id: string | null;
    test_execution_id: string | null;
    status: RunGroupMemberStatusValue;
    error: { code: string; message: string } | null;
  }[];
}

export interface RunGroupMemberDetail {
  environment_id: string;
  environment_name: string;
  position: number;
  run_test_id: string | null;
  test_execution_id: string | null;
  status: LiveRunStatusValue | typeof RunGroupMemberStatus.FAILED;
  counts: LiveRunCounts | null;
  error: { code: string; message: string } | null;
}

export interface RunGroupDetailResponse {
  group_id: string;
  created_at: string;
  member_count: number;
  members: RunGroupMemberDetail[];
}

export interface RunShareResponse {
  token: string;
  url: string;
  expires_at: string | null;
  created_at: string;
}

export interface SharedRunReportResponse {
  test_execution_id: string;
  environment_name: string;
  ordinal: number;
  status: LiveRunStatusValue;
  started_at: string;
  ended_at: string | null;
  versions: {
    agent_label: string;
    environment_label: string;
    suite_label: string;
  };
  counts: LiveRunCounts;
  critical: LiveRunCriticalCounts;
  stops: LiveRunStop[];
  trials: LiveTrialRow[];
  shared_at: string;
  expires_at: string | null;
}

export interface RunPlanReadinessLine {
  check: string;
  status: ReadinessLineStatusValue;
  detail: string;
}

export interface RunPlanBlocker {
  code: string;
  field: string;
  message: string;
  fix: string;
}

export interface RunPlanExtendedResponse {
  conversations: number;
  readiness_lines: RunPlanReadinessLine[];
  blockers: RunPlanBlocker[];
  [key: string]: unknown;
}

export const LIVE_VIEW_PATHS = {
  capabilities: '/api/capabilities/',
  run: (environmentId: string) => `/simulate/api/harness-environments/${environmentId}/run/`,
  runPlan: (environmentId: string) => `/simulate/api/harness-environments/${environmentId}/run-plan/`,
  runByIdempotencyKey: (environmentId: string) =>
    `/simulate/api/harness-environments/${environmentId}/runs/by-idempotency-key/`,
  liveSnapshot: (executionId: string) => `/simulate/v3/test-executions/${executionId}/live/`,
  liveEvents: (executionId: string) => `/simulate/v3/test-executions/${executionId}/live/events/`,
  liveTrial: (executionId: string, callExecutionId: string) =>
    `/simulate/v3/test-executions/${executionId}/live/trials/${callExecutionId}/`,
  callsV3: (executionId: string) => `/simulate/v3/test-executions/${executionId}/calls/`,
  cancel: (executionId: string) => `/simulate/test-executions/${executionId}/cancel/`,
  rerunCalls: (executionId: string) => `/simulate/test-executions/${executionId}/rerun-calls/`,
  resumePlan: (executionId: string) => `/simulate/v3/test-executions/${executionId}/resume-plan/`,
  cost: (executionId: string) => `/simulate/v3/test-executions/${executionId}/cost/`,
  share: (executionId: string) => `/simulate/v3/test-executions/${executionId}/share/`,
  sharedRun: (token: string) => `/simulate/v3/shared-runs/${token}/`,
  runGroups: '/simulate/api/run-groups/',
  runGroupDetail: (groupId: string) => `/simulate/api/run-groups/${groupId}/`,
  liveWs: (executionId: string) => `/ws/simulate/runs/${executionId}/`,
} as const;

export function environmentPageUrl(environmentId: string): string {
  return `/dashboard/simulate/environments/${environmentId}`;
}

export function runDetailPageUrl(
  environmentId: string,
  runTestId: string,
  executionId: string,
): string {
  return `/dashboard/simulate/environments/${environmentId}/runs/${runTestId}/${executionId}`;
}

// Copy pinned from StopRunControl.jsx, runs/runStop.js, runs/runs.constants.js, and api_contracts/harness/live-view.md.
export const LIVE_VIEW_COPY = {
  runSimulation: 'Run simulation',
  runHere: 'Run here',
  runInMoreEnvironments: 'Run in more environments',
  pickAtLeastOne: 'Pick at least one',
  runScenariosButton: (count: number) => new RegExp(`^Run\\s+${count}\\s+scenarios?$`, 'i'),
  saveAndRecheck: 'Save and re-check',
  stopButton: 'Stop simulation',
  stopDialogTitle: 'Stop this run?',
  stopConfirmAction: 'Stop run',
  chipRunning: 'Running',
  chipPaused: 'Paused',
  chipFinishing: 'Finishing',
  chipRunningOrFinishing: /^(Running|Finishing)$/i,
  chipPausedOrRunning: /^(Paused|Running)$/i,
  chipCompleted: 'Completed',
  chipStopRequested: 'Stop requested',
  chipStopped: 'Stopped',
  chipStopUnconfirmed: 'Stop not confirmed',
  chipCleanupFailed: 'Cleanup failed',
  vapiStopRequestedLine: /Stop requested:\s*waiting for Vapi/i,
  stopNotConfirmedLine: /Stop not confirmed/i,
  sandboxWaitingLine: /Waiting for the sandbox to be verified gone/i,
  sandboxStoppedLine: /Stopped:\s*cleanup finished|sandbox verified gone/i,
  cleanupFailedLine: /Cleanup failed:\s*the stop wasn't confirmed|cleanup failed/i,
  endpointCantBeConfirmedLine: /can't be confirmed/i,
  endpointOwnUrlLine: /This agent runs at its own URL, so we can't see it stop\./i,
  providerPauseBanner: /Paused\s*[—-]\s*Vapi returned 429.*(?:Retrying in [1-9]\d*\s*s|Retrying now…).*queued calls hold.*Not counted against the agent/i,
  stalledLine: /No heartbeat for \d+\s*s\s*[—-]\s*the run may be stalled/i,
  backToRunningCall: 'Back to the running call',
  showTranscript: 'Show transcript',
  listenLive: 'Listen live',
  playsWhenCallEnds: 'Plays when the call ends',
  creditsProvisional: /credits?\s*·\s*provisional/i,
  creditsAnyState: /credits?\s*·\s*(provisional|final)/i,
  runGroupRegion: 'Run group',
  runGroupBarTitle: (count: number) => new RegExp(`Run group\\s*·\\s*${count}\\s*environments?`, 'i'),
  runAgain: 'Run again',
  retryInterruptedMenuItem: (count: number) => new RegExp(`Retry\\s+${count}\\s+interrupted`, 'i'),
  retryRestartFromSeed: /These restart from their seed\./i,
  retryFinishedNotCharged: /(?:isn't|aren't) charged again\./i,
  flagOne: '1 flag',
  nextFlag: 'Next flag',
  failedHere: 'Failed here',
  errorsOnly: 'Errors only',
  moments: 'Moments',
  noRunCreated: /No run created/i,
  nothingWasCharged: /Nothing was charged\./i,
  tryAgain: 'Try again',
  couldntConfirmStarted: /Couldn't confirm the run started/i,
  findSubmittedRun: 'Find submitted run',
  share: 'Share',
  createShareLink: 'Create share link',
  revokeShareLink: 'Revoke link',
  sharedRunNotFound: 'Shared run report not found',
  runEpoch: 'Run Epoch',
  epochBarReproduce: /Epoch for .+step 1,\s*reproduce on today's agent/i,
  viewEpochProgress: 'View epoch progress',
} as const;

export function liveViewExecutionMode(): LiveViewExecutionModeValue {
  return process.env.LIVE_VIEW_E2E_MODE === LiveViewExecutionMode.MOCK
    ? LiveViewExecutionMode.MOCK
    : LiveViewExecutionMode.STACK;
}

export async function configureLiveViewViewport(page: Page): Promise<void> {
  await page.setViewportSize(LIVE_VIEW_VIEWPORT);
}

/**
 * Captures a 1400x875 PNG screenshot for UI review and test report attachment.
 * Writes to LIVE_VIEW_SCREENSHOT_DIR when set so Gate G4 collects visual evidence.
 */
export async function captureUiReviewScreenshot(
  page: Page,
  testInfo: TestInfo,
  stateLabel: string,
): Promise<Buffer> {
  await configureLiveViewViewport(page);
  const safeLabel = stateLabel.replace(/[^a-z0-9_-]+/gi, '-').toLowerCase();
  const screenshotBuffer = await page.screenshot({ fullPage: false });
  await testInfo.attach(`ui-review-${safeLabel}`, {
    body: screenshotBuffer,
    contentType: 'image/png',
  });
  const outputDirectory = process.env.LIVE_VIEW_SCREENSHOT_DIR;
  if (outputDirectory) {
    mkdirSync(outputDirectory, { recursive: true });
    const specSlug = testInfo.file.split('/').pop()?.replace(/\.spec\.ts$/, '') ?? 'live-view';
    writeFileSync(join(outputDirectory, `${specSlug}--${safeLabel}.png`), screenshotBuffer);
  }
  return screenshotBuffer;
}

/**
 * Verifies the two normative counts invariants from api_contracts/harness/live-view.md:
 *   1) done == passed + failed + not_scored
 *   2) total == queued + running + grading + done + interrupted + not_started
 */
export function assertLiveCountsInvariant(counts: LiveRunCounts, sampleLabel = 'snapshot'): void {
  validateLiveCountsInvariant(counts, sampleLabel);
}

/** Verifies counts, critical counts, and receipt/state invariants on a LiveRunSnapshot. */
export function assertSnapshotInvariants(snapshot: LiveRunSnapshot, sampleLabel = 'snapshot'): void {
  validateSnapshotInvariants(snapshot, sampleLabel);
}

/**
 * Verifies listen/LiveKit capability tokens and URLs are never leaked into events,
 * logs, or public share payloads (T17).
 */
export function assertNoListenUrlLeaked(
  payload: unknown,
  label = 'payload',
  forbiddenSentinels: string[] = [],
): void {
  validateNoListenUrlLeaked(payload, label, forbiddenSentinels);
}

/** Verifies Cost drawer payload actuals: by_action credits sum to credits_total. */
export function assertCostSumsToTotal(costPayload: RunCostResponse): void {
  const validStates = new Set<string>(Object.values(RunCostState));
  expect(validStates.has(costPayload.state)).toBe(true);
  const actionCreditsSum = costPayload.by_action.reduce((sum, row) => sum + row.credits, 0);
  expect(Math.abs(actionCreditsSum - costPayload.credits_total)).toBeLessThanOrEqual(0.01);
}

export interface SnapshotSampleMonitor {
  samples: LiveRunSnapshot[];
  failures: Error[];
  flush: () => Promise<void>;
  assertClean: (options?: { minSamples?: number }) => Promise<LiveRunSnapshot[]>;
  dispose: () => void;
}

/**
 * Observes every 200 GET /live/ response in the browser, separates response-decoding
 * teardown from invariant assertions, and fails loudly on any violation or missing samples.
 */
export function attachSnapshotSampleMonitor(page: Page, executionId: string): SnapshotSampleMonitor {
  const expectedPath = LIVE_VIEW_PATHS.liveSnapshot(executionId);
  const controller = createSnapshotMonitorController(expectedPath);
  const onResponse = (response: Response) => {
    controller.handleResponse(response);
  };
  page.on('response', onResponse);
  return {
    samples: controller.samples,
    failures: controller.failures,
    flush: controller.flush,
    assertClean: controller.assertClean,
    dispose: () => page.off('response', onResponse),
  };
}

export interface BlockedWebSocketHandle {
  getBlockedAttempts: () => number;
}

/** Blocks the live-view WebSocket route so the UI must fall back to 3 s snapshot polling (T7). */
export async function blockLiveViewWebSocket(
  page: Page,
  executionId: string,
): Promise<BlockedWebSocketHandle> {
  const wsPath = LIVE_VIEW_PATHS.liveWs(executionId);
  let blockedAttempts = 0;
  await page.routeWebSocket(new RegExp(`${wsPath.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}`), (websocket) => {
    blockedAttempts += 1;
    websocket.close({ code: 1006, reason: 'Blocked for polling fallback verification' });
  });
  return {
    getBlockedAttempts: () => blockedAttempts,
  };
}

/**
 * Opens a fresh tab with auth init storage stripped so public share routes
 * execute genuinely logged out without spawning a raw browser context.
 */
export async function openLoggedOutTab(context: BrowserContext): Promise<Page> {
  const publicPage = await context.newPage();
  await publicPage.addInitScript(() => {
    localStorage.removeItem('accessToken');
    localStorage.removeItem('refreshToken');
    localStorage.removeItem('rememberMe');
    sessionStorage.removeItem('organizationId');
    sessionStorage.removeItem('workspaceId');
  });
  await configureLiveViewViewport(publicPage);
  return publicPage;
}

export interface FakeGuestRunHandle {
  jobId: string;
  script: FakeGuestScriptName;
  process: ChildProcess;
  waitForExit: () => Promise<{ code: number | null; stdout: string; stderr: string }>;
  stopProcess: () => void;
}

export interface TriggerFakeGuestOptions {
  jobId: string;
  script: FakeGuestScriptName;
  speed?: number;
  baseUrl?: string;
  cancelTimeoutSeconds?: number;
  autoProvision?: boolean;
  preTerminalDelaySeconds?: number;
  postCancelDelaySeconds?: number;
  listenUrlOverride?: string;
}

/**
 * Launches `python manage.py simulate_fake_guest` inside the E2E backend container
 * for full-stack runs under HARNESS_GUEST_DRIVER=fake.
 */
function localBackendEnv(): Record<string, string> {
  const backendDir = process.env.LIVE_VIEW_BACKEND_DIR ?? '';
  const extraPythonPath = process.env.LIVE_VIEW_BACKEND_PYTHONPATH ?? '';
  const pythonPath = [backendDir, extraPythonPath, process.env.PYTHONPATH ?? '']
    .filter(Boolean)
    .join(':');
  return {
    ...(process.env as Record<string, string>),
    PYTHONPATH: pythonPath,
    DJANGO_SETTINGS_MODULE: process.env.LIVE_VIEW_DJANGO_SETTINGS ?? 'tfc.settings.settings',
    HARNESS_GUEST_DRIVER: 'fake',
    ALLOW_FAKE_HARNESS_GUEST: 'True',
    LITELLM_MODE: 'PRODUCTION',
  };
}

export function triggerFakeGuestRun(options: TriggerFakeGuestOptions): FakeGuestRunHandle {
  const speed = options.speed ?? 4;
  const localPython = process.env.LIVE_VIEW_BACKEND_PYTHON;
  const backendDir = process.env.LIVE_VIEW_BACKEND_DIR;
  const baseUrl =
    options.baseUrl ??
    (localPython ? E2E.apiUrl : '${HARNESS_FAKE_GUEST_BASE_URL:-http://127.0.0.1:8000}');
  const manageArgs = [
    'manage.py',
    'simulate_fake_guest',
    '--job',
    options.jobId,
    '--script',
    options.script,
    '--speed',
    String(speed),
    '--base-url',
    baseUrl,
    ...(options.cancelTimeoutSeconds !== undefined
      ? ['--cancel-timeout', String(options.cancelTimeoutSeconds)]
      : []),
    ...(options.autoProvision ? ['--auto-provision'] : []),
  ];

  const seedScriptPath = fileURLToPath(new URL('./live_view_seed.py', import.meta.url));
  const replayOptions = JSON.stringify({
    action: 'replay_job',
    job_id: options.jobId,
    script: options.script,
    speed,
    base_url: baseUrl,
    cancel_timeout_s: options.cancelTimeoutSeconds ?? 60,
    auto_provision: options.autoProvision ?? true,
    ...(options.preTerminalDelaySeconds ? { pre_terminal_delay_s: options.preTerminalDelaySeconds } : {}),
    ...(options.postCancelDelaySeconds ? { post_cancel_delay_s: options.postCancelDelaySeconds } : {}),
    ...(options.listenUrlOverride ? { listen_url_override: options.listenUrlOverride } : {}),
  });
  const child = localPython
    ? spawn(localPython, [seedScriptPath], {
        cwd: backendDir || undefined,
        env: { ...localBackendEnv(), LIVE_VIEW_SEED_OPTIONS: replayOptions },
        stdio: ['ignore', 'pipe', 'pipe'],
      })
    : spawn(
        'docker',
        [
          'exec',
          '-e',
          'HARNESS_GUEST_DRIVER=fake',
          '-e',
          'ALLOW_FAKE_HARNESS_GUEST=True',
          resolveBackendContainer(),
          'sh',
          '-c',
          `cd /app/backend && PYTHONPATH=/app/backend python ${manageArgs.join(' ')}`,
        ],
        { stdio: ['ignore', 'pipe', 'pipe'] },
      );

  let stdout = '';
  let stderr = '';
  child.stdout.on('data', (chunk: Buffer) => {
    stdout += chunk.toString('utf8');
  });
  child.stderr.on('data', (chunk: Buffer) => {
    stderr += chunk.toString('utf8');
  });

  const exitPromise = new Promise<{ code: number | null; stdout: string; stderr: string }>((resolve) => {
    child.on('close', (code) => resolve({ code, stdout, stderr }));
  });

  return {
    jobId: options.jobId,
    script: options.script,
    process: child,
    waitForExit: () => exitPromise,
    stopProcess: () => {
      if (!child.killed) child.kill('SIGTERM');
    },
  };
}

export interface SeededFakeGuestEnvironment {
  environmentId: string;
  environmentName: string;
  agentDefinitionId: string;
  agentVersionId: string;
  environmentVersionId: string;
  suiteVersionId: string;
  scenarioKeys: string[];
  scenarioNames: string[];
  script: FakeGuestScriptName;
  jobId?: string;
  runTestId?: string;
  testExecutionId?: string;
  fixRunId?: string;
  epochUrl?: string;
  projectId?: string;
  clusterId?: string;
  issueTitle?: string;
  issueJobId?: string;
  draftedCaseIds?: string[];
}

function runLiveViewSeedScript(envOverrides: Record<string, string>): unknown {
  const scriptPath = fileURLToPath(new URL('./live_view_seed.py', import.meta.url));
  const localPython = process.env.LIVE_VIEW_BACKEND_PYTHON;
  if (localPython) {
    const stdout = execFileSync(localPython, [scriptPath], {
      cwd: process.env.LIVE_VIEW_BACKEND_DIR || undefined,
      env: { ...localBackendEnv(), ...envOverrides },
      encoding: 'utf-8',
    });
    const lastLine = stdout.trim().split('\n').pop() ?? '';
    return JSON.parse(lastLine);
  }
  const suffix = envOverrides.SEED_SUFFIX || seedSuffix();
  return runSeedScript(
    resolveBackendContainer(),
    scriptPath,
    `live-view-seed-${suffix}.py`,
    envOverrides,
  );
}

/**
 * Seeds a real versioned harness environment configured for the given fake-guest script,
 * with real scenarios, MinIO authoring archive, backfill versions, and proofs.
 */
export function seedLiveViewEnvironment(options: {
  organizationId: string;
  workspaceId: string;
  script: FakeGuestScriptName;
  speed?: number;
  name?: string;
  scenarioCount?: number;
  multiAgent?: boolean;
  externalActionTools?: string[];
  blockerCode?: string;
  agentDefinitionId?: string;
  createRun?: boolean;
  preReplay?: boolean;
  epochIssueId?: string;
  epochReviewIssueId?: string;
  unproved?: boolean;
  preTerminalDelaySeconds?: number;
  postCancelDelaySeconds?: number;
  listenUrlSentinel?: string;
  dispatchFaults?: Array<'refuse' | 'timeout'>;
  trialActiveDelaySeconds?: number;
  trialActiveDelayRef?: number;
  trialGradingDelaySeconds?: number;
  trialGradingDelayRef?: number;
  emitUsageReport?: boolean;
  seedPricing?: boolean;
  connectorOverride?: string;
  modalityOverride?: 'voice' | 'text';
  sourceKindOverride?: string;
  providerOverride?: string;
  refunds?: number;
  lookups?: number;
  certified?: boolean;
}): SeededFakeGuestEnvironment {
  const suffix = seedSuffix();
  const payload: Record<string, unknown> = {
    action: 'seed_script_environment',
    script: options.script,
    speed: options.speed ?? 4,
    ...(options.name ? { name: options.name } : {}),
    ...(options.scenarioCount !== undefined ? { scenario_count: options.scenarioCount } : {}),
    ...(options.multiAgent !== undefined ? { multi_agent: options.multiAgent } : {}),
    ...(options.externalActionTools ? { external_action_tools: options.externalActionTools } : {}),
    ...(options.blockerCode ? { blocker_code: options.blockerCode } : {}),
    ...(options.agentDefinitionId ? { agent_definition_id: options.agentDefinitionId } : {}),
    ...(options.createRun ? { create_run: true } : {}),
    ...(options.preReplay ? { pre_replay: true } : {}),
    ...(options.epochIssueId ? { epoch_issue_id: options.epochIssueId } : {}),
    ...(options.epochReviewIssueId ? { epoch_review_issue_id: options.epochReviewIssueId } : {}),
    ...(options.unproved ? { unproved: true } : {}),
    ...(options.preTerminalDelaySeconds
      ? { pre_terminal_delay_s: options.preTerminalDelaySeconds }
      : {}),
    ...(options.postCancelDelaySeconds
      ? { post_cancel_delay_s: options.postCancelDelaySeconds }
      : {}),
    ...(options.listenUrlSentinel ? { listen_url_sentinel: options.listenUrlSentinel } : {}),
    ...(options.dispatchFaults ? { dispatch_faults: options.dispatchFaults } : {}),
    ...(options.trialActiveDelaySeconds
      ? { trial_active_delay_s: options.trialActiveDelaySeconds }
      : {}),
    ...(options.trialActiveDelayRef !== undefined
      ? { trial_active_delay_ref: options.trialActiveDelayRef }
      : {}),
    ...(options.trialGradingDelaySeconds
      ? { trial_grading_delay_s: options.trialGradingDelaySeconds }
      : {}),
    ...(options.trialGradingDelayRef !== undefined
      ? { trial_grading_delay_ref: options.trialGradingDelayRef }
      : {}),
    ...(options.emitUsageReport ? { emit_usage_report: true } : {}),
    ...(options.seedPricing ? { seed_pricing: true } : {}),
    ...(options.connectorOverride ? { connector_override: options.connectorOverride } : {}),
    ...(options.modalityOverride ? { modality_override: options.modalityOverride } : {}),
    ...(options.sourceKindOverride ? { source_kind_override: options.sourceKindOverride } : {}),
    ...(options.providerOverride ? { provider_override: options.providerOverride } : {}),
  };
  const seeded = runLiveViewSeedScript({
    SEED_ORG_ID: options.organizationId,
    SEED_WORKSPACE_ID: options.workspaceId,
    SEED_SUFFIX: suffix,
    LIVE_VIEW_SEED_OPTIONS: JSON.stringify(payload),
  }) as Omit<SeededFakeGuestEnvironment, 'script'>;
  return { ...seeded, script: options.script };
}

/** Updates the fake-guest script bound to a job (used before resuming a stopped run in E2E-6). */
export function updateFakeGuestJobScript(
  jobId: string,
  script: FakeGuestScriptName,
  speed = 4,
): void {
  runLiveViewSeedScript({
    SEED_SUFFIX: seedSuffix(),
    LIVE_VIEW_SEED_OPTIONS: JSON.stringify({
      action: 'update_job_script',
      job_id: jobId,
      script,
      speed,
    }),
  });
}

/** Disables or re-enables simulate.liveView on the real E2E backend for one organization. */
/** Marks external-action tools on a run job's capability snapshot for Retry confirmation (E2E-6). */
export function setJobExternalActionTools(jobId: string, tools: string[]): void {
  runLiveViewSeedScript({
    SEED_SUFFIX: seedSuffix(),
    LIVE_VIEW_SEED_OPTIONS: JSON.stringify({
      action: 'set_job_external_tools',
      job_id: jobId,
      tools,
    }),
  });
}

export interface LiveViewFlagToggleResult {
  organizationId: string;
  disabled: boolean;
  globalDisabled: boolean;
  liveViewFlagUnpatched: boolean;
  settingsEnabled: boolean;
  effectiveAllowed: boolean;
}

export function setOrgLiveViewDisabled(
  organizationId: string,
  disabled: boolean,
  options?: { globalDisabled?: boolean },
): LiveViewFlagToggleResult {
  const seedOptions: Record<string, unknown> = {
    action: 'set_org_live_view_disabled',
    organization_id: organizationId,
    disabled,
  };
  if (options?.globalDisabled !== undefined) {
    seedOptions.global_disabled = options.globalDisabled;
  }
  return runLiveViewSeedScript({
    SEED_SUFFIX: seedSuffix(),
    LIVE_VIEW_SEED_OPTIONS: JSON.stringify(seedOptions),
  }) as LiveViewFlagToggleResult;
}

export function setOrgLiveViewEnabled(
  organizationId: string,
  enabled: boolean,
): LiveViewFlagToggleResult {
  return runLiveViewSeedScript({
    SEED_SUFFIX: seedSuffix(),
    LIVE_VIEW_SEED_OPTIONS: JSON.stringify({
      action: 'set_org_live_view_enabled',
      organization_id: organizationId,
      enabled,
    }),
  }) as LiveViewFlagToggleResult;
}

/** Counts real child HostedHarnessJob and TestExecution rows for an environment (E2E-11). */
export function countEnvironmentRuns(environmentId: string): {
  environmentId: string;
  jobs: number;
  executions: number;
  attempts: number;
  receipts: number;
  calls: number;
} {
  return runLiveViewSeedScript({
    SEED_SUFFIX: seedSuffix(),
    LIVE_VIEW_SEED_OPTIONS: JSON.stringify({
      action: 'count_env_runs',
      environment_id: environmentId,
    }),
  }) as {
    environmentId: string;
    jobs: number;
    executions: number;
    attempts: number;
    receipts: number;
    calls: number;
  };
}

/** Advances the newest draft AgentVersion preflight state after a Run Plan blocker fix (E2E-5). */
export function settleBlockerPreflight(
  environmentId: string,
  preflightStatus: 'failed' | 'passed',
  nextBlockerCode?: string,
): { environmentId: string; agentVersionId: string; preflightStatus: string } {
  return runLiveViewSeedScript({
    SEED_SUFFIX: seedSuffix(),
    LIVE_VIEW_SEED_OPTIONS: JSON.stringify({
      action: 'settle_blocker_preflight',
      environment_id: environmentId,
      preflight_status: preflightStatus,
      ...(nextBlockerCode ? { next_blocker_code: nextBlockerCode } : {}),
    }),
  }) as { environmentId: string; agentVersionId: string; preflightStatus: string };
}

export interface T17LeakInspectionResult {
  persistedEventsCount: number;
  leakedEventIds: string[];
  eventFindings: string[];
  logFileChecked: boolean;
  logBytes: number;
  logLeaks: number;
  logFindings: string[];
  backendLogPath: string;
  workerLogChecked: boolean;
  workerLogBytes: number;
  workerLogLeaks: number;
  workerLogFindings: string[];
  workerLogPath: string | null;
  anonymousStatus: number;
  anonymousContainsSentinel: boolean;
  crossOrgStatus: number;
  crossOrgContainsSentinel: boolean;
}

export interface HostedRunReceiptRecord {
  id: string;
  attemptId: string;
  attemptNumber: number;
  scenarioKey: string;
  executionKey: string;
  callExecutionId: string | null;
  digest: string;
  status: string;
  createdAt: string;
}

export interface HostedRunUsageRecord {
  id: string;
  attemptId: string;
  attemptNumber: number;
  executionKey: string;
  action: string;
  amount: number;
  occurredAt: string;
}

/** Reads persisted HostedHarnessReceipt rows and usage report records for a hosted run job (E2E-6). */
export function inspectRunReceipts(jobId: string): {
  jobId: string;
  receipts: HostedRunReceiptRecord[];
  usageRecords: HostedRunUsageRecord[];
} {
  return runLiveViewSeedScript({
    SEED_SUFFIX: seedSuffix(),
    LIVE_VIEW_SEED_OPTIONS: JSON.stringify({
      action: 'inspect_run_receipts',
      job_id: jobId,
    }),
  }) as {
    jobId: string;
    receipts: HostedRunReceiptRecord[];
    usageRecords: HostedRunUsageRecord[];
  };
}

/**
 * Waits for the terminal Results table to finish loading ("Loading calls…" gone,
 * table visible, optional Expand all + expected scenario keys rendered) before
 * taking terminal screenshots or ending a spec.
 */
export async function waitForTerminalResultsLoaded(
  page: Page,
  options: {
    expectedScenarioNames?: string[];
    expandAll?: boolean;
  } = {},
): Promise<void> {
  const { expectedScenarioNames = [], expandAll = expectedScenarioNames.length > 0 } = options;
  await expect(page.getByText(/Loading calls/i)).toHaveCount(0, {
    timeout: UI_READY_TIMEOUT_MS,
  });
  const resultsTable = page.getByRole('table').first();
  await expect(resultsTable).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
  await expect
    .poll(async () => resultsTable.locator('tbody tr').count(), {
      timeout: UI_READY_TIMEOUT_MS,
    })
    .toBeGreaterThanOrEqual(1);

  if (expandAll) {
    const expandAllSwitch = page.getByRole('checkbox', { name: /Expand all/i });
    if ((await expandAllSwitch.count()) > 0 && !(await expandAllSwitch.first().isChecked())) {
      await page.getByText(/^Expand all$/i).first().click({ timeout: UI_READY_TIMEOUT_MS });
    }
  }
  for (const scenarioName of expectedScenarioNames) {
    await expect(resultsTable.getByText(scenarioName, { exact: false }).first()).toBeVisible({
      timeout: UI_READY_TIMEOUT_MS,
    });
  }
}

/**
 * Waits for the Live View Sub-goals and Evals right pane to finish loading
 * (no skeleton placeholders or error banner remaining) before capturing screenshots.
 */
export async function waitForLiveRightPaneLoaded(page: Page): Promise<void> {
  const rightPane = page.getByTestId('live-right-pane');
  await expect(rightPane).toBeVisible({ timeout: UI_READY_TIMEOUT_MS });
  await expect(page.getByTestId('live-right-pane-loading')).toHaveCount(0, {
    timeout: UI_READY_TIMEOUT_MS,
  });
  await expect(page.getByTestId('live-right-pane-error')).toHaveCount(0, {
    timeout: UI_READY_TIMEOUT_MS,
  });
  await expect(rightPane.locator('.MuiSkeleton-root')).toHaveCount(0, {
    timeout: UI_READY_TIMEOUT_MS,
  });
}

function resolveDistributedWorkerContainer(backendContainer: string): string | null {
  try {
    const project = execFileSync(
      'docker',
      ['inspect', '--format', '{{index .Config.Labels "com.docker.compose.project"}}', backendContainer],
      { encoding: 'utf-8' },
    ).trim();
    if (!project) return null;
    const rows = execFileSync(
      'docker',
      [
        'ps',
        '--filter',
        `label=com.docker.compose.project=${project}`,
        '--filter',
        'label=com.docker.compose.service=worker',
        '--format',
        '{{.Names}}',
      ],
      { encoding: 'utf-8' },
    )
      .trim()
      .split('\n')
      .map((line) => line.trim())
      .filter(Boolean);
    return rows.length === 1 ? rows[0] : null;
  } catch {
    return null;
  }
}

function stageDistributedWorkerLogInBackend(
  workerContainer: string,
  backendContainer: string,
  workerLogPath: string,
  coverageHints: string[],
  requireWorkerLog: boolean,
): string {
  const deadline = Date.now() + (requireWorkerLog ? 5_000 : 0);
  let workerLogContent = '';
  let lastError: unknown = null;
  while (true) {
    try {
      workerLogContent = execFileSync('docker', ['exec', workerContainer, 'cat', workerLogPath], {
        encoding: 'utf-8',
        maxBuffer: 32 * 1024 * 1024,
      });
      lastError = null;
      if (
        workerLogContent.length > 0 &&
        (!requireWorkerLog ||
          coverageHints.length === 0 ||
          coverageHints.some((token) => workerLogContent.includes(token)))
      ) {
        break;
      }
    } catch (err) {
      lastError = err;
    }
    if (Date.now() >= deadline) break;
    execFileSync('sleep', ['0.15']);
  }
  if (lastError && workerLogContent.length === 0) {
    if (requireWorkerLog) {
      throw new Error(
        `T17 audit failed: could not read distributed worker log ${workerLogPath} from container ${workerContainer}`,
      );
    }
    return '';
  }
  const stagedPath = `/tmp/e2e-distributed-worker-${seedSuffix()}.log`;
  execFileSync('docker', ['exec', '-i', backendContainer, 'sh', '-c', `cat > "${stagedPath}"`], {
    input: workerLogContent,
    encoding: 'utf-8',
    maxBuffer: 32 * 1024 * 1024,
  });
  return stagedPath;
}

/** Verifies T17 across persisted events, per-run backend/worker logs, anonymous access, and cross-org access. */
export function inspectT17Leaks(options: {
  executionId: string;
  trialId: string;
  sentinel: string;
  baseUrl?: string;
  backendLogPath?: string;
  workerLogPath?: string;
  requireWorkerLog?: boolean;
}): T17LeakInspectionResult {
  const isLocalBackend = Boolean(process.env.LIVE_VIEW_BACKEND_PYTHON);
  const backendLogPath =
    options.backendLogPath ??
    process.env.LIVE_VIEW_BACKEND_LOG_PATH ??
    (isLocalBackend ? '' : '/tmp/futureagi-e2e-backend.log');
  let workerLogPath =
    options.workerLogPath ??
    process.env.LIVE_VIEW_WORKER_LOG_PATH ??
    (isLocalBackend ? '' : '/tmp/futureagi-e2e-worker.log');
  const requireWorkerLog = options.requireWorkerLog ?? false;

  let stagedWorkerLogPath = '';
  let backendContainerForCleanup = '';
  if (!isLocalBackend && workerLogPath) {
    const backendContainer = resolveBackendContainer();
    const workerContainer = resolveDistributedWorkerContainer(backendContainer);
    if (workerContainer) {
      stagedWorkerLogPath = stageDistributedWorkerLogInBackend(
        workerContainer,
        backendContainer,
        workerLogPath,
        [options.executionId, options.trialId].filter(Boolean),
        requireWorkerLog,
      );
      workerLogPath = stagedWorkerLogPath;
      backendContainerForCleanup = backendContainer;
    }
  }

  try {
    return runLiveViewSeedScript({
      SEED_SUFFIX: seedSuffix(),
      LIVE_VIEW_SEED_OPTIONS: JSON.stringify({
        action: 'inspect_t17_leaks',
        execution_id: options.executionId,
        trial_id: options.trialId,
        sentinel: options.sentinel,
        base_url: options.baseUrl ?? (isLocalBackend ? E2E.apiUrl : ''),
        backend_log_path: backendLogPath,
        worker_log_path: workerLogPath,
        require_worker_log: requireWorkerLog,
      }),
    }) as T17LeakInspectionResult;
  } finally {
    if (stagedWorkerLogPath && backendContainerForCleanup) {
      try {
        execFileSync('docker', ['exec', backendContainerForCleanup, 'rm', '-f', stagedWorkerLogPath]);
      } catch {
        // Best-effort cleanup of staged temp log copy.
      }
    }
  }
}

export interface LiveT17BrowserAuditResult {
  domBytes: number;
  consoleMessagesChecked: number;
  localStorageKeysChecked: number;
  sessionStorageKeysChecked: number;
  responsesChecked: number;
  authorizedTrialResponsesChecked: number;
  wsFramesChecked: number;
}

export interface LiveT17BrowserAuditHandle {
  assertNoBrowserLeaks: (label: string) => Promise<LiveT17BrowserAuditResult>;
  getCapturedCounts: () => {
    responses: number;
    authorizedTrialResponses: number;
    wsFrames: number;
  };
  dispose: () => void;
}

/**
 * Attaches live T17 browser listeners (console, textual HTTP response bodies,
 * and /ws/simulate/runs/ WebSocket frames) and audits live DOM (`page.content()`),
 * console, localStorage, sessionStorage, captured HTTP responses, and WS frames
 * while a call is actively live or on a public share page.
 */
export function attachLiveT17BrowserAudit(
  page: Page,
  options: {
    executionId: string;
    sentinel: string;
    allowAuthorizedTrialPath?: boolean;
  },
): LiveT17BrowserAuditHandle {
  const { executionId, sentinel, allowAuthorizedTrialPath = false } = options;
  const authorizedTrialPrefix = `/simulate/v3/test-executions/${executionId}/live/trials/`;
  const consoleMessages: string[] = [];
  const capturedResponses: Array<{
    url: string;
    pathname: string;
    contentType: string;
    cacheControl: string;
    bodyText: string;
  }> = [];
  const capturedWsFrames: Array<{
    url: string;
    pathname: string;
    payloadText: string;
  }> = [];
  const pendingReads = new Set<Promise<void>>();
  const wsCleanupCallbacks: Array<() => void> = [];
  let authorizedTrialResponsesSeen = 0;

  const onConsole = (message: { text: () => string }) => {
    consoleMessages.push(message.text());
  };

  const onResponse = (response: Response) => {
    const contentType = (response.headers()['content-type'] ?? '').toLowerCase();
    if (
      contentType.startsWith('image/') ||
      contentType.startsWith('font/') ||
      contentType.startsWith('audio/') ||
      contentType.startsWith('video/') ||
      contentType.includes('octet-stream') ||
      contentType.includes('wasm')
    ) {
      return;
    }
    let pathname = '';
    try {
      pathname = new URL(response.url()).pathname;
    } catch {
      return;
    }
    const readPromise = (async () => {
      try {
        const bodyText = await response.text();
        capturedResponses.push({
          url: response.url(),
          pathname,
          contentType,
          cacheControl: response.headers()['cache-control'] ?? '',
          bodyText,
        });
        if (allowAuthorizedTrialPath && pathname.startsWith(authorizedTrialPrefix)) {
          authorizedTrialResponsesSeen += 1;
        }
      } catch {
        // Ignore aborted responses during navigation/teardown.
      }
    })();
    pendingReads.add(readPromise);
    readPromise.finally(() => pendingReads.delete(readPromise));
  };

  const onWebSocket = (websocket: WebSocket) => {
    let pathname = '';
    try {
      pathname = new URL(websocket.url()).pathname;
    } catch {
      return;
    }
    if (!pathname.startsWith('/ws/simulate/runs/')) {
      return;
    }
    const onFrameReceived = (frame: { payload: string | Buffer }) => {
      const payloadText =
        typeof frame.payload === 'string' ? frame.payload : frame.payload.toString('utf8');
      capturedWsFrames.push({
        url: websocket.url(),
        pathname,
        payloadText,
      });
    };
    websocket.on('framereceived', onFrameReceived);
    wsCleanupCallbacks.push(() => {
      websocket.off('framereceived', onFrameReceived);
    });
  };

  page.on('console', onConsole);
  page.on('response', onResponse);
  page.on('websocket', onWebSocket);

  const assertNoBrowserLeaks = async (label: string): Promise<LiveT17BrowserAuditResult> => {
    while (pendingReads.size > 0) {
      await Promise.allSettled(Array.from(pendingReads));
    }

    const domHtml = await page.content();
    const storageSnapshot = await page.evaluate(() => {
      const readStorage = (storage: Storage): Array<[string, string]> => {
        const entries: Array<[string, string]> = [];
        for (let idx = 0; idx < storage.length; idx += 1) {
          const key = storage.key(idx);
          if (key !== null) {
            entries.push([key, storage.getItem(key) ?? '']);
          }
        }
        return entries;
      };
      return {
        localStorage: readStorage(window.localStorage),
        sessionStorage: readStorage(window.sessionStorage),
      };
    });

    return auditBrowserT17Capture(
      {
        domHtml,
        consoleMessages,
        localStorage: storageSnapshot.localStorage,
        sessionStorage: storageSnapshot.sessionStorage,
        responses: capturedResponses,
        wsFrames: capturedWsFrames,
      },
      {
        label,
        executionId,
        sentinel,
        allowAuthorizedTrialPath,
      },
    );
  };

  return {
    assertNoBrowserLeaks,
    getCapturedCounts: () => ({
      responses: capturedResponses.length,
      authorizedTrialResponses: authorizedTrialResponsesSeen,
      wsFrames: capturedWsFrames.length,
    }),
    dispose: () => {
      page.off('console', onConsole);
      page.off('response', onResponse);
      page.off('websocket', onWebSocket);
      for (const cleanup of wsCleanupCallbacks) {
        cleanup();
      }
      wsCleanupCallbacks.length = 0;
    },
  };
}

/** Reads the real baseline reproduce run + AgentFixRun created by Run Epoch from an issue (E2E-16). */
export function getIssueJobBaselineRun(issueJobId: string): {
  issueJobId: string;
  jobId: string | null;
  runTestId: string | null;
  testExecutionId: string | null;
  fixRunId: string | null;
  epochUrl: string | null;
} {
  return runLiveViewSeedScript({
    SEED_SUFFIX: seedSuffix(),
    LIVE_VIEW_SEED_OPTIONS: JSON.stringify({
      action: 'get_issue_job_baseline_run',
      issue_job_id: issueJobId,
    }),
  }) as {
    issueJobId: string;
    jobId: string | null;
    runTestId: string | null;
    testExecutionId: string | null;
    fixRunId: string | null;
    epochUrl: string | null;
  };
}

/**
 * Submits a real run via POST /simulate/api/harness-environments/{id}/run/ with
 * an Idempotency-Key header. Under HARNESS_GUEST_DRIVER=fake, the backend dispatches
 * the environment's configured fake_guest_script automatically.
 */
export async function submitEnvironmentRun(
  api: ApiClient,
  seeded: Pick<
    SeededFakeGuestEnvironment,
    'environmentId' | 'agentVersionId' | 'environmentVersionId' | 'suiteVersionId'
  >,
  options?: { trials?: number; idempotencyKey?: string },
): Promise<RunSubmitConfirmed> {
  const idempotencyKey = options?.idempotencyKey ?? `e2e-lv-run-${seedSuffix()}`;
  const response = await api.request<RunSubmitConfirmed>(
    'post',
    LIVE_VIEW_PATHS.run(seeded.environmentId),
    {
      headers: { 'Idempotency-Key': idempotencyKey },
      data: {
        trials: options?.trials ?? 1,
        agent_version_id: seeded.agentVersionId,
        environment_version_id: seeded.environmentVersionId,
        suite_version_id: seeded.suiteVersionId,
      },
    },
  );
  expect(response.status, `POST /run/ failed: ${JSON.stringify(response.body)}`).toBe(202);
  return response.body;
}

/** Polls GET /live/ via actor.api and asserts counts invariants on every poll. */
export async function pollLiveSnapshot(
  api: ApiClient,
  executionId: string,
  predicate: (snapshot: LiveRunSnapshot) => boolean,
  timeoutMs = LIVE_POLL_TIMEOUT_MS,
): Promise<LiveRunSnapshot> {
  let latest: LiveRunSnapshot | null = null;
  await expect
    .poll(
      async () => {
        const snapshot = await api.get<LiveRunSnapshot>(LIVE_VIEW_PATHS.liveSnapshot(executionId));
        assertSnapshotInvariants(snapshot, `api-poll-${executionId}`);
        latest = snapshot;
        return predicate(snapshot);
      },
      { timeout: timeoutMs, intervals: [500, 1_000, 2_000] },
    )
    .toBe(true);
  if (latest === null) {
    throw new Error(`pollLiveSnapshot(${executionId}): snapshot never resolved`);
  }
  return latest;
}

export interface MockLiveViewRouteState {
  liveViewAllowed?: boolean;
  environment?: Record<string, unknown>;
  runPlan?: RunPlanExtendedResponse | (() => RunPlanExtendedResponse);
  runSubmitHandler?: (route: Route) => Promise<void> | void;
  byIdempotencyKey?: RunByIdempotencyKeyResponse | null;
  snapshots?: LiveRunSnapshot[];
  events?: LiveEventItem[];
  trialEvidenceByCallId?: Record<string, LiveTrialEvidenceResponse>;
  defaultTrialEvidence?: LiveTrialEvidenceResponse;
  callsV3?: Record<string, unknown> | ((snapshot: LiveRunSnapshot) => Record<string, unknown>);
  cancelHandler?: (route: Route) => Promise<void> | void;
  rerunCallsHandler?: (route: Route) => Promise<void> | void;
  resumePlan?: RunResumePlanResponse;
  cost?: RunCostResponse;
  share?: RunShareResponse | null;
  sharedReport?: SharedRunReportResponse | null;
  runGroupCreate?: RunGroupCreateResponse;
  runGroupDetail?: RunGroupDetailResponse;
}

export interface InstalledLiveViewMockController {
  advanceSnapshot: () => LiveRunSnapshot;
  setSnapshotIndex: (index: number) => void;
  currentSnapshot: () => LiveRunSnapshot;
  counters: {
    snapshotGets: number;
    eventGets: number;
    cancelPosts: number;
    rerunPosts: number;
    sharePosts: number;
    shareDeletes: number;
    runGroupPosts: number;
  };
  setShare: (share: RunShareResponse | null) => void;
  setLiveViewAllowed: (allowed: boolean) => void;
}

/**
 * Installs frozen LV-03 contract route interceptors on a Playwright page for
 * mock-mode runs and targeted fault-injection flows (E2E-11, E2E-17).
 */
export async function installLiveViewRoutes(
  page: Page,
  ids: {
    environmentId: string;
    runTestId: string;
    testExecutionId: string;
    groupId?: string;
    shareToken?: string;
  },
  state: MockLiveViewRouteState,
): Promise<InstalledLiveViewMockController> {
  let snapshotIndex = 0;
  let activeShare: RunShareResponse | null = state.share ?? null;
  const snapshots = state.snapshots ?? [];
  const counters = {
    snapshotGets: 0,
    eventGets: 0,
    cancelPosts: 0,
    rerunPosts: 0,
    sharePosts: 0,
    shareDeletes: 0,
    runGroupPosts: 0,
  };

  const getCurrentSnapshot = (): LiveRunSnapshot => {
    if (snapshots.length === 0) {
      throw new Error('installLiveViewRoutes: snapshots array is empty');
    }
    const clampedIndex = Math.min(snapshotIndex, snapshots.length - 1);
    return snapshots[clampedIndex];
  };

  let liveViewAllowed = state.liveViewAllowed ?? true;

  await page.route(exactPath(LIVE_VIEW_PATHS.capabilities), (route) =>
    route.fulfill({
      status: 200,
      json: {
        features: {
          [LIVE_VIEW_CAPABILITY_KEY]: {
            display_name: 'Simulation Live View',
            allowed: liveViewAllowed,
            reason_code: null,
            requires_network: false,
            oss_baseline: true,
          },
        },
      },
    }),
  );

  if (state.environment) {
    const environmentPayload = state.environment;
    await page.route(
      exactPath(`/simulate/api/harness-environments/${ids.environmentId}/`),
      (route) => route.fulfill({ status: 200, json: environmentPayload }),
    );
  }

  if (state.runPlan) {
    const planSource = state.runPlan;
    await page.route(
      new RegExp(`${LIVE_VIEW_PATHS.runPlan(ids.environmentId).replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}(\\?.*)?$`),
      (route) => {
        const payload = typeof planSource === 'function' ? planSource() : planSource;
        const trialsParam = new URL(route.request().url()).searchParams.get('trials');
        if (trialsParam) {
          const parsedTrials = Number.parseInt(trialsParam, 10);
          if (!Number.isNaN(parsedTrials) && parsedTrials > 0) {
            return route.fulfill({
              status: 200,
              json: { ...payload, conversations: payload.conversations * parsedTrials },
            });
          }
        }
        return route.fulfill({ status: 200, json: payload });
      },
    );
  }

  if (state.runSubmitHandler) {
    const handler = state.runSubmitHandler;
    await page.route(exactPath(LIVE_VIEW_PATHS.run(ids.environmentId)), (route) => {
      if (route.request().method() !== 'POST') return route.continue();
      return handler(route);
    });
  }

  await page.route(
    new RegExp(
      `${LIVE_VIEW_PATHS.runByIdempotencyKey(ids.environmentId).replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}(\\?.*)?$`,
    ),
    (route) => {
      if (!state.byIdempotencyKey) {
        return route.fulfill({
          status: 404,
          json: { status: false, code: 'not_found', detail: 'No run found for idempotency key.' },
        });
      }
      return route.fulfill({ status: 200, json: state.byIdempotencyKey });
    },
  );

  await page.route(exactPath(LIVE_VIEW_PATHS.liveSnapshot(ids.testExecutionId)), (route) => {
    counters.snapshotGets += 1;
    if (!liveViewAllowed) {
      return route.fulfill({
        status: 404,
        json: {
          status: false,
          code: 'live_view_disabled',
          detail: 'Simulation live view is not enabled for this organization.',
        },
      });
    }
    const snapshot = getCurrentSnapshot();
    assertSnapshotInvariants(snapshot, `mock-snapshot-${counters.snapshotGets}`);
    return route.fulfill({ status: 200, json: snapshot });
  });

  await page.route(
    new RegExp(`${LIVE_VIEW_PATHS.liveEvents(ids.testExecutionId).replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}(\\?.*)?$`),
    (route) => {
      counters.eventGets += 1;
      if (!liveViewAllowed) {
        return route.fulfill({
          status: 404,
          json: {
            status: false,
            code: 'live_view_disabled',
            detail: 'Simulation live view is not enabled for this organization.',
          },
        });
      }
      const query = new URL(route.request().url()).searchParams;
      const afterRaw = query.get('after');
      const afterSeq = afterRaw ? Number.parseInt(afterRaw, 10) : 0;
      const scenarioFilter = query.get('scenario_key');
      const limitRaw = query.get('limit');
      const limit = limitRaw ? Number.parseInt(limitRaw, 10) : 200;
      const allEvents = state.events ?? [];
      const matching = allEvents.filter(
        (eventItem) =>
          eventItem.seq > (Number.isNaN(afterSeq) ? 0 : afterSeq) &&
          (!scenarioFilter || eventItem.scenario_key === scenarioFilter),
      );
      const pageItems = matching.slice(0, Math.max(1, limit));
      const cursor =
        pageItems.length > 0 ? String(pageItems[pageItems.length - 1].seq) : afterRaw ?? '0';
      const body: LiveRunEventsResponse = {
        events: pageItems,
        cursor,
        has_more: matching.length > pageItems.length,
      };
      assertNoListenUrlLeaked(body, 'mock-live-events');
      return route.fulfill({ status: 200, json: body });
    },
  );

  await page.route(
    new RegExp(`/simulate/v3/test-executions/${ids.testExecutionId}/live/trials/[^/]+/$`),
    (route) => {
      if (!liveViewAllowed) {
        return route.fulfill({
          status: 404,
          json: { status: false, code: 'live_view_disabled', detail: 'Simulation live view disabled.' },
        });
      }
      const segments = new URL(route.request().url()).pathname.split('/').filter(Boolean);
      const callExecutionId = segments[segments.length - 1];
      const evidence =
        state.trialEvidenceByCallId?.[callExecutionId] ?? state.defaultTrialEvidence;
      if (!evidence) {
        return route.fulfill({ status: 404, json: { status: false, detail: 'Trial not found.' } });
      }
      return route.fulfill({ status: 200, json: evidence });
    },
  );

  if (state.callsV3) {
    const callsSource = state.callsV3;
    await page.route(
      new RegExp(`${LIVE_VIEW_PATHS.callsV3(ids.testExecutionId).replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}(\\?.*)?$`),
      (route) => {
        const body =
          typeof callsSource === 'function' ? callsSource(getCurrentSnapshot()) : callsSource;
        return route.fulfill({ status: 200, json: body });
      },
    );
  }

  await page.route(exactPath(LIVE_VIEW_PATHS.cancel(ids.testExecutionId)), (route) => {
    if (route.request().method() !== 'POST') return route.continue();
    counters.cancelPosts += 1;
    if (state.cancelHandler) return state.cancelHandler(route);
    if (snapshotIndex + 1 < snapshots.length) snapshotIndex += 1;
    return route.fulfill({ status: 200, json: { status: 'cancelling' } });
  });

  await page.route(exactPath(LIVE_VIEW_PATHS.rerunCalls(ids.testExecutionId)), (route) => {
    if (route.request().method() !== 'POST') return route.continue();
    counters.rerunPosts += 1;
    if (state.rerunCallsHandler) return state.rerunCallsHandler(route);
    return route.fulfill({
      status: 202,
      json: { test_execution_id: ids.testExecutionId, status: 'running' },
    });
  });

  if (state.resumePlan) {
    const resumePlan = state.resumePlan;
    await page.route(exactPath(LIVE_VIEW_PATHS.resumePlan(ids.testExecutionId)), (route) =>
      route.fulfill({ status: 200, json: resumePlan }),
    );
  }

  if (state.cost) {
    const costPayload = state.cost;
    await page.route(exactPath(LIVE_VIEW_PATHS.cost(ids.testExecutionId)), (route) =>
      route.fulfill({ status: 200, json: costPayload }),
    );
  }

  await page.route(exactPath(LIVE_VIEW_PATHS.share(ids.testExecutionId)), (route) => {
    const method = route.request().method();
    if (method === 'POST') {
      counters.sharePosts += 1;
      activeShare = state.share ?? {
        token: ids.shareToken ?? 'shr_liveview_01JEXAMPLETOKEN',
        url: `/shared/runs/${ids.shareToken ?? 'shr_liveview_01JEXAMPLETOKEN'}`,
        expires_at: '2026-12-18T10:15:30.000Z',
        created_at: '2026-12-04T10:15:30.000Z',
      };
      return route.fulfill({ status: 201, json: activeShare });
    }
    if (method === 'DELETE') {
      counters.shareDeletes += 1;
      activeShare = null;
      return route.fulfill({ status: 204, body: '' });
    }
    if (!activeShare) {
      return route.fulfill({
        status: 404,
        json: { status: false, code: 'not_found', detail: 'Share link not found.' },
      });
    }
    return route.fulfill({ status: 200, json: activeShare });
  });

  if (ids.shareToken || state.sharedReport) {
    const token = ids.shareToken ?? state.share?.token ?? 'shr_liveview_01JEXAMPLETOKEN';
    await page.route(exactPath(LIVE_VIEW_PATHS.sharedRun(token)), (route) => {
      if (!activeShare || !state.sharedReport) {
        return route.fulfill({
          status: 404,
          json: { status: false, code: 'not_found', detail: 'Shared run not found.' },
        });
      }
      assertNoListenUrlLeaked(state.sharedReport, 'mock-shared-run-report');
      return route.fulfill({ status: 200, json: state.sharedReport });
    });
  }

  if (state.runGroupCreate) {
    const createResponse = state.runGroupCreate;
    await page.route(exactPath(LIVE_VIEW_PATHS.runGroups), (route) => {
      if (route.request().method() !== 'POST') return route.continue();
      counters.runGroupPosts += 1;
      return route.fulfill({ status: 202, json: createResponse });
    });
  }

  if (ids.groupId && state.runGroupDetail) {
    const groupDetail = state.runGroupDetail;
    await page.route(exactPath(LIVE_VIEW_PATHS.runGroupDetail(ids.groupId)), (route) =>
      route.fulfill({ status: 200, json: groupDetail }),
    );
  }

  return {
    advanceSnapshot: () => {
      if (snapshotIndex + 1 < snapshots.length) snapshotIndex += 1;
      return getCurrentSnapshot();
    },
    setSnapshotIndex: (index: number) => {
      snapshotIndex = Math.max(0, Math.min(index, Math.max(0, snapshots.length - 1)));
    },
    currentSnapshot: getCurrentSnapshot,
    counters,
    setShare: (share: RunShareResponse | null) => {
      activeShare = share;
    },
    setLiveViewAllowed: (allowed: boolean) => {
      liveViewAllowed = allowed;
    },
  };
}
