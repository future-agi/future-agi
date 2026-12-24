import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import PropTypes from "prop-types";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useParams } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { palette } from "src/theme/palette";
import { paths } from "src/routes/paths";
import {
  LIVE_VIEW_FIXTURES,
  LIVE_VIEW_IDS,
} from "src/api/simulate-environments/__mocks__/liveView";
import {
  LIVE_RUN_STATUS,
  RUN_GROUP_MEMBER_CREATE_STATUS,
  resetAllPendingRunGroupSubmissions,
} from "src/api/simulate-environments/runGroups";

const capabilityState = vi.hoisted(() => ({ liveViewAllowed: true }));
const liveRunOverrideState = vi.hoisted(() => ({ resolver: null }));
const axiosGetMock = vi.hoisted(() => vi.fn());
const axiosPostMock = vi.hoisted(() => vi.fn());

vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, enqueueSnackbar: vi.fn() };
});

vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: {
    FIX_MY_AGENT: "fix_my_agent",
    SIMULATE_LIVE_VIEW: "simulate.liveView",
  },
  useCapabilities: () => ({
    data: { coding_agent_attempts_enabled: false },
    isLoading: false,
    isError: false,
  }),
  useFeatureAllowed: (feature) => ({
    allowed:
      feature === "simulate.liveView" ? capabilityState.liveViewAllowed : false,
    reasonCode: null,
    isLoading: false,
    isError: false,
  }),
}));

vi.mock("src/api/simulate-environments/liveRun", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useLiveRun: (executionId, { enabled } = {}) => {
      if (liveRunOverrideState.resolver) {
        return liveRunOverrideState.resolver(executionId, { enabled });
      }
      if (!enabled || !executionId) {
        return {
          snapshot: null,
          run: null,
          trials: [],
          serverNow: null,
          isTerminal: false,
          isLoading: false,
          isFetching: false,
          error: null,
        };
      }
      const isMember1 = executionId === LIVE_VIEW_IDS.testExecutionId;
      const run = {
        ...LIVE_VIEW_FIXTURES.snapshotRunning.run,
        test_execution_id: executionId,
        status: isMember1 ? LIVE_RUN_STATUS.RUNNING : LIVE_RUN_STATUS.COMPLETED,
        ended_at: isMember1 ? null : "2026-12-04T10:15:30.000Z",
        group: {
          id: LIVE_VIEW_IDS.groupId,
          member_count: 3,
          position: isMember1 ? 1 : 2,
        },
      };
      const snapshot = {
        ...LIVE_VIEW_FIXTURES.snapshotRunning,
        run,
        trials: [],
      };
      return {
        snapshot,
        run,
        trials: [],
        serverNow: snapshot.server_now,
        isTerminal: !isMember1,
        isLoading: false,
        isFetching: false,
        error: null,
      };
    },
  };
});

vi.mock("src/api/simulate-environments/runDetail", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useRunDetail: (_envId, _testId, executionId) => ({
      identity: {
        id: executionId || LIVE_VIEW_IDS.testExecutionId,
        executionId: executionId || LIVE_VIEW_IDS.testExecutionId,
        runTestId: LIVE_VIEW_IDS.runTestId,
        ordinal: 3,
        letter: "3",
        color: "#7857FC",
        name: "Customer Support Line",
        agentVersion: "v4",
        startedAt: "2026-12-04T10:12:00.000Z",
        finishedAt: null,
        status: "running",
        runState: "running",
        scenarioIds: [],
        trials: 2,
      },
      stats: {
        total: 4,
        passed: 1,
        failed: 1,
        failingCalls: 1,
        passRate: 50,
        durationS: 210,
        avgDurationMs: 50000,
        scores: {},
        failedCritical: 0,
        agentType: "voice",
      },
      isLoading: false,
      isError: false,
    }),
    useOptimizationRuns: () => ({ runs: [], isLoading: false }),
    useDebugAnalysis: () => ({
      analysis: {
        status: "not_requested",
        isWorking: false,
        errorMessage: null,
        groupingPending: false,
        summary: null,
        goals: [],
        oneOffs: [],
      },
      isLoading: false,
      loadError: null,
      request: vi.fn(),
      isRequesting: false,
      requestError: null,
    }),
    useRunCalls: () => ({ tasks: [], isLoading: false }),
  };
});
vi.mock("../useCallListNavigation", () => ({
  default: () => ({
    hasPrev: false,
    hasNext: false,
    onPrev: vi.fn(),
    onNext: vi.fn(),
  }),
}));

