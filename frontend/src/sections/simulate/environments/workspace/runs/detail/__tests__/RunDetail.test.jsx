import { describe, it, expect, vi, beforeEach } from "vitest";
import PropTypes from "prop-types";
import { useEffect } from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  waitForElementToBeRemoved,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import {
  MemoryRouter,
  useLocation,
  useNavigate,
  useNavigationType,
} from "react-router-dom";
import {
  QueryClient,
  QueryClientProvider,
  useQuery,
} from "@tanstack/react-query";
import axios from "src/utils/axios";

const useRunDetail = vi.fn();
const useOptimizationRuns = vi.fn();
const useDebugAnalysis = vi.fn();
const useDrawerRunCalls = vi.fn();
const useOptimizerAnalysis = vi.fn();
const useCallExecutionV3Detail = vi.fn();
vi.mock("src/api/simulate-environments/runDetail", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useRunDetail: (...args) => useRunDetail(...args),
    useOptimizationRuns: (...args) => useOptimizationRuns(...args),
    useDebugAnalysis: (...args) => useDebugAnalysis(...args),
    useRunCalls: (...args) => useDrawerRunCalls(...args),
    useOptimizerAnalysis: (...args) => useOptimizerAnalysis(...args),
    useCallExecutionV3Detail: (...args) => useCallExecutionV3Detail(...args),
  };
});

// The run's re-grade request, left hanging so a test can look at the page
// while it is on its way.
const runEvaluationsAgain = vi.fn();
vi.mock(
  "src/api/simulate-environments/harnessEnvironments",
  async (importOriginal) => ({
    ...(await importOriginal()),
    runEvaluationsAgain: (...args) => runEvaluationsAgain(...args),
  }),
);

// The table's current page, as `?rowId=` reads it to find an on-page row.
const useRunCalls = vi.fn();
vi.mock("src/api/simulate-environments/runCalls", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, useRunCalls: (...args) => useRunCalls(...args) };
});

const enqueueSnackbar = vi.fn();
// The run's scenario results, which the Run again menu counts.
let reliability = null;
vi.mock(
  "src/api/simulate-environments/runAnalytics",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useRunReliability: () => ({ data: reliability }),
  }),
);
vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    enqueueSnackbar: (...args) => enqueueSnackbar(...args),
  };
});

// The run's fix launch options; Run Epoch reads which failing cases came
// from evidence. None by default.
const fixLaunchOptions = vi.fn();
vi.mock("src/api/simulate-environments/fixRuns", async (importOriginal) => ({
  ...(await importOriginal()),
  useFixLaunchOptions: (id, opts) => fixLaunchOptions(id, opts),
}));
// Self-improvement is in beta; the launch-flow tests below open it explicitly.
const useSelfImprovementOpen = vi.fn();
// Fix my agent is a beta capability; each test sets whether the org has it.
const fixMyAgentAllowed = vi.fn();
const liveViewAllowed = vi.fn();
const useLiveRun = vi.fn();
const useRunCost = vi.fn();
// The deployment's coding-agent setting, as the capabilities read carries it.
const codingAgentOn = vi.fn();
// Insights is a licensed feature; the tab's gate reads it from the
// capabilities read.
const insightsAllowed = vi.fn();
vi.mock("src/hooks/useCapabilities", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useCapabilities: () => ({
      data: {
        coding_agent_attempts_enabled: codingAgentOn(),
        features: {
          insights: { allowed: insightsAllowed() },
          optimization: { allowed: true },
        },
      },
      isLoading: false,
      isError: false,
    }),
    useFeatureAllowed: (feature) => ({
      allowed:
        feature === actual.CAPABILITY.FIX_MY_AGENT
          ? fixMyAgentAllowed()
          : feature === actual.CAPABILITY.SIMULATE_LIVE_VIEW
            ? liveViewAllowed()
            : true,
      isLoading: false,
      isError: false,
    }),
  };
});
vi.mock("src/api/simulate-environments/liveRun", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useLiveRun: (...args) => useLiveRun(...args),
  };
});
vi.mock("src/api/simulate-environments/runCost", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useRunCost: (...args) => useRunCost(...args),
  };
});
vi.mock("../fixmyagent/selfImprovement", async (importOriginal) => ({
  ...(await importOriginal()),
  useSelfImprovementOpen: () => useSelfImprovementOpen(),
}));

// The brief drawer reads its brief itself; stub it to a marker naming its run.
vi.mock("../fixmyagent/CodingAgentBriefDrawer", () => ({
  default: ({ open, sourceRunId }) =>
    open ? <div>{`coding-agent-brief:${sourceRunId}`}</div> : null,
}));

// The launch drawer hosts the heavy product optimizer form; stub it to a marker
// that can fire the form's onSuccess (which the real drawer maps to onLaunched).
vi.mock(
  "src/sections/test-detail/CreateEditOptimization/CreateEditOptimizationForm",
  () => ({
    default: ({ onSuccess }) => (
      <div>
        optimizer-form
        <button type="button" onClick={() => onSuccess?.()}>
          form-success
        </button>
      </div>
    ),
  }),
);

// The fix launch form reads launch-options itself; stub it to a marker that
// names the run it was opened for, and the cases Run Epoch picked.
const launchFix = vi.hoisted(() => ({ props: null }));
vi.mock("../../../improvements/LaunchFixDialog", () => ({
  // Reads the captured props, which the assertions read too.
  default: (props) => {
    launchFix.props = props;
    const { open, sourceRunId, initialTargets, initialNote } = launchFix.props;
    return open ? (
      <>
        <div>{`launch-fix:${sourceRunId}`}</div>
        {initialTargets ? (
          <div>{`fix-targets:${initialTargets.join(",")}`}</div>
        ) : null}
        {initialNote ? <div>{`fix-note:${initialNote}`}</div> : null}
      </>
    ) : null;
  },
}));

function AddEvaluationDrawerStub({ open, executionId }) {
  return open ? <div>add-evals-drawer:{executionId}</div> : null;
}
AddEvaluationDrawerStub.propTypes = {
  open: PropTypes.bool,
  executionId: PropTypes.string,
};
vi.mock("../../../evals/AddEvaluationDrawer", () => ({
  default: AddEvaluationDrawerStub,
}));

// A non-backed environment (client/template — reachable on this route via
// the `?mockRuns=1` QA switch, which mints run history for any env) gets
// the same store-only picker the Evaluations tab falls back to, not the
// real API picker. Stubbed separately so the two are never confused for one
// another.
function AddEvalsDrawerStub({ open, envState }) {
  return open ? (
    <div>add-evals-drawer-fixture:{(envState?.evals || []).length}</div>
  ) : null;
}
AddEvalsDrawerStub.propTypes = {
  open: PropTypes.bool,
  envState: PropTypes.shape({ evals: PropTypes.array }),
};
vi.mock("../../../evals/AddEvalsDrawer", () => ({
  default: AddEvalsDrawerStub,
}));

// An eval the drawer stub and the table stub both ask the run page about.
const RERUN_EVAL = { id: "c1", name: "no_misselling", mapping: { a: "b" } };

function AllEvaluationsDrawerStub({
  open,
  runTestId,
  canRun,
  grading,
  rerunPending,
  onRerun,
  onAddEvaluations,
}) {
  return open ? (
    <div>
      {`all-evals-drawer:${runTestId}:${canRun}:${grading}`}
      <span>{`drawer-rerun-pending:${rerunPending}`}</span>
      <button type="button" onClick={onAddEvaluations}>
        open add flow
      </button>
      <button type="button" onClick={() => onRerun([RERUN_EVAL])}>
        drawer re-run
      </button>
    </div>
  ) : null;
}
AllEvaluationsDrawerStub.propTypes = {
  open: PropTypes.bool,
  runTestId: PropTypes.string,
  canRun: PropTypes.bool,
  grading: PropTypes.bool,
  rerunPending: PropTypes.bool,
  onRerun: PropTypes.func,
  onAddEvaluations: PropTypes.func,
};
vi.mock("../AllEvaluationsDrawer", () => ({
  default: AllEvaluationsDrawerStub,
}));

// The prev/next maths has its own tests; here only the page's wiring matters.
const callListNavigation = vi.fn();
vi.mock("../useCallListNavigation", () => ({
  default: (...args) => callListNavigation(...args),
}));

const TABLE_QUERY = {
  page: 1,
  limit: 50,
  search: "",
  filters: {},
  groupBy: "goal",
};

// The query the stubbed table reports it reads.
let stubQuery = TABLE_QUERY;
// The stubbed table's calls-request error, as it reports it up.
let stubLoadError = null;

// The per-call table owns its own network hook, so stub it to a marker that
// reports its query, can open a call, and shows which call/page it follows.
function RunTraceTableStub({
  onLoadErrorChange,
  onOpenCall,
  onQueryChange,
  activeCallId,
  activePage,
  initialFilters,
  evalActions,
  rerunDisabledReason,
  onRerunScenarios,
  onRerunInRun,
  finishedOnly = false,
  liveTrials = null,
  onRerunEvalsInRun,
  onAskCalls,
  askDisabledReason,
}) {
  useEffect(() => {
    onQueryChange?.(stubQuery);
    return () => onQueryChange?.(null);
  }, [onQueryChange]);
  useEffect(() => {
    onLoadErrorChange?.(stubLoadError);
  }, [onLoadErrorChange]);
  return (
    <div>
      run-trace-table:{JSON.stringify(initialFilters || {})}
      <span>{`active:${activeCallId ?? "-"}:${activePage ?? "-"}`}</span>
      <span>
        {evalActions
          ? `eval-actions:${evalActions.runTestId}:${evalActions.canRun}:${evalActions.grading}:${evalActions.rerunPending}`
          : "eval-actions:-"}
      </span>
      {evalActions && (
        <button type="button" onClick={() => evalActions.onRerun([RERUN_EVAL])}>
          column re-run
        </button>
      )}
      <span>{`rerun-off:${rerunDisabledReason ?? "-"}`}</span>
      {onRerunScenarios && (
        <button
          type="button"
          onClick={() => onRerunScenarios(["scenario-a"], 2)}
        >
          rerun ticked
        </button>
      )}
      {onAskCalls && (
        <button type="button" onClick={() => onAskCalls(["c2", "c3"])}>
          ask ticked
        </button>
      )}
      <span>{`ask-off:${askDisabledReason ?? "-"}`}</span>
      {onRerunInRun && <span>rerun-in-run</span>}
      <span data-testid="trace-finished-only">{`${finishedOnly}:${Array.isArray(liveTrials) ? liveTrials.length : 0}`}</span>
      {onRerunEvalsInRun && <span>rerun-evals-in-run</span>}
      <button
        type="button"
        onClick={() => onOpenCall({ id: "c1", simulationCallType: "voice" })}
      >
        open c1
      </button>
    </div>
  );
}
RunTraceTableStub.propTypes = {
  onLoadErrorChange: PropTypes.func,
  initialFilters: PropTypes.object,
  onOpenCall: PropTypes.func,
  onQueryChange: PropTypes.func,
  activeCallId: PropTypes.string,
  activePage: PropTypes.number,
  evalActions: PropTypes.object,
  rerunDisabledReason: PropTypes.string,
  onRerunScenarios: PropTypes.func,
  onRerunInRun: PropTypes.func,
  finishedOnly: PropTypes.bool,
  liveTrials: PropTypes.array,
  onRerunEvalsInRun: PropTypes.func,
  onAskCalls: PropTypes.func,
  askDisabledReason: PropTypes.string,
};
vi.mock("../trace/RunTraceTable", () => ({ default: RunTraceTableStub }));
vi.mock("../CallDrawer", () => ({
  default: ({ task }) => (task ? <div>{`call-drawer:${task.id}`}</div> : null),
}));

// Analytics opens a call on its own, with no list behind it.
function RunAnalyticsStub({ onOpenCall }) {
  return (
    <button
      type="button"
      onClick={() => onOpenCall({ id: "c9", simulationCallType: "voice" })}
    >
      open from chart
    </button>
  );
}
RunAnalyticsStub.propTypes = {
  onOpenCall: PropTypes.func,
};
vi.mock("../RunAnalytics", () => ({ default: RunAnalyticsStub }));
vi.mock("../evaluate/EvaluateTab", () => ({
  default: ({ askFor, onAskCallsUsed }) => (
    <div>
      evaluate tab
      <span>{`ask-for:${askFor ? askFor.callIds.join(",") : "-"}`}</span>
      {onAskCallsUsed && (
        <button type="button" onClick={onAskCallsUsed}>
          ask used
        </button>
      )}
    </div>
  ),
}));
// What a finding's Improve agent hands RunDetail, set by the test that clicks it.
const insightsImprove = vi.hoisted(() => ({ args: null }));
vi.mock("../insights/RunInsightsTab", () => ({
  default: ({ onImproveAgent, onShowCalls }) => (
    <div>
      insights tab
      {onImproveAgent ? (
        <button
          type="button"
          onClick={() => onImproveAgent(insightsImprove.args)}
        >
          improve-agent
        </button>
      ) : null}
      <button type="button" onClick={() => onShowCalls(["c1", "c2"])}>
        show-category-calls
      </button>
    </div>
  ),
}));
vi.mock("src/components/oss-upgrade-gate", () => ({
  default: ({ feature }) => <div>upgrade gate:{feature}</div>,
}));

function CallDrawerStub({
  task,
  hasPrev,
  hasNext,
  onPrev,
  onNext,
  onClose,
  onOpenTrial,
  runLive,
  runCompletedAt,
}) {
  if (!task) return null;
  return (
    <div
      data-testid="call-drawer-stub"
      data-run-live={String(Boolean(runLive))}
      data-run-completed-at={runCompletedAt ?? ""}
    >
      {`drawer:${task.id}`}
      <span>
        {`task:${task.simulationCallType}|${task.status}|${task.scenario}|${task.persona}`}
      </span>
      <button type="button" onClick={onClose}>
        close call
      </button>
      <button type="button" onClick={onPrev} disabled={!hasPrev}>
        prev call
      </button>
      <button type="button" onClick={onNext} disabled={!hasNext}>
        next call
      </button>
      <button type="button" onClick={() => onOpenTrial("x1", 3)}>
        open trial x1 at step 3
      </button>
    </div>
  );
}
CallDrawerStub.propTypes = {
  task: PropTypes.object,
  hasPrev: PropTypes.bool,
  hasNext: PropTypes.bool,
  onPrev: PropTypes.func,
  onNext: PropTypes.func,
  onClose: PropTypes.func,
  onOpenTrial: PropTypes.func,
  runLive: PropTypes.bool,
  runCompletedAt: PropTypes.string,
};
vi.mock("../CallDrawer", () => ({ default: CallDrawerStub }));

// Resume's mutation and resume-plan query, so tests can verify both flag-off and live-view retry flows.
const resumeMutate = vi.fn();
const useRunResumePlan = vi.fn();
vi.mock(
  "src/api/simulate-environments/rerunScenarios",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useResumeRun: () => ({ mutate: resumeMutate, isPending: false }),
    useRunResumePlan: (...args) => useRunResumePlan(...args),
  }),
);

const { default: RunDetail } = await import("../RunDetail");
const { runCallsQueryOptions } = await import(
  "src/api/simulate-environments/runCalls"
);

const IDENTITY = {
  id: "ex1",
  executionId: "ex1",
  ordinal: 3,
  letter: "3",
  color: "#7857FC",
  name: "Refund Copilot",
  agentVersion: "v2",
  startedAt: "2026-09-10T09:00:00.000Z",
  finishedAt: null,
  status: "passed",
  runState: "finished",
  scenarioIds: ["scenario-a", "scenario-b"],
  trials: 3,
};

const STATS = {
  total: 12,
  passed: 8,
  failed: 4,
  failingCalls: 4,
  passRate: 74,
  durationS: 600,
  avgDurationMs: 50000,
  scores: {},
  failedCritical: 0,
  agentType: "voice",
};

const eligibleDebugRun = () =>
  useRunDetail.mockReturnValue({
    identity: IDENTITY,
    stats: { ...STATS, total: 16, passed: 12, connected: 15 },
    isLoading: false,
  });

const ENV = { id: "env-1", name: "Refund Copilot", platform: {} };

