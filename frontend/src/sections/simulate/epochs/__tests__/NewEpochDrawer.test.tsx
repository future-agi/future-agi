import { beforeEach, describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

import { resetFixRunFixtures } from "src/api/simulate-environments/__tests__/fixtures/fixRuns";

// The Epoch API answers from the fixture store; the run every test starts from
// is the fixture's te-run-6, whose launch options it knows.
vi.mock("src/utils/axios", async (importOriginal) => {
  const { withFakeFixRunsApi } = await import(
    "src/api/simulate-environments/__tests__/fixtures/fixRunsApi"
  );
  return withFakeFixRunsApi(await importOriginal());
});
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useFeatureAllowed: () => ({ allowed: true, isLoading: false }),
}));

const navigate = vi.fn();
vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useNavigate: () => navigate,
}));

// Launch options as the server answers them, unless a test pins its own.
const hooks = vi.hoisted(() => ({ options: null as object | null }));
vi.mock("src/api/simulate-environments/fixRuns", async (importOriginal) => {
  const actual = await importOriginal<{
    useFixLaunchOptions: (id: string, opts: object) => object;
  }>();
  return {
    ...actual,
    useFixLaunchOptions: (id: string, opts: object) =>
      hooks.options ?? actual.useFixLaunchOptions(id, opts),
  };
});

interface Agent {
  id: string;
  name: string;
  modality: string;
  direction: null;
  source: string;
  environmentCount: number;
}
const agent = (id: string, name: string, environmentCount: number): Agent => ({
  id,
  name,
  modality: "voice",
  direction: null,
  source: "archive",
  environmentCount,
});
const BOOKING = agent("agent-booking", "Booking agent", 2);
const FRESH = agent("agent-fresh", "Fresh agent", 0);
const AGENTS = [BOOKING, FRESH];

// The agent list as the server answers one search: every agent, with an
// environment or not.
const asked = vi.hoisted(() => ({ agents: [] as object[] }));
vi.mock("src/api/agents/connectedAgents", () => ({
  useConnectedAgents: (args: { search: string; filters: object }) => {
    asked.agents.push(args);
    const q = args.search.toLowerCase();
    const items = AGENTS.filter((a) => a.name.toLowerCase().includes(q));
    return { data: { items, total: items.length }, isFetching: false };
  },
}));

// One agent's environments, newest first and paged, as the list answers them.
const run = (id: string, number: number) => ({
  test_execution_id: id,
  run_number: number,
});
interface Environment {
  id: string;
  name: string;
  epoch_pickable: boolean;
  created_at: string;
  last_run: ReturnType<typeof run> | null;
}
let environments: Environment[];
vi.mock("src/api/simulate-environments/harnessEnvironments", () => ({
  listHarnessEnvironments: ({
    page,
    limit,
  }: {
    page: number;
    limit: number;
  }) => {
    const all = [...environments].sort(
      (a, b) => Date.parse(b.created_at) - Date.parse(a.created_at),
    );
    const results = all.slice((page - 1) * limit, page * limit);
    const next = page * limit < all.length ? `?page=${page + 1}` : null;
    return Promise.resolve({ count: all.length, next, results });
  },
}));
vi.mock("src/sections/agent-playground/useConnectAgentPath", () => ({
  default: () => "/dashboard/agents/connect",
}));
vi.mock(
  "src/sections/agent-playground/connected/detail/BuildEnvironmentDialog",
  () => ({
    default: ({ agent: a }: { agent: Agent }) => (
      <p>{`Build environment dialog for ${a.name}`}</p>
    ),
  }),
);

const { default: NewEpochDrawer } = await import("../NewEpochDrawer");

const BACK = "/dashboard/simulate/improvements?status=ready";
const env = (
  id: string,
  name: string,
  createdAt: string,
  lastRun: ReturnType<typeof run> | null,
  pickable = true,
): Environment => ({
  id,
  name,
  epoch_pickable: pickable,
  created_at: createdAt,
  last_run: lastRun,
});

