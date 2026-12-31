import { afterEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useNavigate } from "react-router";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  delete: vi.fn(),
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get, delete: mocks.delete },
  endpoints: {
    performanceReport: {
      list: (modelId) => `/model-hub/performance/report/${modelId}/`,
      delete: (modelId, reportId) =>
        `/model-hub/performance/report/${modelId}/${reportId}/`,
    },
  },
}));

vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: (...args) => mocks.enqueueSnackbar(...args),
}));

vi.mock("src/components/iconify", () => ({
  default: () => null,
}));

vi.mock("src/components/loading-screen", () => ({
  LoadingScreen: () => <div data-testid="reports-loading">Loading reports</div>,
}));

import PerformanceReportView from "../PerformanceReportView";

const clients = [];

const createClient = () => {
  const client = new QueryClient({
    defaultOptions: {
      queries: {
        staleTime: 5 * 1000,
        gcTime: 60 * 1000,
        retry: false,
      },
      mutations: {
        retry: false,
      },
    },
  });
  clients.push(client);
  return client;
};

const reportItem = (id, name) => ({
  id,
  name,
  created_at: "2026-01-15T10:00:00Z",
});

const pageReply = (results, { page = 1, next = null } = {}) => ({
  data: { results, current_page: page, next },
});

const cachedKeys = (client) => {
  const queries = client.getQueryCache().getAll();
  return queries.map((q) => q.queryKey);
};

function ModelSwitcher() {
  const navigate = useNavigate();
  return (
    <div>
      <button
        type="button"
        onClick={() => navigate("/dashboard/models/model-a/report")}
      >
        Open Model A
      </button>
      <button
        type="button"
        onClick={() => navigate("/dashboard/models/model-b/report")}
      >
        Open Model B
      </button>
    </div>
  );
}

const mountAt = (initialPath, sharedClient, { withSwitcher = false } = {}) => {
  const client = sharedClient ?? createClient();
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[initialPath]}>
        {withSwitcher && <ModelSwitcher />}
        <Routes>
          <Route
            path="/dashboard/models/:id/report"
            element={<PerformanceReportView />}
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { client, ...view };
};

afterEach(() => {
  clients.splice(0).forEach((client) => client.clear());
  vi.clearAllMocks();
});

