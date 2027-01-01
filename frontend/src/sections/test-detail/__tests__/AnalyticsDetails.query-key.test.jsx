import PropTypes from "prop-types";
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
}));

vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get },
  endpoints: {
    testExecutions: {
      executionAnalytics: (testId) =>
        `/simulate/run-tests/${testId}/eval-summary/`,
    },
  },
}));

vi.mock(
  "src/sections/develop-detail/DatasetSummaryTab/EvalsCard/EvalsCardGraphs",
  () => {
    function MockEvalsCardGraphs({ data, isPending, isLoading }) {
      if (isPending || isLoading) {
        return <div data-testid="analytics-loading">Loading analytics</div>;
      }
      const summary = (data ?? [])
        .map((item) => `${item.name}:${item.total_avg}`)
        .join(",");
      return <div data-testid="analytics-results">{summary}</div>;
    }
    MockEvalsCardGraphs.propTypes = {
      data: PropTypes.arrayOf(
        PropTypes.shape({
          name: PropTypes.string,
          total_avg: PropTypes.number,
        }),
      ),
      isPending: PropTypes.bool,
      isLoading: PropTypes.bool,
    };
    return { default: MockEvalsCardGraphs };
  },
);

import AnalyticsDetails from "../AnalyticsDetails";

const clients = [];

const createClient = () => {
  const client = new QueryClient({
    defaultOptions: {
      queries: {
        staleTime: 5 * 1000,
        gcTime: 60 * 1000,
        retry: false,
      },
    },
  });
  clients.push(client);
  return client;
};

const analyticsReply = (items) => ({
  data: { result: items },
});

const cachedKeys = (client) => {
  const queries = client.getQueryCache().getAll();
  return queries.map((q) => q.queryKey);
};

function RunSwitcher() {
  const navigate = useNavigate();
  return (
    <div>
      <button
        type="button"
        onClick={() =>
          navigate("/dashboard/simulate/test/test-1/exec-a/analytics")
        }
      >
        Open Run A
      </button>
      <button
        type="button"
        onClick={() =>
          navigate("/dashboard/simulate/test/test-1/exec-b/analytics")
        }
      >
        Open Run B
      </button>
    </div>
  );
}

const mountAt = (initialPath, sharedClient, { withSwitcher = false } = {}) => {
  const client = sharedClient ?? createClient();
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[initialPath]}>
        {withSwitcher && <RunSwitcher />}
        <Routes>
          <Route
            path="/dashboard/simulate/test/:testId/:executionId/analytics"
            element={<AnalyticsDetails />}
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

describe("AnalyticsDetails query key scoping", () => {
  it("fetches Run B on in-place run switch within staleTime", async () => {
    let resolveRunB;
    const runBPromise = new Promise((resolve) => {
      resolveRunB = resolve;
    });

    mocks.get.mockImplementation((_url, config) => {
      if (config?.params?.execution_id === "exec-a") {
        return Promise.resolve(
          analyticsReply([{ name: "Accuracy", total_avg: 91 }]),
        );
      }
      return runBPromise;
    });

    const { client } = mountAt(
      "/dashboard/simulate/test/test-1/exec-a/analytics",
      undefined,
      { withSwitcher: true },
    );

    expect(await screen.findByText("Accuracy:91")).toBeInTheDocument();
    expect(mocks.get).toHaveBeenCalledTimes(1);
    expect(mocks.get).toHaveBeenCalledWith(
      "/simulate/run-tests/test-1/eval-summary/",
      { params: { execution_id: "exec-a" } },
    );
    expect(cachedKeys(client)).toEqual([
      ["test-execution-analytics", "test-1", "exec-a"],
    ]);

    fireEvent.click(screen.getByRole("button", { name: "Open Run B" }));

    expect(screen.getByTestId("analytics-loading")).toBeInTheDocument();
    expect(screen.queryByText("Accuracy:91")).not.toBeInTheDocument();
    await waitFor(() => expect(mocks.get).toHaveBeenCalledTimes(2));
    expect(mocks.get).toHaveBeenLastCalledWith(
      "/simulate/run-tests/test-1/eval-summary/",
      { params: { execution_id: "exec-b" } },
    );

    await act(async () => {
      resolveRunB(analyticsReply([{ name: "Accuracy", total_avg: 42 }]));
    });

    expect(await screen.findByText("Accuracy:42")).toBeInTheDocument();
    expect(screen.queryByText("Accuracy:91")).not.toBeInTheDocument();
    expect(cachedKeys(client)).toEqual([
      ["test-execution-analytics", "test-1", "exec-a"],
      ["test-execution-analytics", "test-1", "exec-b"],
    ]);

    fireEvent.click(screen.getByRole("button", { name: "Open Run A" }));
    expect(await screen.findByText("Accuracy:91")).toBeInTheDocument();
    expect(mocks.get).toHaveBeenCalledTimes(2);
  });

  it("fetches Run B on remount without flashing Run A", async () => {
    const sharedClient = createClient();
    let resolveRunB;
    const runBPromise = new Promise((resolve) => {
      resolveRunB = resolve;
    });

    mocks.get.mockImplementation((_url, config) => {
      if (config?.params?.execution_id === "exec-a") {
        return Promise.resolve(
          analyticsReply([{ name: "Faithfulness", total_avg: 88 }]),
        );
      }
      return runBPromise;
    });

    const first = mountAt(
      "/dashboard/simulate/test/test-1/exec-a/analytics",
      sharedClient,
    );
    expect(await screen.findByText("Faithfulness:88")).toBeInTheDocument();
    first.unmount();

    mountAt("/dashboard/simulate/test/test-1/exec-b/analytics", sharedClient);
    expect(screen.getByTestId("analytics-loading")).toBeInTheDocument();
    expect(screen.queryByText("Faithfulness:88")).not.toBeInTheDocument();
    await waitFor(() => expect(mocks.get).toHaveBeenCalledTimes(2));

    await act(async () => {
      resolveRunB(analyticsReply([{ name: "Faithfulness", total_avg: 33 }]));
    });

    expect(await screen.findByText("Faithfulness:33")).toBeInTheDocument();
    expect(screen.queryByText("Faithfulness:88")).not.toBeInTheDocument();
  });

  it("scopes cache entries by both testId and executionId", async () => {
    const sharedClient = createClient();
    mocks.get.mockImplementation((url) => {
      if (url.includes("/test-1/")) {
        return Promise.resolve(
          analyticsReply([{ name: "Tone", total_avg: 95 }]),
        );
      }
      return Promise.resolve(analyticsReply([{ name: "Tone", total_avg: 60 }]));
    });

    const first = mountAt(
      "/dashboard/simulate/test/test-1/exec-a/analytics",
      sharedClient,
    );
    expect(await screen.findByText("Tone:95")).toBeInTheDocument();
    first.unmount();

    mountAt("/dashboard/simulate/test/test-2/exec-a/analytics", sharedClient);
    expect(await screen.findByText("Tone:60")).toBeInTheDocument();
    expect(mocks.get).toHaveBeenCalledTimes(2);
    expect(mocks.get).toHaveBeenLastCalledWith(
      "/simulate/run-tests/test-2/eval-summary/",
      { params: { execution_id: "exec-a" } },
    );
    expect(cachedKeys(sharedClient)).toEqual([
      ["test-execution-analytics", "test-1", "exec-a"],
      ["test-execution-analytics", "test-2", "exec-a"],
    ]);
  });
});