// A fixture diagnosis view-model (the shape `useDebugAnalysis` returns).
const ANALYSIS = {
  status: "completed",
  isWorking: false,
  errorMessage: null,
  groupingPending: false,
  summary: {
    measuredCalls: 12,
    brokenGoals: 1,
    brokenCalls: 3,
  },
  goals: [
    {
      goal: "exact_greeting",
      label: "Opens the call with the exact mandatory greeting",
      criteria: null,
      expected: 'the agent says exactly "Hi there."',
      brokenCallIds: ["c1", "c2", "c3"],
      testedCalls: 12,
      ways: [
        {
          id: "cluster-1",
          title: "Prepends Recording Notice",
          phrase: "prepends a recording notice to the greeting",
          callIds: ["c1", "c2"],
        },
        {
          id: "f-3",
          title: "Omits Word Book",
          phrase: "omits the word book",
          callIds: ["c3"],
        },
      ],
      unexplainedCallIds: [],
    },
  ],
  oneOffs: [
    {
      id: "f-9",
      title:
        "In call 11111111-2222-4333-8444-555555555555 the agent never gave the fare",
      phrase: "omitted price information",
      callIds: ["11111111-2222-4333-8444-555555555555"],
    },
  ],
};

const debugHook = (analysis = ANALYSIS, overrides = {}) => ({
  analysis,
  isLoading: false,
  loadError: null,
  request: vi.fn(),
  isRequesting: false,
  requestError: null,
  ...overrides,
});

const OPT_RUN = {
  id: "opt-1",
  name: "Refund fix v1",
  status: "completed",
  optimiserLabel: "ProTeGi",
  trials: 8,
  startedAt: "2026-09-16T09:00:00.000Z",
};

// `backed` defaults to true: every test in this file except the store-only one
// exercises the real (backed) run-detail route, which is what this whole
// suite predates and assumes. `client` lets a test share a spy-wrapped client,
// and any remaining props (e.g. `onStartRun`) pass straight through to RunDetail.
// The product theme carries the run colours the header badge tints from.
const theme = createTheme({
  palette: { data: Array.from({ length: 8 }, () => "#7857fc") },
});

const renderDetail = ({
  backed = true,
  envState = { evals: [] },
  client: passedClient,
  initialEntries = ["/"],
  ...props
} = {}) => {
  const client =
    passedClient ??
    new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <ThemeProvider theme={theme}>
      <QueryClientProvider client={client}>
        <MemoryRouter useTransitions={false} initialEntries={initialEntries}>
          <LocationProbe />
          <RunDetail
            env={ENV}
            envState={envState}
            backed={backed}
            testId="rt1"
            executionId="ex1"
            {...props}
          />
        </MemoryRouter>
      </QueryClientProvider>
    </ThemeProvider>,
  );
};

// Shows the URL the page wrote and whether it replaced the entry.
function LocationProbe() {
  const location = useLocation();
  const navigationType = useNavigationType();
  const navigate = useNavigate();
  return (
    <>
      <div data-testid="location">{`${location.search}|${navigationType}`}</div>
      <div data-testid="pathname">{location.pathname}</div>
      <button type="button" onClick={() => navigate("/?rowId=nope")}>
        follow link
      </button>
    </>
  );
}

const locationText = () => screen.getByTestId("location").textContent;

// The header's More actions menu holds the coding agent's brief and the exports.
const openMoreMenu = () =>
  fireEvent.click(screen.getByRole("button", { name: "More actions" }));
const moreItem = (label) =>
  screen.queryByRole("menuitem", { name: new RegExp(`^${label}`) });
const expectBlocked = (label, reason) => {
  expect(moreItem(label)).toHaveAttribute("aria-disabled", "true");
  expect(moreItem(label)).toHaveTextContent(reason);
};

const navArgs = () => callListNavigation.mock.calls.at(-1)[0];

beforeEach(() => {
  stubLoadError = null;
  stubQuery = TABLE_QUERY;
  fixLaunchOptions.mockReset();
  fixLaunchOptions.mockReturnValue({ options: undefined });
  useSelfImprovementOpen.mockReturnValue(true);
  fixMyAgentAllowed.mockReturnValue(true);
  liveViewAllowed.mockReturnValue(false);
  useLiveRun.mockReset();
  useLiveRun.mockReturnValue({
    snapshot: null,
    run: null,
    trials: [],
    isTerminal: false,
    isLoading: false,
  });
  useRunCost.mockReset();
  useRunCost.mockReturnValue({
    cost: null,
    data: null,
    isLoading: false,
    isError: false,
    isProvisional: false,
    isFinal: false,
    refetch: vi.fn(),
  });
  useRunResumePlan.mockReset();
  useRunResumePlan.mockReturnValue({
    data: undefined,
    isLoading: false,
    isError: false,
    error: null,
    refetch: vi.fn(),
  });
  insightsAllowed.mockReturnValue(false);
  codingAgentOn.mockReturnValue(false);
  enqueueSnackbar.mockReset();
  runEvaluationsAgain.mockReset();
  runEvaluationsAgain.mockReturnValue(new Promise(() => {}));
  useRunCalls.mockReset();
  useRunCalls.mockReturnValue({ tasks: [], groups: [], isLoading: false });
  useCallExecutionV3Detail.mockReset();
  useCallExecutionV3Detail.mockReturnValue({ data: undefined, error: null });
  callListNavigation.mockReset();
  callListNavigation.mockReturnValue({
    hasPrev: false,
    hasNext: true,
    onPrev: vi.fn(),
    onNext: vi.fn(),
  });
  useRunDetail.mockReturnValue({
    identity: IDENTITY,
    stats: STATS,
    isLoading: false,
  });
  useOptimizationRuns.mockReturnValue({ runs: [], isLoading: false });
  useDebugAnalysis.mockReturnValue(debugHook());
  useDrawerRunCalls.mockReturnValue({
    tasks: [
      { id: "c1", scenario: "spanish-billing · Trial 1", status: "passed" },
      { id: "c2", scenario: "spanish-billing · Trial 2", status: "failed" },
      {
        id: "11111111-2222-4333-8444-555555555555",
        scenario: "spanish-meal-policy · Trial 1",
        status: "failed",
      },
    ],
  });
});

