import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render as baseRender,
  screen,
  within,
} from "src/utils/test-utils";
import { readyEnvironmentFrom } from "../readyEnvironments";
import ReadyEnvironmentPanel from "../starts/ReadyEnvironmentPanel";

const mockAccess = vi.hoisted(() => ({ canEdit: true, canRun: true }));

vi.mock("../../hooks/useSimulationAccess", () => ({
  default: () => mockAccess,
}));

const mockNavigate = vi.fn();
const mockLinkMutate = vi.fn();
const mockFetchDetailRaw = vi.fn();
const mockAgents = vi.hoisted(() => ({ current: [] as unknown[] }));

vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => mockNavigate,
}));

vi.mock("src/api/agents/connectedAgents", () => ({
  useConnectedAgents: () => ({
    data: { items: mockAgents.current, total: mockAgents.current.length },
    isLoading: false,
  }),
}));

vi.mock("src/api/agent-definition/agent-definition-version", () => ({
  useAgentDefinitionVersions: ({
    selectedAgentId,
  }: {
    selectedAgentId?: string;
  }) => ({
    data: selectedAgentId
      ? { pages: [{ results: [{ id: "v1", is_active: true }] }] }
      : undefined,
    isLoading: false,
  }),
}));

vi.mock("src/api/agents/agentDetail", async (importOriginal) => ({
  ...(await importOriginal()),
  fetchAgentDetailRaw: (...args: unknown[]) => mockFetchDetailRaw(...args),
  useLinkObserveProject: () => ({ mutate: mockLinkMutate, isPending: false }),
}));

vi.mock("src/api/project/observe-project-list", () => ({
  fetchAllObserveProjects: () =>
    Promise.resolve([
      { id: "p-free", name: "existing-proj", linked_agent: null },
    ]),
}));

const MOCK_FIT = {
  agent: { name: "Legacy Bot", version: "v1" },
  agent_tools: [{ name: "get_order" }],
  rows: [{ world: "get_order", agent: "get_order", kind: "mapped" }],
  platform_actions: [],
  total: 2,
  unmeasured: [],
};

vi.mock("src/api/harness/releases", () => ({
  useHarnessReleaseFit: () => ({
    data: MOCK_FIT,
    isError: false,
  }),
  createHarnessAdaptation: vi.fn(),
  createHarnessCustomization: vi.fn(),
}));

vi.mock("src/api/harness/harness", () => ({
  harnessIdempotencyKey: () => "idem-gate",
}));

const WORLD = readyEnvironmentFrom({
  id: "rel-1",
  digest: "sha256:" + "ab".repeat(32),
  name: "retail",
  system: true,
  parent: null,
  tools: [{ name: "get_order", description: "", mutates_state: false }],
  policy: { parameters: [], agent_rules: [] },
  suites: [{ id: "suite-1", name: "retail_base", scenario_count: 2 }],
  catalogue: {
    title: "Retail",
    summary: "Store world.",
    channel: "chat",
    records: { orders: 10 },
    apps: [],
  },
});

const LOCKED_BENCHMARK_WORLD = readyEnvironmentFrom({
  id: "rel-bench-1",
  digest: "sha256:" + "cd".repeat(32),
  name: "gsm8k-1.0.0",
  system: true,
  parent: null,
  tools: [{ name: "get_order", description: "", mutates_state: false }],
  policy: { parameters: [], agent_rules: [] },
  suites: [{ id: "suite-bench-1", name: "gsm8k_base", scenario_count: 2 }],
  catalogue: {
    title: "GSM8K",
    summary: "Grade-school math word problems.",
    channel: "chat",
    records: {},
    apps: [],
  },
  benchmark_release: {
    is_locked: true,
    source: "public_benchmark",
    benchmark_id: "gsm8k",
    benchmark_name: "GSM8K",
    release_id: "gsm8k-1.0.0",
  },
});

