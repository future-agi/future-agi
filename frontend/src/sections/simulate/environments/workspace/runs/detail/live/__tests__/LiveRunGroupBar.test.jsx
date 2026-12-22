import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import PropTypes from "prop-types";
import {
  QueryClient,
  QueryClientProvider,
  useQuery,
} from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { palette } from "src/theme/palette";
import { paths } from "src/routes/paths";
import {
  LIVE_VIEW_FIXTURES,
  LIVE_VIEW_IDS,
} from "src/api/simulate-environments/__mocks__/liveView";
import {
  LIVE_RUN_STATUS,
  RUN_GROUP_ERROR_RETRY_BASE_MS,
  RUN_GROUP_POLL_INTERVAL_MS,
} from "src/api/simulate-environments/runGroups";

const capabilityState = vi.hoisted(() => ({ liveViewAllowed: true }));
const axiosGetMock = vi.hoisted(() => vi.fn());

vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: {
    SIMULATE_LIVE_VIEW: "simulate.liveView",
  },
  useFeatureAllowed: () => ({
    allowed: capabilityState.liveViewAllowed,
    reasonCode: null,
    isLoading: false,
    isError: false,
  }),
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      get: (...args) => axiosGetMock(...args),
    },
  };
});

const LiveRunGroupBar = (await import("../LiveRunGroupBar")).default;

const testTheme = createTheme({
  palette: palette("light"),
  spacing: (factor) => `${0.25 * factor}rem`,
});

const GROUP_REF = {
  id: LIVE_VIEW_IDS.groupId,
  member_count: 2,
  position: 1,
};

function renderWithProviders(ui) {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
    },
  });

  function Wrapper({ children }) {
    return (
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <ThemeProvider theme={testTheme}>{children}</ThemeProvider>
        </MemoryRouter>
      </QueryClientProvider>
    );
  }
  Wrapper.propTypes = { children: PropTypes.node.isRequired };

  return { ...render(ui, { wrapper: Wrapper }), queryClient };
}

