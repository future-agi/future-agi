import PropTypes from "prop-types";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useSearchParams } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  render as baseRender,
  fireEvent,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { paths } from "src/routes/paths";
import { benchmarkReleaseFromApi } from "src/api/harness/publicBenchmarks.adapters";
import CatalogueCard from "../../../catalogue/CatalogueCard";
import OverviewPanel from "../../../workspace/overview/OverviewPanel";
import { readyEnvironmentFrom } from "../../readyEnvironments";
import AgentPicker, { useWorldAgents } from "../AgentPicker";
import ReadyEnvironmentPanel from "../ReadyEnvironmentPanel";
import WorldFitReport from "../WorldFitReport";

const navigate = vi.fn();
vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return {
    ...actual,
    useNavigate: () => {
      const realNavigate = actual.useNavigate();
      return (...args) => {
        navigate(...args);
        return realNavigate(...args);
      };
    },
  };
});

const connectedAgentsItems = [
  {
    id: "bench-stub-1",
    name: "τ-bench · Retail · Public Benchmark",
    modality: "text",
    source: "public_benchmark",
    observeProject: null,
  },
  {
    id: "agent-upload-1",
    name: "Local Zip Agent",
    modality: "text",
    source: "archive",
    observeProject: { id: "p-upload", name: "local-zip" },
  },
  {
    id: "agent-gh-1",
    name: "Repo Chat Agent",
    modality: "text",
    source: "github",
    observeProject: { id: "p-gh", name: "repo-chat" },
  },
  {
    id: "agent-retell-1",
    name: "Retell Support Agent",
    modality: "text",
    source: "retell",
    observeProject: { id: "p-retell", name: "retell-support" },
  },
];

vi.mock("src/api/agents/connectedAgents", () => ({
  useConnectedAgents: () => ({
    data: {
      items: connectedAgentsItems,
      total: connectedAgentsItems.length,
    },
    isLoading: false,
  }),
}));

vi.mock("src/api/agents/agentDetail", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useAgentDetail: () => ({ data: null, error: null, isLoading: false }),
    useLinkObserveProject: () => ({ mutateAsync: vi.fn(), isPending: false }),
    useSetObservability: () => ({ mutateAsync: vi.fn(), isPending: false }),
  };
});

vi.mock("src/api/agents/agentConnect", () => ({
  useConnectAvailability: () => ({
    data: { readingEnabled: true },
    isPending: false,
    isError: false,
  }),
}));

vi.mock("src/api/agent-definition/agent-definition-version", () => ({
  useAgentDefinitionVersions: ({ selectedAgentId }) => ({
    data: selectedAgentId
      ? {
          pages: [
            {
              results: [
                {
                  id: `version-${selectedAgentId}`,
                  version_name: "v1",
                  is_active: true,
                },
              ],
            },
          ],
        }
      : undefined,
    isLoading: false,
  }),
}));

const useHarnessReleasesMock = vi.fn();
const useHarnessReleaseFitMock = vi.fn();
const createHarnessAdaptationMock = vi.fn();
vi.mock("src/api/harness/releases", () => ({
  useHarnessReleases: (...args) => useHarnessReleasesMock(...args),
  useHarnessReleaseFit: (...args) => useHarnessReleaseFitMock(...args),
  createHarnessAdaptation: (...args) => createHarnessAdaptationMock(...args),
  createHarnessCustomization: vi.fn(),
}));

vi.mock("src/api/harness/harness", () => ({
  harnessIdempotencyKey: () => "idem-bench-test",
}));

vi.mock("src/api/simulate-environments/environment", () => ({
  harnessJobQuery: (id) => ({
    queryKey: ["harness-job", id],
    queryFn: async () => ({}),
  }),
}));

const RAW_BENCHMARK_RELEASE = {
  is_locked: true,
  source: "public_benchmark",
  benchmark_id: "gsm8k",
  benchmark_name: "GSM8K",
  release_id: "gsm8k-1.0.0",
  environment_release_id: "env-rel-uuid-1",
  environment_release_digest: `sha256:${"11".repeat(32)}`,
  suite_release_id: "suite-rel-uuid-1",
  suite_release_digest: `sha256:${"22".repeat(32)}`,
  grader_kind: "numeric_exact",
  grader_label: "Canonical numeric verifier",
  metric_name: "pass^k",
  repeats: 4,
};

