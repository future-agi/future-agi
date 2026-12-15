import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { render } from "src/utils/test-utils";
import {
  benchmarkReleaseFromApi,
  officialBenchmarkScoreFromApi,
  upstreamUpdateFromApi,
} from "src/api/harness/publicBenchmarks.adapters";
import WorkspaceHeader from "../../workspace/WorkspaceHeader";
import VersionsPanel from "../../workspace/versions/VersionsPanel";
import AgentSummarySection from "../../workspace/overview/AgentSummarySection";
import BenchmarkReleaseCard from "../../workspace/overview/BenchmarkReleaseCard";
import OverviewPanel from "../../workspace/overview/OverviewPanel";
import OfficialBenchmarkScoreCard from "../../workspace/runs/detail/OfficialBenchmarkScoreCard";
import RunDetail from "../../workspace/runs/detail/RunDetail";
import RunDialog from "../../workspace/run/RunDialog";
import SelectionBar from "../../workspace/scenarios/SelectionBar";
import SettingsPanel from "../../workspace/settings/SettingsPanel";
import VerificationModeValue from "../VerificationModeValue";

const axiosGet = vi.fn();
const useHarnessRunReportMock = vi.fn();
const useHarnessReleasesMock = vi.fn();
const useEnvironmentVersionsMock = vi.fn();

// Keep the module's other exports (endpoints): the page's import chain reads
// them.
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: (...args) => axiosGet(...args),
      post: vi.fn(),
    },
  };
});

vi.mock("src/api/harness/releases", async () => {
  const actual = await vi.importActual("src/api/harness/releases");
  return {
    ...actual,
    useHarnessRunReport: (...args) => useHarnessRunReportMock(...args),
    useHarnessReleases: (...args) => useHarnessReleasesMock(...args),
    useHarnessReleaseFit: () => ({
      data: null,
      fit: null,
      progress: null,
      progressId: null,
      isLoading: false,
      isFetching: false,
      isError: false,
      error: null,
      errorUpdateCount: 0,
      retryReading: vi.fn(),
    }),
    useHarnessAdaptationDesign: () => ({
      data: null,
      isLoading: false,
      isError: false,
      error: null,
    }),
  };
});

vi.mock("src/api/agents/connectedAgents", () => ({
  useConnectedAgents: () => ({
    data: { items: [], total: 0 },
    isLoading: false,
  }),
}));

vi.mock("src/api/agents/agentDetail", () => ({
  useAgentDetail: () => ({ data: null, error: null, isLoading: false }),
}));

vi.mock("src/api/agents/agentConnect", () => ({
  useConnectAvailability: () => ({
    data: { readingEnabled: true },
    isPending: false,
    isError: false,
  }),
}));

vi.mock("src/api/simulate-environments/versions", async () => {
  const actual = await vi.importActual(
    "src/api/simulate-environments/versions",
  );
  return {
    ...actual,
    useEnvironmentVersions: (...args) => useEnvironmentVersionsMock(...args),
    useDrafts: () => ({ data: null, isLoading: false }),
    useRunPlan: () => ({
      data: {
        can_run: true,
        runnable: 2,
        blocked_tools: [],
        selection: { total: 2, runnable: 2, held_back: { count: 0 } },
      },
      isLoading: false,
      error: null,
    }),
    useSuiteMembers: () => ({
      data: [{ scenario_key: "tau2-01" }, { scenario_key: "tau2-02" }],
      isLoading: false,
      error: null,
    }),
    useMoveDefault: () => ({
      isPending: false,
      isError: false,
      error: null,
      reset: vi.fn(),
      mutate: vi.fn(),
    }),
  };
});

vi.mock("src/api/simulate-environments/readiness", async () => {
  const actual = await vi.importActual(
    "src/api/simulate-environments/readiness",
  );
  return {
    ...actual,
    useReadiness: () => ({ data: null, isLoading: false }),
    useRereadWhenDefaultsMove: () => {},
  };
});

vi.mock("src/api/simulate-environments/readinessFix", () => ({
  fixIsActive: () => false,
  useFixRun: () => ({ data: null, isLoading: false }),
}));

vi.mock("src/api/simulate-environments/runDetail", async () => {
  const actual = await vi.importActual(
    "src/api/simulate-environments/runDetail",
  );
  return {
    ...actual,
    useCallExecutionV3Detail: () => ({
      data: null,
      isLoading: false,
      isFetching: false,
      error: null,
    }),
    useRunDetail: () => ({
      identity: {
        id: "exec-1",
        executionId: "exec-1",
        ordinal: 1,
        letter: "1",
        color: "#3366ff",
        name: "Terminal-Bench",
        agentVersion: "v1",
        startedAt: "2026-12-01T10:00:00Z",
        status: "passed",
        runState: "completed",
        executionStatus: "completed",
        scoringPending: false,
        trials: 1,
      },
      stats: {
        total: 20,
        passed: 15,
        failed: 5,
        connected: 20,
        failingCalls: 5,
        agentType: "text",
      },
      isLoading: false,
    }),
    useDebugAnalysis: () => ({
      analysis: { status: "not_requested", oneOffs: [], issues: [] },
      isLoading: false,
      loadError: null,
    }),
    useOptimizationRuns: () => ({ runs: [], isLoading: false }),
  };
});

// Simulate fixable failing cases + feature enabled to prove Run Epoch is
// explicitly suppressed on test-only benchmarks.
vi.mock("src/api/simulate-environments/fixRuns", async () => {
  const actual = await vi.importActual("src/api/simulate-environments/fixRuns");
  return {
    ...actual,
    epochTargets: () => ({ imported: [], keys: [] }),
    epochTargetsNote: () => "",
    useFixLaunchOptions: () => ({
      options: {
        scenarios: [
          { scenario_key: "tbench-020", failing_sub_goals: ["exit_code"] },
        ],
      },
    }),
  };
});

