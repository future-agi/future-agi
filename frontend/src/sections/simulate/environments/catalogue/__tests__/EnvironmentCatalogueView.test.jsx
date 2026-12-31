import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render as baseRender,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";

const axiosGet = vi.hoisted(() => vi.fn());
const axiosPost = vi.hoisted(() => vi.fn());
const enqueueSnackbar = vi.hoisted(() => vi.fn());

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: (...args) => enqueueSnackbar(...args),
}));

vi.mock("src/auth/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({ role: "Member" }),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => axiosGet(...args),
    post: (...args) => axiosPost(...args),
  },
}));

vi.mock("src/api/agents/connectedAgents", () => ({
  useConnectedAgents: () => ({
    data: { items: [], total: 0 },
    isLoading: false,
  }),
}));

vi.mock("src/api/simulate-environments/harnessEnvironments", () => ({
  listHarnessEnvironments: vi.fn().mockResolvedValue({
    count: 1,
    next: null,
    previous: null,
    total_pages: 1,
    current_page: 1,
    results: [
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
        last_updated: "2026-09-15T11:00:00Z",
        created_at: "2026-09-14T09:00:00Z",
      },
    ],
  }),
  deleteHarnessEnvironment: vi.fn(),
}));

vi.mock("src/api/integrations", () => ({
  useGitHubConnection: () => ({ data: null, isLoading: false }),
  useGitHubInstallRequest: () => ({ data: null }),
  useSourceRepositories: () => ({ data: [] }),
  useSourceBranches: () => ({ data: [] }),
}));

vi.mock("../../buildDrawer/starts/ReadyEnvironmentPanel", () => ({
  default: ({ item }) => (
    <div data-testid="ready-panel-stub">
      {`${item.world.name} on ${item.initialTab}`}
    </div>
  ),
}));

const { default: EnvironmentsHome } = await import("../../EnvironmentsHome");
const { default: EnvironmentCatalogueView } = await import(
  "../EnvironmentCatalogueView"
);
const { resolveCataloguePollInterval } = await import("../catalogueParams");

const makeRelease = (id, name, title, scenarioCount = 100) => ({
  id,
  digest: "sha256:" + "ab".repeat(32),
  name,
  system: true,
  tools: [
    { name: "get_record", description: "Read a record", mutates_state: false },
  ],
  policy: { parameters: [], agent_rules: [] },
  suites: [
    { id: `suite-${id}`, name: `${name}_base`, scenario_count: scenarioCount },
  ],
  catalogue: {
    title,
    summary: `${title} summary.`,
    channel: "chat",
    records: { items: 40 },
    apps: [],
    example_requests: ["Help me with my request."],
  },
});

const RETAIL_RELEASE = makeRelease(
  "rel-retail",
  "retail",
  "Retail Order Desk",
  220,
);
const TAU_RELEASE = makeRelease(
  "rel-tau-retail",
  "tau_bench_retail",
  "τ-bench · Retail",
  40,
);
const FLIGHT_RELEASE = makeRelease(
  "rel-flight-desk",
  "flight_change_desk",
  "Flight Change Desk",
  220,
);

