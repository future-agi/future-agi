import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor, within } from "src/utils/test-utils";
import useSimulationAccess from "../hooks/useSimulationAccess";

const navigate = vi.fn();
const axiosGet = vi.fn();
const axiosPost = vi.fn();
const axiosPut = vi.fn();
const axiosPatch = vi.fn();
const axiosDelete = vi.fn();
const axiosRequest = vi.fn();
const enqueueSnackbar = vi.fn();

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return { ...actual, useNavigate: () => navigate };
});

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
    put: (...args) => axiosPut(...args),
    patch: (...args) => axiosPatch(...args),
    delete: (...args) => axiosDelete(...args),
    request: (...args) => axiosRequest(...args),
  },
  endpoints: {
    agentDefinitions: {
      list: "/simulate/api/agent-definitions/",
      connectAvailability: "/simulate/api/agent-definitions/connect-availability/",
    },
  },
}));

const { default: PrebuiltEnvironmentsBrowse } = await import(
  "../PrebuiltEnvironmentsBrowse"
);

const makeRelease = ({
  id,
  name,
  title,
  channel = "chat",
  scenarioCount = 120,
  system = true,
  benchmarkRelease = null,
}) => ({
  id,
  digest: `sha256:${id.replace(/[^a-f0-9]/gi, "a").padEnd(64, "0").slice(0, 64)}`,
  name,
  system,
  tools: [
    { name: "lookup_record", description: "Read a record", mutates_state: false },
  ],
  policy: { parameters: [], agent_rules: [] },
  suites: [
    { id: `suite-${id}`, name: `${name}_base`, scenario_count: scenarioCount },
  ],
  catalogue: {
    title,
    summary: `${title} summary.`,
    channel,
    records: { items: 25 },
    apps: [],
    example_requests: ["Help me with my request."],
  },
  benchmark_release: benchmarkRelease,
});

