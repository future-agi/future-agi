import {
  afterAll,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import axios, { endpoints } from "src/utils/axios";
import { HOSTED_AGENT_DETAIL } from "src/api/agents/_fixtures/agentDetail";
import AgentVersionsTab from "../AgentVersionsTab";
import { findSameScenarioComparePair } from "../ConfigCompareCard";

vi.mock("src/utils/axios", async () => {
  const actual = await vi.importActual("src/utils/axios");
  return {
    ...actual,
    default: { get: vi.fn(), post: vi.fn() },
    endpoints: actual.endpoints,
  };
});

const auth = { role: "Owner" };
vi.mock("src/auth/hooks", () => ({ useAuthContext: () => auth }));

const enqueueSnackbar = vi.fn();
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  useSnackbar: () => ({ enqueueSnackbar }),
}));

let currentLocation;
const LocationProbe = () => {
  currentLocation = useLocation();
  return null;
};

const renderTab = (search = "") =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <MemoryRouter
        initialEntries={[
          `/dashboard/agents/connected/${HOSTED_AGENT_DETAIL.id}/versions${search}`,
        ]}
      >
        <Routes>
          <Route
            path="/dashboard/agents/connected/:agentId/versions"
            element={<AgentVersionsTab />}
          />
          <Route path="*" element={null} />
        </Routes>
        <LocationProbe />
      </MemoryRouter>
    </QueryClientProvider>,
  );

// The paginated versions list, newest first, as GET .../versions/ sends it.
const [V2, V1] = [...HOSTED_AGENT_DETAIL.versions].sort(
  (a, b) => b.version_number - a.version_number,
);
const DEFAULT_VERSION_DIFF = {
  base_version: { id: V1.id, version_number: 1, version_name: "v1" },
  target_version: { id: V2.id, version_number: 2, version_name: "v2" },
  prompt_diff: {
    has_changes: true,
    added_lines: 1,
    removed_lines: 1,
    unified_diff: "",
    chunks: [
      { type: "removed", line: "Always ask for order ID." },
      { type: "added", line: "Always verify order ID and email." },
    ],
  },
  parameter_diffs: [
    {
      key: "model",
      change_type: "modified",
      base_value: "gpt-4o-mini",
      target_value: "gpt-4o",
    },
  ],
  performance_delta: {
    score: { base: 0.7, target: 0.85, delta: 0.15 },
    pass_rate: { base: 70, target: 85, delta: 15 },
    test_count: { base: 10, target: 10, delta: 0 },
  },
  summary: ["Prompt updated (+1/-1 lines)", "model changed"],
};

const DEFAULT_AGENT_RUNS = {
  results: [
    {
      kind: "run",
      test_execution_id: "run-v2",
      run_number: 2,
      status: "completed",
      environment: { id: "env-1", name: "Support env" },
      environment_version: { id: "env-v1", version_number: 1, label: "v1" },
      agent_version: { id: V2.id, version_number: 2, label: "v2" },
      graded_pass_rate: 85,
    },
    {
      kind: "run",
      test_execution_id: "run-v1",
      run_number: 1,
      status: "completed",
      environment: { id: "env-1", name: "Support env" },
      environment_version: { id: "env-v1", version_number: 1, label: "v1" },
      agent_version: { id: V1.id, version_number: 1, label: "v1" },
      graded_pass_rate: 70,
    },
  ],
};

const servePages = (pages) =>
  axios.get.mockImplementation((url, config) => {
    if (url.endsWith("/versions/diff/")) {
      return Promise.resolve({ data: DEFAULT_VERSION_DIFF });
    }
    if (url.endsWith("/runs/")) {
      if ((config?.params?.limit ?? 0) > 20) {
        return Promise.reject({
          response: {
            status: 400,
            data: { limit: ["Ensure this value is less than or equal to 20."] },
          },
        });
      }
      return Promise.resolve({ data: DEFAULT_AGENT_RUNS });
    }
    if (url.endsWith("/versions/")) {
      const page = config.params.page;
      return Promise.resolve({
        data: {
          count: pages.flat().length,
          next: page < pages.length ? "next" : null,
          previous: null,
          total_pages: pages.length,
          current_page: page,
          results: pages[page - 1],
        },
      });
    }
    const one = [...pages.flat(), V2, V1].find((v) =>
      url.endsWith(`/versions/${v.id}/`),
    );
    if (one) return Promise.resolve({ data: one });
    return Promise.resolve({ data: HOSTED_AGENT_DETAIL });
  });