const SEED_ENTRIES = [
  {
    id: "e1",
    entry_key: "release:rel-retail",
    name: "Retail Order Desk",
    tagline: "Online store returns, exchanges and refunds.",
    description: "Online store returns, exchanges and refunds.",
    source_kind: "futureagi",
    source_label: "Future AGI",
    source_host: "Future AGI",
    source_url: null,
    agent_type: "chat",
    agent_type_label: "Chat",
    task_type: "customer_support",
    task_type_label: "Customer support",
    category: "retail",
    category_label: "Retail",
    license_spdx: "Apache-2.0",
    license_notice: "Retail Order Desk is distributed under Apache-2.0.",
    support_status: "ready_to_run",
    support_label: "Ready to run",
    support_note: "",
    can_run: true,
    tasks_count: 220,
    splits: ["train", "validation", "test"],
    split_counts: { train: 140, validation: 40, test: 40 },
    rl_access: "rl_ready",
    rl_access_label: "RL ready",
    release_version: "1.2.0",
    release_status: "locked",
    release_status_label: "Locked release",
    usage_count: 140,
    interest_count: 0,
    user_requested: false,
    is_user_added: false,
    system: true,
    created_at: "2026-09-01T00:00:00Z",
    release: RETAIL_RELEASE,
  },
  {
    id: "e2",
    entry_key: "public_benchmark:tau_bench_retail",
    name: "τ-bench · Retail",
    tagline:
      "Help a retail customer change, return or cancel orders under store policy.",
    description: "Public retail customer-service benchmark.",
    source_kind: "public_benchmark",
    source_label: "Public benchmark",
    source_host: "τ-bench",
    source_url: "https://github.com/sierra-research/tau-bench",
    agent_type: "chat",
    agent_type_label: "Chat",
    task_type: "transactions_billing",
    task_type_label: "Transactions & billing",
    category: "retail",
    category_label: "Retail",
    license_spdx: "MIT",
    license_notice: "",
    support_status: "ready_to_run",
    support_label: "Ready to run",
    support_note: "",
    can_run: true,
    tasks_count: 40,
    splits: ["train", "test"],
    split_counts: { train: 30, test: 10 },
    rl_access: "rl_ready",
    rl_access_label: "RL ready",
    release_version: "tau-1.0-retail-40",
    release_status: "locked",
    release_status_label: "Locked release",
    usage_count: 95,
    interest_count: 0,
    user_requested: false,
    is_user_added: false,
    system: true,
    created_at: "2026-09-10T00:00:00Z",
    release: TAU_RELEASE,
  },
  {
    id: "e3",
    entry_key: "public_benchmark:terminal_bench",
    name: "Terminal-Bench",
    tagline: "Containerized shell and debugging tasks.",
    description: "Containerized shell and debugging tasks.",
    source_kind: "public_benchmark",
    source_label: "Public benchmark",
    source_host: "Terminal-Bench",
    source_url: "https://github.com/laude-institute/terminal-bench",
    agent_type: "coding",
    agent_type_label: "Coding",
    task_type: "coding_terminal",
    task_type_label: "Coding & terminal",
    category: "software",
    category_label: "Software",
    license_spdx: "Apache-2.0",
    license_notice: "Terminal-Bench tasks are licensed under Apache-2.0.",
    support_status: "checks_pending",
    support_label: "Checks pending",
    support_note: "Adapter checks are currently running.",
    can_run: false,
    tasks_count: 80,
    splits: ["test"],
    split_counts: { test: 80 },
    rl_access: "not_runnable",
    rl_access_label: "Not runnable",
    release_version: "0.3.0",
    release_status: "preview",
    release_status_label: "Preview",
    usage_count: 30,
    interest_count: 4,
    user_requested: false,
    is_user_added: false,
    system: true,
    created_at: "2026-09-15T00:00:00Z",
    release: {
      ...FLIGHT_RELEASE,
      id: "rel-terminal",
      name: "terminal_bench",
      catalogue: {
        title: "Terminal-Bench",
        summary: "Finish a task in a Linux terminal, checked by its own tests.",
        channel: "chat",
        records: {},
        apps: [],
        example_requests: [],
      },
    },
  },
  {
    id: "e4",
    entry_key: "open_environments:flight_change_desk",
    name: "Flight Change Desk",
    tagline: "Change or cancel a booked flight under fare rules.",
    description: "An airline's change desk hosted on OpenReward.",
    source_kind: "open_environments",
    source_label: "Open environments",
    source_host: "OpenReward",
    source_url: "https://openreward.ai/environments/flight-change-desk",
    agent_type: "chat",
    agent_type_label: "Chat",
    task_type: "customer_support",
    task_type_label: "Customer support",
    category: "travel",
    category_label: "Travel",
    license_spdx: null,
    license_notice: "",
    support_status: "ready_to_run",
    support_label: "Ready to run",
    support_note: "Tested OpenReward adapter ready to run here.",
    can_run: true,
    tasks_count: 220,
    splits: ["train", "validation", "test"],
    split_counts: { train: 160, validation: 20, test: 40 },
    rl_access: "rl_ready",
    rl_access_label: "RL ready",
    release_version: "1.4.0",
    release_status: "locked",
    release_status_label: "Locked release",
    usage_count: 60,
    interest_count: 0,
    user_requested: false,
    is_user_added: false,
    system: true,
    created_at: "2026-09-18T00:00:00Z",
    release: FLIGHT_RELEASE,
  },
  {
    id: "e5",
    entry_key: "ext:github/example-org/warehouse-returns",
    name: "Warehouse Returns",
    tagline: "Receive a return, inspect it and restock or write it off.",
    description: "A warehouse returns bench published in a public GitHub repo.",
    source_kind: "open_environments",
    source_label: "Open environments",
    source_host: "GitHub",
    source_url: "https://github.com/example-org/warehouse-returns",
    agent_type: "chat",
    agent_type_label: "Chat",
    task_type: "operations_logistics",
    task_type_label: "Operations & logistics",
    category: "logistics",
    category_label: "Logistics",
    license_spdx: null,
    license_notice: "",
    support_status: "discovered_unsupported",
    support_label: "Discovered · Unsupported",
    support_note:
      "Found in a public repository. It has no splits or tested adapter, so it can't run here.",
    can_run: false,
    tasks_count: null,
    splits: [],
    split_counts: {},
    rl_access: "not_runnable",
    rl_access_label: "Not runnable",
    release_version: null,
    release_status: "unreleased",
    release_status_label: "Unreleased",
    usage_count: 0,
    interest_count: 2,
    user_requested: false,
    is_user_added: false,
    system: false,
    created_at: "2026-09-20T00:00:00Z",
    release: null,
  },
];

let backendEntries;