vi.mock("src/api/simulate-environments/codingAgent", () => ({
  useCodingAgentAttemptsEnabled: () => false,
}));

vi.mock("src/hooks/useCapabilities", async () => {
  const actual = await vi.importActual("src/hooks/useCapabilities");
  return {
    ...actual,
    CAPABILITY: { ...actual.CAPABILITY, FIX_MY_AGENT: "fix_my_agent" },
    useFeatureAllowed: () => ({ allowed: true }),
    useFeatureLocked: () => ({ locked: false }),
  };
});

vi.mock("src/api/simulate-environments/runs", () => ({
  useEnvironmentRuns: () => ({ runs: [] }),
}));

vi.mock("../../workspace/runs/detail/trace/RunTraceTable", () => ({
  default: () => (
    <div data-testid="run-trace-table-stub">Future AGI trace table</div>
  ),
}));

vi.mock("../../workspace/runs/detail/ReliabilityHeadline", () => ({
  default: () => (
    <div data-testid="reliability-headline-stub">Future AGI pass rate: 80%</div>
  ),
}));

// Exact canonical Django serializer payloads adapted via real API adapters.
const RAW_TERMINAL_BENCH_RELEASE = {
  is_locked: true,
  source: "public_benchmark",
  benchmark_id: "terminal-bench",
  benchmark_name: "Terminal-Bench",
  release_id: "tbench-0.2.1-sub20",
  upstream: "laude-institute/terminal-bench",
  upstream_url: "https://github.com/laude-institute/terminal-bench",
  upstream_revision: "v0.2.1",
  grader_kind: "pytest_upstream",
  grader_label: "Terminal-Bench pytest harness",
  metric_name: "pass@1",
  repeats: 1,
  license: "Apache-2.0",
  is_subset: true,
  subset_label: "Subset · 20 of 80 tasks",
  splits: { train: 0, test: 20 },
  test_only: true,
  rl_allowed: false,
  rl_message: "Scores agents, never trains them.",
  frozen_summary:
    "Tasks, grader (Terminal-Bench pytest harness), and repeats are frozen at v0.2.1.",
  determinism: "deterministic",
  deterministic_checks: ["pytest_exit_code"],
  llm_judged_checks: [],
  determinism_note: "",
  non_deterministic_pinning: null,
  parity: {
    is_matched: true,
    matched: 20,
    total: 20,
    known_failures: 1,
    known_failure_task: "tbench-007",
    known_failure_matched: true,
    verification_mode: "pinned_reference_fixture",
  },
};

const RAW_TAU2_RELEASE = {
  ...RAW_TERMINAL_BENCH_RELEASE,
  benchmark_id: "tau2-bench",
  benchmark_name: "τ²-bench",
  release_id: "tau2-0.4.0",
  upstream: "sierra-research/tau2-bench",
  upstream_revision: "v0.4.0",
  grader_kind: "tau2_hybrid",
  grader_label: "τ²-bench hybrid grader",
  metric_name: "pass^k",
  repeats: 4,
  license: "MIT",
  is_subset: false,
  subset_label: null,
  splits: { train: 0, test: 114 },
  test_only: true,
  rl_allowed: false,
  rl_message: "Scores agents, never trains them.",
  frozen_summary:
    "Tasks, splits, grader (τ²-bench dual-control evaluator), and repeats are frozen at v0.2.0.",
  determinism: "pinned_nondeterministic",
  deterministic_checks: ["database_state_hash", "expected_tool_calls"],
  llm_judged_checks: ["nl_policy_assertion", "communicate_info_check"],
  determinism_note:
    "Database state hashes and tool calls are deterministic; LLM-judged checks are pinned rather than bit-identical.",
  non_deterministic_pinning: {
    judge_model_id: "gpt-4.1-2025-04-14",
    temperature: 0,
    seed: 42,
    judge_prompt_digest: "sha256:9f86d081",
    repeats: 4,
  },
};

const RAW_UPSTREAM_UPDATE = {
  available: true,
  benchmark_id: "terminal-bench",
  current_revision: "v0.2.1",
  upstream_revision: "v0.2.2",
  release_id: "tbench-0.2.2",
  not_comparable: true,
  not_comparable_label: "Not comparable",
  action_label: "Import new release",
  summary: "Importing creates a new locked release; old scores stay.",
};

const LOCKED_BENCHMARK_RELEASE = benchmarkReleaseFromApi(
  RAW_TERMINAL_BENCH_RELEASE,
);
const TAU2_RELEASE = benchmarkReleaseFromApi(RAW_TAU2_RELEASE);
const UPSTREAM_UPDATE = upstreamUpdateFromApi(RAW_UPSTREAM_UPDATE);

const activeClients = [];

const createTestQueryClient = () => {
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0 },
      mutations: { gcTime: 0 },
    },
  });
  activeClients.push(client);
  return client;
};

const wrap = (ui) => {
  const client = createTestQueryClient();
  return {
    client,
    ...render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>),
  };
};