const renderPanel = (world = WORLD) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return baseRender(
    <QueryClientProvider client={client}>
      <ReadyEnvironmentPanel item={{ world, initialTab: "start" }} />
    </QueryClientProvider>,
  );
};

beforeEach(() => {
  mockAccess.canEdit = true;
  mockAccess.canRun = true;
  mockNavigate.mockReset();
  mockLinkMutate.mockReset();
  mockFetchDetailRaw.mockReset();
  mockFetchDetailRaw.mockResolvedValue({
    id: "a-unlinked",
    agent_name: "Legacy Bot",
    observe_project: {
      id: "22222222-3333-4444-5555-666666666666",
      name: "legacy-bot",
      has_traces: false,
    },
  });
  mockAgents.current = [
    {
      id: "a-unlinked",
      name: "Legacy Bot",
      modality: "text",
      source: "github",
      observeProject: null,
    },
  ];
});

describe("ReadyEnvironmentPanel optional tracing project prompt", () => {
  it("keeps Adapt and Run enabled when the chosen agent has no tracing project while keeping optional inline create", async () => {
    renderPanel();
    fireEvent.click(screen.getByRole("radio", { name: "Legacy Bot" }));

    const note = screen.getByTestId("agent-project-note");
    expect(note).toHaveTextContent("Legacy Bot has no tracing project");
    expect(note).toHaveTextContent("You can still build without one.");

    const adaptBtn = screen.getByRole("button", { name: "Adapt to my agent" });
    const runBtn = screen.getByRole("button", { name: "Run the same cases" });
    expect(adaptBtn).toBeEnabled();
    expect(runBtn).toBeEnabled();

    fireEvent.click(
      within(note).getByRole("button", { name: "Create legacy-bot" }),
    );
    expect(mockLinkMutate).toHaveBeenCalledWith(
      { reserveProject: true, projectName: "legacy-bot" },
      expect.any(Object),
    );
    await act(async () => {
      await mockLinkMutate.mock.calls[0][1].onSuccess({
        data: { message: "ok", agent: { id: "a-unlinked" } },
      });
    });

    expect(mockFetchDetailRaw).toHaveBeenCalledWith("a-unlinked");
    expect(screen.getByTestId("agent-project-linked")).toHaveTextContent(
      "Traces go to legacy-bot",
    );
    expect(adaptBtn).toBeEnabled();
    expect(runBtn).toBeEnabled();
  });

  it("still disables Adapt, Run, and inline link controls for viewers", () => {
    mockAccess.canEdit = false;
    mockAccess.canRun = false;
    renderPanel();
    fireEvent.click(screen.getByRole("radio", { name: "Legacy Bot" }));

    const note = screen.getByTestId("agent-project-note");
    expect(
      within(note).getByRole("button", { name: "Create legacy-bot" }),
    ).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Adapt to my agent" }),
    ).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Run the same cases" }),
    ).toBeDisabled();
  });

  it("hides AgentTracingProjectNote and skips detail fetch on locked benchmarks", () => {
    mockAgents.current = [
      {
        id: "a-unlinked",
        name: "Legacy Bot",
        modality: "text",
        source: "github",
        observeProject: null,
      },
      {
        id: "a-unknown",
        name: "Unknown Project Bot",
        modality: "text",
        source: "github",
      },
    ];
    renderPanel(LOCKED_BENCHMARK_WORLD);

    fireEvent.click(screen.getByRole("radio", { name: "Legacy Bot" }));
    expect(screen.queryByTestId("agent-project-note")).toBeNull();
    expect(screen.queryByTestId("agent-project-linked")).toBeNull();
    expect(
      screen.getByRole("button", { name: "Connect agent" }),
    ).toBeEnabled();
    expect(
      screen.getByRole("button", { name: "Connect and run" }),
    ).toBeEnabled();

    fireEvent.click(screen.getByRole("radio", { name: "Unknown Project Bot" }));
    expect(screen.queryByTestId("agent-project-note")).toBeNull();
    expect(mockFetchDetailRaw).not.toHaveBeenCalled();
  });
});