vi.mock("../../../runFromCode/RunFromCodeDrawer", () => ({
  default: () => null,
}));
vi.mock("../RunAgainMenu", () => ({ default: () => null }));
vi.mock("../useRunEvalActions", () => ({
  useRunEvalActions: () => ({
    openAddEval: vi.fn(),
    openEditEval: vi.fn(),
    evalDialogProps: {},
  }),
}));
vi.mock("src/hooks/useKpis", () => ({
  kpisQueryOptions: () => ({ queryKey: ["kpis"], queryFn: async () => [] }),
}));
vi.mock("../CallDrawer", () => ({ default: () => null }));
vi.mock("../AllEvaluationsDrawer", () => ({ default: () => null }));
vi.mock("../RunEvalDialogs", () => ({ default: () => null }));
vi.mock("../RunAnalytics", () => ({ default: () => null }));
vi.mock("../RunReport", () => ({ default: () => null }));
vi.mock("../TestRepairedBanner", () => ({ default: () => null }));
vi.mock("../fixmyagent/FixMyAgentDrawer", () => ({ default: () => null }));
vi.mock("../fixmyagent/OptimizationRunsList", () => ({ default: () => null }));
vi.mock("../fixmyagent/LaunchOptimizationDrawer", () => ({
  default: () => null,
}));
vi.mock("../fixmyagent/CodingAgentBriefDrawer", () => ({
  default: () => null,
}));
vi.mock("../fixmyagent/FixWithCodingAgentButton", () => ({
  default: () => null,
}));
vi.mock("../../../improvements/LaunchFixDialog", () => ({
  default: () => null,
}));
vi.mock("../../../evals/AddEvaluationDrawer", () => ({ default: () => null }));
vi.mock("../../../evals/AddEvalsDrawer", () => ({ default: () => null }));
vi.mock("src/api/simulate-environments/runAnalytics", () => ({
  exportRunResults: vi.fn(),
  useRunReliability: () => ({ data: null }),
}));
vi.mock("src/api/simulate-environments/codingAgent", () => ({
  useCodingAgentAttemptsEnabled: () => false,
}));

vi.mock("../trace/RunTraceTable", () => ({
  default: ({ executionId }) => (
    <div data-testid="mock-run-trace-table">{`trace:${executionId}`}</div>
  ),
}));

vi.mock("../fixmyagent/selfImprovement", () => ({
  useSelfImprovementOpen: () => false,
}));

vi.mock("src/api/simulate-environments/fixRuns", async (importOriginal) => ({
  ...(await importOriginal()),
  useFixLaunchOptions: () => ({ data: null }),
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      get: (...args) => axiosGetMock(...args),
      post: (...args) => axiosPostMock(...args),
    },
  };
});

const RunSimulationMenu = (
  await import("../../../runFromCode/RunSimulationMenu")
).default;
const RunDetail = (await import("../RunDetail")).default;

const testTheme = createTheme({
  palette: palette("light"),
  spacing: (factor) => `${0.25 * factor}rem`,
});

const AGENT_VERSION_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1";
const ENV_1 = LIVE_VIEW_IDS.environmentId;
const ENV_2 = LIVE_VIEW_IDS.secondEnvironmentId;
const ENV_3 = "99999999-9999-4999-8999-999999999993";
const RUN_TEST_1 = LIVE_VIEW_IDS.runTestId;
const EXEC_1 = LIVE_VIEW_IDS.testExecutionId;
const RUN_TEST_3 = "22222222-2222-4222-8222-222222222229";
const EXEC_3 = "11111111-1111-4111-8111-111111111119";

const ENVS_BY_ID = {
  [ENV_1]: {
    id: ENV_1,
    name: "Customer Support Line",
    agentVersion: { id: AGENT_VERSION_ID, version_number: 4 },
    testSubject: {
      id: "agent-support-1",
      name: "Support Agent",
      active_version: "v4",
    },
  },
  [ENV_3]: {
    id: ENV_3,
    name: "Returns & Exchanges",
    agentVersion: { id: AGENT_VERSION_ID, version_number: 4 },
    testSubject: {
      id: "agent-support-1",
      name: "Support Agent",
      active_version: "v4",
    },
  },
};

