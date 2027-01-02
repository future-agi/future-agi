import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render as baseRender,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import {
  CATALOGUE_SOURCE_KIND,
  formatCardMetaLine,
  labelForFilterValue,
} from "../../catalogue/catalogueParams";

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

vi.mock("../../buildDrawer/starts/ReadyEnvironmentPanel", () => ({
  default: ({ item }) => (
    <div data-testid="ready-panel-stub">
      {`${item.world.name} on ${item.initialTab}`}
    </div>
  ),
}));

const {
  ENV_HUB_MODERATION_ACTION,
  claimEnvHubPublisher,
  moderateEnvHubEntry,
  pullEnvHubEntry,
} = await import("src/api/env-hub/registry");
const { default: ForkAction } = await import("../ForkAction");
const { default: EnvironmentCatalogueView } = await import(
  "../../catalogue/EnvironmentCatalogueView"
);

const ORG_ENTRY = {
  id: "rel-org-support",
  entry_key: "hub:acme/support-world",
  name: "Acme Support World",
  tagline: "Private support workflows for Acme.",
  description: "Private support workflows for Acme.",
  source_kind: CATALOGUE_SOURCE_KIND.ORGANIZATION,
  source_label: "Organization",
  source_host: "Acme Org",
  source_url: null,
  agent_type: "chat",
  agent_type_label: "Chat",
  task_type: "customer_support",
  task_type_label: "Customer support",
  category: "retail",
  category_label: "Retail",
  license_spdx: "Apache-2.0",
  license_notice: "",
  support_status: "checks_pending",
  support_label: "Checks pending",
  support_note: "",
  can_run: false,
  tasks_count: 40,
  splits: ["train", "test"],
  split_counts: { train: 30, test: 10 },
  rl_access: "not_runnable",
  rl_access_label: "Not runnable",
  release_version: "1.0.0",
  release_status: "locked",
  release_status_label: "Locked release",
  usage_count: 5,
  interest_count: 0,
  user_requested: false,
  is_user_added: false,
  system: false,
  created_at: "2026-12-22T08:00:00Z",
  release: null,
  hub_ref: "@acme/support-world",
  hub_handle: "acme",
  hub_name: "support-world",
  hub_version: "1.0.0",
  can_fork: true,
};

const OFFICIAL_ENTRY = {
  ...ORG_ENTRY,
  id: "rel-official-retail",
  entry_key: "futureagi:retail",
  name: "Retail Customer Support",
  tagline: "Official retail customer support world.",
  description: "Official retail customer support world.",
  source_kind: CATALOGUE_SOURCE_KIND.FUTUREAGI,
  source_label: "Future AGI",
  source_host: "Future AGI",
  system: true,
  hub_ref: "@futureagi/retail",
  hub_handle: "futureagi",
  hub_name: "retail",
  hub_version: "1.0.0",
  can_fork: true,
};

const FORK_RESPONSE = {
  created: true,
  entry_id: "entry-fork-1",
  version_id: "ver-fork-1",
  ref: "@acme/support-world-fork",
  handle: "acme",
  name: "support-world-fork",
  version: "1.0.0",
  title: "Acme Support World (fork)",
  visibility: "private",
  parent_version_id: "ver-parent-1",
  forked_from: {
    ref: "@acme/support-world",
    version: "1.0.0",
    package_digest: "sha256:pkg-source-111",
  },
  environment_release_id: "env-rel-1",
  suite_release_id: "suite-rel-1",
  public_suite_release_id: "pub-suite-rel-1",
  digests: {
    environment_digest: "sha256:env-digest-aaa",
    suite_digest: "sha256:suite-digest-bbb",
    public_suite_digest: "sha256:pub-suite-digest-ccc",
  },
};

const renderWithQuery = (
  ui,
  route = "/dashboard/simulate/environments/templates",
) => {
  window.history.pushState({}, "", route);
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
  return {
    queryClient,
    ...baseRender(
      <QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>,
    ),
  };
};

