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
import { topicWaits } from "../../../workspace/__tests__/topicWaits";
import OverviewPanel from "../../../workspace/overview/OverviewPanel";
import { readReturnToTopic } from "../../../workspace/returnToTopic";
import { readyEnvironmentFrom } from "../../readyEnvironments";
import AgentPicker, { useWorldAgents } from "../AgentPicker";
import ReadyEnvironmentCard from "../ReadyEnvironmentCard";
import ReadyEnvironmentPanel from "../ReadyEnvironmentPanel";
import { worldItem } from "../startItems";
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
const createHarnessCustomizationMock = vi.fn();
vi.mock("src/api/harness/releases", () => ({
  useHarnessReleases: (...args) => useHarnessReleasesMock(...args),
  useHarnessReleaseFit: (...args) => useHarnessReleaseFitMock(...args),
  createHarnessAdaptation: (...args) => createHarnessAdaptationMock(...args),
  createHarnessCustomization: (...args) =>
    createHarnessCustomizationMock(...args),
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

const mintRlTrainerKeyMock = vi.fn();
const getReadyRlAccessMock = vi.fn();
vi.mock("src/api/simulate-environments/rlAccess", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    mintRlTrainerKey: (...args) => mintRlTrainerKeyMock(...args),
    getReadyRlAccess: (...args) => getReadyRlAccessMock(...args),
  };
});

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

const makeLockedBenchmarkWorld = ({
  tools = [],
  records = {},
  rules = [],
  lock = null,
  catalogueTitle = "GSM8K",
} = {}) =>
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
        ...(lock ? { lock } : {}),
      },
    ],
    catalogue: catalogueTitle
      ? {
          title: catalogueTitle,
          summary: "Grade-school math word problems.",
          channel: "chat",
          records,
          apps: [],
          example_requests: [],
        }
      : null,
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
    createHarnessCustomizationMock.mockReset();
    mintRlTrainerKeyMock.mockReset();
    getReadyRlAccessMock.mockReset();
    getReadyRlAccessMock.mockRejectedValue({ statusCode: 404 });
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
      screen.queryByRole("radio", {
        name: "τ-bench · Retail · Public Benchmark",
      }),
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

  it("AgentPicker distinguishes duplicate agent names via meta while preserving aria-label", () => {
    wrap(
      <AgentPicker
        agents={[
          {
            id: "111111-aaaa",
            name: "Duplicate Bot",
            modality: "text",
            source: "github",
            latestLabel: "v1",
            createdAt: "2026-12-01T10:00:00Z",
          },
          {
            id: "222222-bbbb",
            name: "Duplicate Bot",
            modality: "text",
            source: "github",
            latestLabel: "v1",
            createdAt: "2026-12-08T10:00:00Z",
          },
          {
            id: "333333-cccc",
            name: "Unique Bot",
            modality: "text",
            source: "retell",
            latestLabel: "v2",
          },
        ]}
        isLoading={false}
        value={null}
        onChange={() => {}}
        modality="text"
      />,
    );

    const dupRadios = screen.getAllByRole("radio", { name: "Duplicate Bot" });
    expect(dupRadios).toHaveLength(2);
    expect(dupRadios[0]).toHaveTextContent("#111111");
    expect(dupRadios[1]).toHaveTextContent("#222222");
    expect(dupRadios[0].textContent).not.toBe(dupRadios[1].textContent);

    const uniqueRadio = screen.getByRole("radio", { name: "Unique Bot" });
    expect(uniqueRadio).not.toHaveTextContent("#333333");
  });

  it("ReadyEnvironmentPanel shows Copy to edit on locked benchmarks, uses benchmarkName for copy, labels source Public benchmark, and uses tasks terminology", async () => {
    createHarnessCustomizationMock.mockResolvedValueOnce({
      job: { job_id: "copy-bench-job-1" },
    });

    const lockedCopyWorld = makeLockedBenchmarkWorld({
      catalogueTitle: null,
      lock: { train: 10, test: 10 },
    });
    expect(worldItem(lockedCopyWorld, "start").setup.subtitle).toMatch(
      /20 tasks/,
    );

    wrap(
      <ReadyEnvironmentPanel
        item={{ world: lockedCopyWorld, initialTab: "customize" }}
      />,
    );

    // Copy to edit tab is shown and initialTab="customize" opens it directly.
    expect(screen.getByRole("tab", { name: "Copy to edit" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(
      screen.getByText(
        /Creates an editable private copy without modifying the locked benchmark/,
      ),
    ).toBeInTheDocument();

    fireEvent.change(
      screen.getByRole("textbox", { name: "What should change" }),
      { target: { value: "Add a custom scoring rule" } },
    );
    fireEvent.click(screen.getByRole("button", { name: "Build my copy" }));

    await waitFor(() =>
      expect(navigate).toHaveBeenCalledWith(
        paths.dashboard.simulate.environments.detail("copy-bench-job-1"),
      ),
    );
    expect(createHarnessCustomizationMock).toHaveBeenCalledWith(
      expect.objectContaining({
        suite_id: "suite-rel-uuid-1",
        name: "GSM8K copy",
        change: "Add a custom scoring rule",
      }),
    );

    // World tab shows Tasks, Public benchmark source, Copy to edit copy, and omits empty detail sections.
    fireEvent.click(screen.getByRole("tab", { name: "World" }));
    expect(screen.getByText(/Public benchmark · release/)).toBeInTheDocument();
    expect(screen.queryByText(/Future AGI catalogue/)).toBeNull();
    expect(
      screen.getByText(/Copy to edit creates an unlocked private copy\./),
    ).toBeInTheDocument();
    expect(screen.getByText("Tasks")).toBeInTheDocument();
    expect(screen.queryByText("Scenarios")).toBeNull();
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

  it("ReadyEnvironmentCard is one target: it opens on Use with my agent, with no actions of its own", () => {
    const onOpen = vi.fn();
    const lockedWorld = makeLockedBenchmarkWorld();
    wrap(<ReadyEnvironmentCard world={lockedWorld} onOpen={onOpen} />);

    expect(screen.getAllByRole("button")).toHaveLength(1);
    fireEvent.click(
      screen.getByRole("button", { name: `Open ${lockedWorld.name}` }),
    );
    expect(onOpen).toHaveBeenCalledWith(lockedWorld, "start");
  });

  it("the details' World tab labels the customize action Copy to edit for locked benchmarks", () => {
    wrap(
      <ReadyEnvironmentPanel
        item={{ world: makeLockedBenchmarkWorld(), initialTab: "world" }}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Copy to edit" }));
    expect(screen.getByRole("tab", { name: "Copy to edit" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
  });

  it("ReadyEnvironmentPanel + WorldFitReport show read-only benchmark tools and keep Connect agent / Connect and run enabled even with zero agent tools", () => {
    const unmappedBenchmarkFit = {
      agent: { name: "Local Zip Agent", version: "v1" },
      agent_tools: [],
      rows: [
        { world: "lookup_order", agent: null, kind: "missing" },
        { world: "cancel_order", agent: null, kind: "missing" },
      ],
      platform_actions: [],
      total: 20,
      unmeasured: [{ key: "task-1", title: "Task 1" }],
    };
    useHarnessReleaseFitMock.mockReturnValue({
      data: unmappedBenchmarkFit,
      isError: false,
    });

    const world = makeLockedBenchmarkWorld();
    wrap(<ReadyEnvironmentPanel item={{ world, initialTab: "start" }} />);

    fireEvent.click(screen.getByRole("radio", { name: "Local Zip Agent" }));

    // Ready verdict uses tasks terminology and renders read-only benchmark tool chips.
    expect(screen.getByText("Ready")).toBeInTheDocument();
    expect(
      screen.getByText(/all 20 tasks can be measured with Local Zip Agent\./),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "Benchmark tools provided by the locked world — matched automatically by name.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("lookup_order")).toBeInTheDocument();
    expect(screen.getByText("cancel_order")).toBeInTheDocument();

    // No editable tool-pairing controls, Not available warnings, or live caveats.
    expect(screen.queryByRole("combobox")).toBeNull();
    expect(screen.queryByText("Not available")).toBeNull();
    expect(screen.queryByText(/Pair each world tool with yours/)).toBeNull();
    expect(
      screen.queryByText("Live: only the starting state is checked."),
    ).toBeNull();
    expect(screen.queryByText(/calls its own tools/)).toBeNull();

    // Tasks terminology in review block and footer.
    expect(screen.getByText(/20 tasks · release/)).toBeInTheDocument();
    expect(screen.getByText("20 tasks")).toBeInTheDocument();
    expect(screen.queryByText(/20 scenarios/)).toBeNull();

    // Locked benchmark repeats & grader are surfaced in Review before you adopt.
    expect(
      screen.getByText("4 (pass^4) · locked by benchmark release"),
    ).toBeInTheDocument();
    expect(screen.getByText("Canonical numeric verifier")).toBeInTheDocument();

    // Both Connect agent and Connect and run stay enabled even with 0 agent tools.
    expect(screen.getByRole("button", { name: "Connect agent" })).toBeEnabled();
    expect(
      screen.getByRole("button", { name: "Connect and run" }),
    ).toBeEnabled();
  });

  it("WorldFitReport renders cleanly with zero rows in isolation and in lockedBenchmark mode", () => {
    const { rerender } = wrap(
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
    expect(screen.queryByText(/Pair each world tool with yours/)).toBeNull();
    expect(
      screen.queryByText("Live: only the starting state is checked."),
    ).toBeNull();
    expect(
      screen.queryByText(/calls its own tools; this world only grades it/),
    ).toBeNull();

    rerender(
      <QueryClientProvider client={new QueryClient()}>
        <WorldFitReport
          agentName="ReasoningBot"
          lockedBenchmark
          fit={{
            agent_tools: [],
            rows: [],
            platform_actions: [],
            total: 10,
            unmeasured: [],
          }}
          onPair={() => {}}
        />
      </QueryClientProvider>,
    );
    expect(
      screen.getByText(/all 10 tasks can be measured with ReasoningBot\./),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/Benchmark tools provided by the locked world/),
    ).toBeNull();
  });

  it("ReadyEnvironmentPanel navigates directly on Connect agent (review) and Connect and run (run) using benchmarkName in default name", async () => {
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

    // 1. mode === "review" ("Connect agent") navigates directly to composition_id
    createHarnessAdaptationMock.mockResolvedValueOnce({
      job: {
        job_id: "adapt-job-1",
        metadata: {
          adaptation_result: { composition_id: "comp-bench-review-1" },
        },
      },
    });

    const world = makeLockedBenchmarkWorld({ catalogueTitle: null });
    const { unmount } = wrap(
      <ReadyEnvironmentPanel
        item={{ world, initialTab: "start" }}
        onBusyChange={onBusyChange}
      />,
    );

    fireEvent.click(screen.getByRole("radio", { name: "Local Zip Agent" }));
    topicWaits();
    fireEvent.click(screen.getByRole("button", { name: "Connect agent" }));

    await waitFor(() =>
      expect(navigate).toHaveBeenCalledWith(
        paths.dashboard.simulate.environments.detail("adapt-job-1"),
      ),
    );
    expect(readReturnToTopic()?.environmentId).toBe("adapt-job-1");
    expect(createHarnessAdaptationMock).toHaveBeenLastCalledWith(
      expect.objectContaining({
        suite_id: "suite-rel-uuid-1",
        agent_version_id: "version-agent-upload-1",
        name: "GSM8K · Local Zip Agent",
        mode: "review",
      }),
    );
    expect(onBusyChange).toHaveBeenLastCalledWith(false);
    unmount();

    // 2. mode === "run" ("Connect and run") navigates straight to execution when run is already returned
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
    fireEvent.click(screen.getByRole("button", { name: "Connect and run" }));

    await waitFor(() =>
      expect(navigate).toHaveBeenCalledWith(
        paths.dashboard.simulate.environments.workspaceTab(
          "adapt-job-2",
          "runs",
        ),
      ),
    );
    expect(createHarnessAdaptationMock).toHaveBeenLastCalledWith(
      expect.objectContaining({
        suite_id: "suite-rel-uuid-1",
        agent_version_id: "version-agent-upload-1",
        name: "GSM8K · Local Zip Agent",
        mode: "run",
      }),
    );
    expect(
      screen.queryByRole("status", { name: "Preparing your run" }),
    ).toBeNull();
    expect(onBusyChange).toHaveBeenLastCalledWith(false);
  });

  it("OverviewPanel swaps inline connect inside the same drawer on connectReady return, pins release.suiteReleaseId on multi-suite releases, and hides Manage versions while source is pending", async () => {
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

    // Inline connect renders inside the single host SideDrawer (no stacked second drawer).
    await waitFor(() =>
      expect(
        screen.getAllByText("Connect a new agent").length,
      ).toBeGreaterThanOrEqual(1),
    );
    expect(document.querySelectorAll(".MuiDrawer-root")).toHaveLength(1);
    // Agent picker is hidden underneath while inline connect is active, and tabs are disabled.
    expect(screen.queryByRole("radiogroup", { name: "Agent" })).toBeNull();
    expect(screen.getByRole("tab", { name: "World" })).toBeDisabled();

    // P1-1: Clearing connectReady closes the inline connect view while keeping
    // the benchmark SideDrawer latched open.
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

    // P1-2: Multi-suite release is pinned to release.suiteReleaseId (10 tasks · gsm8k_subset_10),
    // not the base suite (20 tasks · gsm8k_base).
    expect(
      screen.getByRole("tab", { name: "Use with my agent" }),
    ).toHaveAttribute("aria-selected", "true");
    expect(screen.getByText("10 tasks")).toBeInTheDocument();
    expect(screen.getByText(/gsm8k_subset_10/)).toBeInTheDocument();
  });

  it("CatalogueCard opens the details from one target, with no Use with my agent or Customize on the card", () => {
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

    expect(screen.getAllByRole("button")).toHaveLength(1);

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
    expect(screen.getAllByRole("button")).toHaveLength(1);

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
    expect(screen.getAllByRole("button")).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "Open Retail" }));
    expect(onOpen).toHaveBeenLastCalledWith(
      expect.objectContaining({ entry_key: "release:retail" }),
      "start",
    );
  });

  it("ReadyEnvironmentPanel shows RL training tab when ready RL access returns trainable, uses server env_name/base_url, omits hosted run way, and mints a workspace key", async () => {
    getReadyRlAccessMock.mockResolvedValue({
      suite_release_id: "suite-retail-base",
      ready: true,
      release: {
        environment: { name: "retail", digest: `sha256:${"33".repeat(32)}` },
        suite: { name: "retail_base", digest: `sha256:${"44".repeat(32)}` },
      },
      train_tasks: 70,
      test_tasks: 30,
      env_name: "retail@retail_base",
      base_url: "https://rl.example.test/simulate/api/rl/v1",
      reward_version: "futureagi.reward.v1",
      sessions: [],
    });
    mintRlTrainerKeyMock.mockResolvedValueOnce({
      api_key: "fi-ready-api",
      secret_key: "fi-ready-secret",
    });

    const lockedReadyWorld = readyEnvironmentFrom({
      id: "rel-retail-1",
      digest: `sha256:${"33".repeat(32)}`,
      name: "retail",
      system: true,
      tools: [],
      policy: { parameters: [], agent_rules: [] },
      suites: [
        {
          id: "suite-retail-base",
          name: "retail_base",
          scenario_count: 100,
          lock: { train: 70, test: 30 },
        },
      ],
      catalogue: {
        title: "Retail",
        summary: "Retail support environment.",
        channel: "chat",
        records: {},
        apps: [],
        example_requests: [],
      },
    });

    wrap(
      <ReadyEnvironmentPanel
        item={{ world: lockedReadyWorld, initialTab: "world" }}
      />,
    );

    const rlTab = await screen.findByRole("tab", { name: "RL training" });
    expect(getReadyRlAccessMock).toHaveBeenCalledWith("suite-retail-base");
    fireEvent.click(rlTab);

    expect(
      screen.getByText("Trains on retail@retail_base"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/alk\.trainer\.tasks\("retail@retail_base"\)/),
    ).toBeInTheDocument();
    expect(
      screen.getByText("https://rl.example.test/simulate/api/rl/v1"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        /https:\/\/rl\.example\.test\/simulate\/api\/rl\/v1\/evaluations/,
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Your agent loop" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "With TRL" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Agent hosted with us" }),
    ).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Create key" }));

    await waitFor(() =>
      expect(mintRlTrainerKeyMock).toHaveBeenCalledWith(
        expect.objectContaining({
          scope: "workspace",
          environmentId: "",
          keyName: expect.stringMatching(/^rl-trainer-workspace-/),
        }),
      ),
    );
    fireEvent.click(await screen.findByRole("button", { name: "Done" }));
    expect(screen.getByText(/FI_API_KEY="fi-ready-api"/)).toBeInTheDocument();
    expect(
      screen.getByText(/FI_SECRET_KEY="fi-ready-secret"/),
    ).toBeInTheDocument();
  });

  it("ReadyEnvironmentPanel hides RL training tab when ready RL access returns 404 or train_tasks is 0", async () => {
    const lockedWithheldWorld = readyEnvironmentFrom({
      id: "rel-withheld-1",
      digest: `sha256:${"44".repeat(32)}`,
      name: "retail",
      system: true,
      tools: [],
      policy: { parameters: [], agent_rules: [] },
      suites: [
        {
          id: "suite-withheld-base",
          name: "retail_base",
          scenario_count: 20,
          lock: { train: 14, test: 6 },
        },
      ],
      catalogue: null,
    });

    const { unmount } = wrap(
      <ReadyEnvironmentPanel
        item={{ world: lockedWithheldWorld, initialTab: "world" }}
      />,
    );

    await waitFor(() =>
      expect(getReadyRlAccessMock).toHaveBeenCalledWith("suite-withheld-base"),
    );
    expect(screen.getByRole("tab", { name: "World" })).toBeInTheDocument();
    expect(
      screen.getByRole("tab", { name: "Use with my agent" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Customize" })).toBeInTheDocument();
    expect(screen.queryByRole("tab", { name: "RL training" })).toBeNull();
    unmount();

    getReadyRlAccessMock.mockResolvedValueOnce({
      suite_release_id: "suite-eval-only",
      ready: true,
      train_tasks: 0,
      test_tasks: 20,
      env_name: "gsm8k@gsm8k_base",
      base_url: "https://rl.example.test/simulate/api/rl/v1",
      reward_version: "futureagi.reward.v1",
      sessions: [],
    });

    const evalOnlyWorld = readyEnvironmentFrom({
      id: "rel-eval-1",
      digest: `sha256:${"55".repeat(32)}`,
      name: "gsm8k",
      system: true,
      tools: [],
      policy: { parameters: [], agent_rules: [] },
      suites: [
        {
          id: "suite-eval-only",
          name: "gsm8k_base",
          scenario_count: 20,
          lock: { train: 0, test: 20 },
        },
      ],
      catalogue: null,
    });

    wrap(
      <ReadyEnvironmentPanel
        item={{ world: evalOnlyWorld, initialTab: "world" }}
      />,
    );

    await waitFor(() =>
      expect(getReadyRlAccessMock).toHaveBeenCalledWith("suite-eval-only"),
    );
    expect(screen.queryByRole("tab", { name: "RL training" })).toBeNull();
  });
});
