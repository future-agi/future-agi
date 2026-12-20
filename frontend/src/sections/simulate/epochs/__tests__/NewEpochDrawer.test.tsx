import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Mock } from "vitest";
import type { ReactNode } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SnackbarProvider } from "notistack";
import { render, screen, waitFor, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

import {
  fixtureLaunchOptions,
  resetFixRunFixtures,
} from "src/api/simulate-environments/__tests__/fixtures/fixRuns";

// The Epoch API answers from the fixture store: launch options for any run, the
// launch, and each environment's epochs (env-fixture's newest live one is Epoch 15).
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
// Past the first page of every agent: found only by its name.
const RETURNS = agent("agent-returns", "Returns agent", 1);
const HOSTED_ZERO: Agent = {
  id: "agent-vapi-zero",
  name: "Voice Receptionist",
  modality: "voice",
  direction: null,
  source: "vapi",
  environmentCount: 0,
};
const AGENTS = [BOOKING, FRESH, RETURNS, HOSTED_ZERO];
const FIRST_PAGE = 2;

// The agent list as the server answers one search, with or without an environment.
const asked = vi.hoisted(() => ({ agents: [] as object[] }));
vi.mock("src/api/agents/connectedAgents", () => ({
  useConnectedAgents: (args: { search: string; filters: object }) => {
    asked.agents.push(args);
    const q = args.search.toLowerCase();
    const items = q
      ? AGENTS.filter((a) => a.name.toLowerCase().includes(q))
      : AGENTS.slice(0, FIRST_PAGE);
    return { data: { items, total: items.length }, isFetching: false };
  },
}));

// Each agent's environments, newest first and paged, as the list answers them.
const run = (id: string, number: number) => ({
  test_execution_id: id,
  run_number: number,
});
interface Environment {
  id: string;
  name: string;
  status: string;
  epoch_pickable: boolean;
  created_at: string;
  last_run: ReturnType<typeof run> | null;
}
let environments: Record<string, Environment[]>;
let failPage: number | null;
let pagesAsked: number[];
vi.mock("src/api/simulate-environments/harnessEnvironments", () => ({
  listHarnessEnvironments: ({
    page,
    limit,
    agentDefinitionId,
  }: {
    page: number;
    limit: number;
    agentDefinitionId: string;
  }) => {
    pagesAsked.push(page);
    if (page === failPage) return Promise.reject(new Error("unavailable"));
    const all = [...(environments[agentDefinitionId] ?? [])].sort(
      (a, b) => Date.parse(b.created_at) - Date.parse(a.created_at),
    );
    const results = all.slice((page - 1) * limit, page * limit);
    const next = page * limit < all.length ? `?page=${page + 1}` : null;
    return Promise.resolve({ count: all.length, next, results });
  },
}));
const fallbackExecutions = vi.hoisted(() => ({
  byRunTest: {} as Record<string, Array<{ id: string; status: string; run_number?: number }>>,
}));
vi.mock("src/api/simulate-environments/runs", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  listRunTestExecutions: (runTestId: string) =>
    Promise.resolve({ results: fallbackExecutions.byRunTest[runTestId] ?? [] }),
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

const axios = (await import("src/utils/axios")).default as unknown as {
  get: Mock;
  post: Mock;
};
const realGet = axios.get.getMockImplementation()!;
// The next launch-options answers, in order; then the fixture's own.
let optionsQueue: (object | Promise<object>)[];
// Environments no epoch runs in: their epoch list answers empty.
let quiet: Set<string>;
const blocked = (code: string, message: string) => ({
  ...fixtureLaunchOptions("te-run-6"),
  blocked: { code, message },
});
const RUNNING = () =>
  blocked(
    "fix_run_active",
    "An epoch is already running in this environment. Open it, or wait for it to finish.",
  );

const { default: NewEpochDrawer } = await import("../NewEpochDrawer");

const BACK = "/dashboard/simulate/improvements?status=ready";
const env = (
  id: string,
  name: string,
  createdAt: string,
  lastRun: ReturnType<typeof run> | null,
  pickable = true,
  status = "completed",
): Environment => ({
  id,
  name,
  status,
  epoch_pickable: pickable,
  created_at: createdAt,
  last_run: lastRun,
});

function show(presetAgent?: Agent | null) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const Providers = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>
      <SnackbarProvider>{children}</SnackbarProvider>
    </QueryClientProvider>
  );
  return render(
    <Providers>
      <NewEpochDrawer
        open
        agent={presetAgent}
        onClose={() => {}}
        backTo={BACK}
      />
    </Providers>,
  );
}