function WorkspaceRoute() {
  const { envId } = useParams();
  return (
    <RunSimulationMenu
      env={ENVS_BY_ID[envId]}
      canRun
      backed
      trials={2}
      onRunHere={vi.fn()}
    />
  );
}

function RunDetailRoute() {
  const { envId, testId, executionId } = useParams();
  return (
    <RunDetail
      env={ENVS_BY_ID[envId] || { id: envId, name: "Environment" }}
      envState={{ scenarios: [], evals: [] }}
      backed
      testId={testId}
      executionId={executionId}
    />
  );
}

function renderApp(initialPath) {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });

  function Wrapper({ children }) {
    return (
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={[initialPath]}>
          <ThemeProvider theme={testTheme}>{children}</ThemeProvider>
        </MemoryRouter>
      </QueryClientProvider>
    );
  }
  Wrapper.propTypes = { children: PropTypes.node.isRequired };

  return render(
    <Routes>
      <Route
        path="/dashboard/simulate/environments/:envId"
        element={<WorkspaceRoute />}
      />
      <Route
        path="/dashboard/simulate/environments/:envId/runs/:testId/:executionId"
        element={<RunDetailRoute />}
      />
    </Routes>,
    { wrapper: Wrapper },
  );
}

describe("Run group routed integration flow (F26 + F27 + T19)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetAllPendingRunGroupSubmissions();
    capabilityState.liveViewAllowed = true;

    axiosGetMock.mockImplementation((url) => {
      if (url === "/simulate/api/harness-environments/") {
        return Promise.resolve({
          data: {
            count: 3,
            total_pages: 1,
            current_page: 1,
            next: null,
            previous: null,
            results: [
              {
                id: ENV_1,
                name: "Customer Support Line",
                status: "completed",
                stage: "completed",
                agent_type: "voice",
                scenario_count: 52,
                environment_version: { version_number: 3 },
                agent: { id: "agent-support-1", name: "Support Agent" },
              },
              {
                id: ENV_3,
                name: "Returns & Exchanges",
                status: "completed",
                stage: "completed",
                agent_type: "voice",
                scenario_count: 31,
                environment_version: { version_number: 3 },
                agent: { id: "agent-support-1", name: "Support Agent" },
              },
              {
                id: ENV_2,
                name: "Billing Escalation Desk",
                status: "building",
                stage: "building",
                agent_type: "voice",
                scenario_count: 24,
                environment_version: { version_number: 2 },
                agent: { id: "agent-support-1", name: "Support Agent" },
              },
            ],
          },
        });
      }
      if (url === `/simulate/api/run-groups/${LIVE_VIEW_IDS.groupId}/`) {
        return Promise.resolve({
          data: {
            group_id: LIVE_VIEW_IDS.groupId,
            created_at: "2026-12-04T10:12:00.000Z",
            member_count: 3,
            members: [
              {
                environment_id: ENV_1,
                environment_name: "Customer Support Line",
                position: 1,
                run_test_id: RUN_TEST_1,
                test_execution_id: EXEC_1,
                status: LIVE_RUN_STATUS.RUNNING,
                counts: {
                  total: 4,
                  queued: 1,
                  running: 1,
                  grading: 0,
                  done: 2,
                  passed: 1,
                  failed: 1,
                  not_scored: 0,
                  interrupted: 0,
                  not_started: 0,
                },
                error: null,
              },
              {
                environment_id: ENV_3,
                environment_name: "Returns & Exchanges",
                position: 2,
                run_test_id: RUN_TEST_3,
                test_execution_id: EXEC_3,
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
              {
                environment_id: ENV_2,
                environment_name: "Billing Escalation Desk",
                position: 3,
                run_test_id: null,
                test_execution_id: null,
                status: LIVE_RUN_STATUS.FAILED,
                counts: null,
                error: {
                  code: "environment_not_ready",
                  message: "Environment build is not ready to run.",
                },
              },
            ],
          },
        });
      }
      return Promise.resolve({ data: {} });
    });

    axiosPostMock.mockResolvedValue({
      data: {
        group_id: LIVE_VIEW_IDS.groupId,
        runs: [
          {
            environment_id: ENV_1,
            run_test_id: RUN_TEST_1,
            test_execution_id: EXEC_1,
            status: RUN_GROUP_MEMBER_CREATE_STATUS.QUEUED,
            error: null,
          },
          {
            environment_id: ENV_3,
            run_test_id: RUN_TEST_3,
            test_execution_id: EXEC_3,
            status: RUN_GROUP_MEMBER_CREATE_STATUS.QUEUED,
            error: null,
          },
          {
            environment_id: ENV_2,
            run_test_id: null,
            test_execution_id: null,
            status: RUN_GROUP_MEMBER_CREATE_STATUS.FAILED,
            error: {
              code: "environment_not_ready",
              message: "Environment build is not ready to run.",
            },
          },
        ],
      },
    });
  });

  afterEach(() => {
    liveRunOverrideState.resolver = null;
    resetAllPendingRunGroupSubmissions();
  });

  it("starts a partially successful group, navigates to member 1 RunDetail with partial-failure banner, and navigates to sibling member 2", async () => {
    const user = userEvent.setup();
    renderApp(paths.dashboard.simulate.environments.detail(ENV_1));

    await user.click(screen.getByRole("button", { name: "Run simulation" }));
    await user.click(
      screen.getByRole("menuitem", { name: /Run in more environments/ }),
    );

    const picker = await screen.findByRole("dialog", {
      name: "Run in more environments",
    });
    await within(picker).findByText("Returns & Exchanges");
    await user.click(within(picker).getByText("Returns & Exchanges"));
    await user.click(within(picker).getByText("Billing Escalation Desk"));
    await user.click(within(picker).getByRole("button", { name: "Run in 3" }));

    // Navigates automatically to live Member 1 (LiveRunView) with LiveRunGroupBar mounted via groupBarSlot.
    expect(
      await screen.findByTestId("live-run-view", {}, { timeout: 10000 }),
    ).toBeVisible();
    const bar = await screen.findByTestId("live-run-group-bar");
    expect(
      await within(bar).findByText("Run group · 3 environments"),
    ).toBeVisible();

    // Member 1 highlighted; Member 3 failed-to-start banner explicitly shown.
    expect(
      within(bar).getByTestId(`run-group-member-${ENV_1}`),
    ).toHaveAttribute("aria-current", "page");
    expect(
      within(bar).getByTestId("live-run-group-partial-failure"),
    ).toHaveTextContent(
      "Billing Escalation Desk didn't start: Environment build is not ready to run.",
    );

    // Click sibling link to navigate to Member 2 (Returns & Exchanges).
    const siblingLink = within(bar).getByTestId(`run-group-member-${ENV_3}`);
    expect(siblingLink.tagName).toBe("A");
    await user.click(siblingLink);

    expect(await screen.findByTestId("mock-run-trace-table")).toHaveTextContent(
      `trace:${EXEC_3}`,
    );
    const updatedBar = screen.getByTestId("live-run-group-bar");
    expect(
      within(updatedBar).getByTestId(`run-group-member-${ENV_3}`),
    ).toHaveAttribute("aria-current", "page");
    expect(
      within(updatedBar).getByTestId("live-run-group-partial-failure"),
    ).toHaveTextContent(
      "Billing Escalation Desk didn't start: Environment build is not ready to run.",
    );
  });

  it("omits LiveRunGroupBar on RunDetail when simulate.liveView flag is off", () => {
    capabilityState.liveViewAllowed = false;
    renderApp(
      paths.dashboard.simulate.environments.execution(
        ENV_1,
        RUN_TEST_1,
        EXEC_1,
      ),
    );

    expect(screen.getByTestId("mock-run-trace-table")).toHaveTextContent(
      `trace:${EXEC_1}`,
    );
    expect(screen.queryByTestId("live-run-group-bar")).toBeNull();
    expect(axiosGetMock).not.toHaveBeenCalled();
  });

  it("isolates Run Group member switching so Member A header counts and scenarios never render while Member B loads", async () => {
    const user = userEvent.setup();
    const memberARun = {
      ...LIVE_VIEW_FIXTURES.snapshotRunning.run,
      test_execution_id: EXEC_1,
      ordinal: 11,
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
      group: {
        id: LIVE_VIEW_IDS.groupId,
        member_count: 3,
        position: 1,
      },
    };
    const memberATrials = [
      {
        ...LIVE_VIEW_FIXTURES.snapshotRunning.trials[0],
        call_execution_id: "member-a-trial-1",
        scenario_key: "member-a-scenario__t1",
        scenario_name: "Member A unique scenario",
      },
    ];
    const memberBRun = {
      ...LIVE_VIEW_FIXTURES.snapshotRunning.run,
      test_execution_id: EXEC_3,
      ordinal: 22,
      status: LIVE_RUN_STATUS.COMPLETED,
      ended_at: "2026-12-04T10:18:00.000Z",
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
      group: {
        id: LIVE_VIEW_IDS.groupId,
        member_count: 3,
        position: 2,
      },
    };
    let memberBPhase = "stale-member-a";

    liveRunOverrideState.resolver = (executionId, { enabled } = {}) => {
      if (!enabled || !executionId) {
        return {
          snapshot: null,
          run: null,
          trials: [],
          serverNow: null,
          isTerminal: false,
          isLoading: false,
          isFetching: false,
          error: null,
        };
      }
      if (executionId === EXEC_1) {
        return {
          snapshot: {
            ...LIVE_VIEW_FIXTURES.snapshotRunning,
            run: memberARun,
            trials: memberATrials,
          },
          run: memberARun,
          trials: memberATrials,
          serverNow: LIVE_VIEW_FIXTURES.snapshotRunning.server_now,
          isTerminal: false,
          isLoading: false,
          isFetching: false,
          error: null,
        };
      }
      if (memberBPhase === "stale-member-a") {
        // Simulate stale Member A snapshot lingering for a frame after executionId switches to EXEC_3.
        return {
          snapshot: {
            ...LIVE_VIEW_FIXTURES.snapshotRunning,
            run: memberARun,
            trials: memberATrials,
          },
          run: memberARun,
          trials: memberATrials,
          serverNow: LIVE_VIEW_FIXTURES.snapshotRunning.server_now,
          isTerminal: false,
          isLoading: true,
          isFetching: true,
          error: null,
        };
      }
      return {
        snapshot: {
          ...LIVE_VIEW_FIXTURES.snapshotRunning,
          run: memberBRun,
          trials: [],
        },
        run: memberBRun,
        trials: [],
        serverNow: LIVE_VIEW_FIXTURES.snapshotRunning.server_now,
        isTerminal: true,
        isLoading: false,
        isFetching: false,
        error: null,
      };
    };

    const { rerender } = renderApp(
      paths.dashboard.simulate.environments.execution(
        ENV_1,
        RUN_TEST_1,
        EXEC_1,
      ),
    );

    expect(
      await screen.findByTestId("live-run-view", {}, { timeout: 10000 }),
    ).toBeVisible();
    expect(screen.getByText("Run 11")).toBeInTheDocument();
    expect(screen.getByTestId("live-header-summary")).toHaveTextContent(
      "1/4 done",
    );
    expect(
      within(screen.getByTestId("live-scenario-list")).getByText(
        "Member A unique scenario",
      ),
    ).toBeInTheDocument();

    const bar = await screen.findByTestId("live-run-group-bar");
    const siblingLink = within(bar).getByTestId(`run-group-member-${ENV_3}`);
    await user.click(siblingLink);

    // While Member B is still loading (even with a stale Member A snapshot), Member A counts & scenarios NEVER appear.
    expect(screen.queryByText("Run 11")).toBeNull();
    expect(screen.queryByText("Member A unique scenario")).toBeNull();
    expect(screen.queryByTestId("run-results-header")).toBeNull();
    expect(screen.getByTestId("live-run-loading")).toBeInTheDocument();

    // Now Member B's snapshot resolves cleanly on the same mounted RunDetail route.
    memberBPhase = "loaded";
    rerender(
      <Routes>
        <Route
          path="/dashboard/simulate/environments/:envId"
          element={<WorkspaceRoute />}
        />
        <Route
          path="/dashboard/simulate/environments/:envId/runs/:testId/:executionId"
          element={<RunDetailRoute />}
        />
      </Routes>,
    );

    expect(await screen.findByTestId("run-results-header")).toBeInTheDocument();
    expect(screen.getByText("Run 22")).toBeInTheDocument();
    expect(
      screen.getByTestId("run-results-evaluated-requested"),
    ).toHaveTextContent("10 evaluated of 10 requested");
    expect(screen.queryByText("Run 11")).toBeNull();
    expect(screen.queryByText("Member A unique scenario")).toBeNull();
  });
});