const CATALOGUE_ENTRIES = [
  {
    id: "entry-clinic",
    entry_key: "futureagi:clinic_scheduling",
    name: "Clinic front desk",
    tagline: "Appointment scheduling with triage rules.",
    description: "Appointment scheduling with triage rules.",
    source_kind: "futureagi",
    source_label: "Future AGI",
    source_host: "Future AGI",
    source_url: null,
    agent_type: "voice",
    agent_type_label: "Voice",
    task_type: "scheduling",
    task_type_label: "Scheduling",
    category: "healthcare",
    category_label: "Healthcare",
    license_spdx: "Apache-2.0",
    license_notice: "",
    support_status: "ready_to_run",
    support_label: "Ready to run",
    support_note: "",
    can_run: true,
    tasks_count: 120,
    splits: ["train", "validation", "test"],
    split_counts: { train: 80, validation: 20, test: 20 },
    rl_access: "rl_ready",
    rl_access_label: "RL ready",
    release_version: "1.0.0",
    release_status: "locked",
    release_status_label: "Locked release",
    usage_count: 42,
    interest_count: 0,
    user_requested: false,
    is_user_added: false,
    system: true,
    created_at: "2026-10-01T00:00:00Z",
    release: makeRelease({
      id: "rel-clinic",
      name: "clinic_scheduling",
      title: "Clinic front desk",
      channel: "voice",
      scenarioCount: 120,
    }),
  },
  {
    id: "entry-retail",
    entry_key: "futureagi:retail",
    name: "Retail Customer Support",
    tagline: "Online store orders, returns, exchanges and refunds.",
    description: "Online store orders, returns, exchanges and refunds.",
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
    license_notice: "Published under Apache License 2.0.",
    support_status: "ready_to_run",
    support_label: "Ready to run",
    support_note: "",
    can_run: true,
    tasks_count: 100,
    splits: ["train", "test"],
    split_counts: { train: 70, test: 30 },
    rl_access: "rl_ready",
    rl_access_label: "RL ready",
    release_version: "dc59522bbbe5",
    release_status: "locked",
    release_status_label: "Locked release",
    usage_count: 90,
    interest_count: 0,
    user_requested: false,
    is_user_added: false,
    system: true,
    created_at: "2026-10-02T00:00:00Z",
    release: makeRelease({
      id: "rel-retail",
      name: "retail",
      title: "Retail Customer Support",
      channel: "chat",
      scenarioCount: 100,
    }),
  },
  {
    id: "entry-hr",
    entry_key: "futureagi:hr",
    name: "HR Operations",
    tagline: "Leave requests, benefits, onboarding and employee records.",
    description: "Leave requests, benefits, onboarding and employee records.",
    source_kind: "futureagi",
    source_label: "Future AGI",
    source_host: "Future AGI",
    source_url: null,
    agent_type: "chat",
    agent_type_label: "Chat",
    task_type: "hr_it_ops",
    task_type_label: "HR & IT operations",
    category: "hr",
    category_label: "HR",
    license_spdx: null,
    license_notice: "",
    support_status: "ready_to_run",
    support_label: "Ready to run",
    support_note: "",
    can_run: true,
    tasks_count: 80,
    splits: ["train", "test"],
    split_counts: { train: 50, test: 30 },
    rl_access: "rl_ready",
    rl_access_label: "RL ready",
    release_version: "1.0.0",
    release_status: "locked",
    release_status_label: "Locked release",
    usage_count: 30,
    interest_count: 0,
    user_requested: false,
    is_user_added: false,
    system: true,
    created_at: "2026-10-03T00:00:00Z",
    release: makeRelease({
      id: "rel-hr",
      name: "hr",
      title: "HR Operations",
      channel: "chat",
      scenarioCount: 80,
    }),
  },
  {
    id: "entry-tau-retail",
    entry_key: "public_benchmark:tau_59a200c_retail",
    name: "τ-bench · Retail",
    tagline: "Multi-turn retail customer service benchmark.",
    description: "Multi-turn retail customer service benchmark.",
    source_kind: "public_benchmark",
    source_label: "Public benchmark",
    source_host: "github.com/sierra-research/tau-bench",
    source_url: "https://github.com/sierra-research/tau-bench",
    agent_type: "chat",
    agent_type_label: "Chat",
    task_type: "customer_support",
    task_type_label: "Customer support",
    category: "retail",
    category_label: "Retail",
    license_spdx: "MIT",
    license_notice: "Upstream τ-bench MIT licence applies.",
    support_status: "ready_to_run",
    support_label: "Ready to run",
    support_note: "",
    can_run: true,
    tasks_count: 115,
    splits: ["train", "test"],
    split_counts: { train: 75, test: 40 },
    rl_access: "rl_ready",
    rl_access_label: "RL ready",
    release_version: "59a200c",
    release_status: "locked",
    release_status_label: "Locked release",
    usage_count: 60,
    interest_count: 0,
    user_requested: false,
    is_user_added: false,
    system: true,
    created_at: "2026-10-04T00:00:00Z",
    release: makeRelease({
      id: "rel-tau-retail",
      name: "tau-59a200c-retail",
      title: "τ-bench · Retail",
      channel: "chat",
      scenarioCount: 115,
      benchmarkRelease: {
        is_locked: true,
        benchmark_id: "tau-bench-retail",
        benchmark_name: "τ-bench · Retail",
        grader_kind: "tau_bench_db_hash",
        grader_label: "τ-bench DB-hash grader",
      },
    }),
  },
  {
    id: "entry-private",
    entry_key: "release:sha256:privateretail",
    name: "Private Retail Copy",
    tagline: "Workspace-only custom release.",
    description: "Workspace-only custom release.",
    source_kind: "futureagi",
    source_label: "Future AGI",
    source_host: "Workspace",
    source_url: null,
    agent_type: "chat",
    agent_type_label: "Chat",
    task_type: "customer_support",
    task_type_label: "Customer support",
    category: "retail",
    category_label: "Retail",
    license_spdx: null,
    license_notice: "",
    support_status: "ready_to_run",
    support_label: "Ready to run",
    support_note: "",
    can_run: true,
    tasks_count: 20,
    splits: ["train"],
    split_counts: { train: 20 },
    rl_access: "rl_ready",
    rl_access_label: "RL ready",
    release_version: "1.0.0",
    release_status: "preview",
    release_status_label: "Preview",
    usage_count: 5,
    interest_count: 0,
    user_requested: false,
    is_user_added: false,
    system: false,
    created_at: "2026-10-05T00:00:00Z",
    release: makeRelease({
      id: "rel-private",
      name: "private_retail",
      title: "Private Retail Copy",
      channel: "chat",
      scenarioCount: 20,
      system: false,
    }),
  },
  {
    id: "entry-open-env",
    entry_key: "open_environments:flight_change_desk",
    name: "Flight Change Desk",
    tagline: "OpenReward airline desk.",
    description: "OpenReward airline desk.",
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
    support_note: "",
    can_run: true,
    tasks_count: 40,
    splits: ["train", "test"],
    split_counts: { train: 30, test: 10 },
    rl_access: "rl_ready",
    rl_access_label: "RL ready",
    release_version: "1.0.0",
    release_status: "locked",
    release_status_label: "Locked release",
    usage_count: 10,
    interest_count: 0,
    user_requested: false,
    is_user_added: false,
    system: true,
    created_at: "2026-10-06T00:00:00Z",
    release: makeRelease({
      id: "rel-flight",
      name: "flight_change_desk",
      title: "Flight Change Desk",
      channel: "chat",
      scenarioCount: 40,
    }),
  },
];

