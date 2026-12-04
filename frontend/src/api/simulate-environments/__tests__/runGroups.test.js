import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createElement } from "react";
import PropTypes from "prop-types";
import { renderHook, waitFor } from "@testing-library/react";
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
  RUN_GROUP_MEMBER_CREATE_STATUS,
  createRunGroup,
  fetchRunGroup,
  runGroupDetailPath,
  runGroupKey,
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
  });

  afterEach(() => {
    vi.useRealTimers();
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

  it("submits idempotent POST /simulate/api/run-groups/ with normalized snake_case body", async () => {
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
