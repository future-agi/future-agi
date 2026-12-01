import { beforeEach, describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

const AGENT = { id: "agent-1", name: "Booking agent" };
const run = (id: string, number: number) => ({
  test_execution_id: id,
  run_number: number,
});
let environments: object[];

vi.mock("src/api/agents/connectedAgents", () => ({
  useConnectedAgents: () => ({ data: { items: [AGENT], total: 1 } }),
}));
vi.mock("src/sections/agent-playground/useConnectAgentPath", () => ({
  default: () => "/dashboard/agents/connect",
}));
vi.mock("src/api/simulate-environments/harnessEnvironments", () => ({
  listHarnessEnvironments: () => Promise.resolve({ results: environments }),
}));

// launch-options for a run, as the server answers it: its own defaults.
const optionsFor: Record<string, object> = {
  "te-newest": {
    source_run: { id: "te-newest", number: 7 },
    suggested: {
      target_scenario_keys: ["a", "b"],
      protected_scenario_keys: [],
    },
    defaults: { budget_credits: 2400, max_minutes: 200 },
    limits: { cases_min: 1 },
    blocked: null,
  },
  "te-running": {
    source_run: { id: "te-running", number: 2 },
    suggested: { target_scenario_keys: [], protected_scenario_keys: [] },
    defaults: { budget_credits: 1500, max_minutes: 180 },
    limits: { cases_min: 1 },
    blocked: {
      code: "fix_run_not_finished",
      message: "This run is still going.",
    },
  },
};
vi.mock("src/api/simulate-environments/fixRuns", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useFixLaunchOptions: (
    sourceRunId: string,
    { enabled }: { enabled: boolean },
  ) => ({
    options: enabled ? optionsFor[sourceRunId] : undefined,
    error: null,
  }),
}));
vi.mock(
  "src/sections/simulate/environments/workspace/improvements/LaunchFixDialog",
  () => ({
    default: ({
      envId,
      sourceRunId,
    }: {
      envId: string;
      sourceRunId: string;
    }) => <p>{`Run Epoch form for ${envId} from ${sourceRunId}`}</p>,
  }),
);

const { default: NewEpochDrawer } = await import("../NewEpochDrawer");

function show() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const Providers = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return render(
    <Providers>
      <NewEpochDrawer open onClose={() => {}} />
    </Providers>,
  );
}

async function pickAgent(user: ReturnType<typeof userEvent.setup>) {
  await user.click(screen.getByRole("combobox", { name: "Agent" }));
  await user.click(screen.getByRole("option", { name: AGENT.name }));
}

describe("NewEpochDrawer", () => {
  beforeEach(() => {
    environments = [
      {
        id: "env-1",
        name: "Booking line",
        epoch_pickable: true,
        created_at: "2026-11-20T00:00:00Z",
        last_run: run("te-newest", 7),
      },
    ];
  });

  it("keeps Run Epoch off until an agent is chosen, then shows its run's own limits", async () => {
    const user = userEvent.setup();
    show();
    const runEpoch = screen.getByRole("button", { name: "Run Epoch" });
    expect(runEpoch).toBeDisabled();

    await pickAgent(user);

    expect(
      await screen.findByText(
        "Starts from Run 7, the newest run, in Booking line, to see what fails.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "Tries changes within 2,400 credits or 3 h 20 min for the whole epoch.",
      ),
    ).toBeInTheDocument();
    expect(runEpoch).toBeEnabled();
    // One environment: nothing to choose.
    expect(screen.queryByRole("combobox", { name: "Environment" })).toBeNull();

    await user.click(runEpoch);
    expect(
      screen.getByText("Run Epoch form for env-1 from te-newest"),
    ).toBeInTheDocument();
  });

  it("starts in the agent's main environment, offers its others, and says why one can't start", async () => {
    // Newest first, as the environments list answers.
    environments = [
      {
        id: "env-1",
        name: "Booking line",
        epoch_pickable: true,
        created_at: "2026-11-20T00:00:00Z",
        last_run: run("te-newest", 7),
      },
      // Never run, or an agent Epoch can't change: not offered.
      {
        id: "env-3",
        name: "Unrun line",
        epoch_pickable: true,
        created_at: "2026-11-15T00:00:00Z",
        last_run: null,
      },
      {
        id: "env-4",
        name: "Hosted line",
        epoch_pickable: false,
        created_at: "2026-11-12T00:00:00Z",
        last_run: run("te-x", 1),
      },
      {
        id: "env-2",
        name: "Returns line",
        epoch_pickable: true,
        created_at: "2026-11-10T00:00:00Z",
        last_run: run("te-running", 2),
      },
    ];
    const user = userEvent.setup();
    show();
    await pickAgent(user);

    // The main environment is the first one built: Returns, whose run is still going.
    const picker = await screen.findByRole("combobox", { name: "Environment" });
    expect(picker).toHaveTextContent("Returns line");
    expect(screen.getByTestId("new-epoch-blocked")).toHaveTextContent(
      "This run is still going.",
    );
    expect(screen.getByRole("button", { name: "Run Epoch" })).toBeDisabled();

    await user.click(picker);
    expect(screen.getAllByRole("option").map((o) => o.textContent)).toEqual([
      "Returns line",
      "Booking line",
    ]);
    await user.click(screen.getByRole("option", { name: "Booking line" }));

    expect(screen.queryByTestId("new-epoch-blocked")).toBeNull();
    expect(screen.getByRole("button", { name: "Run Epoch" })).toBeEnabled();
  });

  it("says so when none of the agent's environments has run", async () => {
    environments = [
      {
        id: "env-3",
        name: "Unrun line",
        epoch_pickable: true,
        created_at: "2026-11-15T00:00:00Z",
        last_run: null,
      },
    ];
    const user = userEvent.setup();
    show();
    await pickAgent(user);

    expect(await screen.findByTestId("new-epoch-no-run")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Run Epoch" })).toBeDisabled();
  });
});