describe("RunDetail resume", () => {
  const interrupted = (resume) =>
    useRunDetail.mockReturnValue({
      identity: { ...IDENTITY, status: "failed", runState: "failed", resume },
      stats: STATS,
      isLoading: false,
    });

  it("offers Resume on an interrupted run and says how far it got", async () => {
    resumeMutate.mockReset();
    interrupted({ resumable: true, finished: 7, unfinished: 5, history: [] });
    const user = userEvent.setup();
    renderDetail();

    expect(screen.getByText(/agent v2 · 5 not finished/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Resume" }));
    expect(resumeMutate).toHaveBeenCalledTimes(1);
  });

  it.each([
    [
      "a run that cannot resume",
      { resumable: false, finished: null, unfinished: null, history: [] },
    ],
    ["a backend that says nothing", null],
  ])("offers no Resume for %s", (_, resume) => {
    interrupted(resume);
    renderDetail();

    expect(
      screen.queryByRole("button", { name: "Resume" }),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(/not finished/)).not.toBeInTheDocument();
  });

  it("says when a run was resumed", () => {
    interrupted({
      resumable: false,
      finished: null,
      unfinished: null,
      history: [{ at: "2026-11-04T09:00:00Z", by: "u1", calls: 12 }],
    });
    renderDetail();

    expect(screen.getByText(/resumed /)).toBeInTheDocument();
  });

  it("replaces the separate Resume button with Run again -> Retry N interrupted when simulate.liveView is on", async () => {
    resumeMutate.mockReset();
    liveViewAllowed.mockReturnValue(true);
    useRunResumePlan.mockReturnValue({
      data: {
        unfinished: [
          {
            scenario_key: "cancel-subscription__t1",
            scenario_name: "Cancel annual subscription",
            trial_index: 1,
          },
          {
            scenario_key: "address-change__t1",
            scenario_name: "Update shipping address",
            trial_index: 1,
          },
        ],
        finished_count: 7,
        external_action_tools: ["send_refund_email"],
      },
      isLoading: false,
      isError: false,
      error: null,
      refetch: vi.fn(),
    });
    interrupted({ resumable: true, finished: 7, unfinished: 2, history: [] });
    const user = userEvent.setup();
    renderDetail({ onStartRun: vi.fn() });

    expect(
      screen.queryByRole("button", { name: "Resume" }),
    ).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Run again" }));
    expect(screen.getByText("Unfinished work")).toBeInTheDocument();
    await user.click(
      screen.getByRole("menuitem", { name: /Retry 2 interrupted/ }),
    );

    expect(
      screen.getByText(
        "These restart from their seed. The 7 that finished aren't charged again.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Cancel annual subscription · Trial 1"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("retry-external-action-warning"),
    ).toHaveTextContent("send_refund_email");

    await user.click(screen.getByRole("button", { name: "Retry 2" }));
    expect(resumeMutate).toHaveBeenCalledTimes(1);
  });

  it("wires Re-evaluate and Run all with current versions in Run again when simulate.liveView is on", async () => {
    liveViewAllowed.mockReturnValue(true);
    const onStartRun = vi.fn();
    useRunDetail.mockReturnValue({
      identity: {
        ...IDENTITY,
        executionStatus: "completed",
        pinnedAgentVersion: { id: "av-1", label: "v2" },
        environmentVersion: { id: "ev-1", label: "v1" },
        suiteVersion: { id: "sv-1", label: "v3" },
        split: "test",
        seed: 42,
        trials: 3,
        scenarioIds: ["s1", "s2"],
      },
      stats: STATS,
      isLoading: false,
    });
    const user = userEvent.setup();
    renderDetail({ onStartRun });

    await user.click(screen.getByRole("button", { name: "Run again" }));
    await user.click(
      screen.getByRole("menuitem", { name: /Run all again · same versions/ }),
    );
    expect(onStartRun).toHaveBeenCalledWith(["s1", "s2"], 3, {
      initialPicks: {
        agent: "av-1",
        environment: "ev-1",
        suite: "sv-1",
        split: "test",
      },
      seed: 42,
    });

    await user.click(screen.getByRole("button", { name: "Run again" }));
    await user.click(
      screen.getByRole("menuitem", { name: /Run all with current versions/ }),
    );
    expect(onStartRun).toHaveBeenLastCalledWith(["s1", "s2"], 3);

    await user.click(screen.getByRole("button", { name: "Run again" }));
    await user.click(screen.getByRole("menuitem", { name: /Re-evaluate/ }));
    expect(
      screen.getByText("all-evals-drawer:rt1:true:false"),
    ).toBeInTheDocument();
  });
});

describe("RunDetail", () => {
  it("goes back to where it was opened from when the opener says so", async () => {
    const user = userEvent.setup();
    renderDetail({
      initialEntries: [
        {
          pathname: "/run",
          state: {
            backTo: "/dashboard/simulate/environments/env-1/improvements/fix-1",
          },
        },
      ],
    });
    await user.click(screen.getByRole("button", { name: "Back" }));
    expect(screen.getByTestId("pathname").textContent).toBe(
      "/dashboard/simulate/environments/env-1/improvements/fix-1",
    );
  });

  it("renders the identity header with the real ordinal, agent, status and task count", async () => {
    useRunDetail.mockReturnValue({
      identity: IDENTITY,
      stats: STATS,
      isLoading: false,
    });
    renderDetail();

    expect(screen.getByText("Run 3")).toBeInTheDocument();
    // The lifecycle remains Completed even when some calls fail.
    expect(screen.getByText("Completed")).toBeInTheDocument();
    // The sub-line keeps the agent; the env name and task count are in its
    // hover card.
    await userEvent.setup().hover(screen.getByText(/^agent v2/));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      /Refund Copilot · 12 tasks/,
    );
    expect(
      screen.getByRole("tab", { name: /Test runs \(12\)/ }),
    ).toBeInTheDocument();
  });

  it("puts the scenario version and seed in the sub-line's hover card", async () => {
    useRunDetail.mockReturnValue({
      identity: {
        ...IDENTITY,
        suiteVersion: { id: "s3", label: "v3" },
        seed: "7902",
      },
      stats: STATS,
      isLoading: false,
    });
    renderDetail();

    await userEvent.setup().hover(screen.getByText(/^agent v2/));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      /Refund Copilot · 12 tasks · scenarios v3 · seed 7902/,
    );
  });

  it("opens the sub-line's hover card on keyboard focus and keeps its visible text as the name", async () => {
    useRunDetail.mockReturnValue({
      identity: {
        ...IDENTITY,
        environmentVersion: { id: "e2", label: "v2" },
        suiteVersion: { id: "s3", label: "v3" },
        seed: "7902",
      },
      stats: STATS,
      isLoading: false,
    });
    renderDetail();
    const user = userEvent.setup();
    // It names the scenarios version too: that is what often changes between runs.
    const subLine = screen.getByText(/^agent v2 · env v2 · scenarios v3/);
    expect(subLine).toHaveAttribute("tabindex", "0");
    // The hover text describes it; it must not replace the visible name.
    expect(subLine).not.toHaveAttribute("aria-label");

    for (let i = 0; i < 30 && document.activeElement !== subLine; i += 1) {
      await user.tab();
    }
    expect(subLine).toHaveFocus();
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent(/scenarios v3 · seed 7902/);
    expect(subLine).toHaveAttribute("aria-describedby", tip.id);
  });

  // The first frame must already be this page: no made-up "Run complete"
  // title, environment sub-line or zero task count swapping for the run's own.
  it("holds placeholders, not a made-up title, while the run summary loads", () => {
    useRunDetail.mockReturnValue({
      identity: null,
      stats: STATS,
      isLoading: true,
    });
    renderDetail();
    expect(screen.getByTestId("run-title-skeleton")).toBeInTheDocument();
    expect(screen.queryByText("Run complete")).toBeNull();
    expect(screen.queryByText("Refund Copilot")).toBeNull();
    expect(screen.queryByText(/^agent -/)).toBeNull();
    expect(screen.getByRole("tab", { name: "Test runs" })).toBeInTheDocument();
  });

  it("names the environment, not 'agent -', when the run summary fails", () => {
    useRunDetail.mockReturnValue({
      identity: null,
      stats: STATS,
      isLoading: false,
      error: new Error("boom"),
    });
    renderDetail();
    expect(screen.queryByTestId("run-title-skeleton")).toBeNull();
    expect(screen.getByText("Run")).toBeInTheDocument();
    expect(screen.getByText("Refund Copilot")).toBeInTheDocument();
    expect(screen.queryByText(/^agent -/)).toBeNull();
  });

  // On "Test runs" the calls table feeds the header and the header's own read
  // is off, so the table's failed request has to end the wait too.
  it("drops the placeholders when the calls request fails on Test runs", () => {
    useRunDetail.mockReturnValue({
      identity: null,
      stats: STATS,
      isLoading: false,
      error: null,
    });
    stubLoadError = new Error("404");
    renderDetail();
    expect(screen.getByRole("tab", { name: "Test runs" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.queryByTestId("run-title-skeleton")).toBeNull();
    expect(screen.getByText("Run")).toBeInTheDocument();
    expect(screen.getByText("Refund Copilot")).toBeInTheDocument();
  });

  it("disables Run evals and Export when the calls request fails", () => {
    useRunDetail.mockReturnValue({
      identity: null,
      stats: STATS,
      isLoading: false,
      error: null,
    });
    stubLoadError = new Error("404");
    renderDetail();

    expect(screen.getByRole("button", { name: /Run evals/ })).toBeDisabled();
    openMoreMenu();
    expectBlocked("Export CSV", "This run couldn’t be loaded.");
  });

  it("keeps Run evals and Export usable when a refresh fails on a loaded run", () => {
    useRunDetail.mockReturnValue({
      identity: IDENTITY,
      stats: STATS,
      isLoading: false,
      error: new Error("503"),
    });
    stubLoadError = new Error("503");
    renderDetail();

    expect(screen.getByRole("button", { name: /Run evals/ })).toBeEnabled();
    openMoreMenu();
    expect(moreItem("Export CSV")).not.toHaveAttribute("aria-disabled");
  });

  it("disables Run evals and Export when the run detail request fails", () => {
    useRunDetail.mockReturnValue({
      identity: null,
      stats: STATS,
      isLoading: false,
      error: new Error("404"),
    });
    renderDetail();

    expect(screen.getByRole("button", { name: /Run evals/ })).toBeDisabled();
    openMoreMenu();
    expectBlocked("Export CSV", "This run couldn’t be loaded.");
  });

  it.each([
    ["all passed", 12, 0],
    ["all failed", 0, 12],
    ["no conclusive outcomes", 0, 0],
  ])("shows Completed for a completed run with %s", (_, passed, failed) => {
    useRunDetail.mockReturnValue({
      identity: IDENTITY,
      stats: { ...STATS, passed, failed },
      isLoading: false,
    });
    renderDetail();
    expect(screen.getByText("Completed")).toBeInTheDocument();
    expect(screen.queryByText("Passed")).toBeNull();
    expect(screen.queryByText("Failed")).toBeNull();
  });

  it("shows Queued for a pending run", () => {
    useRunDetail.mockReturnValue({
      identity: { ...IDENTITY, runState: "queued", status: "running" },
      stats: { ...STATS, passed: 0, failed: 0 },
      isLoading: false,
    });
    renderDetail();
    expect(screen.getByText("Queued")).toBeInTheDocument();
    expect(screen.queryByText("Running")).toBeNull();
    expect(
      screen.getByRole("button", { name: /Debug failures/ }),
    ).toBeDisabled();
  });

  it("does not show a Failed verdict while the run is still loading", () => {
    // Loading: identity null and zeroed stats must not read as "Failed".
    useRunDetail.mockReturnValue({
      identity: null,
      stats: { total: 0, passed: 0, failed: 0, passRate: 0, scores: {} },
      isLoading: true,
    });
    renderDetail();
    expect(screen.queryByText("Failed")).toBeNull();
  });

  it("offers Stop simulation in the header only while the run can be stopped", () => {
    useRunDetail.mockReturnValue({
      identity: {
        ...IDENTITY,
        runState: "running",
        status: "running",
        stoppable: true,
      },
      stats: STATS,
      isLoading: false,
    });
    const { unmount } = renderDetail();
    expect(
      screen.getByRole("button", { name: "Stop simulation" }),
    ).toHaveTextContent("Stop simulation");
    unmount();

    useRunDetail.mockReturnValue({
      identity: IDENTITY,
      stats: STATS,
      isLoading: false,
    });
    renderDetail();
    expect(
      screen.queryByRole("button", { name: "Stop simulation" }),
    ).toBeNull();
  });

  it("heads a fix's check run with its fix, not a run number, and offers no Stop", () => {
    useRunDetail.mockReturnValue({
      identity: {
        ...IDENTITY,
        runState: "running",
        status: "running",
        stoppable: true,
        fixRun: { id: "fix-1", label: "c2-target" },
      },
      stats: STATS,
      isLoading: false,
    });
    renderDetail();

    expect(screen.getByText(/^Check run c2-target for/)).toHaveTextContent(
      "Check run c2-target for this Epoch",
    );
    expect(screen.getByText(/^agent v2/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "this Epoch" })).toHaveAttribute(
      "href",
      "/dashboard/simulate/environments/env-1/improvements/fix-1",
    );
    expect(screen.queryByText(/^Run 3/)).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Stop simulation" }),
    ).toBeNull();
  });

  it("offers no Re-run or Debug failures on a fix's check run", () => {
    const fixRun = { id: "fix-1", label: "c2-target" };
    useRunDetail.mockReturnValue({
      identity: { ...IDENTITY, fixRun },
      stats: STATS,
      isLoading: false,
    });
    renderDetail({ onStartRun: vi.fn() });

    expect(screen.queryByRole("button", { name: /Run again/ })).toBeNull();
    expect(screen.queryByRole("button", { name: "rerun ticked" })).toBeNull();
    expect(screen.queryByText("rerun-in-run")).toBeNull();
    expect(screen.queryByText("rerun-evals-in-run")).toBeNull();
    expect(screen.queryByRole("button", { name: "Debug failures" })).toBeNull();
  });

  it("offers Compare with original run on a completed check run with a source execution", async () => {
    const user = userEvent.setup();
    useRunDetail.mockReturnValue({
      identity: {
        ...IDENTITY,
        ordinal: null,
        executionStatus: "completed",
        fixRun: {
          id: "fix-1",
          label: "c2-target",
          source_execution_id: "src-exec-1",
        },
      },
      stats: STATS,
      isLoading: false,
    });
    renderDetail();

    const compareButton = screen.getByRole("button", {
      name: "Compare with original run",
    });
    expect(compareButton).toBeInTheDocument();

    await user.click(compareButton);
    expect(screen.getByTestId("pathname").textContent).toBe(
      "/dashboard/simulate/environments/env-1/compare",
    );
    expect(locationText()).toBe("?runs=src-exec-1,ex1|PUSH");
  });

  it.each([
    ["a normal run", { executionStatus: "completed", fixRun: null }],
    [
      "a check run with no source execution",
      {
        ordinal: null,
        executionStatus: "completed",
        fixRun: {
          id: "fix-1",
          label: "c2-target",
          source_execution_id: null,
        },
      },
    ],
    [
      "an unfinished check run",
      {
        ordinal: null,
        status: "running",
        runState: "running",
        executionStatus: "running",
        fixRun: {
          id: "fix-1",
          label: "c2-target",
          source_execution_id: "src-exec-1",
        },
      },
    ],
  ])("hides Compare with original run for %s", (_, overrides) => {
    useRunDetail.mockReturnValue({
      identity: { ...IDENTITY, ...overrides },
      stats: STATS,
      isLoading: false,
    });
    renderDetail();

    expect(
      screen.queryByRole("button", { name: "Compare with original run" }),
    ).toBeNull();
  });

  it("shows Cancelling in the header while a stopped run winds down", () => {
    useRunDetail.mockReturnValue({
      identity: {
        ...IDENTITY,
        runState: "cancelling",
        status: "cancelling",
        stoppable: false,
      },
      stats: STATS,
      isLoading: false,
    });
    renderDetail();

    expect(screen.getByText("Cancelling")).toBeInTheDocument();
    expect(screen.queryByText("Running")).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Stop simulation" }),
    ).toBeNull();
  });

  it.each(["running", "cancelling"])(
    "disables the header actions while the run is %s",
    (status) => {
      useRunDetail.mockReturnValue({
        identity: {
          ...IDENTITY,
          runState: status,
          status,
          stoppable: status === "running",
        },
        stats: STATS,
        isLoading: false,
      });
      renderDetail();

      for (const name of [/Run evals/, /Debug failures/]) {
        expect(screen.getByRole("button", { name })).toBeDisabled();
      }
      // Stop stays available — it is the one action a live run needs.
      if (status === "running") {
        expect(
          screen.getByRole("button", { name: "Stop simulation" }),
        ).toBeEnabled();
      }
      openMoreMenu();
      expectBlocked(
        "Export CSV",
        "Wait for this run to finish before exporting.",
      );
    },
  );

  it("keeps the evaluations reachable while a finished run is graded again", () => {
    useRunDetail.mockReturnValue({
      identity: {
        ...IDENTITY,
        status: "running",
        executionStatus: "evaluating",
        stoppable: false,
      },
      stats: STATS,
      isLoading: false,
    });
    renderDetail();

    expect(screen.getByRole("button", { name: /Run evals/ })).toBeEnabled();
    expect(
      screen.getByRole("button", { name: /Debug failures/ }),
    ).toBeDisabled();
    openMoreMenu();
    expectBlocked(
      "Export CSV",
      "Wait for this run to finish before exporting.",
    );
  });

  describe("Run Epoch", () => {
    const scenario = (key, evidence, failing) => ({
      key,
      name: key,
      passed: !failing,
      failing_sub_goals: failing ? ["booked"] : [],
      evidence_import_id: evidence,
    });
    const finished = () =>
      useRunDetail.mockReturnValue({
        identity: IDENTITY,
        stats: STATS,
        isLoading: false,
      });

    it("starts a fix on the failing cases an evidence import added", async () => {
      const user = userEvent.setup();
      finished();
      fixLaunchOptions.mockReturnValue({
        options: {
          scenarios: [
            scenario("evidence-a", "import-1", true),
            scenario("ordinary", null, true),
            scenario("evidence-b", "import-1", false),
          ],
        },
      });
      renderDetail();

      // It says which cases Epoch starts from.
      await user.hover(screen.getByRole("button", { name: "Run Epoch" }));
      expect(await screen.findByRole("tooltip")).toHaveTextContent(
        "Starts an epoch from the 1 failing scenario that came from imported evidence.",
      );
      await user.click(screen.getByRole("button", { name: "Run Epoch" }));

      expect(screen.getByText("launch-fix:ex1")).toBeInTheDocument();
      expect(screen.getByText("fix-targets:evidence-a")).toBeInTheDocument();
      // Nothing added silently: the form says where its cases came from.
      expect(
        screen.getByText("fix-note:1 failing scenario from imported evidence"),
      ).toBeInTheDocument();
      expect(fixLaunchOptions).toHaveBeenLastCalledWith("ex1", {
        enabled: true,
      });
    });

    it("tops up with the run's other failing cases to reach the minimum, imported first", async () => {
      const user = userEvent.setup();
      finished();
      fixLaunchOptions.mockReturnValue({
        options: {
          limits: { scenarios_min: 3 },
          scenarios: [
            scenario("ordinary-1", null, true),
            scenario("evidence-a", "import-1", true),
            scenario("ordinary-2", null, false),
            scenario("ordinary-3", null, true),
            scenario("ordinary-4", null, true),
          ],
        },
      });
      renderDetail();

      await user.click(screen.getByRole("button", { name: "Run Epoch" }));

      expect(
        screen.getByText("fix-targets:evidence-a,ordinary-1,ordinary-3"),
      ).toBeInTheDocument();
      expect(
        screen.getByText(
          "fix-note:1 from imported evidence, 2 more failing scenarios from this run to reach the minimum",
        ),
      ).toBeInTheDocument();
    });

    it("locks the exports, Run Epoch and Debug failures for a Viewer, saying why", async () => {
      const user = userEvent.setup();
      vi.mocked(useSimulationAccess).mockReturnValue({
        canEdit: false,
        canRun: false,
      });
      finished();
      fixLaunchOptions.mockReturnValue({
        options: { scenarios: [scenario("evidence-a", "import-1", true)] },
      });
      try {
        renderDetail();

        for (const [name, reason] of [
          ["Run Epoch", "You don't have permission to start runs."],
          ["Debug failures", "You don't have permission to start runs."],
        ]) {
          const button = screen.getByRole("button", { name });
          expect(button).toBeDisabled();
          await user.hover(button.parentElement);
          expect(await screen.findByRole("tooltip")).toHaveTextContent(reason);
          await user.unhover(button.parentElement);
          await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());
        }
        openMoreMenu();
        expectBlocked(
          "Export CSV",
          "You don't have permission to export run results.",
        );
      } finally {
        vi.mocked(useSimulationAccess).mockReturnValue({
          canEdit: true,
          canRun: true,
        });
      }
    });

    it.each([
      ["failed", null],
      ["pending", null],
      ["not_requested", null],
      ["failed", "import-1"],
      ["completed", null],
      ["completed", "import-1"],
    ])(
      "reports diagnosis availability without requesting analysis: %s, import %s",
      async (status, evidence) => {
        const request = vi.fn();
        useDebugAnalysis.mockReturnValue(
          debugHook({ ...ANALYSIS, status }, { request }),
        );
        fixLaunchOptions.mockReturnValue({
          options: { scenarios: [scenario("case", evidence, true)] },
        });
        renderDetail();
        await userEvent
          .setup()
          .click(screen.getByRole("button", { name: "Run Epoch" }));
        expect(screen.getByText("launch-fix:ex1")).toBeInTheDocument();
        expect(useDebugAnalysis).toHaveBeenCalledWith("ex1", { poll: false });
        expect(useDebugAnalysis).toHaveBeenCalledWith("ex1", { poll: true });
        expect(launchFix.props.diagnosisUnavailable).toBe(
          status !== "completed",
        );
        expect(launchFix.props.initialTargets).toEqual(
          evidence ? ["case"] : undefined,
        );
        expect(request).not.toHaveBeenCalled();
      },
    );

    it.each([
      { status: "running" },
      { fixRun: { id: "check", label: "check" } },
    ])(
      "does not offer Epoch for live or check runs with cached options",
      (identity) => {
        useRunDetail.mockReturnValue({
          identity: { ...IDENTITY, ...identity },
          stats: STATS,
        });
        fixLaunchOptions.mockReturnValue({
          options: { scenarios: [scenario("ordinary", null, true)] },
        });
        renderDetail();
        expect(screen.queryByRole("button", { name: "Run Epoch" })).toBeNull();
      },
    );

    it("is not offered when all cases passed", () => {
      finished();
      fixLaunchOptions.mockReturnValue({
        options: {
          scenarios: [
            scenario("ordinary", null, false),
            scenario("evidence-b", "import-1", false),
          ],
        },
      });
      renderDetail();

      expect(screen.queryByRole("button", { name: "Run Epoch" })).toBeNull();
    });

    it("reads nothing for an org without Fix my agent", () => {
      finished();
      fixMyAgentAllowed.mockReturnValue(false);
      renderDetail();

      expect(fixLaunchOptions).toHaveBeenLastCalledWith("ex1", {
        enabled: false,
      });
      expect(screen.queryByRole("button", { name: "Run Epoch" })).toBeNull();
    });
  });

  it("enables the header actions once the run has finished", () => {
    useRunDetail.mockReturnValue({
      identity: IDENTITY,
      stats: STATS,
      isLoading: false,
    });
    renderDetail();

    for (const name of [/Run evals/, /Debug failures/]) {
      expect(screen.getByRole("button", { name })).toBeEnabled();
    }
    openMoreMenu();
    expect(moreItem("Export CSV")).not.toHaveAttribute("aria-disabled");
  });

  it("keeps Debug failures enabled to retry a failed diagnosis read even when counts block a new diagnosis", () => {
    useRunDetail.mockReturnValue({
      identity: IDENTITY,
      stats: { ...STATS, connected: null },
      isLoading: false,
    });
    useDebugAnalysis.mockReturnValue(
      debugHook(
        { ...ANALYSIS, status: "not_requested" },
        { loadError: new Error("Network Error") },
      ),
    );
    renderDetail();

    expect(
      screen.getByRole("button", { name: /Debug failures/ }),
    ).toBeEnabled();
  });

  it("shows terminal execution failure despite partial call success", () => {
    useRunDetail.mockReturnValue({
      identity: { ...IDENTITY, runState: "failed", status: "failed" },
      stats: STATS,
      isLoading: false,
    });
    renderDetail();

    expect(screen.getByText("Failed")).toBeInTheDocument();
  });

  it("opens the run's evaluations from the header, and the add flow from there", async () => {
    useRunDetail.mockReturnValue({
      identity: { ...IDENTITY, executionStatus: "completed" },
      stats: STATS,
      isLoading: false,
    });
    const user = userEvent.setup();
    renderDetail();

    expect(screen.queryByRole("button", { name: "Add evals" })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Run evals" }));
    expect(
      screen.getByText("all-evals-drawer:rt1:true:false"),
    ).toBeInTheDocument();

    expect(screen.queryByText(/^add-evals-drawer:/)).toBeNull();
    await user.click(screen.getByRole("button", { name: "open add flow" }));
    expect(screen.getByText("add-evals-drawer:ex1")).toBeInTheDocument();
  });

  it("gives the table's eval column menus this run's gating", () => {
    useRunDetail.mockReturnValue({
      identity: { ...IDENTITY, executionStatus: "completed" },
      stats: STATS,
      isLoading: false,
    });
    renderDetail();
    expect(
      screen.getByText("eval-actions:rt1:true:false:false"),
    ).toBeInTheDocument();
  });

  it("holds the column menus' re-runs while the run is being graded", () => {
    useRunDetail.mockReturnValue({
      identity: { ...IDENTITY, executionStatus: "evaluating" },
      stats: STATS,
      isLoading: false,
    });
    renderDetail();
    expect(
      screen.getByText("eval-actions:rt1:false:true:false"),
    ).toBeInTheDocument();
  });

  it("holds the column menus' re-runs while one sent from the drawer is on its way", async () => {
    useRunDetail.mockReturnValue({
      identity: { ...IDENTITY, executionStatus: "completed" },
      stats: STATS,
      isLoading: false,
    });
    const user = userEvent.setup();
    renderDetail();

    await user.click(screen.getByRole("button", { name: "Run evals" }));
    expect(screen.getByText("drawer-rerun-pending:false")).toBeInTheDocument();
    expect(
      screen.getByText("eval-actions:rt1:true:false:false"),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "drawer re-run" }));
    await user.click(screen.getByText("Run Evaluations"));

    expect(runEvaluationsAgain).toHaveBeenCalledTimes(1);
    expect(runEvaluationsAgain).toHaveBeenCalledWith("env-1", "ex1", ["c1"]);
    expect(
      await screen.findByText("eval-actions:rt1:true:false:true"),
    ).toBeInTheDocument();
    expect(screen.getByText("drawer-rerun-pending:true")).toBeInTheDocument();
  });

  it("holds the drawer's re-runs while one sent from a column menu is on its way", async () => {
    useRunDetail.mockReturnValue({
      identity: { ...IDENTITY, executionStatus: "completed" },
      stats: STATS,
      isLoading: false,
    });
    const user = userEvent.setup();
    renderDetail();

    await user.click(screen.getByRole("button", { name: "Run evals" }));
    await user.click(screen.getByRole("button", { name: "column re-run" }));
    await user.click(screen.getByText("Run Evaluations"));

    expect(runEvaluationsAgain).toHaveBeenCalledWith("env-1", "ex1", ["c1"]);
    expect(
      await screen.findByText("drawer-rerun-pending:true"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("eval-actions:rt1:true:false:true"),
    ).toBeInTheDocument();
  });

  it("lets the drawer grade only once the run has finished", async () => {
    useRunDetail.mockReturnValue({
      identity: {
        ...IDENTITY,
        status: "running",
        executionStatus: "evaluating",
      },
      stats: STATS,
      isLoading: false,
    });
    const user = userEvent.setup();
    renderDetail();

    await user.click(screen.getByRole("button", { name: "Run evals" }));
    expect(
      screen.getByText("all-evals-drawer:rt1:false:true"),
    ).toBeInTheDocument();
  });

  it.each([
    ["evaluating", "completed", false],
    ["running", "completed", false],
    ["cancelling", "cancelled", false],
    ["completed", "completed", true],
  ])(
    "refreshes result caches after %s → %s (grading pending: %s)",
    (from, to, pending) => {
      const client = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      const invalidate = vi.spyOn(client, "invalidateQueries");
      // Build a fresh element each call so RunDetail re-renders.
      const tree = () => (
        <ThemeProvider theme={theme}>
          <QueryClientProvider client={client}>
            <MemoryRouter>
              <RunDetail
                env={ENV}
                envState={{ evals: [] }}
                backed
                testId="rt1"
                executionId="ex1"
              />
            </MemoryRouter>
          </QueryClientProvider>
        </ThemeProvider>
      );

      useRunDetail.mockReturnValue({
        identity: {
          ...IDENTITY,
          status: "running",
          executionStatus: from,
          scoringPending: pending,
        },
        stats: STATS,
        isLoading: false,
      });
      const { rerender } = render(tree());
      expect(invalidate).not.toHaveBeenCalledWith({
        queryKey: ["simulation-run-analytics-v3", "ex1"],
      });
      expect(invalidate).not.toHaveBeenCalledWith({
        queryKey: ["simulation-call-detail-v3"],
      });

      useRunDetail.mockReturnValue({
        identity: { ...IDENTITY, executionStatus: to, scoringPending: false },
        stats: STATS,
        isLoading: false,
      });
      rerender(tree());
      // The header and every calls page, filtered ones included.
      expect(invalidate).toHaveBeenCalledWith({
        queryKey: ["simulation-run-results-v3", "ex1"],
      });
      expect(invalidate).toHaveBeenCalledWith({
        queryKey: ["test-execution-detail", "KPIS", "ex1"],
      });
      expect(invalidate).toHaveBeenCalledWith({
        queryKey: ["simulation-run-analytics-v3", "ex1"],
      });
      expect(invalidate).toHaveBeenCalledWith({
        queryKey: ["harness-run-compare"],
      });
      expect(invalidate).toHaveBeenCalledWith({
        queryKey: ["simulation-call-detail-v3"],
      });
    },
  );

  it("reloads a filtered calls page once the whole run's grading finishes", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    // The table filtered to Failed. None of its calls was grading, so it
    // stopped polling; its next read finds a call whose verdict just failed.
    const { queryKey } = runCallsQueryOptions("ex1", {
      ...TABLE_QUERY,
      filters: { status: ["failed"] },
      unit: "scenario",
    });
    const readFailed = vi
      .fn()
      .mockResolvedValueOnce([])
      .mockResolvedValue(["c7"]);
    function FailedCalls() {
      const { data } = useQuery({
        queryKey,
        queryFn: readFailed,
        staleTime: Infinity,
      });
      return <div>{`failed-calls:${(data ?? []).join(",")}`}</div>;
    }
    const tree = () => (
      <ThemeProvider theme={theme}>
        <QueryClientProvider client={client}>
          <MemoryRouter>
            <FailedCalls />
            <RunDetail
              env={ENV}
              envState={{ evals: [] }}
              backed
              testId="rt1"
              executionId="ex1"
            />
          </MemoryRouter>
        </QueryClientProvider>
      </ThemeProvider>
    );
    const grading = (scoringPending) =>
      useRunDetail.mockReturnValue({
        identity: { ...IDENTITY, executionStatus: "completed", scoringPending },
        stats: STATS,
        isLoading: false,
      });

    grading(true);
    const { rerender } = render(tree());
    await waitFor(() =>
      expect(client.getQueryState(queryKey)?.status).toBe("success"),
    );
    expect(screen.getByText("failed-calls:")).toBeInTheDocument();

    grading(false);
    rerender(tree());
    expect(await screen.findByText("failed-calls:c7")).toBeInTheDocument();
    expect(readFailed).toHaveBeenCalledTimes(2);
  });

  it("falls back to the store-only picker for a non-backed environment reached via ?mockRuns=1", async () => {
    useRunDetail.mockReturnValue({
      identity: IDENTITY,
      stats: STATS,
      isLoading: false,
    });
    const user = userEvent.setup();
    renderDetail({ backed: false, envState: { evals: ["preset-eval"] } });
    expect(screen.getByText("eval-actions:-")).toBeInTheDocument();

    expect(screen.queryByText(/^add-evals-drawer:/)).toBeNull();
    await user.click(screen.getByRole("button", { name: "Add evals" }));

    // The store-only fixture picker opens, fed the client envState …
    expect(screen.getByText("add-evals-drawer-fixture:1")).toBeInTheDocument();
    // … and the real API picker never mounts — it would 404/error against a
    // client-minted id that has no `/harness-environments/{id}/` backend.
    expect(screen.queryByText(/^add-evals-drawer:/)).toBeNull();
  });

  it("invalidates the optimization runs on launch without a detached-client crash", async () => {
    // refetchOptimizations was a detached invalidateQueries, which throws on
    // this.#queryCache in react-query v5.
    useRunDetail.mockReturnValue({
      identity: IDENTITY,
      stats: STATS,
      isLoading: false,
    });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const invalidateSpy = vi.spyOn(client, "invalidateQueries");
    const user = userEvent.setup();
    useOptimizationRuns.mockReturnValue({ runs: [OPT_RUN], isLoading: false });
    renderDetail({ client });
    await user.click(screen.getByRole("tab", { name: /Trials/ }));
    await user.click(
      screen.getByRole("button", { name: "Launch optimization" }),
    );
    // The optimizer form's onSuccess flows through the real launch drawer to
    // onLaunched → queryClient.invalidateQueries.
    await user.click(screen.getByRole("button", { name: "form-success" }));

    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["agent-optimization-runs", "ex1"],
    });
  });

  const runWholeRunAgain = async (user) => {
    await user.click(screen.getByRole("button", { name: /Run again/ }));
    await user.click(
      screen.getByRole("menuitem", { name: /Run the whole run again/ }),
    );
  };

  it("keeps the table's Re-run off while a run is starting", () => {
    useRunDetail.mockReturnValue({
      identity: IDENTITY,
      stats: STATS,
      isLoading: false,
    });
    renderDetail({ onStartRun: vi.fn(), runStarting: true });

    expect(screen.getByText("rerun-off:Starting the run…")).toBeInTheDocument();
  });

  it("re-runs the run's failed or flaky scenarios, marked as a re-run of this run", async () => {
    const user = userEvent.setup();
    const onStartRun = vi.fn();
    reliability = {
      rows: [
        { scenario_key: "scenario-a", verdict: "failed" },
        { scenario_key: "scenario-b", verdict: "flaky" },
        { scenario_key: "scenario-c", verdict: "failed" },
      ],
    };
    useRunDetail.mockReturnValue({
      identity: IDENTITY,
      stats: STATS,
      isLoading: false,
    });
    renderDetail({ onStartRun });

    await user.click(screen.getByRole("button", { name: /Run again/ }));
    await user.click(screen.getByRole("menuitem", { name: /Re-run 2 failed/ }));
    expect(onStartRun).toHaveBeenLastCalledWith(
      ["scenario-a", "scenario-c"],
      3,
      expect.objectContaining({
        rerun: { sourceRunId: "ex1", only: "failed" },
      }),
    );

    await user.click(screen.getByRole("button", { name: /Run again/ }));
    await user.click(
      screen.getByRole("menuitem", { name: /Re-run 1 flaky · 5 trials/ }),
    );
    expect(onStartRun).toHaveBeenLastCalledWith(
      ["scenario-b"],
      5,
      expect.objectContaining({ rerun: { sourceRunId: "ex1", only: "flaky" } }),
    );
    reliability = null;
  });

  it("re-runs the whole run from the header", async () => {
    const user = userEvent.setup();
    const onStartRun = vi.fn();
    useRunDetail.mockReturnValue({
      identity: IDENTITY,
      stats: STATS,
      isLoading: false,
    });
    renderDetail({ onStartRun });

    await runWholeRunAgain(user);
    expect(onStartRun).toHaveBeenCalledWith(["scenario-a", "scenario-b"], 3, {
      initialPicks: {
        agent: undefined,
        environment: undefined,
        suite: undefined,
      },
    });
  });

  it("re-runs with the versions the run was pinned to pre-selected", async () => {
    const user = userEvent.setup();
    const onStartRun = vi.fn();
    useRunDetail.mockReturnValue({
      identity: {
        ...IDENTITY,
        pinnedAgentVersion: { id: "a4", label: "v4" },
        environmentVersion: { id: "e1", label: "v1" },
        suiteVersion: { id: "s2", label: "v2" },
      },
      stats: STATS,
      isLoading: false,
    });
    renderDetail({ onStartRun });

    await runWholeRunAgain(user);
    expect(onStartRun).toHaveBeenCalledWith(["scenario-a", "scenario-b"], 3, {
      initialPicks: { agent: "a4", environment: "e1", suite: "s2" },
    });
  });

  it("re-runs a split run on its split", async () => {
    const user = userEvent.setup();
    const onStartRun = vi.fn();
    useRunDetail.mockReturnValue({
      identity: {
        ...IDENTITY,
        environmentVersion: { id: "e1", label: "v1" },
        suiteVersion: { id: "s2", label: "v2" },
        split: "test",
        lockedVersion: { id: "lv1", label: "2026.11.1", locked: true },
      },
      stats: STATS,
      isLoading: false,
    });
    renderDetail({ onStartRun });

    await runWholeRunAgain(user);
    expect(onStartRun.mock.calls[0][2].initialPicks).toMatchObject({
      environment: "e1",
      suite: "s2",
      split: "test",
    });
  });

  it("opens ticked calls of a split run on All scenarios, the split still offered", async () => {
    const user = userEvent.setup();
    const onStartRun = vi.fn();
    useRunDetail.mockReturnValue({
      identity: { ...IDENTITY, split: "test" },
      stats: STATS,
      isLoading: false,
    });
    renderDetail({ onStartRun });

    await user.click(screen.getByRole("button", { name: "rerun ticked" }));
    expect(onStartRun.mock.calls[0][0]).toEqual(["scenario-a"]);
    expect(onStartRun.mock.calls[0][2].initialPicks.split).toBeUndefined();
  });

  it("hides Run Epoch in Debug failures for hosted non-code agents and shows the diagnosis-only note", async () => {
    eligibleDebugRun();
    const user = userEvent.setup();
    renderDetail({
      env: { ...ENV, agentMode: "connect_only", source: { kind: "vapi" } },
    });

    // Header Run Epoch is hidden for hosted non-code agents before opening Debug failures.
    expect(
      screen.queryByRole("button", { name: "Run Epoch" }),
    ).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Debug failures" }));
    expect(await screen.findByTestId("diagnosis-only-note")).toHaveTextContent(
      "Diagnosis only — this agent runs outside Future AGI. Apply changes where it is hosted.",
    );
    expect(
      screen.queryByRole("button", { name: "Run Epoch" }),
    ).not.toBeInTheDocument();
  });

  it("names the run's locked version and split in the sub-line's hover card", async () => {
    useRunDetail.mockReturnValue({
      identity: {
        ...IDENTITY,
        pinnedAgentVersion: { id: "a4", label: "v4" },
        environmentVersion: { id: "e2", label: "v2" },
        suiteVersion: { id: "s3", label: "v3" },
        split: "train",
        lockedVersion: { id: "lv1", label: "2026.11.1", locked: true },
      },
      stats: STATS,
      isLoading: false,
    });
    renderDetail();

    expect(screen.getByText("Run 3")).toBeInTheDocument();
    await userEvent.setup().hover(screen.getByText(/^agent v4 · env v2/));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      /scenarios v3 · lock 2026\.11\.1 · train/,
    );
  });

  it("re-runs ticked calls with the run's versions pre-selected", async () => {
    const user = userEvent.setup();
    const onStartRun = vi.fn();
    useRunDetail.mockReturnValue({
      identity: {
        ...IDENTITY,
        pinnedAgentVersion: { id: "a4", label: "v4" },
        environmentVersion: { id: "e1", label: "v1" },
        suiteVersion: { id: "s2", label: "v2" },
        seed: "7902065059689103066",
      },
      stats: STATS,
      isLoading: false,
    });
    renderDetail({ onStartRun });

    await user.click(screen.getByRole("button", { name: "rerun ticked" }));
    expect(onStartRun).toHaveBeenCalledWith(["scenario-a"], 2, {
      initialPicks: { agent: "a4", environment: "e1", suite: "s2" },
      seed: "7902065059689103066",
    });
  });

  it("names the run's pinned versions and tags an agent that differs", () => {
    useRunDetail.mockReturnValue({
      identity: {
        ...IDENTITY,
        pinnedAgentVersion: { id: "a4", label: "v4" },
        environmentVersion: { id: "e2", label: "v2" },
        suiteVersion: { id: "s3", label: "v3" },
        agentDiffers: true,
      },
      stats: STATS,
      isLoading: false,
    });
    renderDetail();

    expect(screen.getByText("Run 3")).toBeInTheDocument();
    expect(screen.getByText(/^agent v4 · env v2/)).toBeInTheDocument();
    expect(screen.getByText("A4 differs from E2")).toBeInTheDocument();
  });

  it("falls back to the recorded agent version when the run has no agent pin", () => {
    useRunDetail.mockReturnValue({
      identity: {
        ...IDENTITY,
        pinnedAgentVersion: null,
        environmentVersion: { id: "e2", label: "v2" },
        agentDiffers: true,
      },
      stats: STATS,
      isLoading: false,
    });
    renderDetail();

    expect(screen.getByText(/^agent v2 · env v2/)).toBeInTheDocument();
    expect(
      screen.getByText("Agent differs from its environment version"),
    ).toBeInTheDocument();
  });

  it("shows no differs tag for a run whose agent matches", () => {
    useRunDetail.mockReturnValue({
      identity: IDENTITY,
      stats: STATS,
      isLoading: false,
    });
    renderDetail();

    expect(screen.getByText("Run 3")).toBeInTheDocument();
    expect(screen.getByText(/^agent v2/)).toBeInTheDocument();
    expect(screen.queryByText(/differs from/)).toBeNull();
  });

  it("keeps the header Run again off while a run is starting", () => {
    useRunDetail.mockReturnValue({
      identity: IDENTITY,
      stats: STATS,
      isLoading: false,
    });
    renderDetail({ onStartRun: vi.fn(), runStarting: true });

    expect(screen.getByRole("button", { name: /Run again/ })).toBeDisabled();
  });

  it("does not invent a critical-failure classification", () => {
    useRunDetail.mockReturnValue({
      identity: IDENTITY,
      stats: STATS,
      isLoading: false,
    });
    renderDetail();

    expect(screen.queryByText(/critical/)).toBeNull();
  });

  it("opens the Debug-failures drawer on the goals the evals say broke", async () => {
    const user = userEvent.setup();
    renderDetail();

    expect(screen.queryByText(/exact mandatory greeting/)).toBeNull();
    await user.click(screen.getByRole("button", { name: "Debug failures" }));

    expect(
      screen.getByText(
        "Your agent broke 1 goal on 3 of 12 calls, plus 1 one-off issue.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Opens the call with the exact mandatory greeting"),
    ).toBeInTheDocument();
    // A count beside a goal worded as success must read as the failure it is.
    expect(screen.getByText("Broke on 3 of 12 calls")).toBeInTheDocument();
    expect(
      screen.getByText('Passes when the agent says exactly "Hi there."'),
    ).toBeInTheDocument();
    expect(screen.getByText("Omits the word book")).toBeInTheDocument();
    // One-offs are grouped by name; opening a group shows Omega's prose, with
    // its call ids read as the call's label.
    expect(screen.getByText("Also seen")).toBeInTheDocument();
    await user.click(screen.getByText("Omitted price information"));
    expect(
      screen.getByText(
        'In call "spanish-meal-policy · Trial 1" the agent never gave the fare',
      ),
    ).toBeInTheDocument();
    // Nothing is framed as the user's evals falling short.
    expect(screen.queryByText(/Missed by your evals/)).toBeNull();
  });

  it("heads the drawer with the diagnosis's own counts once it has them", async () => {
    const user = userEvent.setup();
    renderDetail();

    await user.click(screen.getByRole("button", { name: "Debug failures" }));

    // The run reports 4 failing, but the diagnosis measured 3 broken of 12.
    expect(screen.getByText("3 failing of 12 measured")).toBeInTheDocument();
  });

  it("gives no measured count until the diagnosis has one", async () => {
    // The run's failing count holds errored calls; its measured count does not.
    useRunDetail.mockReturnValue({
      identity: IDENTITY,
      stats: {
        ...STATS,
        total: 24,
        failed: 20,
        failingCalls: 19,
        measured: 18,
      },
      isLoading: false,
    });
    useDebugAnalysis.mockReturnValue(
      debugHook({
        ...ANALYSIS,
        status: "running",
        isWorking: true,
        summary: null,
        goals: [],
        oneOffs: [],
      }),
    );
    const user = userEvent.setup();
    renderDetail();

    await user.click(screen.getByRole("button", { name: "Debug failures" }));

    expect(screen.getByText("19 failing")).toBeInTheDocument();
    expect(screen.queryByText(/failing of/)).toBeNull();
  });

  it("folds long tails into one row so the rows still add up", async () => {
    const ways = Array.from({ length: 7 }, (_, i) => ({
      id: `w${i}`,
      title: `Way ${i}`,
      phrase: `way number ${i}`,
      callIds: [`c${i}`],
    }));
    useDebugAnalysis.mockReturnValue(
      debugHook({
        ...ANALYSIS,
        goals: [
          {
            ...ANALYSIS.goals[0],
            ways,
            brokenCallIds: ways.map((w) => w.callIds[0]),
          },
        ],
      }),
    );
    const user = userEvent.setup();
    renderDetail();

    await user.click(screen.getByRole("button", { name: "Debug failures" }));
    expect(screen.getByText("Way number 2")).toBeInTheDocument();
    expect(screen.queryByText("Way number 3")).toBeNull();
    const fold = screen.getByRole("button", { name: "4 other ways" });
    expect(fold.closest("div").parentElement).toHaveTextContent(/^4/);

    await user.click(fold);
    expect(screen.getByText("Way number 6")).toBeInTheDocument();
  });

  it("hands a goal's broken calls to the calls table", async () => {
    const user = userEvent.setup();
    renderDetail();

    await user.click(screen.getByRole("button", { name: "Debug failures" }));
    await user.click(screen.getByRole("button", { name: "View calls" }));

    expect(
      screen.getByText('run-trace-table:{"callExecutionId":["c1","c2","c3"]}'),
    ).toBeInTheDocument();
    // The drawer closes (after its exit transition) so the table is in view.
    await waitForElementToBeRemoved(() =>
      screen.queryByText(/exact mandatory greeting/),
    );
  });

  it("starts no diagnosis before the run's counts arrive", async () => {
    useRunDetail.mockReturnValue({
      identity: null,
      stats: { total: 0, passed: 0, failed: 0, passRate: 0, scores: {} },
      isLoading: true,
    });
    const hook = debugHook({
      ...ANALYSIS,
      status: "not_requested",
      goals: [],
      oneOffs: [],
    });
    useDebugAnalysis.mockReturnValue(hook);
    // Click it anyway, as a quick user would, to show the click does nothing.
    const user = userEvent.setup({ pointerEventsCheck: 0 });
    renderDetail();

    const button = screen.getByRole("button", { name: "Debug failures" });
    expect(button).toBeDisabled();
    await user.click(button);

    expect(hook.request).not.toHaveBeenCalled();
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("requests the diagnosis once when the drawer opens on an unanalyzed run", async () => {
    eligibleDebugRun();
    const hook = debugHook({
      ...ANALYSIS,
      status: "not_requested",
      goals: [],
      oneOffs: [],
    });
    useDebugAnalysis.mockReturnValue(hook);
    const user = userEvent.setup();
    renderDetail();

    expect(hook.request).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Debug failures" }));

    expect(hook.request).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("status")).toHaveTextContent("Analyzing…");
    expect(
      screen.queryByRole("button", { name: "Run Self Improvement" }),
    ).toBeNull();
  });

  it("tells the user when the diagnosis is taking unusually long", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      useDebugAnalysis.mockReturnValue(
        debugHook({ ...ANALYSIS, status: "running", isWorking: true }),
      );
      const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
      renderDetail();
      await user.click(screen.getByRole("button", { name: "Debug failures" }));

      expect(
        screen.getByText("Omega is reading every call in this run"),
      ).toBeInTheDocument();
      await act(async () => {
        vi.advanceTimersByTime(4 * 60 * 1000 + 1);
      });
      expect(
        screen.getByText(/taking longer than expected/),
      ).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("shows a refused request as an error with a retry, not an endless loader", async () => {
    eligibleDebugRun();
    const hook = debugHook(
      { ...ANALYSIS, status: "not_requested", goals: [], oneOffs: [] },
      {
        requestError: {
          code: "execution_not_completed",
          detail: "Test execution contains nonterminal calls",
        },
      },
    );
    useDebugAnalysis.mockReturnValue(hook);
    const user = userEvent.setup();
    renderDetail();

    await user.click(screen.getByRole("button", { name: "Debug failures" }));

    expect(
      screen.getByText(
        "Diagnosis is available once every call in this run finishes.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/nonterminal/)).toBeNull();
    // One automatic request on open, then one from the retry.
    expect(hook.request).toHaveBeenCalledTimes(1);
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(hook.request).toHaveBeenCalledTimes(2);
  });

  it("opens the fix launch form for this run from the diagnosis footer", async () => {
    useOptimizationRuns.mockReturnValue({ runs: [], isLoading: false });
    const user = userEvent.setup();
    renderDetail();

    await user.click(screen.getByRole("button", { name: "Debug failures" }));
    await user.click(screen.getByRole("button", { name: "Run Epoch" }));
    expect(screen.getByText("launch-fix:ex1")).toBeInTheDocument();
    expect(screen.queryByText("optimizer-form")).toBeNull();
  });

  it("hides Run Epoch when the org does not have Epoch", async () => {
    fixMyAgentAllowed.mockReturnValue(false);
    const user = userEvent.setup();
    renderDetail();

    await user.click(screen.getByRole("button", { name: "Debug failures" }));
    expect(screen.queryByRole("button", { name: "Run Epoch" })).toBeNull();
  });

  it("shows the Imagine tab as coming soon (no backend)", async () => {
    const user = userEvent.setup();
    renderDetail();

    await user.click(screen.getByRole("button", { name: "Debug failures" }));
    await user.click(screen.getByText("Imagine"));
    expect(screen.getByLabelText("Coming soon")).toBeInTheDocument();
  });

  it("keeps Improve open while the old optimizer is in beta", async () => {
    useSelfImprovementOpen.mockReturnValue(false);
    const user = userEvent.setup();
    renderDetail();

    await user.click(screen.getByRole("button", { name: "Debug failures" }));
    const cta = screen.getByRole("button", { name: "Run Epoch" });
    expect(cta).toBeEnabled();
    expect(cta).not.toHaveTextContent("Beta");
  });

  it("keeps the Trials tab visible but disabled while self-improvement is in beta", () => {
    useSelfImprovementOpen.mockReturnValue(false);
    useOptimizationRuns.mockReturnValue({ runs: [OPT_RUN], isLoading: false });
    renderDetail();

    const trialsTab = screen.getByRole("tab", { name: /Trials \(1\)/ });
    expect(trialsTab).toBeDisabled();
    expect(trialsTab).toHaveTextContent("Beta");
  });

  it("omits the Trials tab when there are no optimization runs", () => {
    useOptimizationRuns.mockReturnValue({ runs: [], isLoading: false });
    renderDetail();

    expect(screen.queryByRole("tab", { name: /Trials/ })).toBeNull();
  });

  it("shows the Trials tab and its runs when optimizations exist", async () => {
    useOptimizationRuns.mockReturnValue({ runs: [OPT_RUN], isLoading: false });
    const user = userEvent.setup();
    renderDetail();

    const trialsTab = screen.getByRole("tab", { name: /Trials \(1\)/ });
    expect(trialsTab).toBeInTheDocument();
    await user.click(trialsTab);
    expect(screen.getByText("Refund fix v1")).toBeInTheDocument();
    expect(screen.getByText(/ProTeGi · 8 trials/)).toBeInTheDocument();
  });

  it("hands the drawer prev/next for a call opened from the table", async () => {
    const user = userEvent.setup();
    const onNext = vi.fn();
    callListNavigation.mockReturnValue({
      hasPrev: false,
      hasNext: true,
      onPrev: vi.fn(),
      onNext,
    });
    renderDetail();

    await user.click(screen.getByRole("button", { name: "open c1" }));
    expect(screen.getByText("drawer:c1")).toBeInTheDocument();
    expect(navArgs()).toMatchObject({
      executionId: "ex1",
      openCall: { task: { id: "c1" }, source: "table", page: null },
      tableQuery: TABLE_QUERY,
      live: false,
    });
    expect(screen.getByRole("button", { name: "prev call" })).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "next call" }));
    expect(onNext).toHaveBeenCalledTimes(1);
  });

  it("gives the drawer the table's live row for the open call, not the row it opened with", async () => {
    const user = userEvent.setup();
    callListNavigation.mockReturnValue({
      hasPrev: false,
      hasNext: false,
      openRow: { id: "c1", simulationCallType: "voice", status: "live-status" },
      onPrev: vi.fn(),
      onNext: vi.fn(),
    });
    renderDetail();
    await user.click(screen.getByRole("button", { name: "open c1" }));
    expect(screen.getByText(/live-status/)).toBeInTheDocument();
  });

  it("opens the stepped-to call and has the table follow to its page", async () => {
    const user = userEvent.setup();
    renderDetail();
    await user.click(screen.getByRole("button", { name: "open c1" }));

    act(() =>
      navArgs().onStep({
        task: { id: "c51", simulationCallType: "voice" },
        source: "table",
        page: 2,
      }),
    );
    expect(screen.getByText("drawer:c51")).toBeInTheDocument();
    expect(screen.getByText("active:c51:2")).toBeInTheDocument();
  });

  it("tells the navigation a live run is live", async () => {
    const user = userEvent.setup();
    useRunDetail.mockReturnValue({
      identity: {
        ...IDENTITY,
        runState: "running",
        status: "running",
        stoppable: true,
      },
      stats: STATS,
      isLoading: false,
    });
    renderDetail();
    await user.click(screen.getByRole("button", { name: "open c1" }));
    expect(navArgs().live).toBe(true);
    expect(screen.getByTestId("call-drawer-stub")).toHaveAttribute(
      "data-run-live",
      "true",
    );
  });

  it("forwards runCompletedAt and runLive=false from identity to CallDrawer", async () => {
    const user = userEvent.setup();
    useRunDetail.mockReturnValue({
      identity: {
        ...IDENTITY,
        completedAt: "2026-11-09T10:05:00Z",
      },
      stats: STATS,
      isLoading: false,
    });
    renderDetail();
    await user.click(screen.getByRole("button", { name: "open c1" }));
    const stub = screen.getByTestId("call-drawer-stub");
    expect(stub).toHaveAttribute("data-run-live", "false");
    expect(stub).toHaveAttribute(
      "data-run-completed-at",
      "2026-11-09T10:05:00Z",
    );
  });

  it("keeps the open tab in the URL, so a reload lands on it", async () => {
    const user = userEvent.setup();
    renderDetail({ initialEntries: ["/?foo=1&runTab=logs"] });
    expect(screen.getByRole("tab", { name: "Logs" })).toHaveAttribute(
      "aria-selected",
      "true",
    );

    await user.click(screen.getByRole("tab", { name: "Analytics" }));
    expect(locationText()).toContain("runTab=analytics");
    await user.click(screen.getByRole("tab", { name: /^Test runs/ }));
    expect(locationText()).not.toContain("runTab");
    expect(locationText()).toContain("foo=1");
  });

  it("opens Test runs for a tab this run doesn't offer, or offers only disabled", () => {
    const { unmount } = renderDetail({ initialEntries: ["/?runTab=trials"] });
    const testRuns = () => screen.getByRole("tab", { name: /^Test runs/ });
    expect(testRuns()).toHaveAttribute("aria-selected", "true");
    unmount();

    useOptimizationRuns.mockReturnValue({ runs: [OPT_RUN], isLoading: false });
    useSelfImprovementOpen.mockReturnValue(false);
    renderDetail({ initialEntries: ["/?runTab=trials"] });
    expect(testRuns()).toHaveAttribute("aria-selected", "true");
  });

  it("lets the calls table feed the header only while it is shown", async () => {
    const user = userEvent.setup();
    renderDetail();
    expect(useRunDetail).toHaveBeenLastCalledWith(
      "rt1",
      "ex1",
      expect.objectContaining({ callsShown: true }),
    );

    await user.click(screen.getByRole("tab", { name: "Analytics" }));
    expect(useRunDetail).toHaveBeenLastCalledWith(
      "rt1",
      "ex1",
      expect.objectContaining({ callsShown: false }),
    );
  });

  it("has the header read the run itself while a filter narrows the calls table", () => {
    stubQuery = { ...TABLE_QUERY, filters: { status: ["failed"] } };
    renderDetail();
    expect(useRunDetail).toHaveBeenLastCalledWith(
      "rt1",
      "ex1",
      expect.objectContaining({ callsShown: false }),
    );
  });

  it("keeps the calls table feeding the header under a scenario result chip", () => {
    stubQuery = { ...TABLE_QUERY, filters: { scenario_result: ["failed"] } };
    renderDetail();
    expect(useRunDetail).toHaveBeenLastCalledWith(
      "rt1",
      "ex1",
      expect.objectContaining({ callsShown: true }),
    );
  });

  // The capabilities read here lists no features, so Instant eval is not
  // granted: the tab still opens, and the server's check says why an ask
  // can't run.
  it("opens Evaluate with no licence check on the screen", async () => {
    const user = userEvent.setup();
    renderDetail();

    await user.click(screen.getByRole("tab", { name: "Evaluate" }));

    expect(screen.getByText("evaluate tab")).toBeInTheDocument();
  });

  // Insights stays licensed, as on Observe: without the feature the tab
  // shows the upgrade gate and none of its reads start.
  it("keeps Insights behind its licence, as on Observe", async () => {
    const user = userEvent.setup();
    renderDetail();

    await user.click(screen.getByRole("tab", { name: "Insights" }));

    expect(
      await screen.findByText("upgrade gate:insights"),
    ).toBeInTheDocument();
    expect(screen.queryByText("insights tab")).not.toBeInTheDocument();
  });

  it("opens Insights where the organisation has it", async () => {
    insightsAllowed.mockReturnValue(true);
    const user = userEvent.setup();
    renderDetail();

    await user.click(screen.getByRole("tab", { name: "Insights" }));

    expect(screen.getByText("insights tab")).toBeInTheDocument();
  });

  // A finding's Improve agent opens the launch form on the finding's cases. Only a case that
  // failed can be a target: a passing one is also a must-pass case, and the server refuses a
  // fix whose targets all passed.
  describe("Insights opening calls", () => {
    const openInsights = async () => {
      const user = userEvent.setup();
      insightsAllowed.mockReturnValue(true);
      useRunDetail.mockReturnValue({
        identity: IDENTITY,
        stats: STATS,
        isLoading: false,
      });
      renderDetail();
      await user.click(screen.getByRole("tab", { name: "Insights" }));
      return user;
    };

    it("shows a category's trials in the calls table", async () => {
      const user = await openInsights();

      await user.click(
        screen.getByRole("button", { name: "show-category-calls" }),
      );

      expect(
        screen.getByText('run-trace-table:{"callExecutionId":["c1","c2"]}'),
      ).toBeInTheDocument();
    });
  });

  describe("Improve agent from an Insights finding", () => {
    const scenario = (key, failing) => ({
      key,
      name: key,
      passed: !failing,
      failing_sub_goals: failing ? ["booked"] : [],
      evidence_import_id: null,
    });
    const openImprove = async (scenarioKeys, brief) => {
      const user = userEvent.setup();
      insightsAllowed.mockReturnValue(true);
      useRunDetail.mockReturnValue({
        identity: IDENTITY,
        stats: STATS,
        isLoading: false,
      });
      fixLaunchOptions.mockReturnValue({
        options: {
          scenarios: [scenario("fails-a", true), scenario("passes-b", false)],
        },
      });
      insightsImprove.args = { callIds: ["c1"], scenarioKeys, brief };
      renderDetail();
      await user.click(screen.getByRole("tab", { name: "Insights" }));
      await user.click(screen.getByRole("button", { name: "improve-agent" }));
    };

    it("starts the fix on the finding's failing cases and leaves its passing ones out", async () => {
      await openImprove(["fails-a", "passes-b"], "Callers are asked twice");

      expect(screen.getByText("launch-fix:ex1")).toBeInTheDocument();
      expect(screen.getByText("fix-targets:fails-a")).toBeInTheDocument();
      expect(
        screen.getByText("fix-note:Callers are asked twice"),
      ).toBeInTheDocument();
    });

    it("does not hand the finding's note to cases that are not its own", async () => {
      await openImprove(["passes-b"], "Callers are asked twice");

      expect(screen.getByText("launch-fix:ex1")).toBeInTheDocument();
      // No failing case of the finding: the form opens on its own suggestion, without the
      // finding's brief beside cases it does not describe.
      expect(screen.queryByText(/^fix-targets:/)).toBeNull();
      expect(screen.queryByText(/^fix-note:/)).toBeNull();
    });
  });

  it("marks a call opened from Analytics as not from the table", async () => {
    const user = userEvent.setup();
    renderDetail();

    await user.click(screen.getByRole("tab", { name: "Analytics" }));
    await user.click(screen.getByRole("button", { name: "open from chart" }));

    expect(screen.getByText("drawer:c9")).toBeInTheDocument();
    expect(navArgs().openCall).toMatchObject({ source: "analytics" });
    // The table unmounted with the tab switch, so it no longer reports a query.
    expect(navArgs().tableQuery).toBeNull();
  });
});

