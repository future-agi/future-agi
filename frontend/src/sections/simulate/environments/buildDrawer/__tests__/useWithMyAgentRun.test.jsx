import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "../../workspace/workspace.constants";
import {
  render as baseRender,
  act,
  fireEvent,
  screen,
  userEvent,
  waitFor,
} from "src/utils/test-utils";

/* Running the measurable cases from Use with my agent: what its job can come to. */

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

const FIT = {
  agent: { name: "ShopMate", version: "v1" },
  agent_tools: [{ name: "order_details" }],
  rows: [{ world: "get_order", agent: "order_details", kind: "mapped" }],
  platform_actions: [],
  total: 2,
  unmeasured: [],
};
let fit = FIT;
vi.mock("src/api/harness/releases", () => ({
  useHarnessReleaseFit: () => ({ data: fit, isError: false }),
  createHarnessAdaptation: vi.fn(),
}));

let keyCount = 0;
vi.mock("src/api/harness/harness", () => ({
  harnessIdempotencyKey: () => {
    keyCount += 1;
    return `key-${keyCount}`;
  },
}));

const readJob = vi.fn();
vi.mock("src/api/simulate-environments/environment", () => ({
  harnessJobQuery: (id) => ({
    queryKey: ["harness-job", id],
    queryFn: () => readJob(id),
    refetchInterval: () => false,
  }),
}));

const { createHarnessAdaptation } = await import("src/api/harness/releases");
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

const onBusyChange = vi.fn();
const onOtherWorld = vi.fn();
const render = () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const view = baseRender(
    <QueryClientProvider client={client}>
      <ReadyEnvironmentPanel
        item={{ world, initialTab: "start" }}
        onBusyChange={onBusyChange}
        onOtherWorld={onOtherWorld}
      />
    </QueryClientProvider>,
  );
  fireEvent.click(screen.getByRole("radio", { name: "ShopMate" }));
  return view;
};
const run = () => screen.getByRole("button", { name: /^Run the/ });
const preparing = () =>
  screen.queryByRole("status", { name: "Preparing your run" });
const sentKeys = () =>
  createHarnessAdaptation.mock.calls.map(([body]) => body.idempotency_key);

beforeEach(() => {
  navigate.mockReset();
  onBusyChange.mockReset();
  onOtherWorld.mockReset();
  fit = FIT;
  vi.mocked(useSimulationAccess).mockReturnValue({
    canEdit: true,
    canRun: true,
  });
  readJob.mockReset();
  createHarnessAdaptation.mockReset();
  createHarnessAdaptation.mockResolvedValue({ job: { job_id: "adapt-job" } });
});
afterEach(() => vi.useRealTimers());

describe("opening a run", () => {
  it("opens the environment Runs tab as soon as the job exists, without polling in the drawer", async () => {
    render();
    fireEvent.click(run());
    await waitFor(() =>
      expect(navigate).toHaveBeenCalledWith(
        "/dashboard/simulate/environments/adapt-job?tab=runs",
      ),
    );
    expect(createHarnessAdaptation).toHaveBeenCalledWith(
      expect.objectContaining({ mode: "run" }),
    );
    expect(readJob).not.toHaveBeenCalled();
    expect(preparing()).toBeNull();
    expect(onBusyChange).toHaveBeenLastCalledWith(false);
  });

  it("holds the choices only while the initial request is pending", async () => {
    let resolve;
    createHarnessAdaptation.mockReturnValue(
      new Promise((done) => {
        resolve = done;
      }),
    );
    fit = { ...FIT, unmeasured: [{ key: "reply", title: "Reply by email" }] };
    render();
    fireEvent.click(run());
    for (const name of ["World", "Use with my agent", "Customize"])
      expect(screen.getByRole("tab", { name })).toBeDisabled();
    expect(screen.getByRole("radio", { name: "ShopMate" })).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Choose another world" }),
    ).toBeDisabled();
    expect(run()).toBeDisabled();
    expect(navigate).not.toHaveBeenCalled();
    fireEvent.click(run());
    await waitFor(() =>
      expect(createHarnessAdaptation).toHaveBeenCalledTimes(1),
    );
    await act(async () => resolve({ job: { job_id: "adapt-job" } }));
    await waitFor(() =>
      expect(navigate).toHaveBeenCalledWith(
        "/dashboard/simulate/environments/adapt-job?tab=runs",
      ),
    );
    expect(createHarnessAdaptation).toHaveBeenCalledTimes(1);
  });

  it("does not pull someone who already left to the new environment", async () => {
    let resolve;
    createHarnessAdaptation.mockReturnValue(
      new Promise((done) => {
        resolve = done;
      }),
    );
    const { unmount } = render();
    fireEvent.click(run());
    await waitFor(() => expect(createHarnessAdaptation).toHaveBeenCalled());
    unmount();
    await act(async () => resolve({ job: { job_id: "adapt-job" } }));
    await act(() => new Promise((done) => setTimeout(done, 20)));
    expect(navigate).not.toHaveBeenCalled();
    expect(onBusyChange).toHaveBeenLastCalledWith(false);
  });
});

describe("someone who can't", () => {
  const lockedBecause = async (control, reason) => {
    expect(control).toBeDisabled();
    await userEvent.hover(control.closest("span[tabindex]"));
    await waitFor(() =>
      expect(screen.getByRole("tooltip")).toHaveTextContent(reason),
    );
    await userEvent.unhover(control.closest("span[tabindex]"));
  };
  const adapt = () => screen.getByRole("button", { name: "Adapt to my agent" });

  it("edit can neither adapt nor run", async () => {
    vi.mocked(useSimulationAccess).mockReturnValue({
      canEdit: false,
      canRun: false,
    });
    render();

    await lockedBecause(adapt(), WORKSPACE_COPY.viewer.create);
    expect(run()).toBeDisabled();
  });

  it("run can still adapt", async () => {
    vi.mocked(useSimulationAccess).mockReturnValue({
      canEdit: true,
      canRun: false,
    });
    render();

    expect(adapt()).toBeEnabled();
    await lockedBecause(run(), WORKSPACE_COPY.viewer.run);
  });
});

describe("the idempotency key", () => {
  it("is kept for a click whose answer was lost", async () => {
    createHarnessAdaptation.mockRejectedValue({ message: "Network Error" });
    render();
    fireEvent.click(run());
    await screen.findByText("Network Error");
    fireEvent.click(run());

    await waitFor(() => expect(sentKeys()).toHaveLength(2));
    expect(new Set(sentKeys()).size).toBe(1);
  });

  it("changes after it was refused for another request", async () => {
    createHarnessAdaptation.mockRejectedValue({
      error: "idempotency_conflict",
      message: "the key was already used",
    });
    render();
    fireEvent.click(run());
    await screen.findByText("the key was already used");
    fireEvent.click(run());

    await waitFor(() => expect(sentKeys()).toHaveLength(2));
    expect(new Set(sentKeys()).size).toBe(2);
  });
});
