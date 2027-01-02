import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { render } from "src/utils/test-utils";
import { STALE_BUILD_TOOLTIP } from "../myEnvironments.constants";

const navigate = vi.fn();

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return { ...actual, useNavigate: () => navigate };
});

vi.mock("src/api/agents/connectedAgents", () => ({
  useConnectedAgents: () => ({ data: { items: [], total: 0 } }),
}));

vi.mock("src/api/simulate-environments/harnessEnvironments", () => ({
  listHarnessEnvironments: vi.fn(),
  deleteHarnessEnvironment: vi.fn(),
}));

const { listHarnessEnvironments, deleteHarnessEnvironment } = await import(
  "src/api/simulate-environments/harnessEnvironments"
);
const { default: MyEnvironmentsTab } = await import("../MyEnvironmentsTab");
const { buildEnvironmentColumns } = await import(
  "../components/environmentTableColumns"
);

// A small harness-environments page: the four pill states, two voice rows and
// two chat rows, with a real description on the first row.
const HARNESS_ENVS = {
  count: 4,
  next: null,
  previous: null,
  total_pages: 1,
  current_page: 1,
  results: [
    {
      id: "job-support",
      name: "Customer Support Line",
      description: "Handles inbound billing calls",
      domain: "Logistics",
      source_kind: "provider",
      agent_type: "voice",
      status: "completed",
      stage: "completed",
      scenario_count: 8,
      sub_goals_count: 12,
      tools_count: 3,
      runs_count: 1,
      last_updated: "2026-09-15T09:00:00Z",
      created_at: "2026-09-10T09:00:00Z",
    },
    {
      id: "job-billing",
      name: "Billing Chat Agent",
      description: null,
      source_kind: "github",
      agent_type: "chat",
      status: "running",
      stage: "running",
      scenario_count: 0,
      tools_count: null,
      last_updated: "2026-09-15T11:59:50Z",
      created_at: "2026-09-14T09:00:00Z",
    },
    {
      id: "job-triage",
      name: "Repo Triage Bot",
      description: null,
      source_kind: "github",
      agent_type: "chat",
      status: "building",
      stage: "queued",
      scenario_count: 0,
      tools_count: null,
      last_updated: "2026-09-14T12:00:00Z",
      created_at: "2026-09-14T10:00:00Z",
    },
    {
      id: "job-airline",
      name: "Airline Rebooking",
      description: null,
      source_kind: "provider",
      agent_type: "voice",
      status: "failed",
      stage: "failed",
      scenario_count: 0,
      tools_count: null,
      last_updated: "2026-08-01T12:00:00Z",
      created_at: "2026-07-01T09:00:00Z",
    },
  ],
};

// `queries` adds query defaults, e.g. a staleTime like the app's own.
const renderTab = ({ queries } = {}) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, ...queries } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MyEnvironmentsTab />
    </QueryClientProvider>,
  );
};

const rowFor = (name) => screen.getByText(name).closest('[role="row"]');

const openMenu = async (user, name) => {
  await user.click(
    within(rowFor(name)).getByRole("button", { name: "Row actions" }),
  );
};