// A trimmed v3 call-detail payload for a chat call that isn't on the table's
// current page.
const CHAT_DETAIL = {
  id: "x1",
  status: "completed",
  scenario: "Refund request",
  persona: "Impatient Ian",
  outcome: "failed",
  simulation_call_type: "text",
  evaluations: [],
  eval_metrics: {},
};

// Answers the detail fetch only once RunDetail actually enables it.
const detailFor = (id, result) =>
  useCallExecutionV3Detail.mockImplementation((callId, enabled) =>
    callId === id && enabled ? result : { data: undefined, error: null },
  );

describe("RunDetail ?rowId=", () => {
  it("opens a voice row on the table's current page from the URL, with prev/next", async () => {
    // Like react-query: a disabled page query holds no rows and reads pending.
    useRunCalls.mockImplementation((_, { enabled }) =>
      enabled
        ? {
            tasks: [
              { id: "c6", simulationCallType: "voice" },
              {
                id: "c7",
                simulationCallType: "voice",
                status: "passed",
                scenario: "Billing",
                persona: "Pat",
              },
            ],
            groups: [],
            isLoading: false,
          }
        : { tasks: [], groups: [], isLoading: true },
    );
    renderDetail({ initialEntries: ["/?foo=1&rowId=c7"] });

    expect(await screen.findByText("drawer:c7")).toBeInTheDocument();
    expect(
      screen.getByText("task:voice|passed|Billing|Pat"),
    ).toBeInTheDocument();
    expect(navArgs().openCall).toMatchObject({
      task: { id: "c7" },
      source: "table",
    });
    expect(useRunCalls).toHaveBeenCalledWith(
      "ex1",
      expect.objectContaining({ ...TABLE_QUERY, enabled: true }),
    );
    // The row came off the table page; the detail was never needed.
    expect(
      useCallExecutionV3Detail.mock.calls.some(([, enabled]) => enabled),
    ).toBe(false);
    expect(locationText()).toContain("foo=1");
    expect(locationText()).toContain("rowId=c7");
  });

  it("opens an off-page chat row from its detail, with its fields and no prev/next", async () => {
    detailFor("x1", { data: CHAT_DETAIL, error: null });
    renderDetail({ initialEntries: ["/?rowId=x1"] });

    expect(await screen.findByText("drawer:x1")).toBeInTheDocument();
    expect(
      screen.getByText("task:text|failed|Refund request|Impatient Ian"),
    ).toBeInTheDocument();
    expect(navArgs().openCall.source).not.toBe("table");
    expect(locationText()).toContain("rowId=x1");
  });

  it("opens an off-page voice row from its detail", async () => {
    detailFor("v1", {
      data: {
        id: "v1",
        simulation_call_type: "voice",
        outcome: "passed",
        scenario: "Billing",
      },
      error: null,
    });
    renderDetail({ initialEntries: ["/?rowId=v1"] });

    expect(await screen.findByText("drawer:v1")).toBeInTheDocument();
    expect(
      screen.getByText(/^task:voice\|passed\|Billing/),
    ).toBeInTheDocument();
  });

  it("shows no drawer while the table page is still loading", () => {
    useRunCalls.mockReturnValue({ tasks: [], groups: [], isLoading: true });
    detailFor("x1", { data: CHAT_DETAIL, error: null });
    renderDetail({ initialEntries: ["/?rowId=x1"] });

    expect(screen.queryByText(/^drawer:/)).toBeNull();
    expect(locationText()).toContain("rowId=x1");
  });

  it("fetches an off-page row once the table page settles without it", async () => {
    let pageLoading = true;
    useRunCalls.mockImplementation(() => ({
      tasks: [],
      groups: [],
      isLoading: pageLoading,
    }));
    detailFor("x1", { data: CHAT_DETAIL, error: null });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { rerender } = renderDetail({
      client,
      initialEntries: ["/?rowId=x1"],
    });

    expect(screen.queryByText(/^drawer:/)).toBeNull();
    expect(
      useCallExecutionV3Detail.mock.calls.some(([, enabled]) => enabled),
    ).toBe(false);

    pageLoading = false;
    rerender(
      <ThemeProvider theme={theme}>
        <QueryClientProvider client={client}>
          <MemoryRouter initialEntries={["/?rowId=x1"]}>
            <LocationProbe />
            <RunDetail
              env={ENV}
              envState={{ evals: [] }}
              backed
              testId="rt1"
              executionId="ex1"
            />
          </MemoryRouter>
        </QueryClientProvider>
      </ThemeProvider>,
    );

    expect(await screen.findByText("drawer:x1")).toBeInTheDocument();
    expect(navArgs().openCall.source).not.toBe("table");
  });

  it("reports an unknown row and drops the param", async () => {
    detailFor("nope", { data: undefined, error: { statusCode: 404 } });
    renderDetail({ initialEntries: ["/?foo=1&rowId=nope"] });

    await waitFor(() => expect(locationText()).not.toContain("rowId"));
    expect(locationText()).toContain("foo=1");
    expect(enqueueSnackbar).toHaveBeenCalledWith("Row not found", {
      variant: "error",
    });
    expect(screen.queryByText(/^drawer:/)).toBeNull();
  });

  it("reports the same unknown row again when its link is followed a second time", async () => {
    const user = userEvent.setup();
    detailFor("nope", { data: undefined, error: { statusCode: 404 } });
    renderDetail({ initialEntries: ["/?rowId=nope"] });
    await waitFor(() => expect(locationText()).not.toContain("rowId"));

    await user.click(screen.getByRole("button", { name: "follow link" }));

    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(locationText()).not.toContain("rowId"));
  });

  it("says the row couldn't load when the detail fails for another reason", async () => {
    detailFor("x9", { data: undefined, error: { statusCode: 500 } });
    renderDetail({ initialEntries: ["/?rowId=x9"] });

    await waitFor(() => expect(locationText()).not.toContain("rowId"));
    expect(enqueueSnackbar).toHaveBeenCalledWith("Couldn't load the row", {
      variant: "error",
    });
    expect(screen.queryByText(/^drawer:/)).toBeNull();
  });

  it("writes the open row to the URL on open, step and close, replacing the entry", async () => {
    const user = userEvent.setup();
    renderDetail({ initialEntries: ["/?foo=1"] });

    await user.click(screen.getByRole("button", { name: "open c1" }));
    expect(locationText()).toBe("?foo=1&rowId=c1|REPLACE");

    act(() =>
      navArgs().onStep({
        task: { id: "c51", simulationCallType: "voice" },
        source: "table",
        page: 2,
      }),
    );
    expect(screen.getByText("drawer:c51")).toBeInTheDocument();
    expect(locationText()).toBe("?foo=1&rowId=c51|REPLACE");

    await user.click(screen.getByRole("button", { name: "close call" }));
    expect(screen.queryByText(/^drawer:/)).toBeNull();
    expect(locationText()).toBe("?foo=1|REPLACE");
  });

  it("keeps a step link while its call opens and drops it on another call", async () => {
    detailFor("x1", { data: CHAT_DETAIL, error: null });
    renderDetail({ initialEntries: ["/?rowId=x1&participantsStep=3"] });

    expect(await screen.findByText("drawer:x1")).toBeInTheDocument();
    expect(locationText()).toContain("participantsStep=3");

    act(() =>
      navArgs().onStep({
        task: { id: "c51", simulationCallType: "voice" },
        source: "table",
        page: 2,
      }),
    );
    expect(locationText()).toBe("?rowId=c51|REPLACE");
  });

  it("opens another trial from the trials table at its step, even off the table page", async () => {
    const user = userEvent.setup();
    detailFor("x1", { data: CHAT_DETAIL, error: null });
    renderDetail({ initialEntries: ["/?foo=1"] });
    await user.click(screen.getByRole("button", { name: "open c1" }));
    await user.click(
      screen.getByRole("button", { name: "open trial x1 at step 3" }),
    );
    expect(await screen.findByText("drawer:x1")).toBeInTheDocument();
    expect(locationText()).toContain("rowId=x1");
    expect(locationText()).toContain("participantsStep=3");
  });

  it("keeps the open call when a trial picked from the trials table can't be found", async () => {
    const user = userEvent.setup();
    detailFor("x1", { data: undefined, error: { statusCode: 404 } });
    renderDetail({ initialEntries: ["/?foo=1"] });
    await user.click(screen.getByRole("button", { name: "open c1" }));
    await user.click(
      screen.getByRole("button", { name: "open trial x1 at step 3" }),
    );
    await waitFor(() => expect(locationText()).toContain("rowId=c1"));
    expect(screen.getByText("drawer:c1")).toBeInTheDocument();
  });

  it("writes a row opened from Analytics to the URL", async () => {
    const user = userEvent.setup();
    renderDetail();

    await user.click(screen.getByRole("tab", { name: "Analytics" }));
    await user.click(screen.getByRole("button", { name: "open from chart" }));

    // The tab it was opened on stays in the URL beside the row.
    expect(locationText()).toBe("?runTab=analytics&rowId=c9|REPLACE");
  });
});