describe("PerformanceReportView query key scoping", () => {
  it("fetches Model B on in-place model switch within staleTime", async () => {
    let resolveModelB;
    const modelBPromise = new Promise((resolve) => {
      resolveModelB = resolve;
    });

    mocks.get.mockImplementation((url) => {
      if (url.includes("/model-a/")) {
        return Promise.resolve(
          pageReply([reportItem("report-a", "Model A Report")]),
        );
      }
      return modelBPromise;
    });

    const { client } = mountAt("/dashboard/models/model-a/report", undefined, {
      withSwitcher: true,
    });

    expect(await screen.findByText("Model A Report")).toBeInTheDocument();
    expect(mocks.get).toHaveBeenCalledTimes(1);
    expect(mocks.get).toHaveBeenCalledWith(
      "/model-hub/performance/report/model-a/",
      { params: { search_query: "", page: 1 } },
    );
    expect(cachedKeys(client)).toEqual([
      ["performance-report-list", "model-a", ""],
    ]);

    fireEvent.click(screen.getByRole("button", { name: "Open Model B" }));

    expect(screen.getByTestId("reports-loading")).toBeInTheDocument();
    expect(screen.queryByText("Model A Report")).not.toBeInTheDocument();
    await waitFor(() => expect(mocks.get).toHaveBeenCalledTimes(2));
    expect(mocks.get).toHaveBeenLastCalledWith(
      "/model-hub/performance/report/model-b/",
      { params: { search_query: "", page: 1 } },
    );

    await act(async () => {
      resolveModelB(pageReply([reportItem("report-b", "Model B Report")]));
    });

    expect(await screen.findByText("Model B Report")).toBeInTheDocument();
    expect(screen.queryByText("Model A Report")).not.toBeInTheDocument();
    expect(cachedKeys(client)).toEqual([
      ["performance-report-list", "model-a", ""],
      ["performance-report-list", "model-b", ""],
    ]);

    fireEvent.click(screen.getByRole("button", { name: "Open Model A" }));
    expect(await screen.findByText("Model A Report")).toBeInTheDocument();
    expect(mocks.get).toHaveBeenCalledTimes(2);
  });

  it("fetches Model B on remount without flashing Model A", async () => {
    const sharedClient = createClient();
    let resolveModelB;
    const modelBPromise = new Promise((resolve) => {
      resolveModelB = resolve;
    });

    mocks.get.mockImplementation((url) => {
      if (url.includes("/model-a/")) {
        return Promise.resolve(
          pageReply([reportItem("report-a", "Alpha Report")]),
        );
      }
      return modelBPromise;
    });

    const first = mountAt("/dashboard/models/model-a/report", sharedClient);
    expect(await screen.findByText("Alpha Report")).toBeInTheDocument();
    first.unmount();

    mountAt("/dashboard/models/model-b/report", sharedClient);
    expect(screen.getByTestId("reports-loading")).toBeInTheDocument();
    expect(screen.queryByText("Alpha Report")).not.toBeInTheDocument();
    await waitFor(() => expect(mocks.get).toHaveBeenCalledTimes(2));

    await act(async () => {
      resolveModelB(pageReply([reportItem("report-b", "Beta Report")]));
    });

    expect(await screen.findByText("Beta Report")).toBeInTheDocument();
    expect(screen.queryByText("Alpha Report")).not.toBeInTheDocument();
  });

  it("invalidates only the active model on report deletion", async () => {
    let modelBReads = 0;
    mocks.get.mockImplementation((url) => {
      if (url.includes("/model-a/")) {
        return Promise.resolve(
          pageReply([reportItem("report-a", "Model A Report")]),
        );
      }
      modelBReads += 1;
      if (modelBReads === 1) {
        return Promise.resolve(
          pageReply([reportItem("report-b", "Model B Report")]),
        );
      }
      return Promise.resolve(pageReply([]));
    });
    mocks.delete.mockResolvedValueOnce({ data: {} });

    const { client } = mountAt("/dashboard/models/model-a/report", undefined, {
      withSwitcher: true,
    });

    expect(await screen.findByText("Model A Report")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Open Model B" }));
    expect(await screen.findByText("Model B Report")).toBeInTheDocument();
    expect(mocks.get).toHaveBeenCalledTimes(2);

    fireEvent.click(screen.getByRole("button", { name: "Delete" }));

    await waitFor(() => expect(mocks.delete).toHaveBeenCalledTimes(1));
    expect(mocks.delete).toHaveBeenCalledWith(
      "/model-hub/performance/report/model-b/report-b/",
    );
    await waitFor(() =>
      expect(mocks.enqueueSnackbar).toHaveBeenCalledWith(
        "Report deleted successfully",
        { variant: "success" },
      ),
    );
    await waitFor(() => expect(mocks.get).toHaveBeenCalledTimes(3));
    expect(mocks.get).toHaveBeenLastCalledWith(
      "/model-hub/performance/report/model-b/",
      { params: { search_query: "", page: 1 } },
    );
    await waitFor(() =>
      expect(screen.queryByText("Model B Report")).not.toBeInTheDocument(),
    );
    await waitFor(() => expect(client.isFetching()).toBe(0));

    const modelAKey = ["performance-report-list", "model-a", ""];
    expect(client.getQueryState(modelAKey)?.isInvalidated).toBe(false);

    fireEvent.click(screen.getByRole("button", { name: "Open Model A" }));
    expect(await screen.findByText("Model A Report")).toBeInTheDocument();
    expect(mocks.get).toHaveBeenCalledTimes(3);
  });
});