const agentField = () => screen.getByRole("combobox", { name: "Agent" });

async function pick(
  user: ReturnType<typeof userEvent.setup>,
  name: string,
  search = "",
) {
  await user.click(agentField());
  if (search) {
    await user.clear(agentField());
    await user.type(agentField(), search);
  }
  await user.click(
    await screen.findByRole("option", { name: new RegExp(`^${name}`) }),
  );
}

const runEpoch = () => screen.getByRole("button", { name: "Run Epoch" });
const optionsAskedFor = () =>
  axios.get.mock.calls
    .filter(([url]) => String(url).endsWith("/launch-options/"))
    .map(([, config]) => config?.params?.source_run_id);

describe("NewEpochDrawer", () => {
  beforeEach(() => {
    resetFixRunFixtures();
  fallbackExecutions.byRunTest = {};
    navigate.mockReset();
    axios.post.mockClear();
    axios.get.mockClear();
    asked.agents = [];
    failPage = null;
    pagesAsked = [];
    optionsQueue = [];
    quiet = new Set();
    axios.get.mockImplementation(
      (url: string, config: { params?: Record<string, string> } = {}) => {
        // An answer may be a promise the test settles when it chooses.
        if (url.endsWith("/launch-options/") && optionsQueue.length) {
          return Promise.resolve(optionsQueue.shift()).then((data) => ({
            data,
          }));
        }
        if (
          url.endsWith("/agent-fix-runs/") &&
          quiet.has(config.params?.environment_id ?? "")
        ) {
          return Promise.resolve({ data: { count: 0, results: [] } });
        }
        return realGet(url, config);
      },
    );
    environments = {
      [BOOKING.id]: [
        env(
          "env-fixture",
          "Booking line",
          "2026-11-10T00:00:00Z",
          run("te-run-6", 6),
        ),
      ],
      [RETURNS.id]: [
        env(
          "env-returns",
          "Returns line",
          "2026-11-12T00:00:00Z",
          run("te-returns", 3),
        ),
      ],
    };
  });
  afterEach(() => {
    axios.get.mockImplementation(realGet);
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

    await user.click(agentField());
    expect(screen.getAllByRole("option").map((o) => o.textContent)).toEqual([
      "Booking agentVoice · Upload · 2 environments",
      "Fresh agentVoice · Upload · No environment yet",
    ]);
    await user.type(agentField(), "fre");
    // The list the server answered for "fre", after the search settles: only it.
    await waitFor(() =>
      expect(screen.getAllByRole("option").map((o) => o.textContent)).toEqual([
        "Fresh agentVoice · Upload · No environment yet",
      ]),
    );
    expect(asked.agents.at(-1)).toMatchObject({ search: "fre", filters: {} });
  });

  it("keeps an agent found by search picked once the search clears", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const user = userEvent.setup();
    show();
    await pick(user, RETURNS.name, "ret");

    expect(agentField()).toHaveValue(RETURNS.name);
    expect(await screen.findByText(/runs in Returns line/)).toBeInTheDocument();
    expect(
      warn.mock.calls.some(([m]) =>
        String(m).includes("None of the options match"),
      ),
    ).toBe(false);
    warn.mockRestore();
  });

  it("sets the epoch up inline, in the same drawer, and starts it from there", async () => {
    const user = userEvent.setup();
    show();
    // The agent field stays the same element from the first look to the setup
    // under it, so it keeps its focus.
    const field = agentField();
    await pick(user, BOOKING.name);

    // The Run Epoch setup a run's Debug failures opens, under the agent field.
    expect(await screen.findByText("Choose cases")).toBeInTheDocument();
    expect(agentField()).toBe(field);
    expect(agentField()).toHaveFocus();
    expect(agentField()).toHaveValue(BOOKING.name);
    expect(screen.getByText("New epoch")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Searches for a better Booking agent, scored by this environment.",
      ),
    ).toBeInTheDocument();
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

  it("sets the setup up again for another agent", async () => {
    const user = userEvent.setup();
    show();
    await pick(user, BOOKING.name);
    expect(await screen.findByText("Choose cases")).toBeInTheDocument();

    await pick(user, RETURNS.name, "ret");
    expect(await screen.findByText(/runs in Returns line/)).toBeInTheDocument();
    await waitFor(() => expect(optionsAskedFor()).toContain("te-returns"));
    expect(await screen.findByText("Choose cases")).toBeInTheDocument();
  });

  it("starts in the agent's main environment, the first built, on whichever page it is", async () => {
    // 101 environments: the list's page holds 100, the first built is on page 2.
    environments[BOOKING.id] = [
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

    await waitFor(() =>
      expect(
        screen.getByRole("combobox", { name: "Environment" }),
      ).toHaveTextContent("Booking line"),
    );
    expect(
      screen.getByText(
        "Voice · Upload · runs in Booking line · 100 more environments",
      ),
    ).toBeInTheDocument();
    // Only the main environment's run was read: no setup before every page is in.
    expect(new Set(optionsAskedFor())).toEqual(new Set(["te-run-6"]));
  });

  it("stays in the main environment when only a newer one has run, and says so", async () => {
    environments[BOOKING.id] = [
      env("env-main", "Booking line", "2026-11-01T00:00:00Z", null),
      env(
        "env-fixture",
        "Later line",
        "2026-11-09T00:00:00Z",
        run("te-run-6", 6),
      ),
    ];
    const user = userEvent.setup();
    show();
    await pick(user, BOOKING.name);

    expect(await screen.findByTestId("new-epoch-no-run")).toHaveTextContent(
      "Booking line has no run yet.",
    );
    expect(
      screen.getByRole("combobox", { name: "Environment" }),
    ).toHaveTextContent("Booking line · no run yet");
  });

  it("says so when a later page of environments fails, and stops reading", async () => {
    environments[BOOKING.id] = Array.from({ length: 101 }, (_, i) =>
      env(
        `env-${i}`,
        `Line ${i}`,
        `2026-11-01T00:${String(i % 60).padStart(2, "0")}:00Z`,
        run(`te-${i}`, 1),
      ),
    );
    failPage = 2;
    const user = userEvent.setup();
    show();
    await pick(user, BOOKING.name);

    expect(await screen.findByTestId("new-epoch-failed")).toBeInTheDocument();
    await new Promise((resolve) => setTimeout(resolve, 200));
    expect(pagesAsked.filter((page) => page === 2)).toHaveLength(1);
    expect(optionsAskedFor()).toEqual([]);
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
    environments[BOOKING.id] = [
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
    // No setup to start, so the header doesn't promise one.
    expect(
      screen.getByText(
        "Pick the agent to improve. It runs in that agent's main environment.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Voice · Upload · 2 environments"),
    ).toBeInTheDocument();
  });

  it("sends an environment that never ran to run a simulation first", async () => {
    environments[BOOKING.id] = [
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
    optionsQueue = [RUNNING()];
    const user = userEvent.setup();
    show();
    await pick(user, BOOKING.name);

    expect(await screen.findByTestId("new-epoch-running")).toHaveTextContent(
      "Epoch 15 is already running in Booking line.",
    );
    // Never the setup, blocked, on the way there.
    expect(screen.queryByText("Choose cases")).toBeNull();
    expect(screen.queryByRole("button", { name: "Run Epoch" })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Open Epoch 15" }));
    expect(navigate).toHaveBeenCalledWith(
      "/dashboard/simulate/environments/env-fixture/improvements/fix-queued",
      { state: { backTo: BACK } },
    );
  });

  it("turns a launch another epoch beat into Open that epoch", async () => {
    const user = userEvent.setup();
    show();
    await pick(user, BOOKING.name);
    await waitFor(() => expect(runEpoch()).toBeEnabled());

    axios.post.mockImplementationOnce(() =>
      Promise.reject({
        statusCode: 409,
        error: "fix_run_active",
        message: "this environment already has an epoch in progress",
      }),
    );
    optionsQueue = [RUNNING()];
    await user.click(runEpoch());

    expect(
      await screen.findByRole("button", { name: "Open Epoch 15" }),
    ).toBeInTheDocument();
    expect(navigate).not.toHaveBeenCalled();
  });

  it("reads the options again once the epoch running there has ended", async () => {
    // No epoch lives in env-quiet any more, though the options were read while one did.
    environments[BOOKING.id] = [
      env(
        "env-quiet",
        "Quiet line",
        "2026-11-10T00:00:00Z",
        run("te-run-6", 6),
      ),
    ];
    quiet.add("env-quiet");
    // The second read is held until the test lets it go.
    let release: (value: object) => void = () => {};
    const reread = new Promise<object>((resolve) => {
      release = resolve;
    });
    optionsQueue = [RUNNING(), reread];
    const user = userEvent.setup();
    show();
    await pick(user, BOOKING.name);

    // While it is out, the drawer waits: the blocked setup never shows.
    await waitFor(() => expect(optionsQueue).toHaveLength(0));
    expect(
      screen.getByText("Finding the epoch running in Quiet line…"),
    ).toBeInTheDocument();
    expect(screen.queryByText("Choose cases")).toBeNull();

    release(fixtureLaunchOptions("te-run-6"));
    expect(await screen.findByText("Choose cases")).toBeInTheDocument();
    await waitFor(() => expect(runEpoch()).toBeEnabled());
  });

  it("starts in the first built environment, not a first one whose build failed", async () => {
    environments[BOOKING.id] = [
      env(
        "env-broken",
        "Broken line",
        "2026-11-01T00:00:00Z",
        null,
        true,
        "failed",
      ),
      env(
        "env-fixture",
        "Booking line",
        "2026-11-05T00:00:00Z",
        run("te-run-6", 6),
      ),
    ];
    const user = userEvent.setup();
    show();
    await pick(user, BOOKING.name);

    await waitFor(() =>
      expect(
        screen.getByRole("combobox", { name: "Environment" }),
      ).toHaveTextContent("Booking line"),
    );
    expect(await screen.findByText("Choose cases")).toBeInTheDocument();
    expect(screen.queryByTestId("new-epoch-no-run")).toBeNull();
  });

  it("keeps the way back to the Epochs page on a blocked setup's next step", async () => {
    const updating = () =>
      blocked(
        "environment_updating",
        "This environment is updating. Run Epoch once the update finishes.",
      );
    optionsQueue = [updating(), updating()];
    const user = userEvent.setup();
    show();
    await pick(user, BOOKING.name);

    // The setup reads the options again as it opens: blocked both times.
    await waitFor(() => expect(optionsQueue).toHaveLength(0));
    await user.click(await screen.findByTestId("epoch-blocker-action"));
    expect(navigate).toHaveBeenCalledTimes(1);
    expect(navigate.mock.calls[0][1]).toEqual({ state: { backTo: BACK } });
  });

  it("offers only environments Epoch can change, and switches the setup with them", async () => {
    environments[BOOKING.id] = [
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

  it("hides the agent picker and auto-picks the main environment when opened with a preset agent", async () => {
    const user = userEvent.setup();
    show(BOOKING);

    expect(screen.queryByRole("combobox", { name: "Agent" })).toBeNull();
    expect(
      screen.queryByRole("link", { name: "Connect a new agent" }),
    ).toBeNull();
    expect(screen.getByTestId("new-epoch-preset-agent")).toHaveTextContent(
      BOOKING.name,
    );
    expect(await screen.findByText("Choose cases")).toBeInTheDocument();
    expect(
      screen.getByText("Voice · Upload · runs in Booking line"),
    ).toBeInTheDocument();
    await waitFor(() => expect(runEpoch()).toBeEnabled());
    await user.click(runEpoch());
    await waitFor(() => expect(navigate).toHaveBeenCalledTimes(1));
    expect(navigate.mock.calls[0][1]).toEqual({ state: { backTo: BACK } });
  });

  it("disables Run Epoch with a clear reason for a preset hosted agent with non-pickable environments", async () => {
    const hosted: Agent = {
      id: "agent-vapi",
      name: "Customer Support Line",
      modality: "voice",
      direction: null,
      source: "vapi",
      environmentCount: 1,
    };
    environments[hosted.id] = [
      env(
        "env-vapi",
        "Support line",
        "2026-11-10T00:00:00Z",
        run("te-vapi", 1),
        false,
      ),
    ];
    show(hosted);

    expect(screen.queryByRole("combobox", { name: "Agent" })).toBeNull();
    expect(
      await screen.findByTestId("new-epoch-not-editable"),
    ).toHaveTextContent(
      "Customer Support Line runs outside Future AGI, so an epoch can't change it yet.",
    );
    expect(runEpoch()).toBeDisabled();
    expect(
      screen.getByText("Epoch can't change Customer Support Line yet."),
    ).toBeInTheDocument();
  });

  it("disables Run Epoch immediately for a preset hosted agent with no environments", () => {
    const hostedFresh: Agent = {
      id: "agent-retell",
      name: "Guest Booking Line",
      modality: "voice",
      direction: null,
      source: "retell",
      environmentCount: 0,
    };
    show(hostedFresh);

    expect(screen.queryByRole("combobox", { name: "Agent" })).toBeNull();
    expect(screen.getByTestId("new-epoch-not-editable")).toHaveTextContent(
      "Guest Booking Line runs outside Future AGI, so an epoch can't change it yet.",
    );
    expect(
      screen.queryByRole("button", { name: "Build environment" }),
    ).toBeNull();
    expect(runEpoch()).toBeDisabled();
  });

  it("shows an agent outside Future AGI in the picker, disabled, with why", async () => {
    const user = userEvent.setup();
    show();
    await user.click(screen.getByRole("combobox", { name: "Agent" }));
    await user.type(screen.getByRole("combobox", { name: "Agent" }), "e");
    const hosted = await screen.findByRole("option", {
      name: new RegExp(HOSTED_ZERO.name),
    });
    expect(hosted).toHaveAttribute("aria-disabled", "true");
    expect(hosted).toHaveTextContent(
      "Voice · Vapi · Runs outside Future AGI, so an epoch can't change it yet",
    );
    // Uploaded and GitHub agents pick as before.
    expect(
      screen.getByRole("option", { name: new RegExp(BOOKING.name) }),
    ).not.toHaveAttribute("aria-disabled", "true");
  });

  it("falls back to the newest finished run when last_run is still running", async () => {
    const user = userEvent.setup();
    environments[RETURNS.id] = [
      {
        id: "env-returns-1",
        name: "Returns line",
        status: "completed",
        epoch_pickable: true,
        created_at: "2026-11-01T10:00:00Z",
        last_run: {
          test_execution_id: "exec-running-2",
          run_test_id: "rt-returns-1",
          run_number: 2,
          status: "running",
        } as unknown as ReturnType<typeof run>,
      },
    ];
    fallbackExecutions.byRunTest["rt-returns-1"] = [
      { id: "exec-running-2", status: "running", run_number: 2 },
      { id: "exec-finished-1", status: "completed", run_number: 1 },
    ];
    fixtureLaunchOptions("exec-finished-1");

    show(RETURNS);

    await waitFor(() =>
      expect(screen.getByRole("button", { name: /run epoch/i })).toBeEnabled(),
    );
    expect(optionsAskedFor()).toContain("exec-finished-1");
    expect(optionsAskedFor()).not.toContain("exec-running-2");
    await user.click(screen.getByRole("button", { name: /run epoch/i }));
    await waitFor(() => expect(navigate).toHaveBeenCalled());
  });

  it("falls back to the newest failed run when last_run is still running", async () => {
    const user = userEvent.setup();
    environments[RETURNS.id] = [
      {
        id: "env-returns-1",
        name: "Returns line",
        status: "completed",
        epoch_pickable: true,
        created_at: "2026-11-01T10:00:00Z",
        last_run: {
          test_execution_id: "exec-running-3",
          run_test_id: "rt-returns-1",
          run_number: 3,
          status: "running",
        } as unknown as ReturnType<typeof run>,
      },
    ];
    fallbackExecutions.byRunTest["rt-returns-1"] = [
      { id: "exec-running-3", status: "running", run_number: 3 },
      { id: "exec-failed-2", status: "failed", run_number: 2 },
      { id: "exec-completed-1", status: "completed", run_number: 1 },
    ];
    fixtureLaunchOptions("exec-failed-2");

    show(RETURNS);

    await waitFor(() =>
      expect(screen.getByRole("button", { name: /run epoch/i })).toBeEnabled(),
    );
    expect(optionsAskedFor()).toContain("exec-failed-2");
    expect(optionsAskedFor()).not.toContain("exec-running-3");
    expect(optionsAskedFor()).not.toContain("exec-completed-1");
    await user.click(screen.getByRole("button", { name: /run epoch/i }));
    await waitFor(() => expect(navigate).toHaveBeenCalled());
  });

  it.each(["failed", "cancelled"] as const)(
    "uses last_run directly without falling back when last_run status is %s",
    async (status) => {
      const user = userEvent.setup();
      environments[RETURNS.id] = [
        {
          id: "env-returns-1",
          name: "Returns line",
          status: "completed",
          epoch_pickable: true,
          created_at: "2026-11-01T10:00:00Z",
          last_run: {
            test_execution_id: `exec-${status}-2`,
            run_test_id: "rt-returns-1",
            run_number: 2,
            status,
          } as unknown as ReturnType<typeof run>,
        },
      ];
      fallbackExecutions.byRunTest["rt-returns-1"] = [
        { id: `exec-${status}-2`, status, run_number: 2 },
        { id: "exec-older-1", status: "completed", run_number: 1 },
      ];
      fixtureLaunchOptions(`exec-${status}-2`);

      show(RETURNS);

      await waitFor(() =>
        expect(screen.getByRole("button", { name: /run epoch/i })).toBeEnabled(),
      );
      expect(optionsAskedFor()).toContain(`exec-${status}-2`);
      expect(optionsAskedFor()).not.toContain("exec-older-1");
      await user.click(screen.getByRole("button", { name: /run epoch/i }));
      await waitFor(() => expect(navigate).toHaveBeenCalled());
    },
  );
});