describe("T26 Workspace & Run Surfaces (Screens 7, 8 & Official Score)", () => {
  afterEach(() => {
    while (activeClients.length) {
      activeClients.pop().clear();
    }
  });

  beforeEach(() => {
    axiosGet.mockReset();
    useHarnessRunReportMock.mockReset();
    useHarnessReleasesMock.mockReset();
    useHarnessReleasesMock.mockReturnValue({
      data: [],
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    });
    useEnvironmentVersionsMock.mockReset();
    useEnvironmentVersionsMock.mockReturnValue({
      data: null,
      isLoading: false,
      error: null,
    });
    axiosGet.mockResolvedValue({
      data: {
        results: [
          {
            id: "terminal-bench",
            name: "Terminal-Bench",
            upstream: "laude-institute/terminal-bench",
            license: "Apache-2.0",
            grader_label: "Terminal-Bench pytest harness",
            default_revision: "v0.2.1",
            latest_revision: "v0.2.2",
            available_revisions: [
              { revision: "v0.2.1", label: "v0.2.1" },
              { revision: "v0.2.2", label: "v0.2.2 (latest)" },
            ],
            metric_name: "pass@1",
            default_repeats: 1,
            upstream_total_tasks: 80,
            default_splits: { train: 0, test: 80 },
            test_only: true,
            rl_allowed: false,
            access_status: "available",
            access_label: "Public",
            access_note: "",
            determinism: "deterministic",
            deterministic_checks: [],
            llm_judged_checks: [],
            determinism_note: "",
            known_failure_task: "tbench-007",
            subset_presets: [],
            sample_tasks: [],
          },
        ],
      },
    });
  });

  it("Screen 7 Header: pins Locked badge ONCE with frozen tooltip, locks repeats to benchmark release, keeps standard Run button, and hides destructive actions", async () => {
    const user = userEvent.setup();
    wrap(
      <>
        <WorkspaceHeader
          env={{
            id: "env-tbench-1",
            name: "τ²-bench",
            tagline: "Dual-control Support",
            surface: "chat",
            source: { kind: "provider" },
            buildStatus: "ready",
            status: "ready",
            benchmarkRelease: TAU2_RELEASE,
          }}
          envState={{ scenarios: [] }}
          canRun
          backed
          onStartRun={vi.fn()}
        />
        <BenchmarkReleaseCard release={TAU2_RELEASE} />
      </>,
    );

    // Locked badge appears ONCE (header only, not duplicated on Overview card).
    const lockedBadges = screen.getAllByText("Locked");
    expect(lockedBadges).toHaveLength(1);

    await user.hover(lockedBadges[0]);
    expect(
      await screen.findByText(
        "Tasks, splits, grader (τ²-bench dual-control evaluator), and repeats are frozen at v0.2.0.",
      ),
    ).toBeInTheDocument();

    // Repeats locked to benchmark release (4 repeats) with explanatory tooltip.
    const repeatsChip = screen.getByText("4 repeats");
    expect(repeatsChip).toBeInTheDocument();
    await user.hover(repeatsChip);
    expect(
      await screen.findByText("Repeats locked at 4 by benchmark release"),
    ).toBeInTheDocument();

    // Standard Run simulation button is kept unchanged.
    expect(
      screen.getByRole("button", { name: /Run simulation/i }),
    ).toBeInTheDocument();

    // Destructive Rename and More actions (Delete/Fork) are hidden for locked benchmarks.
    expect(
      screen.queryByRole("button", { name: "Rename environment" }),
    ).toBeNull();
    expect(screen.queryByRole("button", { name: "More actions" })).toBeNull();
  });

  it("Screen 7 Versions: renders single upstream update row with Not comparable badge and opens ImportBenchmarkDialog locked to the same benchmark", async () => {
    const user = userEvent.setup();
    useEnvironmentVersionsMock.mockReturnValue({
      data: {
        agent: [],
        environment: [],
        suite: [],
        defaults: { agent: null, environment: null, suite: null },
        empty: true,
        lockedVersions: [],
        benchmarkRelease: LOCKED_BENCHMARK_RELEASE,
        upstreamUpdate: UPSTREAM_UPDATE,
      },
      isLoading: false,
      error: null,
    });

    wrap(
      <VersionsPanel
        env={{
          id: "env-tbench-1",
          versioning: { enabled: true },
          benchmarkRelease: LOCKED_BENCHMARK_RELEASE,
          upstreamUpdate: UPSTREAM_UPDATE,
        }}
      />,
    );

    const row = screen.getByTestId("benchmark-upstream-update-row");
    expect(within(row).getByText("v0.2.1 → v0.2.2")).toBeInTheDocument();
    expect(within(row).getByText("Not comparable")).toBeInTheDocument();
    expect(
      within(row).getByText(
        "Importing creates a new locked release; old scores stay.",
      ),
    ).toBeInTheDocument();

    await user.click(
      within(row).getByRole("button", { name: "Import new release" }),
    );

    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByText("Import public benchmark"),
    ).toBeInTheDocument();
    expect(
      (await within(dialog).findAllByText(/v0\.2\.2/)).length,
    ).toBeGreaterThan(0);
    expect(
      within(dialog).getByText(/requires a fresh score parity check/i),
    ).toBeInTheDocument();
    // Back button hidden on Step 2 during upstream update so user cannot switch benchmarks.
    expect(within(dialog).queryByRole("button", { name: "Back" })).toBeNull();
    expect(
      within(dialog).getByRole("button", { name: "Continue to check" }),
    ).toBeEnabled();
  });

  it("Screen 8 Test-only benchmark: displays Test-only tag and 'Scores agents, never trains them.' with no RL training CTA", () => {
    wrap(<BenchmarkReleaseCard release={LOCKED_BENCHMARK_RELEASE} />);

    expect(screen.getByText("Terminal-Bench")).toBeInTheDocument();
    expect(screen.getByText("tbench-0.2.1-sub20")).toBeInTheDocument();
    expect(screen.getByText("Test-only")).toBeInTheDocument();
    expect(
      screen.getByText("Scores agents, never trains them."),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "Subset · 20 of 80 tasks — scores are for this subset, not the full benchmark",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /train|rl/i })).toBeNull();
  });

  it("BenchmarkReleaseCard displays both deterministic_checks and llm_judged_checks from API for τ²-bench (test-only, pass^4)", () => {
    wrap(<BenchmarkReleaseCard release={TAU2_RELEASE} />);

    const callout = screen.getByTestId("grader-determinism-callout");
    expect(
      within(callout).getByText("Pinned non-deterministic grader"),
    ).toBeInTheDocument();
    expect(
      within(callout).getByText(/database_state_hash, expected_tool_calls/),
    ).toBeInTheDocument();
    expect(
      within(callout).getByText(/nl_policy_assertion, communicate_info_check/),
    ).toBeInTheDocument();
    expect(
      within(callout).getByText(
        /judge_model_id=gpt-4\.1-2025-04-14 · temperature=0 · seed=42 · judge_prompt_digest=sha256:9f86d081 · repeats=4/,
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("4 (pass^4)")).toBeInTheDocument();
    expect(screen.getByText("Test-only")).toBeInTheDocument();
  });

  it("Run page: hides Run Epoch on test-only benchmark, renders Official score ONCE (not duplicated on Report tab), and keeps Future AGI evaluations intact", async () => {
    const user = userEvent.setup();
    const rawOfficial = {
      benchmark_name: "Terminal-Bench",
      release_id: "tbench-0.2.1-sub20",
      upstream_revision: "v0.2.1",
      grader_label: "Terminal-Bench pytest harness",
      metric_name: "pass@1",
      repeats: 1,
      score: 0.75,
      passed: 15,
      total: 20,
      graded_tasks: 20,
      errored_trials: 0,
      ungraded_trials: 0,
      grading_status: "graded",
      is_subset: true,
      subset_label: "Subset · 20 of 80 tasks",
      note: "Scored by the benchmark's own grader. Future AGI evaluations below score this run separately and never change its official score.",
    };
    useHarnessRunReportMock.mockReturnValue({
      data: {
        run_mode: "benchmark",
        manifest: { selection: { trials: 1 } },
        coverage: { runnable: 20, suite_scenarios: 20, base_scenarios: 20 },
        use_cases: [],
        scenarios: [],
        official_benchmark_score: rawOfficial,
        officialBenchmarkScore: officialBenchmarkScoreFromApi(rawOfficial),
      },
      isLoading: false,
      error: null,
    });

    wrap(
      <RunDetail
        env={{
          id: "env-tbench-1",
          name: "Terminal-Bench",
          benchmarkRelease: LOCKED_BENCHMARK_RELEASE,
        }}
        envState={{ evals: [] }}
        backed
        testId="test-1"
        executionId="exec-1"
      />,
    );

    // Run Epoch CTA MUST NOT appear on a test-only benchmark even when fixable & allowed.
    expect(screen.queryByRole("button", { name: "Run Epoch" })).toBeNull();

    // Official score card is collapsed by default with inline benchmark + version and compact score summary.
    expect(screen.getAllByText("Official score")).toHaveLength(1);
    expect(screen.getByText("Terminal-Bench · v0.2.1")).toBeInTheDocument();
    expect(screen.getByText("75%")).toBeInTheDocument();
    expect(screen.getByText("· 15/20 tasks")).toBeInTheDocument();
    expect(screen.queryByText("15 / 20 tasks passed")).toBeNull();

    // Expanding reveals full grader breakdown and subset notice.
    await user.click(
      screen.getByRole("button", { name: "Expand official score details" }),
    );
    expect(screen.getByText("15 / 20 tasks passed")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Subset · 20 of 80 tasks — scores are for this subset, not the full benchmark",
      ),
    ).toBeInTheDocument();

    // Future AGI evaluations section and existing pass-rate headline/table stay intact and separate.
    expect(screen.getByTestId("reliability-headline-stub")).toHaveTextContent(
      "Future AGI pass rate: 80%",
    );
    expect(screen.getByText("Future AGI evaluations")).toBeInTheDocument();
    expect(screen.getByTestId("run-trace-table-stub")).toBeInTheDocument();

    // Switching to Report tab does NOT duplicate the Official score card.
    await user.click(screen.getByRole("tab", { name: "Report" }));
    expect(screen.getAllByText("Official score")).toHaveLength(1);
  });

  it("OfficialBenchmarkScoreCard displays 'Pending benchmark grader' cleanly when grading_status is 'ungraded'", () => {
    const ungradedScore = officialBenchmarkScoreFromApi({
      benchmark_name: "τ-bench",
      release_id: "taubench-1.0.0",
      upstream_revision: "v1.0.0",
      grader_label: "τ-bench DB-hash verifier",
      metric_name: "pass^k",
      repeats: 4,
      score: null,
      passed: 0,
      total: 80,
      graded_tasks: 0,
      errored_trials: 0,
      ungraded_trials: 80,
      grading_status: "ungraded",
      is_subset: false,
      subset_label: null,
      note: "",
    });

    wrap(
      <OfficialBenchmarkScoreCard
        officialScore={ungradedScore}
        defaultExpanded
      />,
    );

    expect(screen.getByText("Official score")).toBeInTheDocument();
    expect(screen.getByText("Pending benchmark grader")).toBeInTheDocument();
    expect(screen.queryByText("0%")).toBeNull();
    expect(screen.queryByText(/not the full benchmark/i)).toBeNull();
  });

  it("OfficialBenchmarkScoreCard displays Partial chip and errored/ungraded trial counts when grading_status is 'partial'", () => {
    const partialScore = officialBenchmarkScoreFromApi({
      benchmark_name: "Terminal-Bench",
      release_id: "tbench-0.2.1-sub20",
      upstream_revision: "v0.2.1",
      grader_label: "Terminal-Bench pytest harness",
      metric_name: "pass@1",
      repeats: 1,
      score: 0.6,
      passed: 12,
      total: 20,
      graded_tasks: 16,
      errored_trials: 2,
      ungraded_trials: 2,
      grading_status: "partial",
      is_subset: true,
      subset_label: "Subset · 20 of 80 tasks",
      note: "",
    });

    wrap(
      <OfficialBenchmarkScoreCard
        officialScore={partialScore}
        defaultExpanded
      />,
    );

    expect(screen.getByText("Partial")).toBeInTheDocument();
    expect(screen.getByText("60%")).toBeInTheDocument();
    expect(screen.getByText("12 / 20 tasks passed")).toBeInTheDocument();
    expect(
      screen.getByText(
        "16 of 20 tasks graded · 2 errored trials · 2 ungraded trials",
      ),
    ).toBeInTheDocument();
  });

  it("RunDialog opened with trials={1} on a locked benchmark (repeats: 4) submits trials: 4", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn();
    useEnvironmentVersionsMock.mockReturnValue({
      data: {
        agent: [
          {
            id: "a1",
            label: "v1",
            status: "active",
            isDefault: true,
            pickable: true,
          },
        ],
        environment: [
          { id: "e1", label: "v1", status: "active", isDefault: true },
        ],
        suite: [
          {
            id: "s1",
            label: "v1",
            status: "active",
            isDefault: true,
            scenarioCount: 2,
          },
        ],
        defaults: {
          agent: {
            id: "a1",
            label: "v1",
            status: "active",
            isDefault: true,
            pickable: true,
          },
          environment: {
            id: "e1",
            label: "v1",
            status: "active",
            isDefault: true,
          },
          suite: {
            id: "s1",
            label: "v1",
            status: "active",
            isDefault: true,
            scenarioCount: 2,
          },
        },
        empty: false,
        lockedVersions: [],
      },
      isLoading: false,
      isError: false,
    });

    wrap(
      <RunDialog
        open
        env={{
          id: "env-tau2-1",
          name: "τ²-bench",
          versioning: { enabled: true },
          benchmarkRelease: TAU2_RELEASE,
        }}
        trials={1}
        onClose={vi.fn()}
        onSubmit={onSubmit}
      />,
    );

    expect(
      await screen.findByText(/Locked by benchmark release/),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /^Run/i }));
    expect(onSubmit).toHaveBeenCalledTimes(1);
    expect(onSubmit.mock.calls[0][6]).toBe(4);
  });

  it("SelectionBar with lockedRepeats={4} hides editable TrialsPicker, shows locked repeats chip, and submits 4", async () => {
    const user = userEvent.setup();
    const onRun = vi.fn();

    wrap(
      <SelectionBar
        count={2}
        trials={1}
        lockedRepeats={4}
        onTrialsChange={vi.fn()}
        onRun={onRun}
        onClear={vi.fn()}
      />,
    );

    const repeatsChip = screen.getByText("4 repeats");
    expect(repeatsChip).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Repeats:/i })).toBeNull();

    await user.hover(repeatsChip);
    expect(
      await screen.findByText("Repeats locked at 4 by benchmark release"),
    ).toBeInTheDocument();

    await user.click(screen.getByText(/Run selected/i));
    expect(onRun).toHaveBeenCalledWith(4);
  });

  it("SettingsPanel disables Rename and shows locked helper text for a locked public benchmark", () => {
    wrap(
      <SettingsPanel
        env={{
          id: "env-tbench-1",
          name: "Terminal-Bench",
          benchmarkRelease: LOCKED_BENCHMARK_RELEASE,
        }}
        backed
      />,
    );

    expect(screen.getByText("Terminal-Bench")).toBeInTheDocument();
    expect(
      screen.getByText("Locked public benchmark releases cannot be renamed."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Rename" })).toBeNull();
  });

  it("BenchmarkReleaseCard surfaces Live upstream world replay, world_runtime, and real splits including Validation 20", () => {
    const retailRelease = benchmarkReleaseFromApi({
      ...RAW_TERMINAL_BENCH_RELEASE,
      benchmark_id: "tau-bench-retail",
      benchmark_name: "τ-bench Retail",
      release_id: "taubench-retail-0.1.0",
      upstream: "sierra-research/tau-bench",
      upstream_revision: "v0.1.0",
      source_mode: "upstream_checkout",
      world_runtime: "tau_bench_world",
      grader_kind: "tau_bench_db_hash",
      grader_label: "τ-bench DB-hash verifier",
      metric_name: "pass^k",
      repeats: 4,
      license: "MIT",
      is_subset: false,
      subset_label: null,
      upstream_total_tasks: 115,
      splits: { train: 500, validation: 20, test: 115 },
      test_only: false,
      rl_allowed: true,
      rl_message: "Train split available for RL training.",
      parity: {
        is_matched: true,
        matched: 20,
        total: 20,
        known_failures: 1,
        known_failure_task: "retail-017",
        known_failure_matched: true,
        verification_mode: "live_upstream_world_replay",
        source_mode: "upstream_checkout",
        world_runtime: "tau_bench_world",
      },
    });

    wrap(<BenchmarkReleaseCard release={retailRelease} />);

    expect(screen.getByText("Live upstream world replay")).toBeInTheDocument();
    expect(screen.getByText(/τ-bench world/)).toHaveAttribute(
      "data-world-runtime",
      "tau_bench_world",
    );
    expect(
      screen.getByText("Train 500 · Validation 20 · Test 115"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Train split available for RL training."),
    ).toBeInTheDocument();
  });

  it("BenchmarkReleaseCard surfaces Live upstream world replay when verification_mode is live_upstream_world_replay", () => {
    const liveRelease = benchmarkReleaseFromApi({
      ...RAW_TERMINAL_BENCH_RELEASE,
      parity: {
        ...RAW_TERMINAL_BENCH_RELEASE.parity,
        verification_mode: "live_upstream_world_replay",
        source_mode: "pinned_archive",
        world_runtime: null,
      },
    });

    wrap(<BenchmarkReleaseCard release={liveRelease} />);

    expect(screen.getByText("Live upstream world replay")).toBeInTheDocument();
  });

  it("BenchmarkReleaseCard renders Test-only exactly once with pure test split count for non-subset test-only releases", () => {
    wrap(<BenchmarkReleaseCard release={TAU2_RELEASE} />);

    expect(screen.getAllByText(/Test-only/)).toHaveLength(1);
    expect(screen.getByText("114 test")).toBeInTheDocument();
  });

  it("BenchmarkReleaseCard treats empty splits {} as null and falls back to upstreamTotalTasks without showing fake 0 test", () => {
    const emptySplitsRelease = benchmarkReleaseFromApi({
      ...RAW_TERMINAL_BENCH_RELEASE,
      is_subset: false,
      subset_label: null,
      upstream_total_tasks: 80,
      splits: {},
    });

    expect(emptySplitsRelease.splits).toBeNull();

    wrap(<BenchmarkReleaseCard release={emptySplitsRelease} />);

    expect(screen.getByText("80 tasks")).toBeInTheDocument();
    expect(screen.queryByText(/0 test/)).toBeNull();
  });

  it("VerificationModeValue renders human-readable runtime labels with accessible MUI Tooltip explanations and data-world-runtime", async () => {
    const user = userEvent.setup();
    const { rerender, container } = render(
      <VerificationModeValue
        verificationMode="live_upstream_world_replay"
        worldRuntime="tau_bench_world"
      />,
    );

    const modeNode = screen.getByText("Live upstream world replay");
    expect(modeNode).toBeInTheDocument();
    const runtimeNode = screen.getByText(/τ-bench world/);
    expect(runtimeNode).toHaveAttribute(
      "data-world-runtime",
      "tau_bench_world",
    );

    await user.hover(runtimeNode);
    expect(
      await screen.findByText(/Stateful τ-bench tool world/),
    ).toBeInTheDocument();
    await user.unhover(runtimeNode);

    rerender(
      <VerificationModeValue
        verificationMode="live_upstream_world_replay"
        worldRuntime="tau2_bench_world"
      />,
    );
    expect(screen.getByText(/· τ²-bench world/)).toHaveAttribute(
      "data-world-runtime",
      "tau2_bench_world",
    );

    rerender(
      <VerificationModeValue
        verificationMode="live_upstream_world_replay"
        worldRuntime="custom_world_v1"
      />,
    );
    expect(screen.getByText(/· custom_world_v1/)).toHaveAttribute(
      "data-world-runtime",
      "custom_world_v1",
    );

    rerender(<VerificationModeValue verificationMode={null} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("BenchmarkReleaseCard renders all 10 new multi-archetype grader kinds and honest Bundled reference suite + sandbox runtimes", () => {
    const cases = [
      {
        benchmark_id: "bfcl-v3-simple",
        benchmark_name: "BFCL v3 · Simple",
        category: "function_calling",
        runner_kind: "function_calling",
        grader_kind: "bfcl_ast",
        grader_label: "BFCL AST grader",
        world_runtime: "function_calling_world",
        expectedGrader: "BFCL AST grader",
        expectedRuntimeLabel: /Function-calling world/,
      },
      {
        benchmark_id: "bfcl-v3-multi-turn",
        benchmark_name: "BFCL v3 · Multi-Turn",
        category: "function_calling",
        runner_kind: "function_calling",
        grader_kind: "bfcl_multi_turn_state",
        grader_label: "BFCL multi-turn state grader",
        world_runtime: "function_calling_world",
        expectedGrader: "BFCL multi-turn state grader",
        expectedRuntimeLabel: /Function-calling world/,
      },
      {
        benchmark_id: "toolbench-g1-g3",
        benchmark_name: "ToolBench · G1–G3",
        category: "function_calling",
        runner_kind: "function_calling",
        grader_kind: "toolbench_exec",
        grader_label: "ToolBench API execution grader",
        world_runtime: "function_calling_world",
        expectedGrader: "ToolBench API execution grader",
        expectedRuntimeLabel: /Function-calling world/,
      },
      {
        benchmark_id: "reasoning-core-symbolic",
        benchmark_name: "Reasoning Core · Symbolic",
        category: "reasoning_math",
        runner_kind: "verifiable_reasoning",
        grader_kind: "symbolic_verifier",
        grader_label: "Symbolic verifier",
        world_runtime: "verifiable_reasoning_world",
        expectedGrader: "Symbolic verifier",
        expectedRuntimeLabel: /Verifiable reasoning sandbox/,
      },
      {
        benchmark_id: "gsm8k",
        benchmark_name: "GSM8K",
        category: "reasoning_math",
        runner_kind: "verifiable_reasoning",
        grader_kind: "numeric_exact",
        grader_label: "Canonical numeric verifier",
        world_runtime: "verifiable_reasoning_world",
        expectedGrader: "Canonical numeric verifier",
        expectedRuntimeLabel: /Verifiable reasoning sandbox/,
      },
      {
        benchmark_id: "math-500",
        benchmark_name: "MATH-500",
        category: "reasoning_math",
        runner_kind: "verifiable_reasoning",
        grader_kind: "math_symbolic",
        grader_label: "Symbolic math verifier",
        world_runtime: "verifiable_reasoning_world",
        expectedGrader: "Symbolic math verifier",
        expectedRuntimeLabel: /Verifiable reasoning sandbox/,
      },
      {
        benchmark_id: "humaneval-plus",
        benchmark_name: "HumanEval+",
        category: "coding_swe",
        runner_kind: "verifiable_reasoning",
        grader_kind: "code_sandbox_tests",
        grader_label: "Isolated code test harness",
        world_runtime: "verifiable_reasoning_world",
        expectedGrader: "Isolated code test harness",
        expectedRuntimeLabel: /Verifiable reasoning sandbox/,
      },
      {
        benchmark_id: "terminal-bench-2",
        benchmark_name: "Terminal-Bench 2.0",
        category: "terminal_cli",
        runner_kind: "container_shell",
        grader_kind: "terminal_bench_container_tests",
        grader_label: "Terminal test suite",
        world_runtime: "container_shell_world",
        expectedGrader: "Terminal test suite",
        expectedRuntimeLabel: /Isolated shell workspace/,
      },
      {
        benchmark_id: "ctf-security-bench",
        benchmark_name: "CTF Security Bench",
        category: "terminal_cli",
        runner_kind: "container_shell",
        grader_kind: "ctf_flag_verifier",
        grader_label: "CTF flag verifier",
        world_runtime: "container_shell_world",
        expectedGrader: "CTF flag verifier",
        expectedRuntimeLabel: /Isolated shell workspace/,
      },
      {
        benchmark_id: "swe-bench-verified",
        benchmark_name: "SWE-bench Verified",
        category: "coding_swe",
        runner_kind: "repo_patch_swe",
        grader_kind: "swe_repo_patch_tests",
        grader_label: "SWE FAIL_TO_PASS / PASS_TO_PASS",
        world_runtime: "swe_repo_patch_world",
        expectedGrader: "SWE FAIL_TO_PASS / PASS_TO_PASS",
        expectedRuntimeLabel: /Git repo-patch sandbox/,
      },
    ];

    const first = benchmarkReleaseFromApi({
      ...RAW_TERMINAL_BENCH_RELEASE,
      ...cases[0],
      source_mode: "bundled_reference_suite",
      parity: {
        ...RAW_TERMINAL_BENCH_RELEASE.parity,
        verification_mode: "bundled_reference_suite",
        source_mode: "bundled_reference_suite",
        world_runtime: cases[0].world_runtime,
      },
    });
    expect(first.category).toBe("function_calling");
    expect(first.runnerKind).toBe("function_calling");

    const { client, rerender } = wrap(<BenchmarkReleaseCard release={first} />);

    cases.forEach((spec) => {
      const release = benchmarkReleaseFromApi({
        ...RAW_TERMINAL_BENCH_RELEASE,
        ...spec,
        source_mode: "bundled_reference_suite",
        parity: {
          ...RAW_TERMINAL_BENCH_RELEASE.parity,
          verification_mode: "bundled_reference_suite",
          source_mode: "bundled_reference_suite",
          world_runtime: spec.world_runtime,
        },
      });
      rerender(
        <QueryClientProvider client={client}>
          <BenchmarkReleaseCard release={release} />
        </QueryClientProvider>,
      );

      expect(screen.getByText(spec.expectedGrader)).toBeInTheDocument();
      expect(screen.getByText("Bundled reference suite")).toBeInTheDocument();
      expect(screen.getByText(spec.expectedRuntimeLabel)).toHaveAttribute(
        "data-world-runtime",
        spec.world_runtime,
      );
    });
  });

  it("OfficialBenchmarkScoreCard resolves grader labels from grader_kind across all 10 new grader kinds", () => {
    const scoreCases = [
      { grader_kind: "bfcl_ast", expected: "BFCL AST grader" },
      {
        grader_kind: "bfcl_multi_turn_state",
        expected: "BFCL multi-turn state grader",
      },
      {
        grader_kind: "toolbench_exec",
        expected: "ToolBench API execution grader",
      },
      { grader_kind: "symbolic_verifier", expected: "Symbolic verifier" },
      { grader_kind: "numeric_exact", expected: "Canonical numeric verifier" },
      { grader_kind: "math_symbolic", expected: "Symbolic math verifier" },
      {
        grader_kind: "code_sandbox_tests",
        expected: "Isolated code test harness",
      },
      {
        grader_kind: "terminal_bench_container_tests",
        expected: "Terminal test suite",
      },
      { grader_kind: "ctf_flag_verifier", expected: "CTF flag verifier" },
      {
        grader_kind: "swe_repo_patch_tests",
        expected: "SWE FAIL_TO_PASS / PASS_TO_PASS",
      },
    ];

    const makeScore = (graderKind) =>
      officialBenchmarkScoreFromApi({
        benchmark_name: "Multi-Archetype Bench",
        release_id: "bench-1.0.0",
        upstream_revision: "v1.0.0",
        grader_kind: graderKind,
        grader_label: null,
        metric_name: "pass@1",
        repeats: 1,
        score: 0.85,
        passed: 17,
        total: 20,
        graded_tasks: 20,
        errored_trials: 0,
        ungraded_trials: 0,
        grading_status: "graded",
        is_subset: false,
        subset_label: null,
        note: "",
      });

    const firstScore = makeScore(scoreCases[0].grader_kind);
    expect(firstScore.graderKind).toBe("bfcl_ast");

    const { client, rerender } = wrap(
      <OfficialBenchmarkScoreCard
        officialScore={firstScore}
        defaultExpanded
      />,
    );

    scoreCases.forEach(({ grader_kind: graderKind, expected }) => {
      rerender(
        <QueryClientProvider client={client}>
          <OfficialBenchmarkScoreCard
            officialScore={makeScore(graderKind)}
            defaultExpanded
          />
        </QueryClientProvider>,
      );
      expect(screen.getByText(expected)).toBeInTheDocument();
    });
  });

  it("AgentSummarySection renders 'Connect your agent' on an unconnected benchmark and respects viewer RBAC", async () => {
    const user = userEvent.setup();
    const onConnect = vi.fn();

    const { client, rerender } = wrap(
      <AgentSummarySection
        subject={null}
        source={{ kind: "public_benchmark" }}
        unconnectedBody="Connect your agent to run and score it on this benchmark."
        onConnectAgent={onConnect}
        connectActionLabel="Connect your agent"
        connectDisabled={false}
      />,
    );

    const cta = screen.getByRole("button", { name: "Connect your agent" });
    expect(cta).toBeEnabled();
    await user.click(cta);
    expect(onConnect).toHaveBeenCalledTimes(1);

    rerender(
      <QueryClientProvider client={client}>
        <AgentSummarySection
          subject={null}
          source={{ kind: "public_benchmark" }}
          unconnectedBody="Connect your agent to run and score it on this benchmark."
          onConnectAgent={onConnect}
          connectActionLabel="Connect your agent"
          connectDisabled
          connectTooltip="Viewers can't attach an agent to this benchmark."
        />
      </QueryClientProvider>,
    );

    const lockedCta = screen.getByRole("button", {
      name: "Connect your agent",
    });
    expect(lockedCta).toBeDisabled();
    await user.hover(lockedCta.parentElement);
    expect(
      await screen.findByText(
        "Viewers can't attach an agent to this benchmark.",
      ),
    ).toBeInTheDocument();
  });

  it("OverviewPanel & WorkspaceHeader on an unconnected locked benchmark show 'Connect your agent' (not 'View agent'), disable Run simulation with tooltip, and switch to 'View agent' once connected", async () => {
    const user = userEvent.setup();
    const lockedWithIds = benchmarkReleaseFromApi({
      ...RAW_TAU2_RELEASE,
      environment_release_id: "rel-tau2-uuid",
      environment_release_digest: `sha256:${"ab".repeat(32)}`,
      suite_release_id: "suite-tau2-uuid",
      suite_release_digest: `sha256:${"cd".repeat(32)}`,
    });

    useHarnessReleasesMock.mockReturnValue({
      data: [
        {
          id: "rel-tau2-uuid",
          digest: `sha256:${"ab".repeat(32)}`,
          name: "tau2-0.4.0",
          system: true,
          tools: [],
          policy: { parameters: [], agent_rules: [] },
          suites: [
            {
              id: "suite-tau2-uuid",
              name: "tau2_base",
              scenario_count: 114,
            },
          ],
          catalogue: {
            title: "τ²-bench",
            summary: "Dual-control customer support benchmark.",
            channel: "chat",
            records: {},
            apps: [],
            example_requests: [],
          },
          benchmark_release: {
            ...RAW_TAU2_RELEASE,
            environment_release_id: "rel-tau2-uuid",
            environment_release_digest: `sha256:${"ab".repeat(32)}`,
            suite_release_id: "suite-tau2-uuid",
            suite_release_digest: `sha256:${"cd".repeat(32)}`,
          },
        },
      ],
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    });

    const unconnectedEnv = {
      id: "env-tau2-synthetic",
      name: "τ²-bench",
      description: "Our agent on tau2",
      surface: "chat",
      source: { kind: "public_benchmark" },
      connector: "hosted_agent",
      testSubject: {
        id: "stub-agent-id",
        name: "τ²-bench",
        active_version: "v1",
      },
      composition: {
        agent: { name: "τ²-bench", version_name: "v1" },
      },
      versioning: { enabled: true },
      benchmarkRelease: lockedWithIds,
      tools: [],
      rules: [],
    };

    const { client, rerender } = wrap(
      <>
        <WorkspaceHeader
          env={unconnectedEnv}
          envState={{ scenarios: [] }}
          canRun
          backed
          onStartRun={vi.fn()}
        />
        <OverviewPanel
          env={unconnectedEnv}
          envState={{ scenarios: [] }}
          onGo={vi.fn()}
          agentConnected
        />
      </>,
    );

    // Header shows neutral "Needs agent" badge (not green "Ready"), disables Run simulation with tooltip, and hides fake synthetic composition subtitle.
    expect(screen.getByText("Needs agent")).toBeInTheDocument();
    expect(screen.queryByText("Ready")).toBeNull();
    const disabledRunBtn = screen.getByRole("button", {
      name: /Run simulation/i,
    });
    expect(disabledRunBtn).toBeDisabled();
    await user.hover(disabledRunBtn.parentElement);
    expect(
      await screen.findByText(
        "Connect your agent first to run this benchmark.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "Public benchmark environment · Connect your agent to run",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Tests τ²-bench/i)).toBeNull();

    // Agent card shows "No agent attached" + "Connect your agent" instead of "View agent" or "More agent actions".
    expect(screen.getByText("No agent attached")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /View agent/i })).toBeNull();
    expect(
      screen.queryByRole("button", { name: "More agent actions" }),
    ).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Use with my agent" }),
    ).toBeNull();

    // Clicking "Connect your agent" opens the SideDrawer on ReadyEnvironmentPanel's start tab.
    await user.click(
      screen.getByRole("button", { name: "Connect your agent" }),
    );

    const startTab = await screen.findByRole("tab", {
      name: "Use with my agent",
    });
    expect(startTab).toHaveAttribute("aria-selected", "true");
    expect(
      screen.getByRole("tab", { name: "Copy to edit" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("tab", { name: "Customize" })).toBeNull();
    expect(
      screen.getByText(/4 \(pass\^4\) · locked by benchmark release/),
    ).toBeInTheDocument();

    // On a composed user-agent benchmark workspace, "Connect your agent" becomes
    // "View agent", Run simulation is enabled, Source stays "Public benchmark"
    // even for an uploaded-folder agent, Manage versions stays enabled,
    // and no "Use with another agent" CTA is shown (once connected is done).
    const connectedEnv = {
      id: "env-tau2-user-agent",
      name: "τ²-bench · Priya Verify Dec08",
      description: "Priya Verify Dec08 on τ²-bench",
      surface: "chat",
      source: { kind: "archive" },
      testSubject: {
        id: "agent-priya-1",
        name: "Priya Verify Dec08",
      },
      composition: {
        agent: { name: "Priya Verify Dec08", version_name: "v1" },
      },
      versioning: { enabled: true },
      benchmarkRelease: lockedWithIds,
      tools: [],
      rules: [],
    };
    rerender(
      <QueryClientProvider client={client}>
        <>
          <WorkspaceHeader
            env={connectedEnv}
            envState={{ scenarios: [] }}
            canRun
            backed
            onStartRun={vi.fn()}
          />
          <OverviewPanel
            env={connectedEnv}
            envState={{ scenarios: [] }}
            onGo={vi.fn()}
            agentConnected
            backedWorld
          />
        </>
      </QueryClientProvider>,
    );

    expect(screen.getByText("Public benchmark")).toBeInTheDocument();
    expect(screen.queryByText("Uploaded folder")).toBeNull();

    expect(
      screen.getByRole("button", { name: /Run simulation/i }),
    ).toBeEnabled();
    expect(screen.getByRole("link", { name: /View agent/i })).toHaveAttribute(
      "href",
      expect.stringContaining("agent-priya-1"),
    );
    expect(
      screen.queryByRole("button", { name: "Connect your agent" }),
    ).toBeNull();
    expect(
      screen.getByRole("button", { name: "More agent actions" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Use with another agent" }),
    ).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Use with my agent" }),
    ).toBeNull();
  });
});