describe("MyEnvironmentsTable", () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-09-15T12:00:00Z"));
    navigate.mockReset();
    listHarnessEnvironments.mockReset();
    listHarnessEnvironments.mockResolvedValue(HARNESS_ENVS);
    deleteHarnessEnvironment.mockReset();
    deleteHarnessEnvironment.mockResolvedValue(undefined);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("maps every harness job to a row with a relative updated time", async () => {
    renderTab();

    expect(
      await screen.findByText("Customer Support Line"),
    ).toBeInTheDocument();
    ["Billing Chat Agent", "Repo Triage Bot", "Airline Rebooking"].forEach(
      (name) => expect(screen.getByText(name)).toBeInTheDocument(),
    );

    expect(
      within(rowFor("Customer Support Line")).getByText("3 hours ago"),
    ).toBeInTheDocument();
    expect(
      within(rowFor("Billing Chat Agent")).getByText("just now"),
    ).toBeInTheDocument();
    expect(
      within(rowFor("Airline Rebooking")).getByText("1 month ago"),
    ).toBeInTheDocument();
  });

  it("maps each stage to its status pill", async () => {
    renderTab();
    await screen.findByText("Customer Support Line");

    ["Ready", "Running", "Building", "Failed"].forEach((label) =>
      expect(screen.getByText(label)).toBeInTheDocument(),
    );
  });

  it("shows a design's own states and keeps the fallback for an unknown status", async () => {
    const [base] = HARNESS_ENVS.results;
    listHarnessEnvironments.mockResolvedValue({
      ...HARNESS_ENVS,
      count: 3,
      results: [
        {
          ...base,
          id: "d1",
          name: "Drafting",
          status: "designing",
          stage: "acquiring_source",
        },
        {
          ...base,
          id: "d2",
          name: "Proposed",
          status: "awaiting_approval",
          stage: "acquiring_source",
        },
        {
          ...base,
          id: "d3",
          name: "Unknown",
          status: "paused",
          stage: "acquiring_source",
        },
      ],
    });
    renderTab();
    await screen.findByText("Drafting");
    expect(
      within(rowFor("Drafting")).getByText("Designing"),
    ).toBeInTheDocument();
    expect(
      within(rowFor("Proposed")).getByText("Awaiting approval"),
    ).toBeInTheDocument();
    expect(within(rowFor("Unknown")).getAllByText("Not run yet")).toHaveLength(
      2,
    );
  });

  it("shows Reading sources, Applying changes, Source failed, and Needs review in the status column (never Awaiting approval)", async () => {
    const [base] = HARNESS_ENVS.results;
    listHarnessEnvironments.mockResolvedValue({
      ...HARNESS_ENVS,
      count: 4,
      results: [
        {
          ...base,
          id: "s1",
          name: "Reading Policy Env",
          status: "reading_sources",
          stage: "reading_sources",
        },
        {
          ...base,
          id: "s1b",
          name: "Applying Policy Env",
          status: "applying_sources",
          stage: "applying_sources",
        },
        {
          ...base,
          id: "s2",
          name: "Failed Policy Env",
          status: "source_failed",
          stage: "source_read_failed",
        },
        {
          ...base,
          id: "s3",
          name: "Repair Policy Env",
          status: "needs_review",
          stage: "source_needs_repair",
        },
      ],
    });
    renderTab();
    await screen.findByText("Reading Policy Env");
    expect(
      within(rowFor("Reading Policy Env")).getByText("Reading sources"),
    ).toBeInTheDocument();
    expect(
      within(rowFor("Applying Policy Env")).getByText("Applying changes"),
    ).toBeInTheDocument();
    expect(
      within(rowFor("Failed Policy Env")).getByText("Source failed"),
    ).toBeInTheDocument();
    expect(
      within(rowFor("Repair Policy Env")).getByText("Needs review"),
    ).toBeInTheDocument();
    expect(screen.queryByText("Awaiting approval")).toBeNull();
  });

  it("maps connectors to voice / chat agent-type cells", async () => {
    renderTab();
    await screen.findByText("Customer Support Line");

    // livekit + vapi → Voice; http + none detected → Chat.
    expect(screen.getAllByText("Voice")).toHaveLength(2);
    expect(screen.getAllByText("Chat")).toHaveLength(2);
  });

  it("renders every column from the real §1 list contract, no dummy headers", async () => {
    renderTab();
    await screen.findByText("Customer Support Line");

    // Every column now maps to a real §1 field, so no "Dummy" header pill remains.
    expect(screen.queryByText("Dummy")).toBeNull();

    const row = within(rowFor("Customer Support Line"));
    // Real description, sub-goals count and run state for the first row. The
    // Domain column is gone: §1 sends `domain` verbatim from the submitter's
    // metadata and it is null for nearly every environment.
    expect(row.queryByText("Handles inbound billing calls")).toBeNull();
    expect(screen.queryByText("Domain")).toBeNull();
    expect(row.queryByText("Logistics")).toBeNull();
    expect(row.getByText("12")).toBeInTheDocument();
    // runs_count 1 → the Runs column shows the number.
    expect(row.getByText("1")).toBeInTheDocument();
  });

  it("renders dashes and the never-run state when the §1 additions are absent", async () => {
    renderTab();
    await screen.findByText("Repo Triage Bot");

    // A row the backend has not authored these fields for: domain and sub-goals
    // fall back to a dash, and a null runs_count reads as a dash too.
    const row = within(rowFor("Repo Triage Bot"));
    expect(row.getAllByText("-").length).toBeGreaterThan(0);
    expect(row.getByText("Not run yet")).toBeInTheDocument();
  });

  it("reads an environment whose last run has no rate yet as run, not Not run yet", async () => {
    listHarnessEnvironments.mockResolvedValue({
      ...HARNESS_ENVS,
      results: HARNESS_ENVS.results.map((env) =>
        env.id === "job-billing"
          ? { ...env, last_run: { run_number: 2, pass_rate: null } }
          : env,
      ),
    });
    renderTab();
    await screen.findByText("Billing Chat Agent");

    expect(
      within(rowFor("Repo Triage Bot")).getByText("Not run yet"),
    ).toBeInTheDocument();
    const billing = within(rowFor("Billing Chat Agent"));
    expect(billing.getAllByText("-").length).toBeGreaterThan(0);
    expect(billing.queryByText("Not run yet")).toBeNull();
  });

  it("shows the inline build catalog when the environments list resolves empty", async () => {
    listHarnessEnvironments.mockResolvedValueOnce({ results: [] });
    renderTab();

    expect(
      await screen.findByText("Build your first environment"),
    ).toBeInTheDocument();
    expect(screen.queryByText("Dummy")).toBeNull();
  });

  it("offers Open + Re-run + Delete on a completed environment that has run", async () => {
    const user = userEvent.setup();
    renderTab();
    await screen.findByText("Customer Support Line", {}, { timeout: 3000 });

    await openMenu(user, "Customer Support Line");

    const menu = screen.getByRole("menu");
    expect(within(menu).getAllByRole("menuitem")).toHaveLength(3);
    expect(within(menu).getByText("Open")).toBeInTheDocument();
    // §1 runs_count 1 means this environment has run, so the run action reads
    // "Re-run simulation" (RowActionsMenu switches on runsTotal > 0).
    expect(
      within(menu).getByRole("menuitem", { name: /Re-run simulation/ }),
    ).toBeInTheDocument();
    expect(within(menu).getByText("Delete")).toBeInTheDocument();

    await user.click(within(menu).getByText("Open"));
    expect(navigate).toHaveBeenCalledWith(
      "/dashboard/simulate/environments/job-support",
    );
  });

  it("opens scenario selection before starting another simulation", async () => {
    const user = userEvent.setup();
    renderTab();
    await screen.findByText("Customer Support Line");

    await openMenu(user, "Customer Support Line");
    await user.click(
      within(screen.getByRole("menu")).getByText("Re-run simulation"),
    );

    expect(navigate).toHaveBeenCalledWith(
      "/dashboard/simulate/environments/job-support?tab=scenarios",
    );
  });

  it("disables the run action while the environment is building", async () => {
    const user = userEvent.setup();
    renderTab();
    await screen.findByText("Repo Triage Bot");

    await openMenu(user, "Repo Triage Bot");

    expect(
      within(screen.getByRole("menu"))
        .getByText("Run simulation")
        .closest('[role="menuitem"]'),
    ).toHaveAttribute("aria-disabled", "true");
  });

  it("drives server pagination: shows the server total and fetches the next page", async () => {
    // A total larger than one page: only the first page of rows comes back, but
    // the pager is driven by the server count.
    listHarnessEnvironments.mockResolvedValue({
      ...HARNESS_ENVS,
      count: 30,
      total_pages: 2,
    });
    const user = userEvent.setup();
    renderTab();
    await screen.findByText("Customer Support Line");

    // The footer reflects the server total, not the four rows on screen.
    expect(screen.getByText(/1–25 of 30/)).toBeInTheDocument();
    expect(listHarnessEnvironments).toHaveBeenCalledWith(
      {
        page: 1,
        limit: 25,
      },
      { signal: expect.any(AbortSignal) },
    );

    // The next chevron is the last button in the tab; clicking it asks the
    // backend for the second page.
    const buttons = screen.getAllByRole("button");
    await user.click(buttons[buttons.length - 1]);

    await waitFor(() =>
      expect(listHarnessEnvironments).toHaveBeenCalledWith(
        {
          page: 2,
          limit: 25,
        },
        { signal: expect.any(AbortSignal) },
      ),
    );
  });

  it("shows the skeleton, not the old page's rows, while the next page loads", async () => {
    listHarnessEnvironments.mockImplementation(({ page }) =>
      page === 1
        ? Promise.resolve({ ...HARNESS_ENVS, count: 30, total_pages: 2 })
        : new Promise(() => {}),
    );
    const user = userEvent.setup();
    renderTab();
    await screen.findByText("Customer Support Line");

    await user.click(screen.getByRole("button", { name: "Next page" }));

    await waitFor(() =>
      expect(screen.queryByText("Customer Support Line")).toBeNull(),
    );
    expect(screen.getByText("26–30 of 30")).toBeInTheDocument();
  });

  it("removes the environment after confirming delete", async () => {
    const user = userEvent.setup();
    renderTab();
    await screen.findByText("Customer Support Line");

    await openMenu(user, "Customer Support Line");
    await user.click(within(screen.getByRole("menu")).getByText("Delete"));

    const dialog = screen.getByRole("dialog");
    expect(within(dialog).getByText("Delete environment?")).toBeInTheDocument();
    expect(
      within(dialog).getByText("Customer Support Line"),
    ).toBeInTheDocument();

    // Delete invalidates the list, so the refetched page no longer carries the
    // removed row.
    deleteHarnessEnvironment.mockResolvedValueOnce(undefined);
    listHarnessEnvironments.mockResolvedValue({
      ...HARNESS_ENVS,
      count: 3,
      results: HARNESS_ENVS.results.filter((r) => r.id !== "job-support"),
    });

    await user.click(within(dialog).getByRole("button", { name: "Delete" }));

    expect(deleteHarnessEnvironment).toHaveBeenCalledWith("job-support");
    await waitFor(() =>
      expect(screen.queryByText("Customer Support Line")).toBeNull(),
    );
    ["Billing Chat Agent", "Repo Triage Bot", "Airline Rebooking"].forEach(
      (name) => expect(screen.getByText(name)).toBeInTheDocument(),
    );
  });

  it.each(["a 404", "a smaller count"])(
    "refetches the previous page when deleting the last row leaves the current page with %s",
    async (response) => {
      let environments = Array.from({ length: 26 }, (_, i) => ({
        ...HARNESS_ENVS.results[0],
        id: `env-${i + 1}`,
        name: `Environment ${i + 1}`,
      }));
      listHarnessEnvironments.mockImplementation(({ page, limit }) => {
        const start = (page - 1) * limit;
        if (start >= environments.length && response === "a 404") {
          return Promise.reject({ statusCode: 404, detail: "Invalid page." });
        }
        return Promise.resolve({
          count: environments.length,
          results: environments.slice(start, start + limit),
        });
      });
      deleteHarnessEnvironment.mockImplementation(async (id) => {
        environments = environments.filter((env) => env.id !== id);
      });

      const user = userEvent.setup();
      renderTab();
      await screen.findByText("1–25 of 26");
      await user.click(screen.getByRole("button", { name: "Next page" }));
      await screen.findByText("Environment 26");
      await openMenu(user, "Environment 26");
      await user.click(within(screen.getByRole("menu")).getByText("Delete"));
      listHarnessEnvironments.mockClear();
      await user.click(
        within(screen.getByRole("dialog")).getByRole("button", {
          name: "Delete",
        }),
      );

      await screen.findByText("1–25 of 25");
      expect(deleteHarnessEnvironment).toHaveBeenCalledWith("env-26");
      expect(listHarnessEnvironments).toHaveBeenCalledWith(
        {
          page: 1,
          limit: 25,
        },
        { signal: expect.any(AbortSignal) },
      );
      expect(screen.getByText("Environment 1")).toBeInTheDocument();
      expect(screen.queryByText("Environment 26")).not.toBeInTheDocument();
    },
  );

  it.each(["a 404", "a smaller count"])(
    "refetches a still-fresh previous page when someone else's delete leaves the next page with %s",
    async (response) => {
      let environments = Array.from({ length: 26 }, (_, i) => ({
        ...HARNESS_ENVS.results[0],
        id: `env-${i + 1}`,
        name: `Environment ${i + 1}`,
      }));
      listHarnessEnvironments.mockImplementation(({ page, limit }) => {
        const start = (page - 1) * limit;
        if (start >= environments.length && response === "a 404") {
          return Promise.reject({ statusCode: 404, detail: "Invalid page." });
        }
        return Promise.resolve({
          count: environments.length,
          results: environments.slice(start, start + limit),
        });
      });

      const user = userEvent.setup();
      // Page one stays fresh in the cache for the whole test, as it can within
      // the app's staleTime, so only an invalidation makes it refetch.
      renderTab({ queries: { staleTime: Infinity } });
      await screen.findByText("1–25 of 26");
      expect(screen.getByText("Environment 5")).toBeInTheDocument();

      // Another user deletes a row on page one; this tab runs no mutation.
      environments = environments.filter((env) => env.id !== "env-5");
      listHarnessEnvironments.mockClear();
      await user.click(screen.getByRole("button", { name: "Next page" }));

      await screen.findByText("1–25 of 25");
      expect(deleteHarnessEnvironment).not.toHaveBeenCalled();
      expect(listHarnessEnvironments).toHaveBeenCalledWith(
        {
          page: 2,
          limit: 25,
        },
        { signal: expect.any(AbortSignal) },
      );
      expect(listHarnessEnvironments).toHaveBeenLastCalledWith(
        {
          page: 1,
          limit: 25,
        },
        { signal: expect.any(AbortSignal) },
      );
      expect(screen.queryByText("Environment 5")).not.toBeInTheDocument();
      expect(screen.getByText("Environment 26")).toBeInTheDocument();
    },
  );

  it("keeps the environment when delete is cancelled", async () => {
    const user = userEvent.setup();
    renderTab();
    await screen.findByText("Customer Support Line");

    await openMenu(user, "Customer Support Line");
    await user.click(within(screen.getByRole("menu")).getByText("Delete"));

    await user.click(
      within(screen.getByRole("dialog")).getByRole("button", {
        name: "Cancel",
      }),
    );

    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.getByText("Customer Support Line")).toBeInTheDocument();
  });

  it("navigates to the detail route on row click", async () => {
    const user = userEvent.setup();
    renderTab();
    await screen.findByText("Customer Support Line");

    await user.click(screen.getByText("Customer Support Line"));

    expect(navigate).toHaveBeenCalledWith(
      "/dashboard/simulate/environments/job-support",
    );
  });

  it("shows the design's columns in order", async () => {
    renderTab();
    await screen.findByText("Customer Support Line");
    const headers = screen
      .getAllByRole("columnheader")
      .map((h) => h.textContent.trim())
      .filter(Boolean);
    expect(headers).toEqual([
      "Name",
      "Status",
      "Agent type",
      "Agent",
      "Last run",
      "Scenarios",
      "Sub-goals",
      "Runs",
      "Updated",
    ]);
  });

  it("puts no Run button on a row", async () => {
    renderTab();
    await screen.findByText("Customer Support Line");
    expect(
      within(rowFor("Customer Support Line")).queryByRole("button", {
        name: /^Run/,
      }),
    ).toBeNull();
  });

  it("keeps the Name column wide enough to read a name beside its version chip", () => {
    const name = buildEnvironmentColumns({}).find((c) => c.id === "name");
    expect(name.minSize).toBeGreaterThanOrEqual(280);
  });

  it("offers no column sorting, since the list API always returns newest first", () => {
    const sortable = buildEnvironmentColumns({}).filter(
      (c) => c.enableSorting !== false,
    );
    expect(sortable.map((c) => c.id)).toEqual([]);
  });

  it("shows Failed with stale-build tooltip for stale runtime build rows while keeping queued and retried-read rows active", async () => {
    const [base] = HARNESS_ENVS.results;
    listHarnessEnvironments.mockResolvedValue({
      ...HARNESS_ENVS,
      count: 3,
      results: [
        {
          ...base,
          id: "job-stale",
          name: "Stuck Build Env",
          status: "building",
          stage: "generating_environment",
          last_updated: "2026-09-13T09:00:00Z",
        },
        {
          ...base,
          id: "job-requeued",
          name: "Requeued Build Env",
          status: "building",
          stage: "queued",
          last_updated: "2026-09-13T09:00:00Z",
        },
        {
          ...base,
          id: "job-retried-read",
          name: "Retried Read Env",
          status: "reading",
          stage: "understanding_agent",
          last_updated: "2026-09-13T09:00:00Z",
        },
      ],
    });
    renderTab();
    await screen.findByText("Stuck Build Env");

    const failedBadge = within(rowFor("Stuck Build Env")).getByText("Failed");
    expect(failedBadge).toBeInTheDocument();
    fireEvent.mouseOver(failedBadge);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      STALE_BUILD_TOOLTIP,
    );

    expect(
      within(rowFor("Requeued Build Env")).getByText("Building"),
    ).toBeInTheDocument();
    expect(
      within(rowFor("Retried Read Env")).getByText("Reading the agent"),
    ).toBeInTheDocument();
  });
});