describe("LiveRunGroupBar (LV-F13 / T19)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    capabilityState.liveViewAllowed = true;
    axiosGetMock.mockResolvedValue({ data: LIVE_VIEW_FIXTURES.runGroupDetail });
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("renders nothing and skips fetching when simulate.liveView flag is off", () => {
    capabilityState.liveViewAllowed = false;

    const { container } = renderWithProviders(
      <LiveRunGroupBar
        group={GROUP_REF}
        currentExecutionId={LIVE_VIEW_IDS.testExecutionId}
      />,
    );

    expect(container).toBeEmptyDOMElement();
    expect(axiosGetMock).not.toHaveBeenCalled();
  });

  it("renders nothing and skips fetching for a standalone run without run.group", () => {
    const { container } = renderWithProviders(
      <LiveRunGroupBar
        group={null}
        currentExecutionId={LIVE_VIEW_IDS.testExecutionId}
      />,
    );

    expect(container).toBeEmptyDOMElement();
    expect(axiosGetMock).not.toHaveBeenCalled();
  });

  it("highlights current member and explicitly displays any member that failed to start with its error (T19)", async () => {
    renderWithProviders(
      <LiveRunGroupBar
        group={GROUP_REF}
        currentExecutionId={LIVE_VIEW_IDS.testExecutionId}
      />,
    );

    const bar = await screen.findByTestId("live-run-group-bar");
    await within(bar).findByText("Customer Support Line");

    expect(axiosGetMock).toHaveBeenCalledWith(
      `/simulate/api/run-groups/${LIVE_VIEW_IDS.groupId}/`,
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
    expect(within(bar).getByText("Run group · 2 environments")).toBeVisible();
    expect(
      within(bar).getByTestId("live-run-group-failed-count"),
    ).toHaveTextContent("1 failed to start");

    const currentMember = within(bar).getByTestId(
      `run-group-member-${LIVE_VIEW_IDS.environmentId}`,
    );
    expect(currentMember).toHaveAttribute("aria-current", "page");
    expect(currentMember).toHaveAttribute("data-member-state", "current");
    expect(currentMember).toHaveTextContent("Customer Support Line");
    expect(currentMember).toHaveTextContent("Running");
    expect(currentMember).toHaveTextContent("2/4 done · 1 passed · 1 failed");
    expect(currentMember).toHaveTextContent("Viewing");

    const failedMember = within(bar).getByTestId(
      `run-group-member-${LIVE_VIEW_IDS.secondEnvironmentId}`,
    );
    expect(failedMember).toHaveAttribute(
      "data-member-state",
      "failed-to-start",
    );
    expect(failedMember).toHaveTextContent("Billing Escalation Desk");
    expect(failedMember).toHaveTextContent("Failed to start");
    expect(failedMember.tagName).not.toBe("A");

    const failureAlert = within(bar).getByTestId(
      "live-run-group-partial-failure",
    );
    expect(failureAlert).toHaveAttribute("role", "alert");
    expect(failureAlert).toHaveTextContent(
      "Billing Escalation Desk didn't start: Environment build is not ready to run.",
    );
  });

  it("exposes stale-error notice with Retry control during temporary polling failure and updates counts upon recovery (fake timers)", async () => {
    vi.useFakeTimers();

    const recoveredGroup = {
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

    axiosGetMock
      .mockResolvedValueOnce({ data: LIVE_VIEW_FIXTURES.runGroupDetail })
      .mockRejectedValueOnce({ statusCode: 503, detail: "Temporary 503" })
      .mockResolvedValueOnce({ data: recoveredGroup });

    renderWithProviders(
      <LiveRunGroupBar
        group={GROUP_REF}
        currentExecutionId={LIVE_VIEW_IDS.testExecutionId}
      />,
    );

    // 1. Initial load renders 2/4 done.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10);
    });
    expect(
      screen.getByTestId(`run-group-member-${LIVE_VIEW_IDS.environmentId}`),
    ).toHaveTextContent("2/4 done · 1 passed · 1 failed");
    expect(
      screen.queryByTestId("live-run-group-stale-notice"),
    ).not.toBeInTheDocument();

    // 2. Temporary 503 poll failure keeps cached members visible AND shows stale notice + Retry.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(RUN_GROUP_POLL_INTERVAL_MS);
    });
    const staleNotice = screen.getByTestId("live-run-group-stale-notice");
    expect(staleNotice).toHaveTextContent(
      "Live group status couldn't refresh — showing last known counts.",
    );
    expect(
      within(staleNotice).getByRole("button", { name: "Retry" }),
    ).toBeEnabled();

    // 3. Automatic bounded retry recovers -> clears stale notice and displays 4/4 done.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(RUN_GROUP_ERROR_RETRY_BASE_MS);
    });
    expect(
      screen.queryByTestId("live-run-group-stale-notice"),
    ).not.toBeInTheDocument();
    expect(
      screen.getByTestId(`run-group-member-${LIVE_VIEW_IDS.environmentId}`),
    ).toHaveTextContent("4/4 done · 3 passed · 1 failed");
  });

  it("sorts members by position, links sibling live pages, and formats all count buckets", async () => {
    const user = userEvent.setup();
    const onSelectMember = vi.fn();
    const thirdEnvironmentId = "99999999-9999-4999-8999-999999999993";
    const thirdRunTestId = "22222222-2222-4222-8222-222222222223";
    const thirdExecutionId = "11111111-1111-4111-8111-111111111113";
    const secondRunTestId = "22222222-2222-4222-8222-222222222228";
    const secondExecutionId = "11111111-1111-4111-8111-111111111118";

    axiosGetMock.mockResolvedValueOnce({
      data: {
        group_id: LIVE_VIEW_IDS.groupId,
        created_at: "2026-12-04T10:12:00.000Z",
        member_count: 3,
        members: [
          {
            environment_id: thirdEnvironmentId,
            environment_name: "Returns & Exchanges",
            position: 3,
            run_test_id: thirdRunTestId,
            test_execution_id: thirdExecutionId,
            status: LIVE_RUN_STATUS.INTERRUPTED,
            counts: {
              total: 5,
              queued: 0,
              running: 0,
              grading: 0,
              done: 3,
              passed: 2,
              failed: 0,
              not_scored: 1,
              interrupted: 2,
              not_started: 0,
            },
            error: null,
          },
          LIVE_VIEW_FIXTURES.runGroupDetail.members[0],
          {
            environment_id: LIVE_VIEW_IDS.secondEnvironmentId,
            environment_name: "Billing Escalation Desk",
            position: 2,
            run_test_id: secondRunTestId,
            test_execution_id: secondExecutionId,
            status: LIVE_RUN_STATUS.COMPLETED,
            counts: {
              total: 10,
              queued: 0,
              running: 0,
              grading: 0,
              done: 10,
              passed: 9,
              failed: 1,
              not_scored: 0,
              interrupted: 0,
              not_started: 0,
            },
            error: null,
          },
        ],
      },
    });

    renderWithProviders(
      <LiveRunGroupBar
        group={{ id: LIVE_VIEW_IDS.groupId, member_count: 3, position: 1 }}
        currentExecutionId={LIVE_VIEW_IDS.testExecutionId}
        onSelectMember={onSelectMember}
      />,
    );

    const bar = await screen.findByTestId("live-run-group-bar");
    await within(bar).findByText("Returns & Exchanges");

    expect(
      within(bar).queryByTestId("live-run-group-partial-failure"),
    ).not.toBeInTheDocument();

    const siblingLinks = within(bar).getAllByRole("link");
    expect(siblingLinks).toHaveLength(2);
    expect(siblingLinks[0]).toHaveAttribute(
      "href",
      paths.dashboard.simulate.environments.execution(
        LIVE_VIEW_IDS.secondEnvironmentId,
        secondRunTestId,
        secondExecutionId,
      ),
    );
    expect(siblingLinks[0]).toHaveTextContent(
      "10/10 done · 9 passed · 1 failed",
    );

    expect(siblingLinks[1]).toHaveAttribute(
      "href",
      paths.dashboard.simulate.environments.execution(
        thirdEnvironmentId,
        thirdRunTestId,
        thirdExecutionId,
      ),
    );
    expect(siblingLinks[1]).toHaveTextContent("Interrupted");
    expect(siblingLinks[1]).toHaveTextContent(
      "3/5 done · 2 passed · 1 not scored · 2 interrupted",
    );

    await user.click(siblingLinks[0]);
    expect(onSelectMember).toHaveBeenCalledTimes(1);
    expect(onSelectMember).toHaveBeenCalledWith(
      expect.objectContaining({
        environment_id: LIVE_VIEW_IDS.secondEnvironmentId,
      }),
      paths.dashboard.simulate.environments.execution(
        LIVE_VIEW_IDS.secondEnvironmentId,
        secondRunTestId,
        secondExecutionId,
      ),
    );
  });

  it("renders a graceful fallback with Retry when initial group detail fails to load", async () => {
    const user = userEvent.setup();
    axiosGetMock
      .mockRejectedValueOnce(new Error("Network offline"))
      .mockResolvedValueOnce({ data: LIVE_VIEW_FIXTURES.runGroupDetail });

    renderWithProviders(
      <LiveRunGroupBar
        group={GROUP_REF}
        currentExecutionId={LIVE_VIEW_IDS.testExecutionId}
      />,
    );

    expect(
      await screen.findByText(
        "Run group · 2 environments · Couldn't load sibling runs.",
      ),
    ).toBeVisible();

    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("Customer Support Line")).toBeVisible();
  });

  it("syncs the current member chip counts and status from live run props and never overwrites the liveRunKey queryFn on invalidation", async () => {
    axiosGetMock.mockResolvedValue({
      data: {
        ...LIVE_VIEW_FIXTURES.runGroupDetail,
        members: [
          {
            ...LIVE_VIEW_FIXTURES.runGroupDetail.members[0],
            status: "running",
            counts: {
              total: 4,
              queued: 2,
              running: 1,
              grading: 0,
              done: 1,
              passed: 1,
              failed: 0,
              not_scored: 0,
              interrupted: 0,
              not_started: 0,
            },
          },
          LIVE_VIEW_FIXTURES.runGroupDetail.members[1],
        ],
      },
    });

    const { liveRunKey } = await import(
      "src/api/simulate-environments/liveRun"
    );
    const fetchLiveSnapshot = vi
      .fn()
      .mockResolvedValueOnce({
        run: {
          test_execution_id: LIVE_VIEW_IDS.testExecutionId,
          status: "running",
          counts: {
            total: 4,
            queued: 3,
            running: 1,
            grading: 0,
            done: 0,
            passed: 0,
            failed: 0,
            not_scored: 0,
            interrupted: 0,
            not_started: 0,
          },
        },
      })
      .mockResolvedValueOnce({
        run: {
          test_execution_id: LIVE_VIEW_IDS.testExecutionId,
          status: "running",
          counts: {
            total: 4,
            queued: 1,
            running: 1,
            grading: 0,
            done: 2,
            passed: 2,
            failed: 0,
            not_scored: 0,
            interrupted: 0,
            not_started: 0,
          },
        },
      });

    function LiveRunAndGroupHarness() {
      const liveQuery = useQuery({
        queryKey: liveRunKey(LIVE_VIEW_IDS.testExecutionId),
        queryFn: fetchLiveSnapshot,
      });
      return (
        <LiveRunGroupBar
          group={GROUP_REF}
          currentExecutionId={LIVE_VIEW_IDS.testExecutionId}
          currentRunCounts={liveQuery.data?.run?.counts ?? null}
          currentRunStatus={liveQuery.data?.run?.status ?? null}
        />
      );
    }

    const { queryClient } = renderWithProviders(<LiveRunAndGroupHarness />);

    const currentPill = await screen.findByTestId(
      `run-group-member-${LIVE_VIEW_IDS.environmentId}`,
    );
    expect(currentPill).toHaveTextContent("0/4 done");
    expect(currentPill).not.toHaveTextContent("1/4 done");
    expect(currentPill).not.toHaveTextContent("1 passed");

    await act(async () => {
      await queryClient.invalidateQueries({
        queryKey: liveRunKey(LIVE_VIEW_IDS.testExecutionId),
      });
    });

    expect(fetchLiveSnapshot).toHaveBeenCalledTimes(2);
    const refreshed = queryClient.getQueryData(
      liveRunKey(LIVE_VIEW_IDS.testExecutionId),
    );
    expect(refreshed?.run?.counts?.done).toBe(2);
    await waitFor(() => {
      expect(currentPill).toHaveTextContent("2/4 done");
      expect(currentPill).toHaveTextContent("2 passed");
    });
  });

  it("never overlays Member A counts onto Member B when switching currentExecutionId before Member B live counts arrive", async () => {
    const memberAId = "exec-member-a";
    const memberBId = "exec-member-b";
    const memberAEnvId = "env-member-a";
    const memberBEnvId = "env-member-b";
    axiosGetMock.mockResolvedValue({
      data: {
        group_id: LIVE_VIEW_IDS.groupId,
        member_count: 2,
        members: [
          {
            environment_id: memberAEnvId,
            environment_name: "Customer Support Line",
            position: 1,
            run_test_id: "rt-member-a",
            test_execution_id: memberAId,
            status: LIVE_RUN_STATUS.RUNNING,
            counts: {
              total: 4,
              queued: 2,
              running: 1,
              grading: 0,
              done: 1,
              passed: 1,
              failed: 0,
              not_scored: 0,
              interrupted: 0,
              not_started: 0,
            },
            error: null,
          },
          {
            environment_id: memberBEnvId,
            environment_name: "Returns & Exchanges",
            position: 2,
            run_test_id: "rt-member-b",
            test_execution_id: memberBId,
            status: LIVE_RUN_STATUS.COMPLETED,
            counts: {
              total: 10,
              queued: 0,
              running: 0,
              grading: 0,
              done: 10,
              passed: 9,
              failed: 1,
              not_scored: 0,
              interrupted: 0,
              not_started: 0,
            },
            error: null,
          },
        ],
      },
    });
    const memberACounts = {
      total: 4,
      queued: 1,
      running: 1,
      grading: 0,
      done: 2,
      passed: 2,
      failed: 0,
      not_scored: 0,
      interrupted: 0,
      not_started: 0,
    };

    const { rerender } = renderWithProviders(
      <LiveRunGroupBar
        group={GROUP_REF}
        currentExecutionId={memberAId}
        currentEnvironmentId={memberAEnvId}
        currentRunCounts={memberACounts}
        currentRunStatus={LIVE_RUN_STATUS.RUNNING}
      />,
    );

    const memberAPill = await screen.findByTestId(
      `run-group-member-${memberAEnvId}`,
    );
    expect(memberAPill).toHaveAttribute("aria-current", "page");
    expect(memberAPill).toHaveTextContent("2/4 done");

    // Switch to Member B while Member B's live counts are null (still loading).
    rerender(
      <LiveRunGroupBar
        group={GROUP_REF}
        currentExecutionId={memberBId}
        currentEnvironmentId={memberBEnvId}
        currentRunCounts={null}
        currentRunStatus={null}
      />,
    );

    const memberBPill = await screen.findByTestId(
      `run-group-member-${memberBEnvId}`,
    );
    expect(memberBPill).toHaveAttribute("aria-current", "page");
    expect(memberBPill).toHaveTextContent("10/10 done");
    expect(memberBPill).toHaveTextContent("9 passed");
    expect(memberBPill).not.toHaveTextContent("2/4 done");
  });
});