function show() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const Providers = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return render(
    <Providers>
      <NewEpochDrawer open onClose={() => {}} backTo={BACK} />
    </Providers>,
  );
}

async function pick(user: ReturnType<typeof userEvent.setup>, name: string) {
  await user.click(screen.getByRole("combobox", { name: "Agent" }));
  await user.click(
    await screen.findByRole("option", { name: new RegExp(name) }),
  );
}

const runEpoch = () => screen.getByRole("button", { name: "Run Epoch" });

describe("NewEpochDrawer", () => {
  beforeEach(() => {
    resetFixRunFixtures();
    navigate.mockReset();
    hooks.options = null;
    asked.agents = [];
    environments = [
      env(
        "env-fixture",
        "Booking line",
        "2026-11-10T00:00:00Z",
        run("te-run-6", 6),
      ),
    ];
  });

  it("finds any agent by a server-side search, one with no environment too", async () => {
    const user = userEvent.setup();
    show();
    // Until an agent is picked: what an epoch does, and nothing to start.
    expect(screen.getByText("How an epoch runs")).toBeInTheDocument();
    expect(runEpoch()).toBeDisabled();
    expect(screen.getByRole("link", { name: "Connect it" })).toHaveAttribute(
      "href",
      "/dashboard/agents/connect",
    );

    await user.click(screen.getByRole("combobox", { name: "Agent" }));
    expect(screen.getAllByRole("option").map((o) => o.textContent)).toEqual([
      "Booking agentVoice · Upload · 2 environments",
      "Fresh agentVoice · Upload · No environment yet",
    ]);
    await user.type(screen.getByRole("combobox", { name: "Agent" }), "fre");
    await waitFor(() =>
      expect(asked.agents.at(-1)).toMatchObject({ search: "fre", filters: {} }),
    );
    expect(screen.getAllByRole("option")).toHaveLength(1);
  });

  it("sets the epoch up inline, in the same drawer, and starts it from there", async () => {
    const user = userEvent.setup();
    show();
    await pick(user, BOOKING.name);

    // The Run Epoch setup a run's Debug failures opens, under the agent field.
    expect(await screen.findByText("Choose cases")).toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "Agent" })).toHaveValue(
      BOOKING.name,
    );
    expect(screen.getByText("New epoch")).toBeInTheDocument();
    expect(
      screen.getByText("Voice · Upload · runs in Booking line"),
    ).toBeInTheDocument();

    await waitFor(() => expect(runEpoch()).toBeEnabled());
    await user.click(runEpoch());

    await waitFor(() => expect(navigate).toHaveBeenCalledTimes(1));
    const [to, how] = navigate.mock.calls[0];
    expect(to).toMatch(
      /^\/dashboard\/simulate\/environments\/env-fixture\/improvements\/fix-new-\d+$/,
    );
    // The new epoch's crumb comes back to the Epochs page as it was left.
    expect(how).toEqual({ state: { backTo: BACK } });
  });

  it("starts in the agent's main environment, the first built, on whichever page it is", async () => {
    // 101 environments: the list's page holds 100, the first built is on page 2.
    environments = [
      env(
        "env-fixture",
        "Booking line",
        "2026-01-01T00:00:00Z",
        run("te-run-6", 6),
      ),
      ...Array.from({ length: 100 }, (_, i) =>
        env(
          `env-later-${i}`,
          `Later line ${i}`,
          `2026-11-${String((i % 28) + 1).padStart(2, "0")}T00:00:00Z`,
          run(`te-later-${i}`, 1),
        ),
      ),
    ];
    const user = userEvent.setup();
    show();
    await pick(user, BOOKING.name);

    const picker = await screen.findByRole("combobox", { name: "Environment" });
    expect(picker).toHaveTextContent("Booking line");
    expect(
      screen.getByText(
        "Voice · Upload · runs in Booking line · 100 more environments",
      ),
    ).toBeInTheDocument();
  });

  it("hands an agent with no environment to the normal build", async () => {
    const user = userEvent.setup();
    show();
    await pick(user, FRESH.name);

    expect(screen.getByTestId("new-epoch-no-environment")).toHaveTextContent(
      "Fresh agent has no environment yet.",
    );
    expect(screen.getByText("What happens next")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Run Epoch" })).toBeNull();

    await user.click(screen.getByRole("button", { name: "Build environment" }));
    expect(
      screen.getByText("Build environment dialog for Fresh agent"),
    ).toBeInTheDocument();
  });

  it("says why an agent we can only call can't start one yet", async () => {
    environments = [
      env(
        "env-hosted",
        "Hosted line",
        "2026-11-10T00:00:00Z",
        run("te-x", 1),
        false,
      ),
    ];
    const user = userEvent.setup();
    show();
    await pick(user, BOOKING.name);

    expect(
      await screen.findByTestId("new-epoch-not-editable"),
    ).toHaveTextContent(
      "Booking agent runs outside Future AGI, so an epoch can't change it yet.",
    );
    expect(runEpoch()).toBeDisabled();
  });

  it("sends an environment that never ran to run a simulation first", async () => {
    environments = [
      env("env-unrun", "Unrun line", "2026-11-10T00:00:00Z", null),
    ];
    const user = userEvent.setup();
    show();
    await pick(user, BOOKING.name);

    expect(await screen.findByTestId("new-epoch-no-run")).toHaveTextContent(
      "Unrun line has no run yet.",
    );
    await user.click(screen.getByRole("button", { name: "Open environment" }));
    expect(navigate).toHaveBeenCalledWith(
      "/dashboard/simulate/environments/env-unrun",
      { state: { backTo: BACK } },
    );
  });

  it("opens the epoch already running there instead of starting a second", async () => {
    // The fixture store's newest live epoch in env-fixture is Epoch 15.
    const { fixtureLaunchOptions } = await import(
      "src/api/simulate-environments/__tests__/fixtures/fixRuns"
    );
    hooks.options = {
      options: {
        ...fixtureLaunchOptions("te-run-6"),
        blocked: {
          code: "fix_run_active",
          message: "An epoch is already running in this environment.",
        },
      },
      isLoading: false,
      error: null,
    };
    const user = userEvent.setup();
    show();
    await pick(user, BOOKING.name);

    expect(await screen.findByTestId("new-epoch-running")).toHaveTextContent(
      "Epoch 15 is already improving Booking agent in Booking line.",
    );
    expect(screen.queryByRole("button", { name: "Run Epoch" })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Open Epoch 15" }));
    expect(navigate).toHaveBeenCalledWith(
      "/dashboard/simulate/environments/env-fixture/improvements/fix-queued",
      { state: { backTo: BACK } },
    );
  });

  it("offers only environments Epoch can change, and switches the setup with them", async () => {
    environments = [
      env(
        "env-fixture",
        "Booking line",
        "2026-11-01T00:00:00Z",
        run("te-run-6", 6),
      ),
      env("env-unrun", "Unrun line", "2026-11-05T00:00:00Z", null),
      env(
        "env-hosted",
        "Hosted line",
        "2026-11-07T00:00:00Z",
        run("te-x", 1),
        false,
      ),
    ];
    const user = userEvent.setup();
    show();
    await pick(user, BOOKING.name);

    const picker = await screen.findByRole("combobox", { name: "Environment" });
    await user.click(picker);
    const menu = within(screen.getByRole("listbox"));
    expect(menu.getAllByRole("option").map((o) => o.textContent)).toEqual([
      "Booking line",
      "Unrun line · no run yet",
    ]);
    await user.click(
      menu.getByRole("option", { name: "Unrun line · no run yet" }),
    );
    expect(await screen.findByTestId("new-epoch-no-run")).toBeInTheDocument();
  });
});