const buildFacets = (entries) => {
  const countBy = (getItems) => {
    const map = new Map();
    entries.forEach((entry) => {
      getItems(entry).forEach(({ value, label }) => {
        if (!value) return;
        const prev = map.get(value) || { value, label, count: 0 };
        prev.count += 1;
        map.set(value, prev);
      });
    });
    return [...map.values()];
  };
  return {
    agent_type: countBy((e) =>
      e.agent_type ? [{ value: e.agent_type, label: e.agent_type_label }] : [],
    ),
    task_type: countBy((e) =>
      e.task_type ? [{ value: e.task_type, label: e.task_type_label }] : [],
    ),
    category: countBy((e) =>
      e.category ? [{ value: e.category, label: e.category_label }] : [],
    ),
    support: countBy((e) => [
      { value: e.support_status, label: e.support_label },
    ]),
    split: countBy((e) =>
      (e.splits || []).map((s) => ({
        value: s,
        label: s[0].toUpperCase() + s.slice(1),
      })),
    ),
    source: countBy((e) => [{ value: e.source_kind, label: e.source_label }]),
    release: countBy((e) => [
      { value: e.release_status, label: e.release_status_label },
    ]),
  };
};

const filterEntries = (entries, params = {}) => {
  const q = (params.q || "").trim().toLowerCase();
  return entries.filter((e) => {
    if (q && !`${e.name} ${e.tagline || ""}`.toLowerCase().includes(q))
      return false;
    if (params.agent_type && e.agent_type !== params.agent_type) return false;
    if (params.task_type && e.task_type !== params.task_type) return false;
    if (params.category && e.category !== params.category) return false;
    if (params.support && e.support_status !== params.support) return false;
    if (params.split && !(e.splits || []).includes(params.split)) return false;
    if (params.source && e.source_kind !== params.source) return false;
    if (params.release && e.release_status !== params.release) return false;
    return true;
  });
};

const findCardByKey = async (entryKey) => {
  await waitFor(() => {
    expect(
      document.querySelector(`li[data-entry-key="${entryKey}"]`),
    ).not.toBeNull();
  });
  return document.querySelector(`li[data-entry-key="${entryKey}"]`);
};

const renderWithQuery = (
  ui,
  route = "/dashboard/simulate/environments?view=worlds",
) => {
  window.history.pushState({}, "", route);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  client.setQueryData(["agents", "connect", "availability"], {
    reading_enabled: true,
  });
  return baseRender(
    <QueryClientProvider client={client}>{ui}</QueryClientProvider>,
  );
};

beforeEach(() => {
  backendEntries = SEED_ENTRIES.map((e) => ({ ...e }));
  axiosGet.mockReset();
  axiosPost.mockReset();
  enqueueSnackbar.mockReset();

  axiosGet.mockImplementation((url, config = {}) => {
    if (url.includes("/simulate/api/harness-releases/catalogue/")) {
      const filtered = filterEntries(backendEntries, config.params || {});
      return Promise.resolve({
        data: {
          results: filtered,
          total: backendEntries.length,
          filtered_total: filtered.length,
          facets: buildFacets(backendEntries),
        },
      });
    }
    if (url.includes("/simulate/api/harness-releases/")) {
      return Promise.resolve({ data: { results: [RETAIL_RELEASE] } });
    }
    return Promise.resolve({ data: {} });
  });

  axiosPost.mockImplementation((url, payload) => {
    if (url.includes("/simulate/api/harness-releases/catalogue/interest/")) {
      const target = backendEntries.find(
        (e) => e.entry_key === payload.entry_key,
      );
      if (target && !target.user_requested) {
        target.user_requested = true;
        target.interest_count += 1;
      }
      return Promise.resolve({
        data: {
          entry_key: payload.entry_key,
          requested: true,
          interest_count: target ? target.interest_count : 1,
        },
      });
    }
    if (
      url.includes(
        "/simulate/api/harness-releases/catalogue/open-environments/",
      )
    ) {
      const added = {
        id: "e-added",
        entry_key: "ext:github/example-org/sample-env",
        name: "example-org/sample-env",
        tagline: "",
        description: "",
        source_kind: "open_environments",
        source_label: "Open environments",
        source_host: "GitHub",
        source_url: payload.url,
        agent_type: null,
        agent_type_label: null,
        task_type: null,
        task_type_label: null,
        category: null,
        category_label: null,
        license_spdx: null,
        license_notice: "",
        support_status: "discovered_unsupported",
        support_label: "Discovered · Unsupported",
        support_note:
          "Added by link. We haven't read or tested an adapter for it yet, so it can't run here.",
        can_run: false,
        tasks_count: null,
        splits: [],
        split_counts: {},
        rl_access: "not_runnable",
        rl_access_label: "Not runnable",
        release_version: null,
        release_status: "unreleased",
        release_status_label: "Unreleased",
        usage_count: 0,
        interest_count: 0,
        user_requested: false,
        is_user_added: true,
        system: false,
        created_at: "2026-12-03T00:00:00Z",
        release: null,
      };
      backendEntries = [added, ...backendEntries];
      return Promise.resolve({ data: { entry: added, created: true } });
    }
    return Promise.resolve({ data: {} });
  });
});