const makeLockedBenchmarkWorld = ({ tools = [], records = {}, rules = [] } = {}) =>
  readyEnvironmentFrom({
    id: "env-rel-uuid-1",
    digest: `sha256:${"11".repeat(32)}`,
    name: "gsm8k-1.0.0",
    system: true,
    tools,
    policy: { parameters: [], agent_rules: rules },
    suites: [
      {
        id: "suite-rel-uuid-1",
        digest: `sha256:${"22".repeat(32)}`,
        name: "gsm8k_base",
        scenario_count: 20,
      },
    ],
    catalogue: {
      title: "GSM8K",
      summary: "Grade-school math word problems.",
      channel: "chat",
      records,
      apps: [],
      example_requests: [],
    },
    benchmark_release: RAW_BENCHMARK_RELEASE,
  });

const wrap = (ui) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return baseRender(
    <QueryClientProvider client={client}>{ui}</QueryClientProvider>,
  );
};

function WorldAgentsHarness({ modality }) {
  const { agents, isLoading } = useWorldAgents(modality, {
    persistedOnly: true,
  });
  return (
    <AgentPicker
      agents={agents}
      isLoading={isLoading}
      value={null}
      onChange={() => {}}
      modality={modality}
    />
  );
}
WorldAgentsHarness.propTypes = {
  modality: PropTypes.oneOf(["voice", "text"]),
};

function ClearConnectReadyButton() {
  const [, setParams] = useSearchParams();
  return (
    <button
      type="button"
      data-testid="clear-connect-ready"
      onClick={() =>
        setParams(
          (prev) => {
            const next = new URLSearchParams(prev);
            next.delete("connectReady");
            return next;
          },
          { replace: true },
        )
      }
    >
      Finish connectReady
    </button>
  );
}