describe("RunDetail build notice", () => {
  it("says when the run used a build without the environment's actors, and says nothing otherwise", () => {
    const notice =
      "This run used a build without the environment's actors, so none of them came in.";
    useRunDetail.mockReturnValue({
      identity: { ...IDENTITY, buildNotice: notice },
      stats: STATS,
      isLoading: false,
    });
    const { unmount } = renderDetail();
    expect(screen.getByTestId("run-build-notice")).toHaveTextContent(notice);
    unmount();

    useRunDetail.mockReturnValue({
      identity: IDENTITY,
      stats: STATS,
      isLoading: false,
    });
    renderDetail();
    expect(screen.queryByTestId("run-build-notice")).toBeNull();
  });
});

describe("RunDetail Debug failures needs connected calls and a failure", () => {
  const withCounts = (connected, failed) =>
    useRunDetail.mockReturnValue({
      identity: IDENTITY,
      stats: { ...STATS, connected, failed: 1, failingCalls: failed },
      isLoading: false,
    });
  const unanalyzed = () => {
    const hook = debugHook({
      ...ANALYSIS,
      status: "not_requested",
      goals: [],
      oneOffs: [],
    });
    useDebugAnalysis.mockClear();
    useDebugAnalysis.mockReturnValue(hook);
    return hook;
  };

  it.each([
    [14, 4, "You need at least 15 connected calls to debug failures."],
    [15, 0, "Nothing failed in this run, so there’s nothing to debug."],
  ])(
    "with %i connected and %i failing it is disabled, says why, and never requests a diagnosis",
    async (connected, failed, reason) => {
      withCounts(connected, failed);
      const hook = unanalyzed();
      // A disabled MUI button takes no pointer events; force the click through.
      const user = userEvent.setup({ pointerEventsCheck: 0 });
      renderDetail();

      const button = screen.getByRole("button", { name: "Debug failures" });
      expect(button).toBeDisabled();
      // The reason is visible without hover and linked via aria-describedby.
      const visibleReason = screen.getByText(reason);
      expect(visibleReason).toBeVisible();
      expect(button.parentElement).toHaveAttribute(
        "aria-describedby",
        visibleReason.id,
      );
      // The reason also reaches the keyboard through the focusable wrapper.
      expect(button.parentElement).toHaveAttribute("tabindex", "0");
      await user.hover(button.parentElement);
      expect(await screen.findByRole("tooltip")).toHaveTextContent(reason);

      await user.click(button);
      expect(hook.request).not.toHaveBeenCalled();
    },
  );

  it("disables Debug failures with a loading indicator while the run summary or existing diagnosis check loads", () => {
    useRunDetail.mockReturnValue({
      identity: null,
      stats: {},
      isLoading: true,
      error: null,
    });
    unanalyzed();
    const { unmount } = renderDetail();

    const loadingButton = screen.getByRole("button", {
      name: "Debug failures",
    });
    expect(loadingButton).toBeDisabled();
    expect(loadingButton).toHaveAttribute("aria-busy", "true");
    expect(within(loadingButton).getByRole("progressbar")).toBeInTheDocument();
    unmount();

    withCounts(14, 4);
    useDebugAnalysis.mockReturnValue(
      debugHook(
        { ...ANALYSIS, status: "not_requested", goals: [], oneOffs: [] },
        { isLoading: true },
      ),
    );
    renderDetail();

    const checkingButton = screen.getByRole("button", {
      name: "Debug failures",
    });
    expect(checkingButton).toBeDisabled();
    expect(checkingButton).toHaveAttribute("aria-busy", "true");
    expect(within(checkingButton).getByRole("progressbar")).toBeInTheDocument();
    expect(
      screen.queryByText(
        "You need at least 15 connected calls to debug failures.",
      ),
    ).toBeNull();
  });

  it("does not offer a new diagnosis without its authoritative count", () => {
    withCounts(15, undefined);
    unanalyzed();
    renderDetail();
    expect(
      screen.getByRole("button", { name: "Debug failures" }),
    ).toBeDisabled();
  });

  it("fails closed on an unknown connected count, even with a failing call", async () => {
    withCounts(undefined, 1);
    const hook = unanalyzed();
    const user = userEvent.setup({ pointerEventsCheck: 0 });
    renderDetail();

    const button = screen.getByRole("button", { name: "Debug failures" });
    expect(button).toBeDisabled();
    await user.hover(button.parentElement);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Debug failure counts are not available for this run yet.",
    );

    await user.click(button);
    expect(hook.request).not.toHaveBeenCalled();
  });

  it("on a run the rule blocks, a diagnosis already made stays openable", async () => {
    withCounts(5, 0);
    const diagnosed = debugHook();
    // The page reads the run's diagnosis by its id; a closed read is empty.
    useDebugAnalysis.mockImplementation((id) =>
      id
        ? diagnosed
        : debugHook({ ...ANALYSIS, status: "not_requested", goals: [] }),
    );
    const user = userEvent.setup();
    renderDetail();

    const button = screen.getByRole("button", { name: "Debug failures" });
    expect(button).toBeEnabled();
    await user.click(button);

    expect(
      screen.getByText("Opens the call with the exact mandatory greeting"),
    ).toBeInTheDocument();
    expect(diagnosed.request).not.toHaveBeenCalled();
  });

  it.each([
    [5, 0, false],
    [15, 1, true],
  ])(
    "a failed diagnosis on a run with %i connected and %i failing offers Try again: %s",
    async (connected, failed, retryable) => {
      withCounts(connected, failed);
      const hook = debugHook({
        ...ANALYSIS,
        status: "failed",
        errorMessage: "Debug analysis failed",
        goals: [],
        oneOffs: [],
      });
      useDebugAnalysis.mockReturnValue(hook);
      const user = userEvent.setup();
      renderDetail();

      await user.click(screen.getByRole("button", { name: "Debug failures" }));

      expect(screen.getByText(/Debug analysis failed/)).toBeInTheDocument();
      if (retryable) {
        await user.click(screen.getByRole("button", { name: "Try again" }));
        expect(hook.request).toHaveBeenCalledTimes(1);
      } else {
        // A retry would be refused: the run needs more connected calls first.
        expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
        expect(
          screen.getByText(
            "Debug analysis failed. You need at least 15 connected calls to debug failures.",
          ),
        ).toBeInTheDocument();
      }
    },
  );

  it("a rule refusal says why and offers no Try again", async () => {
    withCounts(15, 1);
    useDebugAnalysis.mockReturnValue(
      debugHook(
        { ...ANALYSIS, status: "not_requested", goals: [], oneOffs: [] },
        { requestError: { code: "investigation_too_few_calls" } },
      ),
    );
    const user = userEvent.setup();
    renderDetail();

    await user.click(screen.getByRole("button", { name: "Debug failures" }));

    expect(
      screen.getByText(
        "You need at least 15 connected calls to debug failures.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
    expect(screen.queryByText("Couldn't finish the diagnosis")).toBeNull();
  });

  it("a server error still offers Try again", async () => {
    withCounts(15, 1);
    const hook = debugHook(
      { ...ANALYSIS, status: "not_requested", goals: [], oneOffs: [] },
      { requestError: { statusCode: 500, message: "Internal Server Error" } },
    );
    useDebugAnalysis.mockReturnValue(hook);
    const user = userEvent.setup();
    renderDetail();

    await user.click(screen.getByRole("button", { name: "Debug failures" }));
    await user.click(screen.getByRole("button", { name: "Try again" }));

    expect(hook.request).toHaveBeenCalledTimes(2);
  });

  it("with 15 connected and a failing call it is enabled and requests the diagnosis on open", async () => {
    withCounts(15, 1);
    const hook = unanalyzed();
    const user = userEvent.setup();
    renderDetail();

    const button = screen.getByRole("button", { name: "Debug failures" });
    expect(button).toBeEnabled();
    await user.click(button);
    expect(hook.request).toHaveBeenCalledTimes(1);
  });

  it("shows the server's refusal in the same words", async () => {
    withCounts(15, 1);
    useDebugAnalysis.mockReturnValue(
      debugHook(
        { ...ANALYSIS, status: "not_requested", goals: [], oneOffs: [] },
        {
          requestError: {
            code: "investigation_nothing_failed",
            detail: "raw server text",
          },
        },
      ),
    );
    const user = userEvent.setup();
    renderDetail();

    await user.click(screen.getByRole("button", { name: "Debug failures" }));

    expect(
      screen.getByText(
        "Nothing failed in this run, so there’s nothing to debug.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText("raw server text")).toBeNull();
  });
});

describe("RunDetail Fix with your coding agent", () => {
  const NAME = "Fix with your coding agent";
  const failing = (yes) => ({
    options: {
      scenarios: [
        { key: "case", name: "case", failing_sub_goals: yes ? ["booked"] : [] },
      ],
    },
  });

  // A finished run with a failing case, unless a test says otherwise.
  beforeEach(() => fixLaunchOptions.mockReturnValue(failing(true)));

  it.each([
    ["a run where every case passed", { status: "passed" }],
    ["a cancelled run where nothing failed", { status: "cancelled" }],
  ])("is not offered on %s", (_label, identity) => {
    codingAgentOn.mockReturnValue(true);
    fixLaunchOptions.mockReturnValue(failing(false));
    useRunDetail.mockReturnValue({
      identity: { ...IDENTITY, ...identity },
      stats: STATS,
    });
    renderDetail();
    openMoreMenu();
    expect(moreItem(NAME)).toBeNull();
  });

  it("is offered on a cancelled run with failing cases", () => {
    codingAgentOn.mockReturnValue(true);
    useRunDetail.mockReturnValue({
      identity: { ...IDENTITY, status: "cancelled" },
      stats: STATS,
    });
    renderDetail();
    openMoreMenu();
    expect(moreItem(NAME)).toBeInTheDocument();
  });

  it("is not offered while coding-agent attempts are off", () => {
    renderDetail();
    openMoreMenu();
    expect(moreItem(NAME)).toBeNull();
  });

  it("is not offered to an org without Epoch", () => {
    codingAgentOn.mockReturnValue(true);
    fixMyAgentAllowed.mockReturnValue(false);
    renderDetail();
    openMoreMenu();
    expect(moreItem(NAME)).toBeNull();
  });

  it.each([
    ["a running run", { status: "running" }],
    ["a stopping run", { status: "cancelling" }],
    ["a fix's check run", { fixRun: { id: "check", label: "check" } }],
  ])("is not offered on %s", (_label, identity) => {
    codingAgentOn.mockReturnValue(true);
    useRunDetail.mockReturnValue({
      identity: { ...IDENTITY, ...identity },
      stats: STATS,
    });
    renderDetail();
    openMoreMenu();
    expect(moreItem(NAME)).toBeNull();
  });

  it("opens the run's brief from the header without starting a diagnosis", async () => {
    codingAgentOn.mockReturnValue(true);
    const request = vi.fn();
    useDebugAnalysis.mockReturnValue(
      debugHook({ ...ANALYSIS, status: "not_requested" }, { request }),
    );
    const user = userEvent.setup();
    renderDetail();

    openMoreMenu();
    expect(moreItem(NAME)).toHaveTextContent(
      "A brief for Claude Code, Cursor or Codex",
    );
    await user.click(moreItem(NAME));

    expect(screen.getByText("coding-agent-brief:ex1")).toBeInTheDocument();
    expect(request).not.toHaveBeenCalled();
  });

  it("stays offered and opens the brief even while an Epoch runs in the environment", async () => {
    codingAgentOn.mockReturnValue(true);
    fixLaunchOptions.mockReturnValue({
      options: {
        ...failing(true).options,
        blocked: {
          code: "fix_run_active",
          message:
            "An epoch is already running in this environment. Open it, or wait for it to finish.",
        },
      },
    });
    const user = userEvent.setup();
    renderDetail();

    openMoreMenu();
    expect(moreItem(NAME)).not.toHaveAttribute("aria-disabled");
    await user.click(moreItem(NAME));
    expect(screen.getByText("coding-agent-brief:ex1")).toBeInTheDocument();
  });

  it("is not offered in Debug failures, which charges for a diagnosis", async () => {
    codingAgentOn.mockReturnValue(true);
    const user = userEvent.setup();
    renderDetail();
    // The header's menu offers it on this run.
    openMoreMenu();
    expect(moreItem(NAME)).toBeInTheDocument();
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());

    await user.click(screen.getByRole("button", { name: "Debug failures" }));
    const drawer = await screen.findByRole("presentation");
    expect(
      Array.from(drawer.querySelectorAll("button")).map((b) => b.textContent),
    ).not.toContain(NAME);
  });
});

describe("Live view in-place hand-off and results header (LV-F10)", () => {
  const RUNNING_LIVE_RUN = {
    test_execution_id: "ex1",
    run_test_id: "rt1",
    environment_id: "env-1",
    ordinal: 3,
    status: "running",
    started_at: "2026-12-04T10:12:00.000Z",
    ended_at: null,
    versions: {
      agent_label: "v4",
      environment_label: "v2",
      suite_label: "v7",
    },
    counts: {
      total: 52,
      queued: 10,
      running: 2,
      grading: 0,
      done: 40,
      passed: 26,
      failed: 13,
      not_scored: 1,
      interrupted: 0,
      not_started: 0,
    },
    stop: null,
    stops: [],
  };

  const PROVISIONAL_COST = {
    credits_total: 14.5,
    state: "provisional",
    final_reason: "Waiting for usage seal after sandbox cleanup.",
    by_action: [
      {
        action: "voice_call",
        quantity: 52,
        unit: "minutes",
        rate: 0.25,
        credits: 13.0,
        share: 0.8966,
      },
      {
        action: "grading",
        quantity: 52,
        unit: "trials",
        rate: 0.0288,
        credits: 1.5,
        share: 0.1034,
      },
    ],
    not_in_total: [
      {
        item: "Vapi call minutes (customer account)",
        status: "billed_by_provider",
        amount: 52.0,
        currency: "USD",
      },
    ],
    history: [
      {
        at: "2026-12-04T10:15:30.000Z",
        event: "52 trials metered",
        credits: 14.5,
      },
    ],
  };

  it("keeps RunDetail unchanged and disables useLiveRun when simulate.liveView flag is off", () => {
    liveViewAllowed.mockReturnValue(false);
    renderDetail();

    expect(useLiveRun).toHaveBeenCalledWith("ex1", { enabled: false });
    expect(screen.queryByTestId("run-results-header")).toBeNull();
    expect(
      screen.getByRole("tab", { name: "Test runs (12)" }),
    ).toBeInTheDocument();
  });

  it("hands off in place on terminal status without navigating, invalidates results caches, renders RunResultsHeader, and opens RunCostDrawer", async () => {
    liveViewAllowed.mockReturnValue(true);
    useLiveRun.mockReturnValue({
      snapshot: { run: RUNNING_LIVE_RUN, trials: [] },
      run: RUNNING_LIVE_RUN,
      trials: [],
      isTerminal: false,
      isLoading: false,
    });
    useRunCost.mockReturnValue({
      cost: PROVISIONAL_COST,
      data: PROVISIONAL_COST,
      isLoading: false,
      isError: false,
      isProvisional: true,
      isFinal: false,
      refetch: vi.fn(),
    });

    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    client.setQueryData(["simulation-run-results-v3", "ex1", "summary"], {
      stale: true,
    });
    client.setQueryData(
      ["simulation-run-results-v3", "ex1", 1, 100, "", {}, "goal"],
      { stale: true },
    );
    client.setQueryData(["simulation-run-analytics-v3", "ex1"], {
      stale: true,
    });
    client.setQueryData(["test-execution-detail", "KPIS", "ex1"], {
      stale: true,
    });
    client.setQueryData(["simulation-run-cost", "ex1"], { stale: true });

    const { rerender } = renderDetail({
      client,
      initialEntries: ["/dashboard/simulate/environments/env-1/runs/rt1/ex1"],
    });

    expect(useLiveRun).toHaveBeenCalledWith("ex1", { enabled: true });
    expect(screen.queryByTestId("run-results-header")).toBeNull();
    expect(screen.getByTestId("pathname")).toHaveTextContent(
      "/dashboard/simulate/environments/env-1/runs/rt1/ex1",
    );

    const completedLiveRun = {
      ...RUNNING_LIVE_RUN,
      status: "completed",
      ended_at: "2026-12-04T10:17:15.000Z",
      counts: {
        total: 52,
        queued: 0,
        running: 0,
        grading: 0,
        done: 52,
        passed: 33,
        failed: 18,
        not_scored: 1,
        interrupted: 0,
        not_started: 0,
      },
    };
    useLiveRun.mockReturnValue({
      snapshot: { run: completedLiveRun, trials: [] },
      run: completedLiveRun,
      trials: [],
      isTerminal: true,
      isLoading: false,
    });

    rerender(
      <ThemeProvider theme={theme}>
        <QueryClientProvider client={client}>
          <MemoryRouter
            initialEntries={[
              "/dashboard/simulate/environments/env-1/runs/rt1/ex1",
            ]}
          >
            <LocationProbe />
            <RunDetail
              env={ENV}
              envState={{ evals: [] }}
              backed
              testId="rt1"
              executionId="ex1"
            />
          </MemoryRouter>
        </QueryClientProvider>
      </ThemeProvider>,
    );

    expect(screen.getByTestId("pathname")).toHaveTextContent(
      "/dashboard/simulate/environments/env-1/runs/rt1/ex1",
    );
    expect(screen.getByTestId("run-results-header")).toBeInTheDocument();
    expect(screen.getByTestId("run-results-status-chip")).toHaveTextContent(
      "Completed",
    );
    expect(screen.getByTestId("run-results-pass-rate")).toHaveTextContent(
      "65% passed",
    );
    expect(
      screen.getByTestId("run-results-evaluated-requested"),
    ).toHaveTextContent("52 evaluated of 52 requested");
    expect(
      screen.getByRole("tab", { name: "Results (52)" }),
    ).toBeInTheDocument();

    expect(
      client.getQueryState(["simulation-run-results-v3", "ex1", "summary"])
        ?.isInvalidated,
    ).toBe(true);
    expect(
      client.getQueryState([
        "simulation-run-results-v3",
        "ex1",
        1,
        100,
        "",
        {},
        "goal",
      ])?.isInvalidated,
    ).toBe(true);
    expect(
      client.getQueryState(["simulation-run-analytics-v3", "ex1"])
        ?.isInvalidated,
    ).toBe(true);
    expect(
      client.getQueryState(["test-execution-detail", "KPIS", "ex1"])
        ?.isInvalidated,
    ).toBe(true);
    expect(
      client.getQueryState(["simulation-run-cost", "ex1"])?.isInvalidated,
    ).toBe(true);

    const user = userEvent.setup();
    const costButton = screen.getByTestId("run-results-cost-button");
    expect(costButton).toHaveTextContent("14.5 credits · provisional");
    await user.click(costButton);

    expect(screen.getByTestId("run-cost-drawer")).toBeInTheDocument();
    expect(screen.getByTestId("run-cost-drawer-total")).toHaveTextContent(
      "14.5 credits",
    );
    expect(screen.getByText("$52.00")).toBeInTheDocument();
    expect(screen.getByText("52 trials metered")).toBeInTheDocument();
  });

  it("shows only finished trials count in RunDetail results header and tab for a stopped run (T20)", () => {
    liveViewAllowed.mockReturnValue(true);
    const stoppedRun = {
      ...RUNNING_LIVE_RUN,
      status: "stopped",
      ended_at: "2026-12-04T10:16:20.000Z",
      counts: {
        total: 43,
        queued: 0,
        running: 0,
        grading: 0,
        done: 16,
        passed: 12,
        failed: 2,
        not_scored: 2,
        interrupted: 12,
        not_started: 15,
      },
      stop: {
        status: "confirmed",
        kind: "sandbox",
        provider: null,
        requested_at: "2026-12-04T10:16:00.000Z",
        confirmed_at: "2026-12-04T10:16:20.000Z",
        confirmed_by: "sandbox_deleted",
        reason: null,
        check_window_minutes: 5,
        cleanup_grace_minutes: 10,
      },
      stops: [
        {
          status: "confirmed",
          kind: "sandbox",
          provider: null,
          requested_at: "2026-12-04T10:16:00.000Z",
          confirmed_at: "2026-12-04T10:16:20.000Z",
          confirmed_by: "sandbox_deleted",
          reason: null,
          check_window_minutes: 5,
          cleanup_grace_minutes: 10,
        },
      ],
    };
    const finalCost = {
      ...PROVISIONAL_COST,
      credits_total: 314,
      state: "final",
      final_reason: "Usage sealed.",
    };
    const stoppedTrials = [
      { call_execution_id: "c1", state: "done", verdict: "passed" },
      { call_execution_id: "c2", state: "interrupted", verdict: null },
      { call_execution_id: "c3", state: "not_started", verdict: null },
    ];
    useLiveRun.mockReturnValue({
      snapshot: { run: stoppedRun, trials: stoppedTrials },
      run: stoppedRun,
      trials: stoppedTrials,
      isTerminal: true,
      isLoading: false,
    });
    useRunCost.mockReturnValue({
      cost: finalCost,
      data: finalCost,
      isLoading: false,
      isError: false,
      isProvisional: false,
      isFinal: true,
      refetch: vi.fn(),
    });

    renderDetail();

    expect(screen.getByTestId("run-results-status-chip")).toHaveTextContent(
      "Stopped",
    );
    expect(screen.getByTestId("run-results-pass-rate")).toHaveTextContent(
      "86% passed",
    );
    expect(
      screen.getByTestId("run-results-evaluated-requested"),
    ).toHaveTextContent("16 evaluated of 43 requested");
    expect(screen.getByTestId("run-results-cost-button")).toHaveTextContent(
      "314 credits · final",
    );
    expect(
      screen.getByRole("tab", { name: "Results (16)" }),
    ).toBeInTheDocument();
  });
});

describe("RunDetail share button integration (LV-F14 / T18)", () => {
  const COMPLETED_LIVE_RUN = {
    test_execution_id: "ex1",
    run_test_id: "rt1",
    environment_id: "env-1",
    ordinal: 3,
    status: "completed",
    started_at: "2026-12-04T10:12:00.000Z",
    ended_at: "2026-12-04T10:15:30.000Z",
    last_event_at: "2026-12-04T10:15:30.000Z",
    versions: {
      agent_label: "v4",
      environment_label: "v2",
      suite_label: "v7",
    },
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
    critical: { total: 2, passed: 2, failed: 0 },
    pause: null,
    stop: null,
    stops: [],
    resume: { resumable: false, finished: 4, unfinished: 0, history: [] },
    epoch: null,
    group: null,
    listen_live: { available: false, reason: "call_ended" },
  };

  it("mounts RunShareButton in RunResultsHeader on a finished run behind simulate.liveView and opens RunShareDialog", async () => {
    liveViewAllowed.mockReturnValue(true);
    useLiveRun.mockReturnValue({
      snapshot: { run: COMPLETED_LIVE_RUN, trials: [] },
      run: COMPLETED_LIVE_RUN,
      trials: [],
      isTerminal: true,
      isLoading: false,
    });
    useRunCost.mockReturnValue({
      cost: null,
      data: null,
      isLoading: false,
      isError: false,
      isProvisional: false,
      isFinal: false,
      refetch: vi.fn(),
    });

    const getSpy = vi.spyOn(axios, "get").mockRejectedValue({
      statusCode: 404,
      code: "not_found",
    });
    const postSpy = vi.spyOn(axios, "post").mockResolvedValue({
      data: {
        token: "shr_rundetail_1",
        url: "https://app.futureagi.com/shared/runs/shr_rundetail_1",
        expires_at: "2027-01-03T10:18:00.000Z",
        created_at: "2026-12-04T10:18:00.000Z",
      },
    });

    try {
      renderDetail();

      const shareButton = screen.getByRole("button", { name: "Share" });
      expect(shareButton).toBeEnabled();

      const user = userEvent.setup();
      await user.click(shareButton);

      expect(await screen.findByText("Share run report")).toBeInTheDocument();
      expect(screen.getByText("Run 3 · Refund Copilot")).toBeInTheDocument();

      const createButton = await screen.findByRole(
        "button",
        { name: "Create share link" },
        { timeout: 10000 },
      );
      await user.click(createButton);

      expect(
        await screen.findByText(
          "https://app.futureagi.com/shared/runs/shr_rundetail_1",
          {},
          { timeout: 10000 },
        ),
      ).toBeInTheDocument();
      expect(postSpy).toHaveBeenCalledWith(
        "/simulate/v3/test-executions/ex1/share/",
        { expires_in_days: 30 },
      );
    } finally {
      getSpy.mockRestore();
      postSpy.mockRestore();
    }
  });

  it("suppresses the Share button on RunDetail while the run is still active", () => {
    liveViewAllowed.mockReturnValue(true);
    const activeRun = {
      ...COMPLETED_LIVE_RUN,
      status: "running",
      ended_at: null,
      counts: {
        ...COMPLETED_LIVE_RUN.counts,
        done: 1,
        running: 1,
        queued: 2,
        passed: 1,
        failed: 0,
      },
    };
    useLiveRun.mockReturnValue({
      snapshot: { run: activeRun, trials: [] },
      run: activeRun,
      trials: [],
      isTerminal: false,
      isLoading: false,
    });
    useRunCost.mockReturnValue({
      cost: null,
      data: null,
      isLoading: false,
      isError: false,
      isProvisional: false,
      isFinal: false,
      refetch: vi.fn(),
    });

    renderDetail({ identity: { status: "running", runState: "running" } });

    expect(
      screen.queryByRole("button", { name: "Share" }),
    ).not.toBeInTheDocument();
  });

  it("does not mount RunShareButton on RunDetail when simulate.liveView is disabled", () => {
    liveViewAllowed.mockReturnValue(false);
    useLiveRun.mockReturnValue({
      snapshot: { run: COMPLETED_LIVE_RUN, trials: [] },
      run: COMPLETED_LIVE_RUN,
      trials: [],
      isTerminal: true,
      isLoading: false,
    });

    renderDetail();

    expect(
      screen.queryByTestId("run-results-header-share-slot"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Share" }),
    ).not.toBeInTheDocument();
  });
});

describe("RunDetail header fallback when ordinal is missing", () => {
  it("never renders Run undefined when identity.ordinal is absent", () => {
    useRunDetail.mockReturnValue({
      identity: {
        ...IDENTITY,
        ordinal: undefined,
        runNumber: undefined,
        letter: "R",
        name: "Desktop Operations CUA Agent",
      },
      stats: STATS,
      isLoading: false,
    });
    renderDetail();
    expect(screen.queryByText(/Run undefined/i)).not.toBeInTheDocument();
    expect(
      screen.getByText("Desktop Operations CUA Agent"),
    ).toBeInTheDocument();
  });
});

describe("RunDetail — asking about ticked calls", () => {
  // C1
  it("asks about the ticked calls on the Evaluate tab", async () => {
    const user = userEvent.setup();
    renderDetail();

    await user.click(screen.getByRole("button", { name: "ask ticked" }));

    expect(screen.getByRole("tab", { name: "Evaluate" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.getByText("ask-for:c2,c3")).toBeInTheDocument();
  });

  // C2
  it("clears the held calls once an ask on them launches", async () => {
    const user = userEvent.setup();
    renderDetail();
    await user.click(screen.getByRole("button", { name: "ask ticked" }));

    await user.click(screen.getByRole("button", { name: "ask used" }));

    expect(screen.getByText("ask-for:-")).toBeInTheDocument();
  });

  // C3 (guard: passes on the base). The table gets neither re-run nor asking on a check run.
  it("a check run hands the table no re-run and no ticked-calls question", () => {
    useRunDetail.mockReturnValue({
      identity: { ...IDENTITY, fixRun: { id: "check", label: "check" } },
      stats: STATS,
    });
    renderDetail({ onStartRun: vi.fn() });

    expect(screen.queryByRole("button", { name: "rerun ticked" })).toBeNull();
    expect(screen.queryByRole("button", { name: "ask ticked" })).toBeNull();
  });

  // C4 (guard: passes on the base)
  it("a run with no Evaluate tab offers no ticked-calls question", () => {
    renderDetail({ backed: false });

    expect(screen.queryByRole("button", { name: "ask ticked" })).toBeNull();
  });

  // C5
  it("gives the table's question the Evaluate tab's reason, not re-run's", () => {
    useRunDetail.mockReturnValue({
      identity: { ...IDENTITY, status: "running" },
      stats: STATS,
    });
    renderDetail();

    expect(
      screen.getByText(
        "ask-off:Wait for this run to finish before asking about its trials.",
      ),
    ).toBeInTheDocument();
  });
});

describe("RunDetail — waiting for capacity", () => {
  it("shows Waiting for capacity with ordinal queue position and notice for platform capacity", () => {
    useRunDetail.mockReturnValue({
      identity: {
        ...IDENTITY,
        status: "running",
        runState: "waiting_for_capacity",
        executionStatus: "pending",
        stoppable: true,
        capacityQueue: {
          state: "waiting_for_capacity",
          position: 3,
          reason: "platform_capacity",
        },
      },
      stats: STATS,
      isLoading: false,
    });
    renderDetail();

    expect(
      screen.getByText("Waiting for capacity · 3rd in line"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("run-capacity-queue-notice")).toHaveTextContent(
      "Waiting for capacity — 3rd in line. Your run will start automatically when a sandbox frees up.",
    );
    expect(
      screen.getByRole("button", { name: "Stop simulation" }),
    ).toBeInTheDocument();
  });

  it("tailors notice copy when waiting on org capacity and hides it once stopping", () => {
    useRunDetail.mockReturnValue({
      identity: {
        ...IDENTITY,
        status: "running",
        runState: "waiting_for_capacity",
        executionStatus: "pending",
        stoppable: true,
        capacityQueue: {
          state: "waiting_for_capacity",
          position: 2,
          reason: "org_capacity",
        },
      },
      stats: STATS,
      isLoading: false,
    });
    const { unmount } = renderDetail();

    expect(screen.getByTestId("run-capacity-queue-notice")).toHaveTextContent(
      "Waiting for capacity — 2nd in line for your organization. Your run will start automatically when a slot frees up.",
    );
    unmount();

    useRunDetail.mockReturnValue({
      identity: {
        ...IDENTITY,
        status: "cancelling",
        runState: "stop_requested",
        executionStatus: "cancelling",
        stop: { status: "requested", kind: "sandbox" },
        capacityQueue: {
          state: "waiting_for_capacity",
          position: 2,
          reason: "org_capacity",
        },
      },
      stats: STATS,
      isLoading: false,
    });
    renderDetail();
    expect(screen.queryByTestId("run-capacity-queue-notice")).toBeNull();
  });

  it("shows a plain-English warning notice when max wait is exceeded while keeping Stop enabled", () => {
    useRunDetail.mockReturnValue({
      identity: {
        ...IDENTITY,
        status: "running",
        runState: "waiting_for_capacity",
        executionStatus: "pending",
        stoppable: true,
        capacityQueue: {
          state: "waiting_for_capacity",
          position: 3,
          reason: "platform_capacity",
          max_wait_seconds: 900,
          wait_exceeded: true,
        },
      },
      stats: STATS,
      isLoading: false,
    });
    const { unmount } = renderDetail();

    expect(
      screen.getByTestId("run-capacity-wait-exceeded-notice"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("run-capacity-queue-notice")).toHaveTextContent(
      /Waiting longer than expected/i,
    );
    expect(screen.getByTestId("run-capacity-queue-notice")).toHaveTextContent(
      /15 minutes/,
    );
    expect(screen.getByTestId("run-capacity-queue-notice")).toHaveTextContent(
      /3rd in line/,
    );
    expect(
      screen.getByRole("button", { name: "Stop simulation" }),
    ).toBeEnabled();
    unmount();

    useRunDetail.mockReturnValue({
      identity: {
        ...IDENTITY,
        status: "running",
        runState: "waiting_for_capacity",
        executionStatus: "pending",
        stoppable: true,
        capacityQueue: {
          state: "waiting_for_capacity",
          position: 2,
          reason: "org_capacity",
          max_wait_seconds: null,
          wait_exceeded: true,
        },
      },
      stats: STATS,
      isLoading: false,
    });
    renderDetail();
    const fallbackNotice = screen.getByTestId("run-capacity-queue-notice");
    expect(fallbackNotice).toHaveTextContent(/Waiting longer than expected/i);
    expect(fallbackNotice).not.toHaveTextContent(/NaN/);
  });
});

describe("RunDetail header layout", () => {
  it("groups the Back button with the shrinkable run status bar and wraps header actions separately", () => {
    useRunDetail.mockReturnValue({
      identity: {
        ...IDENTITY,
        ordinal: 2,
        letter: "2",
        status: "failed",
        executionStatus: "failed",
        runCost: { credits: 0, state: "final" },
      },
      stats: STATS,
      isLoading: false,
    });
    renderDetail({ onStartRun: vi.fn() });

    const header = screen.getByTestId("run-detail-header");
    const identityGroup = screen.getByTestId("run-detail-header-identity");
    const actionsGroup = screen.getByTestId("run-detail-header-actions");

    expect(window.getComputedStyle(header).flexWrap).toBe("wrap");
    expect(window.getComputedStyle(identityGroup).minWidth).toMatch(/^0(px)?$/);
    expect(window.getComputedStyle(actionsGroup).flexWrap).toBe("wrap");
    // A group that may not shrink keeps all its buttons on one line, past a phone's edge.
    expect(window.getComputedStyle(actionsGroup).flexShrink).not.toBe("0");

    expect(
      within(identityGroup).getByRole("button", { name: "Back" }),
    ).toBeInTheDocument();
    expect(within(identityGroup).getByText("2")).toBeInTheDocument();
    expect(within(identityGroup).getByText("Run 2")).toBeInTheDocument();
    expect(within(identityGroup).getByText("Completed")).toBeInTheDocument();

    expect(
      within(actionsGroup).getByRole("button", { name: /Run evals/ }),
    ).toBeInTheDocument();
    expect(
      within(actionsGroup).getByRole("button", { name: /Run again/ }),
    ).toBeInTheDocument();
    // The less used actions come last, in the menu.
    expect(
      within(actionsGroup).getAllByRole("button").at(-1),
    ).toHaveAccessibleName("More actions");
  });

  it("keeps the Back button paired with a long subtitle inside the identity container", () => {
    useRunDetail.mockReturnValue({
      identity: {
        ...IDENTITY,
        ordinal: 2,
        letter: "2",
        agentName: "Very Long Customer Support Voice Agent Name v12",
        environmentVersionLabel: "env v14",
        suiteVersionLabel: "scenarios v22",
      },
      stats: STATS,
      isLoading: false,
    });
    renderDetail({ onStartRun: vi.fn() });

    const header = screen.getByTestId("run-detail-header");
    const identityGroup = screen.getByTestId("run-detail-header-identity");
    const actionsGroup = screen.getByTestId("run-detail-header-actions");

    expect(header.children).toHaveLength(2);
    expect(header.children[0]).toBe(identityGroup);
    expect(header.children[1]).toBe(actionsGroup);
    expect(
      within(identityGroup).getByRole("button", { name: "Back" }),
    ).toBeInTheDocument();
  });
});