const assertNoMutationRequests = () => {
  expect(axiosPost).not.toHaveBeenCalled();
  expect(axiosPut).not.toHaveBeenCalled();
  expect(axiosPatch).not.toHaveBeenCalled();
  expect(axiosDelete).not.toHaveBeenCalled();
  expect(axiosRequest).not.toHaveBeenCalled();
};

const renderBrowse = (route = "/dashboard/simulate/environments/templates") => {
  window.history.pushState({}, "", route);
  return render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <PrebuiltEnvironmentsBrowse />
    </QueryClientProvider>,
  );
};

const PHONE_VIEWPORT_WIDTH = 390;
const DESKTOP_VIEWPORT_WIDTH = 1440;

const createViewportMatcher = (viewportWidth) => (query) => {
  const minMatch = /min-width:\s*([\d.]+)px/.exec(query);
  const maxMatch = /max-width:\s*([\d.]+)px/.exec(query);
  return {
    matches:
      Boolean(minMatch || maxMatch) &&
      (!minMatch || viewportWidth >= Number(minMatch[1])) &&
      (!maxMatch || viewportWidth <= Number(maxMatch[1])),
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  };
};

const matchedStylesFor = (element, properties) => {
  const resolved = {};
  const collectRules = (rules) => {
    for (const rule of rules) {
      if (rule.selectorText) {
        let isMatch = false;
        try {
          isMatch = element.matches(rule.selectorText);
        } catch {
          isMatch = false;
        }
        if (isMatch) {
          for (const property of properties) {
            const value = rule.style.getPropertyValue(property);
            if (value) resolved[property] = value;
          }
        }
      }
      const condition = rule.conditionText ?? rule.media?.mediaText;
      if (
        rule.cssRules &&
        (!condition || window.matchMedia(condition).matches)
      ) {
        collectRules(rule.cssRules);
      }
    }
  };
  for (const sheet of document.styleSheets) {
    collectRules(sheet.cssRules);
  }
  return resolved;
};

