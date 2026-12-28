import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Route, Routes } from "react-router-dom";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
// The page loads the drawer once it is opened: read here, the first test does
// not wait for all of its files.
import "src/sections/projects/TracesDrawer/TracesDrawer";
import MetricDetailPage from "../MetricDetailPage";
import { driver, field, kpi, metric, trend } from "./metricPageFixtures";

const mock = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  read: vi.fn(),
}));
vi.mock("src/utils/axios", () => ({
  default: { get: mock.get, post: mock.post },
  readQuery: mock.read,
  endpoints: {
    derivedMetrics: Object.fromEntries(
      ["detail", "kpi", "trend", "drivers", "fields"].map((name) => [
        name,
        (id) => `/metrics/${id}/${name}`,
      ]),
    ),
    project: {
      traceSessionQuery: (id) => `/sessions/${id}`,
      getSessionEvalLogs: (id) => `/sessions/${id}/evals`,
      getTrace: (id) => `/traces/${id}`,
    },
  },
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    currentOrganizationId: "org-a",
    isReady: true,
  }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: "ws-a",
    currentWorkspaceRole: "workspace_member",
    isReady: true,
  }),
}));
vi.mock("../useMetricsEnabled", () => ({
  useMetricsEnabled: () => ({ enabled: true }),
}));
vi.mock("react-apexcharts", () => ({ default: () => null }));
// The real session screen, with its own session, tab and queries. Only what is
// asked for beside them is replaced.
vi.mock("src/components/observeComments/ObserveCommentsButton", () => ({
  default: () => null,
}));
vi.mock("src/api/scores/scores", async (original) => ({
  ...(await original()),
  useScoresForSource: () => ({ data: [], isLoading: false }),
}));
vi.mock("src/components/traceDetailDrawer/AddLabelDrawer", () => ({
  default: () => null,
}));
vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: () => null,
}));
vi.mock("src/components/traceDetail/TraceDetailPanel", () => ({
  CaptureCoverageNotice: () => null,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/utils/logger", () => ({ default: { debug: vi.fn() } }));

let client;
let responses;
const readMetric = async (url) =>
  url.endsWith("/evals")
    ? { data: { result: { items: [], total: 0, page: 0, page_size: 100 } } }
    : { data: responses[url.split("/").at(-1)] };
const session = () => screen.getByTestId("session-screen").dataset.sessionId;
const words = (id) =>
  screen.findByText(`Question of ${id}`, {}, { timeout: 20_000 });

beforeEach(() => {
  window.history.replaceState({}, "", "/dashboard/metrics/metric-a");
  responses = structuredClone({
    detail: metric,
    kpi,
    trend,
    fields: { results: [field] },
    drivers: {
      provenance: kpi.provenance,
      effective_window: kpi.effective_window,
      results: [driver, { ...driver, unit_id: "session-b" }],
      next_cursor: null,
    },
  });
  mock.get.mockReset().mockImplementation(readMetric);
  mock.post.mockReset().mockResolvedValue({
    data: {
      result: {
        id: "queue-a",
        labels: [
          {
            id: "label-1",
            name: "Helpfulness",
            type: "thumbs_up_down",
            settings: {},
          },
        ],
      },
    },
  });
  mock.read.mockReset().mockImplementation(async (url) => ({
    data: {
      result: {
        response: [
          {
            trace_id: `trace-of-${url.split("/").at(-1)}`,
            input: `Question of ${url.split("/").at(-1)}`,
            output: "A reply",
          },
        ],
        next: false,
        session_metadata: { total_traces: 1 },
      },
    },
  }));
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0, staleTime: 300000 } },
  });
});
afterEach(() => {
  cleanup();
  client.clear();
});