describe("T29 Environment Catalogue", () => {
  it("opens from EnvironmentsHome inside the 960px SideDrawer via Build environment -> Browse all, goes back to build, and closes cleanly", async () => {
    renderWithQuery(
      <EnvironmentsHome />,
      "/dashboard/simulate/environments?keep=1",
    );

    fireEvent.click(
      await screen.findByRole("button", { name: "Build environment" }),
    );
    fireEvent.click(await screen.findByRole("button", { name: "Browse all" }));

    expect(
      await screen.findByRole("heading", { name: "Catalogue" }),
    ).toBeInTheDocument();
    const catalogueSurface = document.querySelector(
      '.MuiDrawer-paper [data-catalogue-surface="drawer"]',
    );
    expect(catalogueSurface).not.toBeNull();
    // EnvironmentsHome stays mounted behind the right-hand SideDrawer.
    expect(
      screen.getByRole("tab", { name: /^My environments/, hidden: true }),
    ).toBeInTheDocument();
    expect(window.location.search).toContain("view=worlds");
    expect(window.location.search).toContain("from=build");
    expect(window.location.search).toContain("keep=1");

    // Back arrow returns to Build environment inside the same drawer.
    fireEvent.click(
      screen.getByRole("button", { name: "Back to build environment" }),
    );
    expect(await screen.findByText("Connect your agent")).toBeInTheDocument();
    expect(window.location.search).not.toContain("view=worlds");
    expect(window.location.search).toContain("build=");
    expect(window.location.search).toContain("keep=1");

    // Re-enter Catalogue and click X Close to return cleanly to EnvironmentsHome.
    fireEvent.click(await screen.findByRole("button", { name: "Browse all" }));
    expect(
      await screen.findByRole("heading", { name: "Catalogue" }),
    ).toBeInTheDocument();
    fireEvent.click(
      within(
        document.querySelector('[data-catalogue-surface="drawer"]'),
      ).getByRole("button", { name: "Close" }),
    );
    await waitFor(() =>
      expect(
        document.querySelector('[data-catalogue-surface="drawer"]'),
      ).toBeNull(),
    );
    expect(window.location.search).not.toContain("view=worlds");
    expect(window.location.search).not.toContain("build=");
    expect(window.location.search).toContain("keep=1");
    expect(
      screen.getByRole("tab", { name: /^My environments/ }),
    ).toBeInTheDocument();
  });

  it("opens directly inside the SideDrawer on ?view=worlds deep-link while preserving underlying tab and unknown params on close", async () => {
    renderWithQuery(
      <EnvironmentsHome />,
      "/dashboard/simulate/environments?tab=personas&view=worlds&source=open_environments&utm=keep",
    );

    expect(
      await screen.findByRole("heading", { name: "Catalogue" }),
    ).toBeInTheDocument();
    const drawerSurface = document.querySelector(
      '.MuiDrawer-paper [data-catalogue-surface="drawer"]',
    );
    expect(drawerSurface).not.toBeNull();
    expect(
      screen.getByRole("tab", { name: "Personas", hidden: true }),
    ).toHaveAttribute("aria-selected", "true");
    expect(
      within(screen.getByLabelText("Active filters")).getByText(
        "Source: Open environments",
      ),
    ).toBeInTheDocument();

    fireEvent.click(
      within(drawerSurface).getByRole("button", { name: "Close" }),
    );
    await waitFor(() =>
      expect(
        document.querySelector('[data-catalogue-surface="drawer"]'),
      ).toBeNull(),
    );
    expect(window.location.search).not.toContain("view=worlds");
    expect(window.location.search).not.toContain("source=");
    expect(window.location.search).toContain("tab=personas");
    expect(window.location.search).toContain("utm=keep");
  });

  it("renders tasks, splits, RL access on one line, exactly one support tag, and valid button HTML", async () => {
    renderWithQuery(<EnvironmentCatalogueView onBack={vi.fn()} />);

    expect(
      document.querySelector('[data-catalogue-surface="page"]'),
    ).not.toBeNull();
    expect(screen.queryByRole("button", { name: "Close" })).toBeNull();

    const retailCard = await findCardByKey("release:rel-retail");
    expect(retailCard).toHaveTextContent(
      "220 tasks · Train / Validation / Test · RL ready",
    );
    expect(retailCard.querySelectorAll("[data-support-status]")).toHaveLength(
      1,
    );
    expect(within(retailCard).getByText("Ready to run")).toBeInTheDocument();
    // Drawer card style: agent type chip, support status leads the meta line,
    // and the whole card is the one way in.
    expect(within(retailCard).getByText("Chat")).toBeInTheDocument();
    expect(retailCard).toHaveTextContent(
      "Ready to run · 220 tasks · Train / Validation / Test · RL ready",
    );
    expect(within(retailCard).getAllByRole("button")).toHaveLength(1);
    // Valid HTML: no <p> tags inside card <button>.
    expect(retailCard.querySelector("button p")).toBeNull();

    const discoveredCard = await findCardByKey(
      "ext:github/example-org/warehouse-returns",
    );
    expect(
      discoveredCard.querySelectorAll("[data-support-status]"),
    ).toHaveLength(1);
    expect(
      within(discoveredCard).getByText("Discovered · Unsupported"),
    ).toBeInTheDocument();
    expect(discoveredCard).toHaveTextContent("Not runnable");
  });

  it("supports all 8 filter/sort controls, debounced search, and removable filter chips synced to URL", async () => {
    renderWithQuery(
      <EnvironmentCatalogueView onBack={vi.fn()} />,
      "/dashboard/simulate/environments?view=worlds&utm=keep",
    );
    await findCardByKey("release:rel-retail");

    for (const label of [
      "Agent type",
      "Task type",
      "Category",
      "Support",
      "Split",
      "Source",
      "Release",
      "Sort",
    ]) {
      expect(screen.getByRole("combobox", { name: label })).toBeInTheDocument();
    }

    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Source" }));
    fireEvent.click(
      within(screen.getByRole("listbox")).getByRole("option", {
        name: /Open environments/,
      }),
    );

    await waitFor(() =>
      expect(window.location.search).toContain("source=open_environments"),
    );
    expect(window.location.search).toContain("utm=keep");
    const chipBar = screen.getByLabelText("Active filters");
    expect(
      within(chipBar).getByText("Source: Open environments"),
    ).toBeInTheDocument();
    await findCardByKey("open_environments:flight_change_desk");
    expect(
      document.querySelector('li[data-entry-key="release:rel-retail"]'),
    ).toBeNull();

    const chip = within(chipBar)
      .getByText("Source: Open environments")
      .closest(".MuiChip-root");
    fireEvent.click(chip.querySelector(".MuiChip-deleteIcon"));

    await waitFor(() =>
      expect(window.location.search).not.toContain("source="),
    );
    expect(window.location.search).toContain("utm=keep");
    await findCardByKey("release:rel-retail");

    // Debounced search updates URL after debounce interval.
    fireEvent.change(
      screen.getByRole("textbox", { name: "Search catalogue" }),
      {
        target: { value: "Flight" },
      },
    );
    await waitFor(() => expect(window.location.search).toContain("q=Flight"));
    await findCardByKey("open_environments:flight_change_desk");
  });

  it("keeps a runnable card to one target and shows source/demand actions for Discovered · Unsupported", async () => {
    renderWithQuery(
      <EnvironmentCatalogueView onBack={vi.fn()} />,
      "/dashboard/simulate/environments?view=worlds&source=open_environments",
    );

    const flightCard = await findCardByKey(
      "open_environments:flight_change_desk",
    );
    expect(within(flightCard).getAllByRole("button")).toHaveLength(1);
    expect(
      within(flightCard).queryByRole("button", { name: "Use with my agent" }),
    ).toBeNull();

    const warehouseCard = await findCardByKey(
      "ext:github/example-org/warehouse-returns",
    );
    const sourceLink = within(warehouseCard).getByRole("link", {
      name: /View on source/,
    });
    expect(sourceLink).toHaveAttribute(
      "href",
      "https://github.com/example-org/warehouse-returns",
    );
    expect(sourceLink).toHaveAttribute("target", "_blank");
    expect(
      within(warehouseCard).getByRole("button", {
        name: "Tell us you need this",
      }),
    ).toBeEnabled();
    expect(
      within(warehouseCard).queryByRole("button", {
        name: "Use with my agent",
      }),
    ).toBeNull();
  });

  it("records demand with Tell us you need this, renders role=status Thanks, noted, and persists on reload", async () => {
    const first = renderWithQuery(
      <EnvironmentCatalogueView onBack={vi.fn()} />,
      "/dashboard/simulate/environments?view=worlds&source=open_environments",
    );

    const warehouseCard = await findCardByKey(
      "ext:github/example-org/warehouse-returns",
    );
    fireEvent.click(
      within(warehouseCard).getByRole("button", {
        name: "Tell us you need this",
      }),
    );

    await waitFor(() =>
      expect(axiosPost).toHaveBeenCalledWith(
        "/simulate/api/harness-releases/catalogue/interest/",
        { entry_key: "ext:github/example-org/warehouse-returns" },
      ),
    );
    const status = await within(warehouseCard).findByRole("status");
    expect(status).toHaveTextContent("Thanks, noted");
    first.unmount();

    // Simulate reload with a brand-new QueryClient reading persisted server state.
    renderWithQuery(
      <EnvironmentCatalogueView onBack={vi.fn()} />,
      "/dashboard/simulate/environments?view=worlds&source=open_environments",
    );
    const reloadedCard = await findCardByKey(
      "ext:github/example-org/warehouse-returns",
    );
    expect(within(reloadedCard).getByRole("status")).toHaveTextContent(
      "Thanks, noted",
    );
  });

  it("shows a snackbar toast if Tell us you need this fails", async () => {
    axiosPost.mockRejectedValueOnce({ message: "Server unavailable" });
    renderWithQuery(
      <EnvironmentCatalogueView onBack={vi.fn()} />,
      "/dashboard/simulate/environments?view=worlds&source=open_environments",
    );
    const warehouseCard = await findCardByKey(
      "ext:github/example-org/warehouse-returns",
    );
    fireEvent.click(
      within(warehouseCard).getByRole("button", {
        name: "Tell us you need this",
      }),
    );

    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith("Server unavailable", {
        variant: "error",
      }),
    );
  });

  it("refuses non-OpenReward/GitHub links via TextField helperText without calling POST", async () => {
    renderWithQuery(<EnvironmentCatalogueView onBack={vi.fn()} />);
    await findCardByKey("release:rel-retail");

    fireEvent.click(
      screen.getByRole("button", { name: "Add open environment" }),
    );
    const dialog = screen.getByRole("dialog");
    const input = within(dialog).getByLabelText("Environment URL");

    fireEvent.change(input, {
      target: { value: "https://example.com/not-supported" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Add link" }));

    expect(input).toHaveAttribute("aria-invalid", "true");
    expect(
      within(dialog).getByText(
        "Only OpenReward (openreward.ai) and GitHub (github.com) environment links are supported.",
      ),
    ).toBeInTheDocument();
    expect(axiosPost).not.toHaveBeenCalled();
  });

  it("adds a valid GitHub link, highlights it, opens its drawer immediately, and claims nothing unread", async () => {
    renderWithQuery(<EnvironmentCatalogueView onBack={vi.fn()} />);
    await findCardByKey("release:rel-retail");

    fireEvent.click(
      screen.getByRole("button", { name: "Add open environment" }),
    );
    const dialog = screen.getByRole("dialog");
    fireEvent.change(within(dialog).getByLabelText("Environment URL"), {
      target: { value: "github.com/example-org/sample-env" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Add link" }));

    await waitFor(() =>
      expect(axiosPost).toHaveBeenCalledWith(
        "/simulate/api/harness-releases/catalogue/open-environments/",
        { url: "https://github.com/example-org/sample-env" },
      ),
    );

    // Drawer opens immediately showing honest unread status.
    expect(await screen.findByText("Not read yet")).toBeInTheDocument();
    const addedDrawer = document.querySelector(
      '[data-catalogue-surface="entry-drawer"]',
    );
    expect(
      within(addedDrawer).queryByTestId("entry-drawer-metadata"),
    ).toBeNull();
    expect(within(addedDrawer).queryByText(/Licence/i)).toBeNull();

    const addedCard = await findCardByKey("ext:github/example-org/sample-env");
    expect(addedCard).toHaveAttribute("data-highlighted", "true");
    expect(
      within(addedCard).getByText("Discovered · Unsupported"),
    ).toBeInTheDocument();
    expect(addedCard).toHaveTextContent("Not runnable");
    expect(addedCard).not.toHaveTextContent(/tasks/i);
  });

  it("opens ReadyEnvironmentPanel inside the drawer for release-backed cards", async () => {
    renderWithQuery(<EnvironmentCatalogueView onBack={vi.fn()} />);
    const retailCard = await findCardByKey("release:rel-retail");

    fireEvent.click(
      within(retailCard).getByRole("button", {
        name: "Open Retail Order Desk",
      }),
    );
    expect(await screen.findByTestId("ready-panel-stub")).toHaveTextContent(
      "Retail Order Desk on start",
    );

    const drawer = document.querySelector(
      '[data-catalogue-surface="entry-drawer"]',
    );
    const metadata = within(drawer).getByTestId("entry-drawer-metadata");
    expect(metadata).toHaveTextContent("Agent type: Chat");
    expect(metadata).toHaveTextContent("Category: Retail");
    expect(metadata).toHaveTextContent("Licence: Apache-2.0");

    fireEvent.mouseOver(within(metadata).getByText("Apache-2.0"));
    expect(
      await screen.findByRole("tooltip", {
        name: "Retail Order Desk is distributed under Apache-2.0.",
      }),
    ).toBeInTheDocument();
  });

  it("opens the honest non-runnable drawer (not ReadyEnvironmentPanel) for a checks_pending entry with a release", async () => {
    renderWithQuery(<EnvironmentCatalogueView onBack={vi.fn()} />);
    const terminalCard = await findCardByKey("public_benchmark:terminal_bench");

    fireEvent.click(within(terminalCard).getByText("Terminal-Bench"));
    expect(
      await screen.findByText("Adapter checks are currently running."),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("ready-panel-stub")).toBeNull();

    const drawer = document.querySelector(
      '[data-catalogue-surface="entry-drawer"]',
    );
    const metadata = within(drawer).getByTestId("entry-drawer-metadata");
    expect(metadata).toHaveTextContent("Agent type: Coding");
    expect(metadata).toHaveTextContent("Category: Software");
    expect(metadata).toHaveTextContent("Licence: Apache-2.0");

    expect(
      within(drawer).getByText(
        "Terminal-Bench tasks are licensed under Apache-2.0.",
      ),
    ).toBeInTheDocument();
    expect(within(drawer).getByText("Licence")).toBeInTheDocument();
  });

  it("omits the Licence item in the header and details when license_spdx is null or empty", async () => {
    renderWithQuery(
      <EnvironmentCatalogueView onBack={vi.fn()} />,
      "/dashboard/simulate/environments?view=worlds&source=open_environments",
    );

    const flightCard = await findCardByKey(
      "open_environments:flight_change_desk",
    );
    fireEvent.click(
      within(flightCard).getByRole("button", {
        name: "Open Flight Change Desk",
      }),
    );

    const flightDrawer = await waitFor(() => {
      const node = document.querySelector(
        '[data-catalogue-surface="entry-drawer"]',
      );
      expect(node).not.toBeNull();
      return node;
    });
    const flightMetadata = within(flightDrawer).getByTestId(
      "entry-drawer-metadata",
    );
    expect(flightMetadata).toHaveTextContent("Agent type: Chat");
    expect(flightMetadata).toHaveTextContent("Category: Travel");
    expect(within(flightDrawer).queryByText(/Licence/i)).toBeNull();

    fireEvent.click(
      within(flightDrawer).getByRole("button", { name: "Close" }),
    );
    await waitFor(() =>
      expect(
        document.querySelector('[data-catalogue-surface="entry-drawer"]'),
      ).toBeNull(),
    );

    const warehouseCard = await findCardByKey(
      "ext:github/example-org/warehouse-returns",
    );
    fireEvent.click(
      within(warehouseCard).getByRole("button", {
        name: "Open Warehouse Returns",
      }),
    );

    const warehouseDrawer = await waitFor(() => {
      const node = document.querySelector(
        '[data-catalogue-surface="entry-drawer"]',
      );
      expect(node).not.toBeNull();
      return node;
    });
    const warehouseMetadata = within(warehouseDrawer).getByTestId(
      "entry-drawer-metadata",
    );
    expect(warehouseMetadata).toHaveTextContent("Agent type: Chat");
    expect(warehouseMetadata).toHaveTextContent("Category: Logistics");
    expect(within(warehouseDrawer).queryByText(/Licence/i)).toBeNull();
  });

  it("does not strand the user when page exceeds total_pages, rendering Back to page 1 and Pagination", async () => {
    axiosGet.mockImplementation((url, config = {}) => {
      if (url.includes("/simulate/api/harness-releases/catalogue/")) {
        const page = Number(config.params?.page || 1);
        const isFirstPage = page <= 1;
        return Promise.resolve({
          data: {
            results: isFirstPage ? backendEntries : [],
            total: backendEntries.length,
            filtered_total: backendEntries.length,
            page,
            page_size: 60,
            total_pages: 1,
            facets: buildFacets(backendEntries),
          },
        });
      }
      return Promise.resolve({ data: {} });
    });

    renderWithQuery(
      <EnvironmentCatalogueView onBack={vi.fn()} />,
      "/dashboard/simulate/environments?view=worlds&page=9",
    );

    expect(
      await screen.findByText("No environments on this page"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Page 9 is past the last page (1)."),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("navigation", { name: "Catalogue pagination" }),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Back to page 1" }));

    await waitFor(() =>
      expect(window.location.search).not.toContain("page="),
    );
    await findCardByKey("release:rel-retail");
  });

  it("enables background refetchInterval ONLY while at least one visible entry has a live non-stale acquisition", () => {
    expect(
      resolveCataloguePollInterval({
        state: { data: { results: SEED_ENTRIES } },
      }),
    ).toBe(false);

    expect(
      resolveCataloguePollInterval({
        state: {
          data: {
            results: [
              {
                entry_key: "hub:upstream/stale-env",
                acquisition: {
                  kind: "upstream_prepare",
                  state: "materializing",
                  stale: true,
                  poll_after_seconds: 4,
                },
              },
              {
                entry_key: "hub:upstream/failed-env",
                acquisition: {
                  kind: "upstream_prepare",
                  state: "failed",
                  stale: false,
                  poll_after_seconds: 4,
                },
              },
            ],
          },
        },
      }),
    ).toBe(false);

    expect(
      resolveCataloguePollInterval({
        state: {
          data: {
            results: [
              {
                entry_key: "hub:upstream/live-a",
                acquisition: {
                  kind: "upstream_prepare",
                  state: "materializing",
                  stale: false,
                  poll_after_seconds: 8,
                },
              },
              {
                entry_key: "public_benchmark:tau",
                acquisition: {
                  kind: "benchmark_import",
                  state: "checking_parity",
                  stale: false,
                  poll_after_seconds: 5,
                },
              },
            ],
          },
        },
      }),
    ).toBe(5000);
  });

  it("reopens CatalogueEntryDrawer from the ?entry= URL param and removes it on close", async () => {
    renderWithQuery(
      <EnvironmentCatalogueView onBack={vi.fn()} />,
      "/dashboard/simulate/environments?view=worlds&entry=release:rel-retail",
    );

    expect(await screen.findByTestId("ready-panel-stub")).toHaveTextContent(
      "Retail Order Desk on start",
    );
    const drawer = document.querySelector(
      '[data-catalogue-surface="entry-drawer"]',
    );
    expect(drawer).not.toBeNull();

    fireEvent.click(within(drawer).getByRole("button", { name: "Close" }));
    await waitFor(() =>
      expect(
        document.querySelector('[data-catalogue-surface="entry-drawer"]'),
      ).toBeNull(),
    );
    expect(window.location.search).not.toContain("entry=");
  });

  it("opens ImportBenchmarkDialog pre-selected from ?import= URL param and from import_benchmark cards", async () => {
    const benchmarkSpecEntry = {
      ...SEED_ENTRIES[1],
      entry_key: "public_benchmark:tau-bench-retail",
      benchmark_id: "tau-bench-retail",
      name: "τ-bench Retail Spec",
      can_run: false,
      release: null,
      primary_action: "import_benchmark",
      acquisition: null,
    };
    backendEntries = [benchmarkSpecEntry, ...SEED_ENTRIES];

    const origGet = axiosGet.getMockImplementation();
    axiosGet.mockImplementation((url, config = {}) => {
      if (url === "/simulate/api/harness-benchmarks/") {
        return Promise.resolve({
          data: {
            results: [
              {
                id: "tau-bench-retail",
                name: "τ-bench Retail",
                upstream: "sierra-research/tau-bench",
                default_revision: "v1.0.0",
                latest_revision: "v1.0.0",
                available_revisions: [{ revision: "v1.0.0", label: "v1.0.0" }],
                grader_label: "DB-hash grader",
                default_repeats: 1,
                upstream_total_tasks: 40,
                default_splits: { train: 0, test: 40 },
                test_only: true,
                access_status: "available",
              },
            ],
          },
        });
      }
      return origGet(url, config);
    });

    renderWithQuery(
      <EnvironmentCatalogueView onBack={vi.fn()} />,
      "/dashboard/simulate/environments?view=worlds&source=public_benchmark",
    );

    const specCard = await findCardByKey("public_benchmark:tau-bench-retail");
    fireEvent.click(
      within(specCard).getByRole("button", { name: "Import" }),
    );

    await waitFor(() =>
      expect(window.location.search).toContain("import=tau-bench-retail"),
    );
    expect(
      await screen.findByText("sierra-research/tau-bench · DB-hash grader"),
    ).toBeInTheDocument();
  });

  it("allows closing CatalogueEntryDrawer while acquiring and shows background progress toast and AcquisitionPill", async () => {
    const preparingEntry = {
      ...SEED_ENTRIES[4],
      entry_key: "hub:upstream/data-agent",
      name: "Data Agent",
      hub_handle: "upstream",
      hub_name: "data-agent",
      hub_ref: "@upstream/data-agent",
      can_prepare: true,
      primary_action: "prepare",
      upstream_state: "materializing",
      acquisition: {
        kind: "upstream_prepare",
        id: "pin-1",
        state: "materializing",
        stale: false,
        poll_after_seconds: 10,
      },
    };
    backendEntries = [preparingEntry, ...SEED_ENTRIES];

    const origGet = axiosGet.getMockImplementation();
    axiosGet.mockImplementation((url, config = {}) => {
      if (url.includes("/simulate/api/hub/environments/upstream/data-agent/prepare/")) {
        return Promise.resolve({
          data: { status: "materializing", poll_after_seconds: 10 },
        });
      }
      if (
        url.includes("/simulate/api/harness-releases/catalogue/") &&
        config?.params?.acquiring
      ) {
        return Promise.resolve({
          data: {
            results: [preparingEntry],
            total: 1,
            filtered_total: 1,
            facets: {},
          },
        });
      }
      return origGet(url, config);
    });

    renderWithQuery(
      <EnvironmentCatalogueView onBack={vi.fn()} />,
      "/dashboard/simulate/environments?view=worlds&entry=hub:upstream/data-agent",
    );

    const pill = await screen.findByTestId("acquisition-pill");
    expect(pill).toHaveTextContent("1 importing");

    const drawer = await waitFor(() => {
      const node = document.querySelector(
        '[data-catalogue-surface="entry-drawer"]',
      );
      expect(node).not.toBeNull();
      return node;
    });

    fireEvent.click(within(drawer).getByRole("button", { name: "Close" }));
    await waitFor(() =>
      expect(
        document.querySelector('[data-catalogue-surface="entry-drawer"]'),
      ).toBeNull(),
    );
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Still importing in the background. We'll show it here when it's ready.",
      { variant: "info" },
    );
  });

  it("opens the unified Catalogue filtered to public benchmarks when Import benchmark is clicked in EnvironmentsHome", async () => {
    renderWithQuery(
      <EnvironmentsHome />,
      "/dashboard/simulate/environments?keep=1",
    );

    fireEvent.click(
      await screen.findByRole("button", { name: "Import benchmark" }),
    );

    expect(
      await screen.findByRole("heading", { name: "Catalogue" }),
    ).toBeInTheDocument();
    expect(window.location.search).toContain("view=worlds");
    expect(window.location.search).toContain("source=public_benchmark");
    expect(window.location.search).toContain("from=import");
    expect(window.location.search).toContain("keep=1");
  });
});