describe("PrebuiltEnvironmentsBrowse", () => {
  beforeEach(() => {
    useSimulationAccess.mockReturnValue({
      canEdit: true,
      canRun: true,
      canUnlockVersion: false,
    });
    window.history.pushState(
      {},
      "",
      "/dashboard/simulate/environments/templates",
    );
    navigate.mockReset();
    axiosGet.mockReset();
    axiosPost.mockReset();
    axiosPut.mockReset();
    axiosPatch.mockReset();
    axiosDelete.mockReset();
    axiosRequest.mockReset();
    enqueueSnackbar.mockReset();

    axiosGet.mockImplementation((url) => {
      if (url.includes("/simulate/api/harness-releases/catalogue/")) {
        return Promise.resolve({
          data: {
            results: CATALOGUE_ENTRIES,
            total: CATALOGUE_ENTRIES.length,
            filtered_total: CATALOGUE_ENTRIES.length,
            facets: {},
          },
        });
      }
      if (url.includes("connect-availability")) {
        return Promise.resolve({ data: { reading_enabled: true } });
      }
      return Promise.resolve({ data: { results: [], count: 0 } });
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("renders the full Environment Catalogue in standalone page mode and navigates back to environments", async () => {
    renderBrowse();

    expect(await screen.findByText("Clinic front desk")).toBeInTheDocument();
    expect(
      document.querySelector('[data-catalogue-surface="page"]'),
    ).not.toBeNull();
    expect(
      document.querySelector('[data-catalogue-surface="entry-drawer"]'),
    ).toBeNull();
    expect(screen.queryByRole("button", { name: "Close" })).toBeNull();
    expect(
      screen.getByText("120 tasks · Train / Validation / Test · RL ready"),
    ).toBeInTheDocument();

    fireEvent.click(
      screen.getByRole("button", { name: "Back to environments" }),
    );
    expect(navigate).toHaveBeenCalledWith("/dashboard/simulate/environments");
    assertNoMutationRequests();
  });

  it("opens the ready-environment drawer on Use with my agent for ?hub=@futureagi/retail&intent=train without mutating", async () => {
    renderBrowse(
      "/dashboard/simulate/environments/templates?hub=@futureagi/retail&intent=train",
    );

    const drawer = await waitFor(() => {
      const node = document.querySelector(
        '[data-catalogue-surface="entry-drawer"]',
      );
      expect(node).not.toBeNull();
      return node;
    });

    expect(
      within(drawer).getByText("Retail Customer Support"),
    ).toBeInTheDocument();
    expect(
      within(drawer).getByRole("tab", { name: "Use with my agent" }),
    ).toHaveAttribute("aria-selected", "true");
    expect(
      within(drawer).getByText("Use it with your agent"),
    ).toBeInTheDocument();

    const catalogueGetCalls = axiosGet.mock.calls.filter(
      ([url, config]) =>
        url.includes("/simulate/api/harness-releases/catalogue/") &&
        !config?.params?.acquiring,
    );
    expect(catalogueGetCalls).toHaveLength(1);
    assertNoMutationRequests();
  });

  it("opens the ready-environment drawer on Customize for ?hub=@futureagi/retail&intent=fork without mutating", async () => {
    renderBrowse(
      "/dashboard/simulate/environments/templates?hub=@futureagi/retail&intent=fork",
    );

    const drawer = await waitFor(() => {
      const node = document.querySelector(
        '[data-catalogue-surface="entry-drawer"]',
      );
      expect(node).not.toBeNull();
      return node;
    });

    expect(
      within(drawer).getByText("Retail Customer Support"),
    ).toBeInTheDocument();
    expect(
      within(drawer).getByRole("tab", { name: "Make an editable copy" }),
    ).toHaveAttribute("aria-selected", "true");
    expect(
      within(drawer).getAllByText("Make an editable copy").length,
    ).toBeGreaterThanOrEqual(2);
    assertNoMutationRequests();
  });

  it("opens on the World tab for intent=open, omitted intent, optional @version, and refs without leading @", async () => {
    const first = renderBrowse(
      "/dashboard/simulate/environments/templates?hub=@futureagi/retail&intent=open",
    );

    const openDrawer = await waitFor(() => {
      const node = document.querySelector(
        '[data-catalogue-surface="entry-drawer"]',
      );
      expect(node).not.toBeNull();
      return node;
    });
    expect(
      within(openDrawer).getByRole("tab", { name: "World" }),
    ).toHaveAttribute("aria-selected", "true");
    assertNoMutationRequests();
    first.unmount();

    renderBrowse(
      "/dashboard/simulate/environments/templates?hub=futureagi/retail@1.0.0",
    );

    const versionedDrawer = await waitFor(() => {
      const node = document.querySelector(
        '[data-catalogue-surface="entry-drawer"]',
      );
      expect(node).not.toBeNull();
      return node;
    });
    expect(
      within(versionedDrawer).getByText("Retail Customer Support"),
    ).toBeInTheDocument();
    expect(
      within(versionedDrawer).getByRole("tab", { name: "World" }),
    ).toHaveAttribute("aria-selected", "true");
    assertNoMutationRequests();
  });

  it("resolves official hub name mappings (hr-operations, hyphenated ready names, and benchmark_id)", async () => {
    const hrRender = renderBrowse(
      "/dashboard/simulate/environments/templates?hub=@futureagi/hr-operations&intent=train",
    );
    const hrDrawer = await waitFor(() => {
      const node = document.querySelector(
        '[data-catalogue-surface="entry-drawer"]',
      );
      expect(node).not.toBeNull();
      return node;
    });
    expect(within(hrDrawer).getByText("HR Operations")).toBeInTheDocument();
    expect(
      within(hrDrawer).getByRole("tab", { name: "Use with my agent" }),
    ).toHaveAttribute("aria-selected", "true");
    assertNoMutationRequests();
    hrRender.unmount();

    const clinicRender = renderBrowse(
      "/dashboard/simulate/environments/templates?hub=@futureagi/clinic-scheduling&intent=fork",
    );
    const clinicDrawer = await waitFor(() => {
      const node = document.querySelector(
        '[data-catalogue-surface="entry-drawer"]',
      );
      expect(node).not.toBeNull();
      return node;
    });
    expect(
      within(clinicDrawer).getByText("Clinic front desk"),
    ).toBeInTheDocument();
    expect(
      within(clinicDrawer).getByRole("tab", { name: "Make an editable copy" }),
    ).toHaveAttribute("aria-selected", "true");
    assertNoMutationRequests();
    clinicRender.unmount();

    renderBrowse(
      "/dashboard/simulate/environments/templates?hub=@futureagi/tau-bench-retail&intent=train",
    );
    const benchmarkDrawer = await waitFor(() => {
      const node = document.querySelector(
        '[data-catalogue-surface="entry-drawer"]',
      );
      expect(node).not.toBeNull();
      return node;
    });
    expect(
      within(benchmarkDrawer).getByText("τ-bench · Retail"),
    ).toBeInTheDocument();
    expect(
      within(benchmarkDrawer).getByRole("tab", { name: "Use with my agent" }),
    ).toHaveAttribute("aria-selected", "true");
    assertNoMutationRequests();
  });

  it.each([
    ["unknown official entry", "@futureagi/does-not-exist"],
    ["non-official publisher handle", "@acme/retail"],
    ["malformed reference", "not-a-valid-ref"],
    ["invalid semver version", "@futureagi/retail@v1"],
    ["two-character name", "@futureagi/hr"],
    ["private non-system release", "@futureagi/private-retail"],
    ["open_environments entry", "@futureagi/flight-change-desk"],
  ])(
    "renders the catalogue with no drawer and no error for %s (%s)",
    async (_label, hubParam) => {
      renderBrowse(
        `/dashboard/simulate/environments/templates?hub=${encodeURIComponent(hubParam)}&intent=train`,
      );

      expect(
        await screen.findByText("Retail Customer Support"),
      ).toBeInTheDocument();
      expect(
        document.querySelector('[data-catalogue-surface="entry-drawer"]'),
      ).toBeNull();
      expect(screen.queryByRole("button", { name: "Close" })).toBeNull();
      expect(screen.queryByRole("alert")).toBeNull();
      expect(enqueueSnackbar).not.toHaveBeenCalled();
      assertNoMutationRequests();
    },
  );

  it("closes the drawer without re-opening, clears hub/intent while keeping other params, and allows opening cards afterward", async () => {
    renderBrowse(
      "/dashboard/simulate/environments/templates?hub=@futureagi/retail&intent=train&utm=site",
    );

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
    expect(window.location.search).not.toContain("hub=");
    expect(window.location.search).not.toContain("intent=");
    expect(window.location.search).toContain("utm=site");
    assertNoMutationRequests();

    fireEvent.click(
      screen.getByRole("button", { name: "Open HR Operations" }),
    );
    const nextDrawer = await waitFor(() => {
      const node = document.querySelector(
        '[data-catalogue-surface="entry-drawer"]',
      );
      expect(node).not.toBeNull();
      return node;
    });
    expect(within(nextDrawer).getByText("HR Operations")).toBeInTheDocument();
    assertNoMutationRequests();
  });

  it("stacks the ready-environment UseTab footer and full-width actions below sm while keeping desktop side-by-side", async () => {
    renderBrowse(
      "/dashboard/simulate/environments/templates?hub=@futureagi/retail&intent=train",
    );

    const drawer = await waitFor(() => {
      const node = document.querySelector(
        '[data-catalogue-surface="entry-drawer"]',
      );
      expect(node).not.toBeNull();
      return node;
    });

    const footer = within(drawer).getByTestId("ready-use-footer");
    const actions = within(drawer).getByTestId("ready-use-footer-actions");
    const adaptButton = within(actions).getByRole("button", {
      name: "Adapt to my agent",
    });
    const runButton = within(actions).getByRole("button", {
      name: "Run the same cases",
    });

    vi.stubGlobal("matchMedia", createViewportMatcher(PHONE_VIEWPORT_WIDTH));
    expect(
      matchedStylesFor(footer, ["flex-direction", "align-items"]),
    ).toEqual({
      "flex-direction": "column",
      "align-items": "stretch",
    });
    expect(
      matchedStylesFor(actions, ["flex-direction", "align-items"]),
    ).toEqual({
      "flex-direction": "column",
      "align-items": "stretch",
    });
    expect(
      matchedStylesFor(adaptButton.parentElement, ["display", "width"]),
    ).toEqual({
      display: "flex",
      width: "100%",
    });
    expect(
      matchedStylesFor(runButton.parentElement, ["display", "width"]),
    ).toEqual({
      display: "flex",
      width: "100%",
    });
    expect(matchedStylesFor(adaptButton, ["width"])).toEqual({ width: "100%" });
    expect(matchedStylesFor(runButton, ["width"])).toEqual({ width: "100%" });

    vi.stubGlobal("matchMedia", createViewportMatcher(DESKTOP_VIEWPORT_WIDTH));
    expect(
      matchedStylesFor(footer, [
        "flex-direction",
        "align-items",
        "justify-content",
      ]),
    ).toEqual({
      "flex-direction": "row",
      "align-items": "center",
      "justify-content": "space-between",
    });
    expect(
      matchedStylesFor(actions, ["flex-direction", "align-items"]),
    ).toEqual({
      "flex-direction": "row",
      "align-items": "center",
    });
    expect(
      matchedStylesFor(adaptButton.parentElement, ["display", "width"]),
    ).toEqual({
      display: "flex",
      width: "auto",
    });
    expect(
      matchedStylesFor(runButton.parentElement, ["display", "width"]),
    ).toEqual({
      display: "flex",
      width: "auto",
    });
    expect(matchedStylesFor(adaptButton, ["width"])).toEqual({ width: "auto" });
    expect(matchedStylesFor(runButton, ["width"])).toEqual({ width: "auto" });
  });

  it("stretches ViewerLock wrappers on narrow screens and keeps them auto width on desktop", async () => {
    useSimulationAccess.mockReturnValue({
      canEdit: false,
      canRun: false,
      canUnlockVersion: false,
    });
    renderBrowse(
      "/dashboard/simulate/environments/templates?hub=@futureagi/retail&intent=train",
    );

    const drawer = await waitFor(() => {
      const node = document.querySelector(
        '[data-catalogue-surface="entry-drawer"]',
      );
      expect(node).not.toBeNull();
      return node;
    });

    const actions = within(drawer).getByTestId("ready-use-footer-actions");
    const adaptButton = within(actions).getByRole("button", {
      name: "Adapt to my agent",
    });
    const runButton = within(actions).getByRole("button", {
      name: "Run the same cases",
    });
    const adaptLockWrapper = adaptButton.closest('span[tabindex="0"]');
    const runLockWrapper = runButton.closest('span[tabindex="0"]');

    expect(adaptLockWrapper).not.toBeNull();
    expect(runLockWrapper).not.toBeNull();

    vi.stubGlobal("matchMedia", createViewportMatcher(PHONE_VIEWPORT_WIDTH));
    expect(
      matchedStylesFor(adaptLockWrapper, ["display", "width"]),
    ).toEqual({
      display: "flex",
      width: "100%",
    });
    expect(matchedStylesFor(runLockWrapper, ["display", "width"])).toEqual({
      display: "flex",
      width: "100%",
    });

    vi.stubGlobal("matchMedia", createViewportMatcher(DESKTOP_VIEWPORT_WIDTH));
    expect(
      matchedStylesFor(adaptLockWrapper, ["display", "width"]),
    ).toEqual({
      display: "flex",
      width: "auto",
    });
    expect(matchedStylesFor(runLockWrapper, ["display", "width"])).toEqual({
      display: "flex",
      width: "auto",
    });
  });

  it("shows Agent type, Category, and Licence metadata in the drawer header with wrapping at 390px and 1440px", async () => {
    renderBrowse(
      "/dashboard/simulate/environments/templates?hub=@futureagi/retail&intent=train",
    );

    const drawer = await waitFor(() => {
      const node = document.querySelector(
        '[data-catalogue-surface="entry-drawer"]',
      );
      expect(node).not.toBeNull();
      return node;
    });

    const metadata = within(drawer).getByTestId("entry-drawer-metadata");
    expect(metadata).toHaveTextContent("Agent type: Chat");
    expect(metadata).toHaveTextContent("Category: Retail");
    expect(metadata).toHaveTextContent("Licence: Apache-2.0");

    fireEvent.mouseOver(within(metadata).getByText("Apache-2.0"));
    expect(
      await screen.findByRole("tooltip", {
        name: "Published under Apache License 2.0.",
      }),
    ).toBeInTheDocument();

    for (const viewportWidth of [
      PHONE_VIEWPORT_WIDTH,
      DESKTOP_VIEWPORT_WIDTH,
    ]) {
      vi.stubGlobal("matchMedia", createViewportMatcher(viewportWidth));
      expect(
        matchedStylesFor(metadata, ["display", "flex-direction", "flex-wrap"]),
      ).toEqual({
        display: "flex",
        "flex-direction": "row",
        "flex-wrap": "wrap",
      });
    }

    assertNoMutationRequests();
  });

  it("omits the Licence header badge when license_spdx is null or empty and omits empty tooltips when license_notice is blank", async () => {
    const hrRender = renderBrowse(
      "/dashboard/simulate/environments/templates?hub=@futureagi/hr-operations&intent=train",
    );

    const hrDrawer = await waitFor(() => {
      const node = document.querySelector(
        '[data-catalogue-surface="entry-drawer"]',
      );
      expect(node).not.toBeNull();
      return node;
    });

    const hrMetadata = within(hrDrawer).getByTestId("entry-drawer-metadata");
    expect(hrMetadata).toHaveTextContent("Agent type: Chat");
    expect(hrMetadata).toHaveTextContent("Category: HR");
    expect(within(hrDrawer).queryByText(/Licence/i)).toBeNull();
    assertNoMutationRequests();
    hrRender.unmount();

    renderBrowse(
      "/dashboard/simulate/environments/templates?hub=@futureagi/clinic-scheduling&intent=fork",
    );

    const clinicDrawer = await waitFor(() => {
      const node = document.querySelector(
        '[data-catalogue-surface="entry-drawer"]',
      );
      expect(node).not.toBeNull();
      return node;
    });

    const clinicMetadata = within(clinicDrawer).getByTestId(
      "entry-drawer-metadata",
    );
    expect(clinicMetadata).toHaveTextContent("Agent type: Voice");
    expect(clinicMetadata).toHaveTextContent("Category: Healthcare");
    expect(clinicMetadata).toHaveTextContent("Licence: Apache-2.0");

    fireEvent.mouseOver(within(clinicMetadata).getByText("Apache-2.0"));
    expect(screen.queryByRole("tooltip")).toBeNull();
    assertNoMutationRequests();
  });
});