it.each(
  ["detail", "drivers", "fields"].flatMap((resource) =>
    ["success", "error"].map((outcome) => ({ resource, outcome })),
  ),
)(
  "preserves the real drawer's session and Evals tab through a $resource refetch and $outcome",
  async ({ resource, outcome }) => {
    render(
      <QueryClientProvider client={client}>
        <Routes>
          <Route
            path="/dashboard/metrics/:metricId"
            element={<MetricDetailPage />}
          />
        </Routes>
      </QueryClientProvider>,
    );
    await screen.findByTestId("metric-hero");
    fireEvent.click(screen.getByRole("tab", { name: "Drivers" }));
    fireEvent.click(await screen.findByRole("button", { name: "session-a" }));
    expect(await words("session-a")).toBeVisible();
    // Prev and Next go through the drivers of the page.
    expect(screen.getByLabelText("Session 1 of 2")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    expect(await words("session-b")).toBeVisible();
    expect(screen.getByRole("button", { name: "Next" })).toBeDisabled();
    fireEvent.click(screen.getByRole("tab", { name: "Evals" }));
    expect(session()).toBe("session-b");
    expect(screen.getByTestId("session-evals")).toBeVisible();

    let resolve;
    let reject;
    const pending = new Promise((resolvePromise, rejectPromise) => {
      resolve = resolvePromise;
      reject = rejectPromise;
    });
    mock.get.mockImplementation((url) =>
      url.endsWith(`/${resource}`) ? pending : readMetric(url),
    );
    await act(async () => {
      void client.invalidateQueries({
        predicate: ({ queryKey }) => queryKey[4] === resource,
      });
    });
    const label = {
      detail: "metric",
      drivers: "drivers",
      fields: "field metadata",
    }[resource];
    expect(await screen.findByText(`Loading ${label}…`)).toBeVisible();
    await waitFor(() =>
      expect(screen.queryByTestId("session-evals")).not.toBeInTheDocument(),
    );
    expect(screen.queryByText("passed: false")).not.toBeInTheDocument();

    if (outcome === "error") {
      await act(async () => reject({ statusCode: 503 }));
      expect(
        await screen.findByText(
          `Could not load ${label}. Retry or reload the metric.`,
        ),
      ).toBeVisible();
      expect(screen.queryByTestId("session-evals")).not.toBeInTheDocument();
      mock.get.mockImplementation(readMetric);
      fireEvent.click(screen.getByRole("button", { name: `Retry ${label}` }));
    } else {
      await act(async () => resolve({ data: responses[resource] }));
    }

    expect(await screen.findByTestId("session-evals")).toBeVisible();
    expect(session()).toBe("session-b");
    expect(screen.getByRole("tab", { name: "Evals" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.queryByText("Question of session-b")).toBeNull();
    // The list is the page's own: the session query is asked for words alone.
    expect([...new Set(mock.read.mock.calls.map(([url]) => url))]).toEqual([
      "/sessions/session-a",
      "/sessions/session-b",
    ]);
    mock.read.mock.calls.forEach(([, { params }]) =>
      expect(params).toEqual({
        page_number: 0,
        page_size: 10,
        navigation: "none",
      }),
    );

    // An intentional close still clears navigation, unlike a masked read.
    fireEvent.click(screen.getByRole("button", { name: "Close (Esc)" }));
    await waitFor(() =>
      expect(screen.queryByTestId("session-screen")).toBeNull(),
    );
    fireEvent.click(await screen.findByRole("button", { name: "session-a" }));
    expect(await words("session-a")).toBeVisible();
    expect(screen.getByRole("tab", { name: "Conversation" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
  },
);

it("loads the project's labels when somebody annotates a conversation driver from /dashboard/metrics/:metricId", async () => {
  render(
    <QueryClientProvider client={client}>
      <Routes>
        <Route
          path="/dashboard/metrics/:metricId"
          element={<MetricDetailPage />}
        />
      </Routes>
    </QueryClientProvider>,
  );
  await screen.findByTestId("metric-hero");
  fireEvent.click(screen.getByRole("tab", { name: "Drivers" }));
  fireEvent.click(await screen.findByRole("button", { name: "session-a" }));
  expect(await words("session-a")).toBeVisible();
  expect(mock.post).not.toHaveBeenCalled();

  fireEvent.click(screen.getByRole("button", { name: "Annotate" }));
  await waitFor(() =>
    expect(mock.post).toHaveBeenCalledWith(
      "/model-hub/annotation-queues/get-or-create-default/",
      { project_id: metric.project_id },
    ),
  );
  expect(await screen.findByText("Helpfulness")).toBeVisible();
  expect(
    screen.queryByText(/This project has no labels yet/),
  ).not.toBeInTheDocument();
});