describe("ForkAction & Environment Hub catalogue integration", () => {
  beforeEach(() => {
    axiosGet.mockReset();
    axiosPost.mockReset();
    enqueueSnackbar.mockReset();
  });

  it("maps organization and community source fallback labels in catalogueParams", () => {
    expect(labelForFilterValue("source", "organization")).toBe("Organization");
    expect(labelForFilterValue("source", "community")).toBe("Community");
  });

  it("includes hub_ref in formatCardMetaLine only for organization and community entries", () => {
    expect(
      formatCardMetaLine({
        source_kind: CATALOGUE_SOURCE_KIND.ORGANIZATION,
        hub_ref: "@org/ops-world-fork",
        tasks_count: 24,
        splits: ["train", "test"],
        rl_access_label: "RL ready",
      }),
    ).toBe("@org/ops-world-fork · 24 tasks · Train / Test · RL ready");

    expect(
      formatCardMetaLine({
        source_kind: CATALOGUE_SOURCE_KIND.COMMUNITY,
        hub_ref: "@partner/ops-world",
        tasks_count: 10,
        splits: ["test"],
        rl_access_label: "Eval only",
      }),
    ).toBe("@partner/ops-world · 10 tasks · Test · Eval only");

    expect(
      formatCardMetaLine({
        source_kind: CATALOGUE_SOURCE_KIND.ORGANIZATION,
        hub_ref: "   ",
        tasks_count: 24,
        splits: ["train", "test"],
        rl_access_label: "RL ready",
      }),
    ).toBe("24 tasks · Train / Test · RL ready");

    expect(
      formatCardMetaLine({
        source_kind: CATALOGUE_SOURCE_KIND.FUTUREAGI,
        hub_ref: "@futureagi/retail",
        tasks_count: 220,
        splits: ["train", "validation", "test"],
        rl_access_label: "RL ready",
      }),
    ).toBe("220 tasks · Train / Validation / Test · RL ready");

    expect(
      formatCardMetaLine({
        source_kind: CATALOGUE_SOURCE_KIND.PUBLIC_BENCHMARK,
        hub_ref: "@futureagi/tau",
        tasks_count: 40,
        splits: ["test"],
        rl_access_label: "Eval only",
      }),
    ).toBe("40 tasks · Test · Eval only");

    expect(
      formatCardMetaLine({
        source_kind: CATALOGUE_SOURCE_KIND.OPEN_ENVIRONMENTS,
        hub_ref: "@external/warehouse",
        tasks_count: null,
        splits: [],
        rl_access_label: "Not runnable",
      }),
    ).toBe("Not runnable");
  });

  it("calls pull, moderate, and publisher claim endpoints with exact PF-24 contracts", async () => {
    axiosPost.mockResolvedValue({ data: { ok: true } });

    await pullEnvHubEntry({
      handle: "@acme",
      name: "support-world",
      version: "1.0.0",
    });
    expect(axiosPost).toHaveBeenCalledWith(
      "/simulate/api/hub/environments/acme/support-world/pull/",
      { version: "1.0.0" },
    );

    await moderateEnvHubEntry({
      handle: "acme",
      name: "support-world",
      action: ENV_HUB_MODERATION_ACTION.YANK,
      version: "1.0.0",
      reason: "Superseded by 1.0.1",
    });
    expect(axiosPost).toHaveBeenCalledWith(
      "/simulate/api/hub/environments/acme/support-world/moderate/",
      {
        action: "yank",
        version: "1.0.0",
        reason: "Superseded by 1.0.1",
      },
    );

    await claimEnvHubPublisher({
      handle: "@acme",
      displayName: "Acme Corp",
    });
    expect(axiosPost).toHaveBeenCalledWith("/simulate/api/hub/publishers/", {
      handle: "acme",
      display_name: "Acme Corp",
      kind: "organization",
    });
  });

  it("hides ForkAction when privateRegistryEnabled is false or entry cannot be forked", () => {
    const hiddenByFlag = renderWithQuery(
      <ForkAction entry={ORG_ENTRY} privateRegistryEnabled={false} canEdit />,
    );
    expect(hiddenByFlag.container.firstChild).toBeNull();
    hiddenByFlag.unmount();

    const hiddenByEntry = renderWithQuery(
      <ForkAction
        entry={{ ...ORG_ENTRY, can_fork: false }}
        privateRegistryEnabled
        canEdit
      />,
    );
    expect(hiddenByEntry.container.firstChild).toBeNull();
    hiddenByEntry.unmount();

    const hiddenByMissingHandle = renderWithQuery(
      <ForkAction
        entry={{ ...ORG_ENTRY, hub_handle: null }}
        privateRegistryEnabled
        canEdit
      />,
    );
    expect(hiddenByMissingHandle.container.firstChild).toBeNull();
  });

  it("disables Fork for viewers without sending a POST request", () => {
    renderWithQuery(
      <ForkAction entry={ORG_ENTRY} privateRegistryEnabled canEdit={false} />,
    );

    const button = screen.getByRole("button", { name: "Fork" });
    expect(button).toBeDisabled();
    fireEvent.click(button);
    expect(axiosPost).not.toHaveBeenCalled();
  });

  it("sends POST .../fork/ with Idempotency-Key, shows loading and error states, retries safely, and displays created fork copy as plain text", async () => {
    const onForked = vi.fn();
    let resolvePending;
    axiosPost
      .mockRejectedValueOnce({
        statusCode: 500,
        detail: "Fork failed temporarily.",
      })
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolvePending = resolve;
          }),
      );

    const { container } = renderWithQuery(
      <ForkAction
        entry={ORG_ENTRY}
        privateRegistryEnabled
        canEdit
        onForked={onForked}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Fork" }));

    const errorAlert = await screen.findByTestId("fork-action-error");
    expect(errorAlert).toHaveTextContent("Fork failed temporarily.");

    const firstCallHeaders = axiosPost.mock.calls[0][2]?.headers;
    expect(firstCallHeaders?.["Idempotency-Key"]).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Fork" }));

    await waitFor(() => {
      expect(screen.getByRole("button", { name: "Forking…" })).toBeDisabled();
    });

    const secondCallHeaders = axiosPost.mock.calls[1][2]?.headers;
    expect(secondCallHeaders?.["Idempotency-Key"]).toBe(
      firstCallHeaders["Idempotency-Key"],
    );
    expect(axiosPost.mock.calls[1][0]).toBe(
      "/simulate/api/hub/environments/acme/support-world/fork/",
    );
    expect(axiosPost.mock.calls[1][1]).toEqual({ version: "1.0.0" });

    resolvePending({
      data: {
        ...FORK_RESPONSE,
        title: '<script>alert("xss")</script>Acme Support World (fork)',
      },
    });

    const resultPanel = await screen.findByTestId("fork-action-result");
    expect(resultPanel).toHaveTextContent("@acme/support-world-fork");
    expect(resultPanel).toHaveTextContent("v1.0.0");
    expect(resultPanel).toHaveTextContent(
      '<script>alert("xss")</script>Acme Support World (fork)',
    );
    expect(resultPanel).toHaveTextContent("sha256:env-digest-aaa");
    expect(resultPanel).toHaveTextContent("sha256:suite-digest-bbb");
    expect(onForked).toHaveBeenCalledTimes(1);
    expect(container.querySelector("script")).toBeNull();
  });

  it("Flow B10: filters Source = Organization, opens entry drawer, presses Fork, sees created copy, and refreshes catalogue", async () => {
    let entries = [OFFICIAL_ENTRY, ORG_ENTRY];
    axiosGet.mockImplementation((url, config = {}) => {
      if (url.includes("/simulate/api/harness-releases/catalogue/")) {
        const source = config.params?.source;
        const filtered = source
          ? entries.filter((entry) => entry.source_kind === source)
          : entries;
        return Promise.resolve({
          data: {
            results: filtered,
            total: entries.length,
            filtered_total: filtered.length,
            facets: {
              source: [
                { value: "futureagi", label: "Future AGI", count: 1 },
                {
                  value: "organization",
                  label: "Organization",
                  count: entries.filter((e) => e.source_kind === "organization")
                    .length,
                },
              ],
            },
            features: {
              private_registry: true,
              community_hub: false,
            },
          },
        });
      }
      return Promise.resolve({ data: {} });
    });

    axiosPost.mockImplementation((url) => {
      if (url.endsWith("/fork/")) {
        const forkedEntry = {
          ...ORG_ENTRY,
          id: "rel-org-support-fork",
          entry_key: "hub:acme/support-world-fork",
          name: FORK_RESPONSE.title,
          hub_ref: FORK_RESPONSE.ref,
          hub_name: FORK_RESPONSE.name,
        };
        entries = [...entries, forkedEntry];
        return Promise.resolve({ data: FORK_RESPONSE });
      }
      return Promise.resolve({ data: {} });
    });

    renderWithQuery(<EnvironmentCatalogueView onBack={vi.fn()} />);

    await screen.findByText("Acme Support World");

    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Source" }));
    fireEvent.click(
      within(screen.getByRole("listbox")).getByRole("option", {
        name: /Organization/,
      }),
    );

    await waitFor(() =>
      expect(window.location.search).toContain("source=organization"),
    );
    expect(
      within(screen.getByLabelText("Active filters")).getByText(
        "Source: Organization",
      ),
    ).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.queryByText("Retail Customer Support")).toBeNull(),
    );

    fireEvent.click(
      screen.getByRole("button", { name: "Open Acme Support World" }),
    );

    const drawer = await waitFor(() => {
      const node = document.querySelector(
        '[data-catalogue-surface="entry-drawer"]',
      );
      expect(node).not.toBeNull();
      return node;
    });

    fireEvent.click(within(drawer).getByRole("button", { name: "Fork" }));

    const resultPanel = await within(drawer).findByTestId("fork-action-result");
    expect(resultPanel).toHaveTextContent("@acme/support-world-fork");
    expect(resultPanel).toHaveTextContent("Acme Support World (fork)");
    // One fork per open drawer: the button cannot fork the same entry again.
    expect(within(drawer).getByRole("button", { name: "Forked" })).toBeDisabled();

    const forkCall = axiosPost.mock.calls.find(([url]) =>
      url.endsWith("/fork/"),
    );
    expect(forkCall).toBeTruthy();
    expect(forkCall[0]).toBe(
      "/simulate/api/hub/environments/acme/support-world/fork/",
    );
    expect(forkCall[2]?.headers?.["Idempotency-Key"]).toBeTruthy();

    fireEvent.click(
      within(resultPanel).getByRole("button", {
        name: "View in Organization catalogue",
      }),
    );

    await waitFor(() =>
      expect(
        document.querySelector('[data-catalogue-surface="entry-drawer"]'),
      ).toBeNull(),
    );
    expect(window.location.search).toContain("source=organization");
    expect(
      await screen.findByText("Acme Support World (fork)"),
    ).toBeInTheDocument();
  });

  it("hides Organization source filter option and Fork button when features.private_registry is false", async () => {
    axiosGet.mockResolvedValue({
      data: {
        results: [OFFICIAL_ENTRY],
        total: 1,
        filtered_total: 1,
        facets: {
          source: [{ value: "futureagi", label: "Future AGI", count: 1 }],
        },
        features: {
          private_registry: false,
          community_hub: false,
        },
      },
    });

    renderWithQuery(<EnvironmentCatalogueView onBack={vi.fn()} />);

    await screen.findByText("Retail Customer Support");

    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Source" }));
    const listbox = screen.getByRole("listbox");
    expect(within(listbox).queryByRole("option", { name: /Organization/ })).toBeNull();
    fireEvent.keyDown(listbox, { key: "Escape" });

    fireEvent.click(
      screen.getByRole("button", { name: "Open Retail Customer Support" }),
    );
    const drawer = await waitFor(() => {
      const node = document.querySelector(
        '[data-catalogue-surface="entry-drawer"]',
      );
      expect(node).not.toBeNull();
      return node;
    });
    expect(within(drawer).queryByRole("button", { name: "Fork" })).toBeNull();
  });

  it("renders ForkAction in CatalogueEntryDrawer for a runnable release-backed Organization entry", async () => {
    const runnableOrgEntry = {
      ...ORG_ENTRY,
      id: "rel-org-runnable",
      entry_key: "release:sha256:runnableorg",
      name: "Certified Org World",
      support_status: "ready_to_run",
      support_label: "Ready to run",
      can_run: true,
      rl_access: "rl_ready",
      rl_access_label: "RL ready",
      release: {
        id: "rel-org-runnable",
        digest: `sha256:${"ab".repeat(32)}`,
        name: "certified_org_world",
        system: false,
        tools: [],
        policy: { parameters: [], agent_rules: [] },
        suites: [
          {
            id: "suite-org-runnable",
            name: "certified_org_world_base",
            scenario_count: 40,
          },
        ],
        catalogue: {
          title: "Certified Org World",
          summary: "Private runnable org world.",
          channel: "chat",
          records: {},
          apps: [],
          example_requests: [],
        },
      },
    };

    axiosGet.mockImplementation((url) => {
      if (url.includes("/simulate/api/harness-releases/catalogue/")) {
        return Promise.resolve({
          data: {
            results: [runnableOrgEntry],
            total: 1,
            filtered_total: 1,
            facets: {
              source: [{ value: "organization", label: "Organization", count: 1 }],
            },
            features: {
              private_registry: true,
              community_hub: false,
            },
          },
        });
      }
      return Promise.resolve({ data: { results: [] } });
    });

    axiosPost.mockResolvedValueOnce({ data: FORK_RESPONSE });

    renderWithQuery(<EnvironmentCatalogueView onBack={vi.fn()} />);

    fireEvent.click(
      await screen.findByRole("button", { name: "Open Certified Org World" }),
    );

    const drawer = await waitFor(() => {
      const node = document.querySelector(
        '[data-catalogue-surface="entry-drawer"]',
      );
      expect(node).not.toBeNull();
      return node;
    });

    expect(within(drawer).getByTestId("ready-panel-stub")).toBeInTheDocument();
    fireEvent.click(within(drawer).getByRole("button", { name: "Fork" }));

    expect(
      await within(drawer).findByTestId("fork-action-result"),
    ).toHaveTextContent("@acme/support-world-fork");
  });

  it("shows both original and forked cards with distinct hub refs and highlights the forked card after returning to Organization catalogue", async () => {
    const sharedRelease = {
      id: "rel-org-ops-world",
      digest: `sha256:${"cd".repeat(32)}`,
      name: "ops_world",
      system: false,
      tools: [],
      policy: { parameters: [], agent_rules: [] },
      suites: [
        {
          id: "suite-org-ops-world",
          name: "ops_world_base",
          scenario_count: 24,
        },
      ],
      catalogue: {
        title: "Org Ops World",
        summary: "Private operations environment.",
        channel: "chat",
        records: {},
        apps: [],
        example_requests: [],
      },
    };

    const originalOpsEntry = {
      ...ORG_ENTRY,
      id: "rel-org-ops-world",
      entry_key: `release:${sharedRelease.digest}`,
      name: "Org Ops World",
      support_status: "ready_to_run",
      support_label: "Ready to run",
      can_run: true,
      tasks_count: 24,
      splits: ["train", "test"],
      split_counts: { train: 18, test: 6 },
      rl_access: "rl_ready",
      rl_access_label: "RL ready",
      release: sharedRelease,
      hub_ref: "@org/ops-world",
      hub_handle: "org",
      hub_name: "ops-world",
      hub_version: "1.0.0",
      can_fork: true,
    };

    const forkedOpsResponse = {
      ...FORK_RESPONSE,
      ref: "@org/ops-world-fork",
      handle: "org",
      name: "ops-world-fork",
      title: "Org Ops World",
      forked_from: {
        ref: "@org/ops-world",
        version: "1.0.0",
        package_digest: "sha256:pkg-ops-111",
      },
    };

    let entries = [originalOpsEntry];

    axiosGet.mockImplementation((url, config = {}) => {
      if (url.includes("/simulate/api/harness-releases/catalogue/")) {
        const source = config.params?.source;
        const filtered = source
          ? entries.filter((entry) => entry.source_kind === source)
          : entries;
        return Promise.resolve({
          data: {
            results: filtered,
            total: entries.length,
            filtered_total: filtered.length,
            facets: {
              source: [
                {
                  value: CATALOGUE_SOURCE_KIND.ORGANIZATION,
                  label: "Organization",
                  count: entries.length,
                },
              ],
            },
            features: {
              private_registry: true,
              community_hub: false,
            },
          },
        });
      }
      return Promise.resolve({ data: { results: [] } });
    });

    axiosPost.mockImplementation((url) => {
      if (url.endsWith("/fork/")) {
        const forkedOpsEntry = {
          ...originalOpsEntry,
          entry_key: "hub:org/ops-world-fork",
          hub_ref: "@org/ops-world-fork",
          hub_name: "ops-world-fork",
        };
        entries = [originalOpsEntry, forkedOpsEntry];
        return Promise.resolve({ data: forkedOpsResponse });
      }
      return Promise.resolve({ data: {} });
    });

    renderWithQuery(
      <EnvironmentCatalogueView onBack={vi.fn()} />,
      "/dashboard/simulate/environments/templates?source=organization",
    );

    const originalCard = await waitFor(() => {
      const node = document.querySelector(
        `li[data-entry-key="${originalOpsEntry.entry_key}"]`,
      );
      expect(node).not.toBeNull();
      return node;
    });
    expect(originalCard).toHaveTextContent("@org/ops-world");

    fireEvent.click(
      within(originalCard).getByRole("button", { name: "Open Org Ops World" }),
    );

    const drawer = await waitFor(() => {
      const node = document.querySelector(
        '[data-catalogue-surface="entry-drawer"]',
      );
      expect(node).not.toBeNull();
      return node;
    });

    fireEvent.click(within(drawer).getByRole("button", { name: "Fork" }));

    const resultPanel = await within(drawer).findByTestId("fork-action-result");
    expect(resultPanel).toHaveTextContent("@org/ops-world-fork");

    fireEvent.click(
      within(resultPanel).getByRole("button", {
        name: "View in Organization catalogue",
      }),
    );

    await waitFor(() =>
      expect(
        document.querySelector('[data-catalogue-surface="entry-drawer"]'),
      ).toBeNull(),
    );

    const forkedCard = await waitFor(() => {
      const node = document.querySelector(
        'li[data-entry-key="hub:org/ops-world-fork"]',
      );
      expect(node).not.toBeNull();
      return node;
    });

    const refreshedOriginalCard = document.querySelector(
      `li[data-entry-key="${originalOpsEntry.entry_key}"]`,
    );
    expect(refreshedOriginalCard).not.toBeNull();
    expect(refreshedOriginalCard).toHaveTextContent("@org/ops-world");
    expect(refreshedOriginalCard).not.toHaveAttribute("data-highlighted");

    expect(forkedCard).toHaveTextContent("Org Ops World");
    expect(forkedCard).toHaveTextContent("@org/ops-world-fork");
    expect(forkedCard).toHaveAttribute("data-highlighted", "true");

    const forkedBanner = screen.getByTestId("catalogue-forked-banner");
    expect(forkedBanner).toHaveTextContent(
      "Forked copy Org Ops World (@org/ops-world-fork) is ready in your Organization catalogue.",
    );

    fireEvent.click(
      within(forkedBanner).getByRole("button", { name: "Open forked copy" }),
    );

    const forkedDrawer = await waitFor(() => {
      const node = document.querySelector(
        '[data-catalogue-surface="entry-drawer"]',
      );
      expect(node).not.toBeNull();
      return node;
    });
    expect(forkedDrawer).toHaveTextContent("@org/ops-world-fork");
  });
});