describe("Locked public benchmark connect-agent flow", () => {
  beforeEach(() => {
    navigate.mockReset();
    useHarnessReleasesMock.mockReset();
    useHarnessReleasesMock.mockReturnValue({
      data: [],
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    });
    useHarnessReleaseFitMock.mockReset();
    useHarnessReleaseFitMock.mockReturnValue({
      data: null,
      isFetching: false,
      isError: false,
      isPlaceholderData: false,
      error: null,
      refetch: vi.fn(),
    });
    createHarnessAdaptationMock.mockReset();
  });

  afterEach(() => {
    window.history.pushState({}, "", "/");
  });

  it("benchmarkReleaseFromApi preserves release UUIDs/digests and readyEnvironmentFrom attaches benchmarkRelease", () => {
    const adapted = benchmarkReleaseFromApi(RAW_BENCHMARK_RELEASE);
    expect(adapted.environmentReleaseId).toBe("env-rel-uuid-1");
    expect(adapted.environmentReleaseDigest).toBe(`sha256:${"11".repeat(32)}`);
    expect(adapted.suiteReleaseId).toBe("suite-rel-uuid-1");
    expect(adapted.suiteReleaseDigest).toBe(`sha256:${"22".repeat(32)}`);

    const minimal = benchmarkReleaseFromApi({ is_locked: true });
    expect(minimal.environmentReleaseId).toBeNull();
    expect(minimal.environmentReleaseDigest).toBeNull();
    expect(minimal.suiteReleaseId).toBeNull();
    expect(minimal.suiteReleaseDigest).toBeNull();

    const world = makeLockedBenchmarkWorld();
    expect(world.benchmarkRelease).toEqual(adapted);
  });

  it("AgentPicker (useWorldAgents) filters out source === 'public_benchmark' while keeping real user agents", () => {
    wrap(<WorldAgentsHarness modality="text" />);

    expect(
      screen.queryByRole("radio", { name: "τ-bench · Retail · Public Benchmark" }),
    ).toBeNull();
    expect(
      screen.getByRole("radio", { name: "Local Zip Agent" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("radio", { name: "Repo Chat Agent" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("radio", { name: "Retell Support Agent" }),
    ).toBeInTheDocument();
  });

  it("ReadyEnvironmentPanel hides Customize on locked benchmarks, labels source Public benchmark, and omits empty detail sections", () => {
    const emptyDetailsWorld = makeLockedBenchmarkWorld();
    wrap(
      <ReadyEnvironmentPanel
        item={{ world: emptyDetailsWorld, initialTab: "customize" }}
      />,
    );

    // Customize tab is omitted and initialTab="customize" clamps to World.
    expect(screen.queryByRole("tab", { name: "Customize" })).toBeNull();
    expect(screen.getByRole("tab", { name: "World" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.getByText(/Public benchmark · release/)).toBeInTheDocument();
    expect(screen.queryByText(/Future AGI catalogue/)).toBeNull();
    // All detail arrays are empty, so Show details is hidden.
    expect(screen.queryByRole("button", { name: "Show details" })).toBeNull();

    const toolsOnlyWorld = makeLockedBenchmarkWorld({
      tools: [
        {
          name: "lookup_order",
          description: "Read order details",
          mutates_state: false,
        },
      ],
    });
    const { container } = wrap(
      <ReadyEnvironmentPanel
        item={{ world: toolsOnlyWorld, initialTab: "world" }}
      />,
    );
    const showDetails = within(container).getByRole("button", {
      name: "Show details",
    });
    fireEvent.click(showDetails);
    expect(
      within(container).getAllByText("lookup_order").length,
    ).toBeGreaterThan(0);
    expect(within(container).queryByText("Seeded records")).toBeNull();
    expect(
      within(container).queryByText("Rules the agent is graded on"),
    ).toBeNull();
  });

  it("ReadyEnvironmentPanel + WorldFitReport handle empty fit.rows without disabling Adapt to my agent or rendering an empty tool table", () => {
    const toollessFit = {
      agent: { name: "Local Zip Agent", version: "v1" },
      agent_tools: [],
      rows: [],
      platform_actions: [],
      total: 20,
      unmeasured: [],
    };
    useHarnessReleaseFitMock.mockReturnValue({
      data: toollessFit,
      isError: false,
    });

    const world = makeLockedBenchmarkWorld();
    wrap(<ReadyEnvironmentPanel item={{ world, initialTab: "start" }} />);

    fireEvent.click(screen.getByRole("radio", { name: "Local Zip Agent" }));

    // Verdict renders cleanly while tool-pairing copy and empty table are omitted.
    expect(screen.getByText("Ready")).toBeInTheDocument();
    expect(
      screen.getByText(/all 20 cases can be measured with Local Zip Agent\./),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(
        /A case can only be graded if your agent has the tool it needs/,
      ),
    ).toBeNull();
    expect(screen.queryByText("World tool")).toBeNull();
    expect(screen.queryByText("Local Zip Agent's tool")).toBeNull();

    // Locked benchmark repeats & grader are surfaced in Review before you adopt.
    expect(
      screen.getByText("4 (pass^4) · locked by benchmark release"),
    ).toBeInTheDocument();
    expect(screen.getByText("Canonical numeric verifier")).toBeInTheDocument();

    // Both Adapt to my agent and Run the same cases stay enabled for tool-less benchmarks.
    expect(
      screen.getByRole("button", { name: "Adapt to my agent" }),
    ).toBeEnabled();
    expect(
      screen.getByRole("button", { name: "Run the same cases" }),
    ).toBeEnabled();
  });

  it("WorldFitReport renders cleanly with zero rows in isolation", () => {
    wrap(
      <WorldFitReport
        agentName="ReasoningBot"
        fit={{
          agent_tools: [],
          rows: [],
          platform_actions: [],
          total: 10,
          unmeasured: [],
        }}
        onPair={() => {}}
      />,
    );

    expect(
      screen.getByText(/all 10 cases can be measured with ReasoningBot\./),
    ).toBeInTheDocument();
    expect(screen.queryByText("World tool")).toBeNull();
    expect(
      screen.queryByText(/Pair each world tool with yours/),
    ).toBeNull();
    expect(
      screen.queryByText("Live: only the starting state is checked."),
    ).toBeNull();
    expect(
      screen.queryByText(/calls its own tools; this world only grades it/),
    ).toBeNull();
  });

  it("ReadyEnvironmentPanel navigates directly on both Adapt to my agent (review) and Run the same cases (run) when adaptation_result is returned", async () => {
    const toollessFit = {
      agent: { name: "Local Zip Agent", version: "v1" },
      agent_tools: [],
      rows: [],
      platform_actions: [],
      total: 20,
      unmeasured: [],
    };
    useHarnessReleaseFitMock.mockReturnValue({
      data: toollessFit,
      isError: false,
    });
    const onBusyChange = vi.fn();

    // 1. mode === "review" ("Adapt to my agent") navigates directly to composition_id
    createHarnessAdaptationMock.mockResolvedValueOnce({
      job: {
        job_id: "adapt-job-1",
        metadata: {
          adaptation_result: { composition_id: "comp-bench-review-1" },
        },
      },
    });

    const world = makeLockedBenchmarkWorld();
    const { unmount } = wrap(
      <ReadyEnvironmentPanel
        item={{ world, initialTab: "start" }}
        onBusyChange={onBusyChange}
      />,
    );

    fireEvent.click(screen.getByRole("radio", { name: "Local Zip Agent" }));
    fireEvent.click(screen.getByRole("button", { name: "Adapt to my agent" }));

    await waitFor(() =>
      expect(navigate).toHaveBeenCalledWith(
        paths.dashboard.simulate.environments.detail("comp-bench-review-1"),
      ),
    );
    expect(createHarnessAdaptationMock).toHaveBeenLastCalledWith(
      expect.objectContaining({
        suite_id: "suite-rel-uuid-1",
        agent_version_id: "version-agent-upload-1",
        mode: "review",
      }),
    );
    expect(onBusyChange).toHaveBeenLastCalledWith(false);
    unmount();

    // 2. mode === "run" ("Run the same cases") navigates straight to execution when run is already returned
    navigate.mockReset();
    onBusyChange.mockReset();
    createHarnessAdaptationMock.mockResolvedValueOnce({
      job: {
        job_id: "adapt-job-2",
        metadata: {
          adaptation_result: {
            composition_id: "comp-bench-run-1",
            run: {
              run_test_id: "rt-bench-9",
              test_execution_id: "te-bench-9",
            },
          },
        },
      },
    });

    wrap(
      <ReadyEnvironmentPanel
        item={{ world, initialTab: "start" }}
        onBusyChange={onBusyChange}
      />,
    );

    fireEvent.click(screen.getByRole("radio", { name: "Local Zip Agent" }));
    fireEvent.click(screen.getByRole("button", { name: "Run the same cases" }));

    await waitFor(() =>
      expect(navigate).toHaveBeenCalledWith(
        paths.dashboard.simulate.environments.execution(
          "comp-bench-run-1",
          "rt-bench-9",
          "te-bench-9",
        ),
      ),
    );
    expect(createHarnessAdaptationMock).toHaveBeenLastCalledWith(
      expect.objectContaining({
        suite_id: "suite-rel-uuid-1",
        agent_version_id: "version-agent-upload-1",
        mode: "run",
      }),
    );
    expect(
      screen.queryByRole("status", { name: "Preparing your run" }),
    ).toBeNull();
    expect(onBusyChange).toHaveBeenLastCalledWith(false);
  });

  it("OverviewPanel latches drawer open on connectReady return, pins release.suiteReleaseId on multi-suite releases, and hides Manage versions while source is pending", async () => {
    window.history.pushState(
      {},
      "",
      "/dashboard/simulate/environments/env-gsm8k?connectReady=new",
    );

    const pinnedRelease = benchmarkReleaseFromApi({
      ...RAW_BENCHMARK_RELEASE,
      suite_release_id: "suite-pinned-10",
    });

    useHarnessReleasesMock.mockReturnValue({
      data: [
        {
          id: "env-rel-uuid-1",
          digest: `sha256:${"11".repeat(32)}`,
          name: "gsm8k-1.0.0",
          system: true,
          tools: [],
          policy: { parameters: [], agent_rules: [] },
          suites: [
            {
              id: "suite-base-20",
              name: "gsm8k_base",
              scenario_count: 20,
            },
            {
              id: "suite-pinned-10",
              name: "gsm8k_subset_10",
              scenario_count: 10,
            },
          ],
          catalogue: {
            title: "GSM8K",
            summary: "Grade-school math word problems.",
            channel: "chat",
            records: {},
            apps: [],
            example_requests: [],
          },
          benchmark_release: RAW_BENCHMARK_RELEASE,
        },
      ],
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    });

    wrap(
      <>
        <ClearConnectReadyButton />
        <OverviewPanel
          env={{
            id: "env-gsm8k",
            name: "GSM8K",
            description: "Locked benchmark before source settles",
            surface: "chat",
            source: null,
            versioning: { enabled: true },
            benchmarkRelease: pinnedRelease,
            tools: [],
            rules: [],
          }}
          envState={{ scenarios: [] }}
          onGo={vi.fn()}
          agentConnected
        />
      </>,
    );

    // P2-1: Before env.source arrives on a locked benchmark, Manage versions stays hidden.
    expect(
      screen.queryByRole("button", { name: "More agent actions" }),
    ).toBeNull();

    // The connect overlay opens on ?connectReady=new inside the benchmark drawer.
    await waitFor(() =>
      expect(
        screen.getAllByText("Connect a new agent").length,
      ).toBeGreaterThanOrEqual(2),
    );

    // P1-1: Clearing connectReady (as ReadyAgentConnectSidebar does after connecting)
    // closes the overlay while keeping the benchmark SideDrawer latched open.
    fireEvent.click(screen.getByTestId("clear-connect-ready"));
    await waitFor(() =>
      expect(window.location.search).not.toContain("connectReady"),
    );

    // P2-3: Accessible h2 heading and tab-agnostic subtitle on the benchmark drawer.
    expect(
      await screen.findByRole("heading", { level: 2, name: "GSM8K" }),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Public benchmark · gsm8k-1.0.0"),
    ).toBeInTheDocument();

    // P1-2: Multi-suite release is pinned to release.suiteReleaseId (10 scenarios · gsm8k_subset_10),
    // not the base suite (20 scenarios · gsm8k_base).
    expect(
      screen.getByRole("tab", { name: "Use with my agent" }),
    ).toHaveAttribute("aria-selected", "true");
    expect(screen.getByText("10 scenarios")).toBeInTheDocument();
    expect(screen.getByText(/gsm8k_subset_10/)).toBeInTheDocument();
  });

  it("CatalogueCard hides Customize on locked public benchmarks while keeping Use with my agent", () => {
    const onOpen = vi.fn();
    const baseEntry = {
      entry_key: "public_benchmark:gsm8k",
      name: "GSM8K",
      tagline: "Grade-school math word problems.",
      source_kind: "public_benchmark",
      source_label: "Public benchmark",
      source_host: "GSM8K",
      support_status: "ready_to_run",
      support_label: "Ready to run",
      can_run: true,
      tasks_count: 20,
      splits: ["test"],
      rl_access: "test_only",
      rl_access_label: "Test-only",
      release_version: "gsm8k-1.0.0",
      release: { benchmark_release: { is_locked: true } },
    };

    const { rerender } = wrap(
      <CatalogueCard
        entry={baseEntry}
        onOpen={onOpen}
        onRequestInterest={() => {}}
      />,
    );

    expect(
      screen.getByRole("button", { name: "Use with my agent" }),
    ).toBeEnabled();
    expect(screen.queryByRole("button", { name: "Customize" })).toBeNull();

    // Also hidden when release.benchmark_release.is_locked is true regardless of source_kind.
    rerender(
      <QueryClientProvider client={new QueryClient()}>
        <CatalogueCard
          entry={{
            ...baseEntry,
            entry_key: "release:locked-bench",
            source_kind: "futureagi",
            release: { benchmark_release: { is_locked: true } },
          }}
          onOpen={onOpen}
          onRequestInterest={() => {}}
        />
      </QueryClientProvider>,
    );
    expect(
      screen.getByRole("button", { name: "Use with my agent" }),
    ).toBeEnabled();
    expect(screen.queryByRole("button", { name: "Customize" })).toBeNull();

    // Standard catalogue entries still show Customize.
    rerender(
      <QueryClientProvider client={new QueryClient()}>
        <CatalogueCard
          entry={{
            ...baseEntry,
            entry_key: "release:retail",
            name: "Retail",
            source_kind: "futureagi",
            release: { benchmark_release: null },
          }}
          onOpen={onOpen}
          onRequestInterest={() => {}}
        />
      </QueryClientProvider>,
    );
    expect(
      screen.getByRole("button", { name: "Use with my agent" }),
    ).toBeEnabled();
    expect(screen.getByRole("button", { name: "Customize" })).toBeEnabled();
  });
});
