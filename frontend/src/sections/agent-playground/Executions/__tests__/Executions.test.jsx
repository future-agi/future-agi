import { describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Link, Route, Routes } from "react-router-dom";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";
import Executions from "../Executions";

const { detail } = vi.hoisted(() => ({ detail: vi.fn() }));
vi.mock("../ExecutionDetailView", () => ({
  default: ({ graphId, executionId }) => {
    detail(graphId, executionId);
    return <output>{executionId}</output>;
  },
}));

const row = (id, status = "success") => ({
  id,
  status,
  started_at: "2026-10-23T12:34:00Z",
});
const page = (executions, next = null) => ({
  data: { result: { executions, metadata: { next_page: next } } },
});
const key = (id) => ["agent-playground", "graph-executions", id];

function openHistory() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: Infinity } },
  });
  const pages = {
    a: [page([row("a-latest")], 2), page([row("a-older", "failed")])],
    b: [page([row("b-latest")])],
  };
  const request = vi.spyOn(axios, "get").mockImplementation((url, config) => {
    const id = Object.keys(pages).find(
      (agent) => endpoints.agentPlayground.graphExecutions(agent) === url,
    );
    if (!id) throw new Error(`Unexpected request: ${url}`);
    return Promise.resolve(pages[id][config.params.page_number - 1]);
  });
  client.setQueryData(key("b"), { pages: pages.b, pageParams: [1] });
  detail.mockClear();
  window.history.replaceState({}, "", "/history/a");
  const view = render(
    <QueryClientProvider client={client}>
      <Link to="/history/a">Agent A</Link>
      <Link to="/history/b">Agent B</Link>
      <Routes>
        <Route path="/history/:agentId" element={<Executions />} />
      </Routes>
    </QueryClientProvider>,
  );
  return {
    client,
    pages,
    request,
    close() {
      view.unmount();
      client.clear();
      request.mockRestore();
    },
  };
}

