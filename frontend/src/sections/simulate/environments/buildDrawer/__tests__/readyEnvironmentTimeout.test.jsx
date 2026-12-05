import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import { act, render, fireEvent, screen } from "src/utils/test-utils";

const navigate = vi.fn();
vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return { ...actual, useNavigate: () => navigate };
});
vi.mock("src/api/agents/connectedAgents", () => ({
  useConnectedAgents: () => ({
    data: {
      items: [
        {
          id: "a1",
          name: "ShopMate",
          modality: "text",
          source: "retell",
          observeProject: { id: "p-1", name: "shopmate" },
        },
      ],
      total: 1,
    },
    isLoading: false,
  }),
}));
vi.mock("src/api/agent-definition/agent-definition-version", () => ({
  useAgentDefinitionVersions: ({ selectedAgentId }) => ({
    data: selectedAgentId
      ? { pages: [{ results: [{ id: "version-1", is_active: true }] }] }
      : undefined,
    isLoading: false,
  }),
}));
const fit = {
  agent: { name: "ShopMate", version: "v1" },
  agent_tools: [{ name: "order_details" }],
  rows: [{ world: "get_order", agent: "order_details", kind: "mapped" }],
  platform_actions: [],
  total: 2,
  unmeasured: [],
};
const createHarnessAdaptation = vi.fn();
vi.mock("src/api/harness/releases", () => ({
  useHarnessReleaseFit: () => ({ data: fit, isError: false }),
  createHarnessAdaptation: (...args) => createHarnessAdaptation(...args),
}));
let keyCount = 0;
vi.mock("src/api/harness/harness", () => ({
  harnessIdempotencyKey: () => `key-${++keyCount}`,
}));
const readJob = vi.fn();
vi.mock("src/api/simulate-environments/environment", () => ({
  harnessJobQuery: (id) => ({
    queryKey: ["harness-job", id],
    queryFn: () => readJob(id),
    refetchInterval: () => false,
  }),
}));
const { default: ReadyEnvironmentPanel } = await import(
  "../starts/ReadyEnvironmentPanel"
);
const { readyEnvironmentFrom } = await import("../readyEnvironments");
const world = readyEnvironmentFrom({
  id: "rel-1",
  digest: "sha256:" + "ab".repeat(32),
  name: "retail",
  system: true,
  parent: null,
  tools: [],
  policy: { parameters: [], agent_rules: [] },
  suites: [{ id: "suite-1", name: "retail_base", scenario_count: 2 }],
  catalogue: null,
});
const renderPanel = () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <ReadyEnvironmentPanel item={{ world, initialTab: "start" }} />
    </QueryClientProvider>,
  );
  fireEvent.click(screen.getByRole("radio", { name: "ShopMate" }));
};
const pass = (ms) => act(() => vi.advanceTimersByTimeAsync(ms));

describe("ready-world run timeout", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    keyCount = 0;
    readJob.mockReset();
    createHarnessAdaptation.mockReset();
    createHarnessAdaptation.mockResolvedValue({ job: { job_id: "adapt-job" } });
    readJob.mockResolvedValue({
      job: { metadata: { adaptation_result: { composition_id: "env-1" } } },
      status: { state: "completed", failure: null },
    });
    vi.mocked(useSimulationAccess).mockReturnValue({
      canEdit: true,
      canRun: true,
    });
  });
  afterEach(() => vi.useRealTimers());
  it("does not submit a second adaptation after the run status times out", async () => {
    renderPanel();
    fireEvent.click(screen.getByRole("button", { name: /^Run the/ }));
    for (let update = 0; update < 3; update += 1) await pass(100);
    expect(readJob).toHaveBeenCalledWith("adapt-job");
    readJob.mockRejectedValue(new Error("Offline"));
    await pass(40000);
    expect(screen.getByRole("button", { name: /^Run the/ })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: /^Run the/ }));
    readJob.mockResolvedValue({
      status: { state: "completed" },
      job: {
        metadata: {
          adaptation_result: {
            composition_id: "env-1",
            run: { run_test_id: "rt-1", test_execution_id: "te-1" },
          },
        },
      },
    });
    await pass(2500);
    expect(navigate).toHaveBeenCalledWith(
      expect.stringMatching(/env-1.*rt-1.*te-1/),
    );
    expect(createHarnessAdaptation).toHaveBeenCalledTimes(1);
    expect(new Set(readJob.mock.calls.map(([id]) => id))).toEqual(
      new Set(["adapt-job"]),
    );
  });
});
