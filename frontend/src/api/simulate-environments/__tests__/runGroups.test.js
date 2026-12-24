import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createElement } from "react";
import PropTypes from "prop-types";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  LIVE_VIEW_FIXTURES,
  LIVE_VIEW_IDS,
} from "src/api/simulate-environments/__mocks__/liveView";

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      get: vi.fn(),
      post: vi.fn(),
    },
  };
});

const axios = (await import("src/utils/axios")).default;
const {
  LIVE_RUN_STATUS,
  RUN_GROUP_ERROR_MAX_BACKOFF_MS,
  RUN_GROUP_ERROR_RETRY_BASE_MS,
  RUN_GROUP_MAX_CONSECUTIVE_POLL_ERRORS,
  RUN_GROUP_MEMBER_CREATE_STATUS,
  RUN_GROUP_POLL_INTERVAL_MS,
  clearPendingRunGroupSubmission,
  createRunGroup,
  fetchRunGroup,
  getPendingRunGroupSubmission,
  isRecoverableRunGroupError,
  resetAllPendingRunGroupSubmissions,
  resolveOrCreatePendingRunGroupSubmission,
  runGroupDetailPath,
  runGroupKey,
  runGroupRefetchInterval,
  runGroupsCreatePath,
  shouldPollRunGroup,
  useRunGroup,
} = await import("../runGroups");

function createWrapper() {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });

  function Wrapper({ children }) {
    return createElement(
      QueryClientProvider,
      { client: queryClient },
      children,
    );
  }
  Wrapper.propTypes = { children: PropTypes.node.isRequired };
  return { queryClient, Wrapper };
}