describe("execution history", () => {
  it("follows new arrivals until the user clicks a run, even the current newest", async () => {
    const history = openHistory();
    try {
      await screen.findByText("a-latest");
      history.pages.a[0] = page([row("a-next", "running"), row("a-latest")]);
      await act(() => history.client.invalidateQueries({ queryKey: key("a") }));
      const next = await screen.findByText("Running");
      expect(screen.getByRole("status")).toHaveTextContent("a-next");

      fireEvent.click(next);
      history.pages.a[0] = page([
        row("a-new", "pending"),
        row("a-next", "running"),
        row("a-latest"),
      ]);
      await act(() => history.client.invalidateQueries({ queryKey: key("a") }));
      await screen.findByText("Pending");
      expect(screen.getByRole("status")).toHaveTextContent("a-next");
    } finally {
      history.close();
    }
  });

  it("keeps a run selected from page two when a refetch prepends a newer run", async () => {
    const history = openHistory();
    try {
      await screen.findByText("a-latest");
      // Fire the native scroll event on the scrollable list, not the row.
      let el = screen.getByText("Success");
      while (el && getComputedStyle(el).overflowY !== "auto")
        el = el.parentElement;
      expect(el).not.toBeNull();
      fireEvent.scroll(el);
      fireEvent.click(await screen.findByText("Failed"));
      await screen.findByText("a-older");
      history.pages.a[0] = page([row("a-new", "running"), row("a-latest")], 2);
      await act(() => history.client.invalidateQueries({ queryKey: key("a") }));
      await screen.findByText("Running");
      expect(screen.getByRole("status")).toHaveTextContent("a-older");
    } finally {
      history.close();
    }
  });

  it("selects the new agent's newest run without requesting stale detail on a cached switch", async () => {
    const history = openHistory();
    try {
      await screen.findByText("a-latest");
      fireEvent.click(screen.getByText("Agent B"));
      await screen.findByText("b-latest");
      expect(detail).not.toHaveBeenCalledWith("b", "a-latest");
      fireEvent.click(screen.getByText("Agent A"));
      await waitFor(() =>
        expect(screen.getByRole("status")).toHaveTextContent("a-latest"),
      );
      expect(detail).not.toHaveBeenCalledWith("a", "b-latest");
    } finally {
      history.close();
    }
  });

  it("renders an error state with retry instead of 'No executions yet' when loading fails", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const request = vi
      .spyOn(axios, "get")
      .mockRejectedValueOnce({
        status: false,
        result: "Internal server error",
        statusCode: 500,
      })
      .mockResolvedValueOnce(page([row("a-recovered")]));

    window.history.replaceState({}, "", "/history/a");
    const view = render(
      <QueryClientProvider client={client}>
        <Routes>
          <Route path="/history/:agentId" element={<Executions />} />
        </Routes>
      </QueryClientProvider>,
    );

    try {
      expect(
        await screen.findByText("Couldn't load executions"),
      ).toBeInTheDocument();
      expect(screen.getByRole("alert")).toHaveTextContent(
        "Try again in a moment.",
      );
      expect(screen.queryByText("No executions yet")).not.toBeInTheDocument();

      fireEvent.click(screen.getByRole("button", { name: "Retry" }));
      expect(await screen.findByText("a-recovered")).toBeInTheDocument();
      expect(request).toHaveBeenCalledTimes(2);
    } finally {
      view.unmount();
      client.clear();
      request.mockRestore();
    }
  });

  it("still renders 'No executions yet' when the query succeeds with an empty list", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const request = vi.spyOn(axios, "get").mockResolvedValueOnce(page([]));

    window.history.replaceState({}, "", "/history/a");
    const view = render(
      <QueryClientProvider client={client}>
        <Routes>
          <Route path="/history/:agentId" element={<Executions />} />
        </Routes>
      </QueryClientProvider>,
    );

    try {
      expect(await screen.findByText("No executions yet")).toBeInTheDocument();
      expect(
        screen.queryByText("Couldn't load executions"),
      ).not.toBeInTheDocument();
    } finally {
      view.unmount();
      client.clear();
      request.mockRestore();
    }
  });

  it("keeps loaded executions visible if a background refetch fails", async () => {
    const history = openHistory();
    try {
      await screen.findByText("a-latest");
      history.request.mockRejectedValueOnce({
        status: false,
        result: "Internal server error",
        statusCode: 500,
      });
      await act(() => history.client.invalidateQueries({ queryKey: key("a") }));
      expect(screen.getByRole("status")).toHaveTextContent("a-latest");
      expect(
        screen.queryByText("Couldn't load executions"),
      ).not.toBeInTheDocument();
    } finally {
      history.close();
    }
  });

  it("keeps loaded rows and offers a retry when the next page fails", async () => {
    const history = openHistory();
    try {
      await screen.findByText("a-latest");
      history.request.mockRejectedValueOnce({
        status: false,
        result: "Internal server error",
        statusCode: 500,
      });
      let el = screen.getByText("Success");
      while (el && getComputedStyle(el).overflowY !== "auto")
        el = el.parentElement;
      fireEvent.scroll(el);

      expect(await screen.findByRole("alert")).toHaveTextContent(
        "Couldn't load more executions",
      );
      expect(screen.getByText("Success")).toBeInTheDocument();

      fireEvent.click(screen.getByRole("button", { name: "Retry" }));
      expect(await screen.findByText("Failed")).toBeInTheDocument();
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    } finally {
      history.close();
    }
  });

  it("keeps the error up with a busy button while the first load is retried", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const request = vi
      .spyOn(axios, "get")
      .mockRejectedValueOnce({
        status: false,
        result: "Internal server error",
        statusCode: 500,
      })
      .mockReturnValue(new Promise(() => {}));

    window.history.replaceState({}, "", "/history/a");
    const view = render(
      <QueryClientProvider client={client}>
        <Routes>
          <Route path="/history/:agentId" element={<Executions />} />
        </Routes>
      </QueryClientProvider>,
    );

    try {
      fireEvent.click(await screen.findByRole("button", { name: "Retry" }));
      expect(
        await screen.findByRole("button", { name: /Retrying/ }),
      ).toBeDisabled();
      expect(screen.getByText("Couldn't load executions")).toBeInTheDocument();
    } finally {
      view.unmount();
      client.clear();
      request.mockRestore();
    }
  });
});