// jsdom has no layout, so every box measures 0×0 and looks "not scrollable".
// Tests that scroll give the versions list a real-looking size first.
const sizeOf = { scrollHeight: 0, clientHeight: 0 };
const realDescriptors = {};
const fakeListSize = ({ scrollHeight, clientHeight }) => {
  Object.assign(sizeOf, { scrollHeight, clientHeight });
};
beforeAll(() => {
  ["scrollHeight", "clientHeight"].forEach((key) => {
    realDescriptors[key] = Object.getOwnPropertyDescriptor(
      Element.prototype,
      key,
    );
    Object.defineProperty(Element.prototype, key, {
      configurable: true,
      get() {
        return this.dataset?.testid === "versions-scroll" ? sizeOf[key] : 0;
      },
    });
  });
});
afterAll(() => {
  Object.entries(realDescriptors).forEach(([key, d]) => {
    if (d) Object.defineProperty(Element.prototype, key, d);
  });
});

beforeEach(() => {
  axios.get.mockReset();
  axios.post.mockReset();
  enqueueSnackbar.mockReset();
  auth.role = "Owner";
  fakeListSize({ scrollHeight: 800, clientHeight: 300 });
  servePages([[V2, V1]]);
});

describe("AgentVersionsTab", () => {
  it("reads versions from the paginated versions list", async () => {
    renderTab();
    await screen.findAllByTestId("version-entry");
    expect(axios.get).toHaveBeenCalledWith(
      `/simulate/agent-definitions/${HOSTED_AGENT_DETAIL.id}/versions/`,
      { params: { page: 1, limit: 10 }, signal: expect.any(AbortSignal) },
    );
  });

  it("marks the version the page is showing", async () => {
    renderTab("?v=v1-id");
    const [newest, oldest] = await screen.findAllByTestId("version-entry");
    await waitFor(() => expect(oldest).toHaveAttribute("aria-current", "true"));
    expect(newest).not.toHaveAttribute("aria-current");
  });

  it("keeps an off-page selected version pinned to the top", async () => {
    servePages([[V2], [V1]]);
    renderTab("?v=v1-id");
    const labels = () =>
      screen
        .getAllByTestId("version-entry")
        .map((e) => within(e).getByTestId("version-label").textContent);
    await waitFor(() => expect(labels()).toEqual(["v1", "v2"]));
    expect(screen.getAllByTestId("version-entry")[0]).toHaveAttribute(
      "aria-current",
      "true",
    );
    // The filled dot marks the version the page is showing, like a radio.
    const dots = screen.getAllByTestId("version-dot");
    expect(dots[0]).toHaveAttribute("data-selected", "true");
    expect(dots[1]).not.toHaveAttribute("data-selected");

    const list = screen.getByTestId("versions-scroll");
    Object.defineProperty(list, "scrollTop", {
      value: 500,
      configurable: true,
    });
    fireEvent.scroll(list);

    // Its page has loaded, but it stays pinned and isn't listed twice.
    await waitFor(() =>
      expect(axios.get).toHaveBeenCalledWith(
        expect.stringMatching(/\/versions\/$/),
        {
          params: { page: 2, limit: 10 },
          signal: expect.any(AbortSignal),
        },
      ),
    );
    await waitFor(() =>
      expect(screen.queryAllByTestId("version-skeleton")).toHaveLength(0),
    );
    expect(labels()).toEqual(["v1", "v2"]);
  });

  it("doesn't pin a selected version that's on the first page", async () => {
    servePages([[V2, V1]]);
    renderTab("?v=v1-id");
    const labels = () =>
      screen
        .getAllByTestId("version-entry")
        .map((e) => within(e).getByTestId("version-label").textContent);
    await waitFor(() => expect(labels()).toEqual(["v2", "v1"]));
  });

  it("says why the versions couldn't load and retries", async () => {
    let fail = true;
    const ok = axios.get.getMockImplementation();
    axios.get.mockImplementation((url, config) =>
      fail && url.endsWith("/versions/")
        ? Promise.reject({ message: "Versions are unavailable." })
        : ok(url, config),
    );
    renderTab();
    expect(
      await screen.findByText("Couldn't load versions"),
    ).toBeInTheDocument();
    expect(screen.getByText("Versions are unavailable.")).toBeInTheDocument();
    expect(screen.queryByTestId("version-skeleton")).toBeNull();
    fail = false;
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findAllByTestId("version-entry")).toHaveLength(2);
  });

  it("selects a version from its label in the timeline", async () => {
    renderTab();
    const [, oldest] = await screen.findAllByTestId("version-entry");
    fireEvent.click(within(oldest).getByTestId("version-label"));
    await waitFor(() => expect(currentLocation.search).toBe("?v=v1-id"));
    expect(within(oldest).getByTestId("version-label")).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });

  it("shows skeleton rows while the first page loads", async () => {
    axios.get.mockImplementation((url) =>
      url.endsWith("/versions/")
        ? new Promise(() => {})
        : Promise.resolve({ data: HOSTED_AGENT_DETAIL }),
    );
    renderTab();
    expect(
      (await screen.findAllByTestId("version-skeleton")).length,
    ).toBeGreaterThan(0);
    expect(screen.queryByTestId("version-entry")).toBeNull();
    expect(screen.queryByText("No versions yet")).toBeNull();
  });

  it("adds skeleton rows below the list while the next page loads", async () => {
    let releasePage2;
    axios.get.mockImplementation((url, config) => {
      if (!url.endsWith("/versions/"))
        return Promise.resolve({ data: HOSTED_AGENT_DETAIL });
      if (config.params.page === 1) {
        return Promise.resolve({
          data: { count: 2, next: "next", current_page: 1, results: [V2] },
        });
      }
      return new Promise((resolve) => {
        releasePage2 = () =>
          resolve({
            data: { count: 2, next: null, current_page: 2, results: [V1] },
          });
      });
    });
    renderTab();
    await screen.findAllByTestId("version-entry");
    expect(screen.queryByTestId("version-skeleton")).toBeNull();

    const list = screen.getByTestId("versions-scroll");
    Object.defineProperty(list, "scrollTop", {
      value: 500,
      configurable: true,
    });
    fireEvent.scroll(list);

    expect(
      (await screen.findAllByTestId("version-skeleton")).length,
    ).toBeGreaterThan(0);
    releasePage2();
    expect(await screen.findByText("First version")).toBeInTheDocument();
    expect(screen.queryByTestId("version-skeleton")).toBeNull();
  });

  it("keeps loading pages while the list is too short to scroll", async () => {
    fakeListSize({ scrollHeight: 300, clientHeight: 300 });
    servePages([[V2], [V1]]);
    renderTab();
    expect(await screen.findByText("First version")).toBeInTheDocument();
    expect(screen.getAllByTestId("version-entry")).toHaveLength(2);
  });

  it("loads older versions when the list is scrolled to the end", async () => {
    servePages([[V2], [V1]]);
    renderTab();
    await screen.findAllByTestId("version-entry");
    expect(screen.getAllByTestId("version-entry")).toHaveLength(1);
    expect(
      screen.queryByRole("button", { name: "Show older versions" }),
    ).toBeNull();

    const list = screen.getByTestId("versions-scroll");
    Object.defineProperty(list, "scrollTop", {
      value: 500,
      configurable: true,
    });
    fireEvent.scroll(list);

    expect(await screen.findByText("First version")).toBeInTheDocument();
    expect(screen.getAllByTestId("version-entry")).toHaveLength(2);
  });

  it("lists every version, newest first", async () => {
    renderTab();
    expect(await screen.findByText("2 versions")).toBeInTheDocument();
    const entries = screen.getAllByTestId("version-entry");
    expect(
      entries.map((e) => within(e).getByTestId("version-label").textContent),
    ).toEqual(["v2", "v1"]);
  });

  it("marks the latest version and the one in production with neutral tags", async () => {
    renderTab();
    const [newest, oldest] = await screen.findAllByTestId("version-entry");
    expect(within(newest).getByText("Latest")).toBeInTheDocument();
    expect(within(newest).getByText("In production")).toBeInTheDocument();
    expect(within(oldest).queryByText("Latest")).toBeNull();
    expect(within(oldest).queryByText("In production")).toBeNull();
    expect(screen.queryByText("Draft")).toBeNull();
  });

  it("marks a draft version", async () => {
    servePages([[{ ...V2, status: "draft", is_active: false }, V1]]);
    renderTab();
    const [newest] = await screen.findAllByTestId("version-entry");
    expect(within(newest).getByText("Draft")).toBeInTheDocument();
    expect(within(newest).queryByText("In production")).toBeNull();
  });

  it("shows each version's commit message and date", async () => {
    renderTab();
    const [newest] = await screen.findAllByTestId("version-entry");
    expect(within(newest).getByText("Shorter greeting")).toBeInTheDocument();
    expect(within(newest).getByText(/15-10-2026/)).toBeInTheDocument();
  });

  it("opens an older version on the Definition tab through ?v=", async () => {
    renderTab();
    const [, oldest] = await screen.findAllByTestId("version-entry");
    fireEvent.click(
      within(oldest).getByRole("button", { name: "View definition" }),
    );
    expect(currentLocation.pathname).toBe(
      `/dashboard/agents/connected/${HOSTED_AGENT_DETAIL.id}/definition`,
    );
    expect(currentLocation.search).toBe("?v=v1-id");
  });

  it("opens the version in production on the Definition tab with a clean URL", async () => {
    renderTab("?v=v1-id");
    const [newest] = await screen.findAllByTestId("version-entry");
    fireEvent.click(
      within(newest).getByRole("button", { name: "View definition" }),
    );
    expect(currentLocation.pathname).toBe(
      `/dashboard/agents/connected/${HOSTED_AGENT_DETAIL.id}/definition`,
    );
    expect(currentLocation.search).toBe("");
  });

  it("offers Set as production only off the version in production", async () => {
    renderTab();
    const [newest, oldest] = await screen.findAllByTestId("version-entry");
    expect(
      within(newest).queryByRole("button", { name: "Set as production" }),
    ).toBeNull();
    expect(
      within(oldest).getByRole("button", { name: "Set as production" }),
    ).toBeInTheDocument();
  });

  it("sets a version as production after confirming, and says environments stay pinned", async () => {
    axios.post.mockResolvedValue({ data: {} });
    renderTab();
    const [, oldest] = await screen.findAllByTestId("version-entry");
    fireEvent.click(
      within(oldest).getByRole("button", { name: "Set as production" }),
    );
    expect(axios.post).not.toHaveBeenCalled();
    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByText("Set v1 as production?"),
    ).toBeInTheDocument();
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Set as production" }),
    );
    await waitFor(() =>
      expect(axios.post).toHaveBeenCalledWith(
        `/simulate/agent-definitions/${HOSTED_AGENT_DETAIL.id}/versions/v1-id/production/`,
        {},
      ),
    );
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "v1 is now in production. Environments that didn't move keep their version and are offered it.",
        { variant: "success" },
      ),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(currentLocation.search).toBe("");
  });

  it("shows the server's reason when a version can't be set as production", async () => {
    axios.post.mockRejectedValue({
      response: { data: { detail: "Version is discarded." } },
    });
    renderTab();
    const [, oldest] = await screen.findAllByTestId("version-entry");
    fireEvent.click(
      within(oldest).getByRole("button", { name: "Set as production" }),
    );
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Set as production" }),
    );
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith("Version is discarded.", {
        variant: "error",
      }),
    );
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it.each([
    ["names", { id: "env-1", name: "Refund flow" }],
    // The page may not show which environment manages it, only that one does.
    ["does not name", null],
  ])(
    "won't offer Set as production on an agent an environment manages, when the page %s it",
    async (_, managedBy) => {
      const versions = axios.get.getMockImplementation();
      axios.get.mockImplementation((url, config) =>
        url.endsWith(`/agent-definitions/${HOSTED_AGENT_DETAIL.id}/`)
          ? Promise.resolve({
              data: {
                ...HOSTED_AGENT_DETAIL,
                managed_by: managedBy,
                managed_by_environment: true,
              },
            })
          : versions(url, config),
      );
      renderTab();
      const [, oldest] = await screen.findAllByTestId("version-entry");
      await waitFor(() =>
        expect(
          within(oldest).getByRole("button", { name: "View definition" }),
        ).toBeInTheDocument(),
      );
      expect(
        within(oldest).queryByRole("button", { name: "Set as production" }),
      ).toBeNull();
    },
  );

  it("won't offer Set as production to a viewer", async () => {
    auth.role = "workspace_viewer";
    renderTab();
    const [, oldest] = await screen.findAllByTestId("version-entry");
    expect(
      within(oldest).queryByRole("button", { name: "Set as production" }),
    ).toBeNull();
    expect(
      within(oldest).getByRole("button", { name: "View definition" }),
    ).toBeInTheDocument();
  });

  it("keeps Enter on a version's action with the action, not the row", async () => {
    renderTab();
    const [, oldest] = await screen.findAllByTestId("version-entry");
    const action = within(oldest).getByRole("button", {
      name: "Set as production",
    });
    fireEvent.keyDown(action, { key: "Enter" });
    expect(currentLocation.search).toBe("");
  });

  it("shows non-code version diff and links Compare scores to same-scenario run compare", async () => {
    renderTab();
    const region = await screen.findByRole("region", { name: "Compare" });
    expect(within(region).queryByLabelText("Coming soon")).toBeNull();
    expect(await within(region).findByText("model")).toBeInTheDocument();
    expect(within(region).getByText("gpt-4o-mini")).toBeInTheDocument();
    expect(within(region).getByText("gpt-4o")).toBeInTheDocument();
    expect(
      within(region).getByText("+ Always verify order ID and email."),
    ).toBeInTheDocument();
    expect(
      within(region).getByText("- Always ask for order ID."),
    ).toBeInTheDocument();

    const compareScoresBtn = within(region).getByRole("button", {
      name: "Compare scores",
    });
    expect(axios.get).toHaveBeenCalledWith(
      `/simulate/agent-definitions/${HOSTED_AGENT_DETAIL.id}/runs/`,
      { params: { limit: 20 }, signal: expect.any(AbortSignal) },
    );
    fireEvent.click(compareScoresBtn);
    await waitFor(() => {
      expect(currentLocation.pathname).toBe(
        "/dashboard/simulate/environments/env-1/compare",
      );
      expect(currentLocation.search).toBe("?runs=run-v1,run-v2");
    });
  });

  it("lets a non-code version row's Compare action select that version against its predecessor", async () => {
    const V3 = {
      ...V2,
      id: "v3-id",
      version_number: 3,
      version_name_display: "v3",
      commit_message: "Latest version",
      is_active: true,
      is_latest: true,
    };
    const V2Older = { ...V2, is_active: false, is_latest: false };
    servePages([[V3, V2Older, V1]]);
    renderTab("?v=v3-id");

    const entries = await screen.findAllByTestId("version-entry");
    expect(entries).toHaveLength(3);
    const [, v2Row, v1Row] = entries;
    expect(within(v1Row).queryByRole("button", { name: "Compare" })).toBeNull();

    await waitFor(() =>
      expect(axios.get).toHaveBeenCalledWith(
        `/simulate/agent-definitions/${HOSTED_AGENT_DETAIL.id}/versions/diff/`,
        {
          params: { base_version_id: V2.id, target_version_id: V3.id },
          signal: expect.any(AbortSignal),
        },
      ),
    );

    fireEvent.click(within(v2Row).getByRole("button", { name: "Compare" }));

    await waitFor(() =>
      expect(axios.get).toHaveBeenCalledWith(
        `/simulate/agent-definitions/${HOSTED_AGENT_DETAIL.id}/versions/diff/`,
        {
          params: { base_version_id: V1.id, target_version_id: V2.id },
          signal: expect.any(AbortSignal),
        },
      ),
    );
    const region = screen.getByRole("region", { name: "Compare" });
    const [baseSelect, targetSelect] = within(region).getAllByRole("combobox");
    expect(baseSelect).toHaveTextContent("v1");
    expect(targetSelect).toHaveTextContent("v2");
  });

  it("shows an error state when the versionDiff endpoint is missing", async () => {
    const originalVersionDiff = endpoints.agentDefinitions.versionDiff;
    endpoints.agentDefinitions.versionDiff = undefined;
    try {
      renderTab();
      const region = await screen.findByRole("region", { name: "Compare" });
      expect(
        await within(region).findByText("Version diff endpoint is unavailable."),
      ).toBeInTheDocument();
      expect(
        within(region).queryByText(/No configuration or prompt changes/),
      ).toBeNull();
    } finally {
      endpoints.agentDefinitions.versionDiff = originalVersionDiff;
    }
  });

  it("ignores score-delta summary lines in the no-changes empty state", async () => {
    const ok = axios.get.getMockImplementation();
    axios.get.mockImplementation((url, config) =>
      url.endsWith("/versions/diff/")
        ? Promise.resolve({
            data: {
              ...DEFAULT_VERSION_DIFF,
              prompt_diff: {
                has_changes: false,
                added_lines: 0,
                removed_lines: 0,
                unified_diff: "",
                chunks: [],
              },
              parameter_diffs: [],
              summary: ["Score +15%"],
            },
          })
        : ok(url, config),
    );
    renderTab();
    const region = await screen.findByRole("region", { name: "Compare" });
    expect(
      await within(region).findByText(
        "No configuration or prompt changes between v1 and v2.",
      ),
    ).toBeInTheDocument();
    expect(within(region).queryByText("Score +15%")).toBeNull();
  });

  it("pairs only completed runs on the same environment and environment version", () => {
    const baseRun = (overrides) => ({
      testExecutionId: "run-1",
      status: "completed",
      environment: { id: "env-1", name: "Support env" },
      environmentVersion: { id: "env-v2", number: 2 },
      agentVersion: { id: V1.id, number: 1 },
      ...overrides,
    });

    // Running / failed runs are ignored.
    expect(
      findSameScenarioComparePair(
        [
          baseRun({
            testExecutionId: "run-v2-running",
            status: "running",
            agentVersion: { id: V2.id, number: 2 },
          }),
          baseRun({
            testExecutionId: "run-v1-done",
            status: "completed",
            agentVersion: { id: V1.id, number: 1 },
          }),
        ],
        V1.id,
        V2.id,
      ),
    ).toBeNull();

    // Completed runs from different environment versions are not paired.
    expect(
      findSameScenarioComparePair(
        [
          baseRun({
            testExecutionId: "run-v2-env3",
            environmentVersion: { id: "env-v3", number: 3 },
            agentVersion: { id: V2.id, number: 2 },
          }),
          baseRun({
            testExecutionId: "run-v1-env2",
            environmentVersion: { id: "env-v2", number: 2 },
            agentVersion: { id: V1.id, number: 1 },
          }),
        ],
        V1.id,
        V2.id,
      ),
    ).toBeNull();

    // Matching completed runs on the same environment version pair with base first.
    expect(
      findSameScenarioComparePair(
        [
          baseRun({
            testExecutionId: "run-v2-failed",
            status: "failed",
            agentVersion: { id: V2.id, number: 2 },
          }),
          baseRun({
            testExecutionId: "run-v2-ok",
            status: "completed",
            agentVersion: { id: V2.id, number: 2 },
          }),
          baseRun({
            testExecutionId: "run-v1-ok",
            status: "completed",
            agentVersion: { id: V1.id, number: 1 },
          }),
        ],
        V1.id,
        V2.id,
      ),
    ).toEqual({
      envId: "env-1",
      envName: "Support env",
      baseRunId: "run-v1-ok",
      headRunId: "run-v2-ok",
      url: "/dashboard/simulate/environments/env-1/compare?runs=run-v1-ok,run-v2-ok",
    });
  });

  describe("a version whose check failed", () => {
    const failed = { ...V1, preflight_status: "failed" };
    const base = `/simulate/agent-definitions/${HOSTED_AGENT_DETAIL.id}/versions/${V1.id}`;

    beforeEach(() => {
      servePages([[V2, failed]]);
    });

    it("checks it again on Retry and says so", async () => {
      axios.post.mockResolvedValue({ data: {} });
      renderTab();
      const [, oldest] = await screen.findAllByTestId("version-entry");
      fireEvent.click(within(oldest).getByRole("button", { name: "Retry" }));
      await waitFor(() =>
        expect(axios.post).toHaveBeenCalledWith(`${base}/retry/`, {}),
      );
      await waitFor(() =>
        expect(enqueueSnackbar).toHaveBeenCalledWith(
          "v1 is being checked again",
          { variant: "info" },
        ),
      );
    });

    it("discards it only after confirming", async () => {
      axios.post.mockResolvedValue({ data: {} });
      renderTab();
      const [, oldest] = await screen.findAllByTestId("version-entry");
      fireEvent.click(within(oldest).getByRole("button", { name: "Discard" }));
      expect(axios.post).not.toHaveBeenCalled();
      const dialog = await screen.findByRole("dialog");
      fireEvent.click(within(dialog).getByRole("button", { name: "Discard" }));
      await waitFor(() =>
        expect(axios.post).toHaveBeenCalledWith(`${base}/discard/`, {}),
      );
      await waitFor(() =>
        expect(enqueueSnackbar).toHaveBeenCalledWith("v1 discarded", {
          variant: "success",
        }),
      );
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    });

    it("keeps the dialog open and says why a discard was refused", async () => {
      axios.post.mockRejectedValue({
        response: { data: { detail: "v1 is in production" } },
      });
      renderTab();
      const [, oldest] = await screen.findAllByTestId("version-entry");
      fireEvent.click(within(oldest).getByRole("button", { name: "Discard" }));
      const dialog = await screen.findByRole("dialog");
      fireEvent.click(within(dialog).getByRole("button", { name: "Discard" }));
      await waitFor(() =>
        expect(enqueueSnackbar).toHaveBeenCalledWith("v1 is in production", {
          variant: "error",
        }),
      );
      expect(screen.getByRole("dialog")).toBeInTheDocument();
    });

    it("offers Retry read for a failed reading that hit agent_reading_call_limit", async () => {
      const callLimitFailed = {
        ...V1,
        preflight_status: "failed",
        check_failure: {
          code: "agent_reading_call_limit",
          message: "Stopped.",
          retryable: false,
          calls: 61,
          limit: 60,
        },
      };
      servePages([[callLimitFailed]]);
      axios.post.mockResolvedValue({ data: {} });
      renderTab();
      const [entry] = await screen.findAllByTestId("version-entry");
      expect(entry).toHaveTextContent("(61/60 model calls)");
      fireEvent.click(
        within(entry).getByRole("button", { name: "Retry read" }),
      );
      await waitFor(() =>
        expect(axios.post).toHaveBeenCalledWith(`${base}/retry/`, {}),
      );
    });

    it("shows a fallback reason when a failed check has no check_failure detail", async () => {
      renderTab();
      const [, oldest] = await screen.findAllByTestId("version-entry");
      expect(within(oldest).getByTestId("version-check-failure")).toHaveTextContent(
        "Check failed without returning a detail. Try Retry to check again.",
      );
    });

    it("shows the structured check_failure reason instead of the fallback when present", async () => {
      const withReason = {
        ...V1,
        preflight_status: "failed",
        check_failure: {
          code: "credentials_missing",
          message: "Missing credentials: OPENAI_API_KEY",
          retryable: false,
        },
      };
      servePages([[withReason]]);
      renderTab();
      const [entry] = await screen.findAllByTestId("version-entry");
      const reason = within(entry).getByTestId("version-check-failure");
      expect(reason).toHaveTextContent("Missing credentials: OPENAI_API_KEY");
      expect(reason).not.toHaveTextContent(
        "Check failed without returning a detail.",
      );
    });
  });
});