describe("runGroups API module", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetAllPendingRunGroupSubmissions();
  });

  afterEach(() => {
    vi.useRealTimers();
    resetAllPendingRunGroupSubmissions();
  });

  it("builds contract-validated paths through apiPath()", () => {
    expect(runGroupsCreatePath()).toBe("/simulate/api/run-groups/");
    expect(runGroupDetailPath(LIVE_VIEW_IDS.groupId)).toBe(
      `/simulate/api/run-groups/${LIVE_VIEW_IDS.groupId}/`,
    );
    expect(runGroupKey(LIVE_VIEW_IDS.groupId)).toEqual([
      "simulation-run-group",
      LIVE_VIEW_IDS.groupId,
    ]);
  });

  it("submits idempotent POST /simulate/api/run-groups/ with normalized snake_case body including agent_version_id", async () => {
    axios.post.mockResolvedValueOnce({
      data: LIVE_VIEW_FIXTURES.runGroupCreateResponse,
    });

    const response = await createRunGroup(
      {
        environment_ids: [
          LIVE_VIEW_IDS.environmentId,
          LIVE_VIEW_IDS.secondEnvironmentId,
        ],
        trials: 2,
        agent_version_id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1",
        seed: undefined,
      },
      "idem-group-123",
    );

    expect(axios.post).toHaveBeenCalledWith(
      "/simulate/api/run-groups/",
      {
        environment_ids: [
          LIVE_VIEW_IDS.environmentId,
          LIVE_VIEW_IDS.secondEnvironmentId,
        ],
        trials: 2,
        agent_version_id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1",
      },
      {
        headers: { "Idempotency-Key": "idem-group-123" },
      },
    );
    expect(response.group_id).toBe(LIVE_VIEW_IDS.groupId);
    expect(response.runs[0].status).toBe(RUN_GROUP_MEMBER_CREATE_STATUS.QUEUED);
    expect(response.runs[1].status).toBe(RUN_GROUP_MEMBER_CREATE_STATUS.FAILED);
  });

  it("generates an Idempotency-Key header automatically when omitted or blank", async () => {
    axios.post.mockResolvedValueOnce({
      data: LIVE_VIEW_FIXTURES.runGroupCreateResponse,
    });

    await createRunGroup(
      { environment_ids: [LIVE_VIEW_IDS.environmentId] },
      "   ",
    );

    const headers = axios.post.mock.calls[0][2].headers;
    expect(typeof headers["Idempotency-Key"]).toBe("string");
    expect(headers["Idempotency-Key"].length).toBeGreaterThan(0);
  });

  it("fetches GET /simulate/api/run-groups/{groupId}/", async () => {
    axios.get.mockResolvedValueOnce({
      data: LIVE_VIEW_FIXTURES.runGroupDetail,
    });

    const group = await fetchRunGroup(LIVE_VIEW_IDS.groupId);

    expect(axios.get).toHaveBeenCalledWith(
      `/simulate/api/run-groups/${LIVE_VIEW_IDS.groupId}/`,
      { signal: undefined },
    );
    expect(group.group_id).toBe(LIVE_VIEW_IDS.groupId);
    expect(group.members).toHaveLength(2);
  });

  it("polls only while at least one group member has an active live status", () => {
    expect(shouldPollRunGroup(null)).toBe(false);
    expect(shouldPollRunGroup({ members: [] })).toBe(false);
    expect(shouldPollRunGroup(LIVE_VIEW_FIXTURES.runGroupDetail)).toBe(true);
    expect(
      shouldPollRunGroup({
        members: [{ status: LIVE_RUN_STATUS.QUEUED }],
      }),
    ).toBe(true);
    expect(
      shouldPollRunGroup({
        members: [{ status: LIVE_RUN_STATUS.STOP_REQUESTED }],
      }),
    ).toBe(true);
    expect(
      shouldPollRunGroup({
        members: [
          { status: LIVE_RUN_STATUS.COMPLETED },
          { status: LIVE_RUN_STATUS.FAILED },
          { status: LIVE_RUN_STATUS.STOPPED },
          { status: LIVE_RUN_STATUS.STOP_UNCONFIRMED },
          { status: LIVE_RUN_STATUS.CLEANUP_FAILED },
          { status: LIVE_RUN_STATUS.INTERRUPTED },
        ],
      }),
    ).toBe(false);
    expect(
      shouldPollRunGroup({
        members: [{ status: "unknown_future_status" }],
      }),
    ).toBe(false);
  });

  it("computes bounded backoff on recoverable polling errors and stops on non-recoverable or exhausted errors", () => {
    expect(isRecoverableRunGroupError({ statusCode: 503 })).toBe(true);
    expect(isRecoverableRunGroupError({ statusCode: 429 })).toBe(true);
    expect(isRecoverableRunGroupError(new Error("Network offline"))).toBe(true);
    expect(isRecoverableRunGroupError({ statusCode: 404 })).toBe(false);
    expect(isRecoverableRunGroupError({ statusCode: 403 })).toBe(false);

    expect(
      runGroupRefetchInterval({
        data: LIVE_VIEW_FIXTURES.runGroupDetail,
        error: null,
        consecutiveErrors: 0,
      }),
    ).toBe(RUN_GROUP_POLL_INTERVAL_MS);

    expect(
      runGroupRefetchInterval({
        data: LIVE_VIEW_FIXTURES.runGroupDetail,
        error: { statusCode: 503 },
        consecutiveErrors: 1,
      }),
    ).toBe(RUN_GROUP_ERROR_RETRY_BASE_MS);

    expect(
      runGroupRefetchInterval({
        data: LIVE_VIEW_FIXTURES.runGroupDetail,
        error: { statusCode: 503 },
        consecutiveErrors: 4,
      }),
    ).toBe(RUN_GROUP_ERROR_MAX_BACKOFF_MS);

    expect(
      runGroupRefetchInterval({
        data: LIVE_VIEW_FIXTURES.runGroupDetail,
        error: { statusCode: 503 },
        consecutiveErrors: RUN_GROUP_MAX_CONSECUTIVE_POLL_ERRORS + 1,
      }),
    ).toBe(false);

    expect(
      runGroupRefetchInterval({
        data: LIVE_VIEW_FIXTURES.runGroupDetail,
        error: { statusCode: 404 },
        consecutiveErrors: 1,
      }),
    ).toBe(false);
  });

  it("persists unresolved submission payload and idempotency key until explicitly cleared", () => {
    const first = resolveOrCreatePendingRunGroupSubmission(
      LIVE_VIEW_IDS.environmentId,
      {
        environmentIds: [
          LIVE_VIEW_IDS.environmentId,
          LIVE_VIEW_IDS.secondEnvironmentId,
        ],
        selectedEnvironments: [
          { id: LIVE_VIEW_IDS.secondEnvironmentId, name: "Billing Desk" },
        ],
        trials: 2,
        agentVersionId: "agent-ver-4",
      },
    );

    const reused = resolveOrCreatePendingRunGroupSubmission(
      LIVE_VIEW_IDS.environmentId,
      {
        environmentIds: [
          LIVE_VIEW_IDS.environmentId,
          "99999999-9999-4999-8999-999999999999",
        ],
        selectedEnvironments: [
          { id: "99999999-9999-4999-8999-999999999999", name: "Different Env" },
        ],
        trials: 5,
        agentVersionId: "agent-ver-5",
      },
    );

    // Never silently overwrites an unresolved pending submission even when defaults change.
    expect(reused.idempotencyKey).toBe(first.idempotencyKey);
    expect(reused.payload).toEqual({
      environment_ids: [
        LIVE_VIEW_IDS.environmentId,
        LIVE_VIEW_IDS.secondEnvironmentId,
      ],
      trials: 2,
      agent_version_id: "agent-ver-4",
    });
    expect(getPendingRunGroupSubmission(LIVE_VIEW_IDS.environmentId)).toEqual(
      first,
    );

    clearPendingRunGroupSubmission(LIVE_VIEW_IDS.environmentId);
    expect(
      getPendingRunGroupSubmission(LIVE_VIEW_IDS.environmentId),
    ).toBeNull();
  });

  it("recovers automatically after a temporary polling failure and updates member counts (fake timers)", async () => {
    vi.useFakeTimers();

    const updatedGroup = {
      ...LIVE_VIEW_FIXTURES.runGroupDetail,
      members: [
        {
          ...LIVE_VIEW_FIXTURES.runGroupDetail.members[0],
          status: LIVE_RUN_STATUS.COMPLETED,
          counts: {
            total: 4,
            queued: 0,
            running: 0,
            grading: 0,
            done: 4,
            passed: 3,
            failed: 1,
            not_scored: 0,
            interrupted: 0,
            not_started: 0,
          },
        },
        LIVE_VIEW_FIXTURES.runGroupDetail.members[1],
      ],
    };

    axios.get
      .mockResolvedValueOnce({ data: LIVE_VIEW_FIXTURES.runGroupDetail })
      .mockRejectedValueOnce({ statusCode: 503, detail: "Temporary outage" })
      .mockResolvedValueOnce({ data: updatedGroup });

    const { Wrapper } = createWrapper();
    const { result } = renderHook(
      () => useRunGroup(LIVE_VIEW_IDS.groupId, { enabled: true }),
      { wrapper: Wrapper },
    );

    // 1. Initial load succeeds with 2/4 done and active running status.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10);
    });
    expect(axios.get).toHaveBeenCalledTimes(1);
    expect(result.current.data.members[0].counts.done).toBe(2);
    expect(result.current.isStaleError).toBe(false);

    // 2. Scheduled 3s poll hits a temporary 503 -> stale error exposed while cached data stays available.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(RUN_GROUP_POLL_INTERVAL_MS);
    });
    expect(axios.get).toHaveBeenCalledTimes(2);
    expect(result.current.isStaleError).toBe(true);
    expect(result.current.data.members[0].counts.done).toBe(2);

    // 3. Bounded retry poll fires after 6s backoff -> recovers and updates counts to 4/4 done.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(RUN_GROUP_ERROR_RETRY_BASE_MS);
    });
    expect(axios.get).toHaveBeenCalledTimes(3);
    expect(result.current.isStaleError).toBe(false);
    expect(result.current.data.members[0].status).toBe(
      LIVE_RUN_STATUS.COMPLETED,
    );
    expect(result.current.data.members[0].counts.done).toBe(4);
    expect(result.current.data.members[0].counts.passed).toBe(3);

    // 4. All members are now terminal -> no further polls scheduled.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(RUN_GROUP_ERROR_MAX_BACKOFF_MS);
    });
    expect(axios.get).toHaveBeenCalledTimes(3);
  });

  it("useRunGroup respects enabled=false and fetches when enabled=true", async () => {
    axios.get.mockResolvedValueOnce({
      data: {
        ...LIVE_VIEW_FIXTURES.runGroupDetail,
        members: [
          {
            ...LIVE_VIEW_FIXTURES.runGroupDetail.members[0],
            status: LIVE_RUN_STATUS.COMPLETED,
          },
          LIVE_VIEW_FIXTURES.runGroupDetail.members[1],
        ],
      },
    });

    const { Wrapper } = createWrapper();
    const disabledHook = renderHook(
      () => useRunGroup(LIVE_VIEW_IDS.groupId, { enabled: false }),
      { wrapper: Wrapper },
    );
    expect(axios.get).not.toHaveBeenCalled();
    disabledHook.unmount();

    const enabledHook = renderHook(
      () => useRunGroup(LIVE_VIEW_IDS.groupId, { enabled: true }),
      { wrapper: Wrapper },
    );
    await waitFor(() =>
      expect(enabledHook.result.current.isSuccess).toBe(true),
    );
    expect(axios.get).toHaveBeenCalledTimes(1);
    expect(enabledHook.result.current.data.group_id).toBe(
      LIVE_VIEW_IDS.groupId,
    );
  });
});
