import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";

const state = vi.hoisted(() => ({
  options: null,
  header: null,
  get: vi.fn(),
  workspace: "workspace-1",
  realQuery: false,
  placeholder: false,
  history: null,
  scroll: null,
  fetchNext: vi.fn(),
  hasNext: false,
  isError: false,
  loading: false,
  fetchingNext: false,
  noData: false,
  pages: null,
  refetch: vi.fn(),
  params: {},
  totalCost: undefined,
  captureCoverage: undefined,
  canEdit: false,
  sessionId: "session-1",
  name: null,
}));
vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useParams: () => state.params,
}));
vi.mock("@tanstack/react-query", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useInfiniteQuery: (options) => {
      state.options = options;
      if (state.realQuery) return actual.useInfiniteQuery(options);
      return {
        isPlaceholderData: state.placeholder,
        isLoading: state.loading,
        isFetchingNextPage: state.fetchingNext,
        data: state.noData
          ? undefined
          : state.pages
            ? { pages: state.pages }
            : {
                pages: [
                  {
                    data: {
                      result: {
                        response: [{ id: "cached-row" }],
                        capture_coverage: state.captureCoverage,
                        session_metadata: {
                          session_id: state.sessionId,
                          name: state.name,
                          next_session_id: "session-2",
                          previous_session_id: "session-0",
                          total_cost: state.totalCost,
                        },
                      },
                    },
                  },
                ],
              },
        fetchNextPage: state.fetchNext,
        hasNextPage: state.hasNext,
        isError: state.isError,
        refetch: state.refetch,
      };
    },
  };
});
vi.mock("src/utils/axios", () => ({
  readQuery: (...args) => state.get(...args),
  default: { get: (...args) => state.get(...args) },
  endpoints: { project: { traceSessionQuery: (id) => `/sessions/${id}/query/` } },
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: state.workspace }),
}));
vi.mock("src/sections/project/useObserveProjectPermissions", () => ({
  default: () => ({ canEdit: state.canEdit }),
}));
// The real hook binds the listener; state.scroll lets a test call the latest
// callback directly.
vi.mock("src/hooks/use-scroll-end", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    useScrollEnd: (callback, deps) => {
      state.scroll = callback;
      return actual.useScrollEnd(callback, deps);
    },
  };
});
vi.mock("./Header", () => ({
  default: (props) => {
    state.header = props;
    return null;
  },
}));
vi.mock("./SessionConversation", () => ({
  default: (props) => {
    state.history = props;
    return (
      <div data-testid="session-history" ref={props.scrollRef}>
        {props.traces.map((row) => row.id).join(",")}
      </div>
    );
  },
}));
vi.mock("./SessionEvalsList", () => ({ default: () => null }));
vi.mock("./Filters", () => ({ default: () => null }));
vi.mock("src/components/InlineAnnotator", () => ({
  default: (props) => {
    state.annotator = props;
    return null;
  },
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("./useTraceDrawerStore", () => ({
  useTraceDrawerStore: () => ({ viewType: "list", setViewType: vi.fn() }),
}));
vi.mock("src/utils/utils", () => ({ formatMs: (value) => value }));
vi.mock("src/utils/logger", () => ({ default: { debug: vi.fn() } }));
import TracesDrawer from "./TracesDrawer";
import {
  QueryClient,
  QueryClientProvider,
  keepPreviousData,
} from "@tanstack/react-query";

const context = {
  workspace_id: "workspace-1",
  project_id: null,
  user_id: "public-user",
  filters: [
    {
      column_id: "company_id",
      property_id: "custom_attribute:company_id",
      source: "traces",
      filter_config: {
        col_type: "SPAN_ATTRIBUTE",
        filter_type: "text",
        filter_op: "in",
        filter_value: [2, 5, 10],
        attribute_value_types: ["number", "number", "number"],
      },
    },
  ],
  sort_params: [{ column_id: "total_tokens", direction: "asc" }],
  cursor_mode: false,
};

describe("Session drawer navigation request", () => {
  beforeEach(() => {
    state.get.mockReset();
    state.workspace = "workspace-1";
    state.realQuery = false;
    state.placeholder = false;
    state.history = null;
    state.annotator = null;
    state.fetchNext.mockReset();
    state.hasNext = false;
    state.isError = false;
    state.loading = false;
    state.fetchingNext = false;
    state.noData = false;
    state.pages = null;
    state.refetch.mockReset();
    state.params = {};
    state.totalCost = undefined;
    state.captureCoverage = undefined;
  });
  it.each([
    [0.000029999999999999997, "$0.00003"],
    [3e-8, "$0.00000003"],
    [2.37e-5, "$0.0000237"],
    [0, "$0.00"],
    [null, "N/A"],
    [undefined, "N/A"],
  ])("formats session cost %s without float noise or false missing values", (cost, display) => {
    state.totalCost = cost;
    render(
      <TracesDrawer
        open
        onClose={vi.fn()}
        rowData={{ session_id: "session-1" }}
      />,
    );
    expect(screen.getByText(`Total Cost: ${display}`, { exact: true })).toBeVisible();
  });
  // The answer says the name (trace_session.py, session_metadata.name).
  it("names the session it moves to with Next or Prev", () => {
    const props = {
      open: true,
      onClose: vi.fn(),
      rowData: { session_id: "session-1", session_name: "clk-sess-5" },
    };
    try {
      state.name = "clk-sess-5";
      const view = render(<TracesDrawer {...props} />);
      expect(state.header.sessionName).toBe("clk-sess-5");
      state.sessionId = "session-2";
      state.name = "clk-sess-6";
      view.rerender(<TracesDrawer {...props} />);
      expect(state.header.sessionName).toBe("clk-sess-6");
    } finally {
      state.sessionId = "session-1";
      state.name = null;
    }
  });
  it("names the opened list row's session, and no other session without a name", () => {
    const props = {
      open: true,
      onClose: vi.fn(),
      rowData: { session_id: "session-1", session_name: "clk-sess-5" },
    };
    const view = render(<TracesDrawer {...props} />);
    expect(state.header.sessionName).toBe("clk-sess-5");
    try {
      // Next: the answer is another session's, which has no name.
      state.sessionId = "session-2";
      view.rerender(<TracesDrawer {...props} />);
      expect(state.header.rowData.session_id).toBe("session-2");
      expect(state.header.sessionName).toBeUndefined();
    } finally {
      state.sessionId = "session-1";
    }
  });
  it("keeps a parent-only session zero scoped to observed requests as children arrive", () => {
    state.totalCost = 0;
    state.captureCoverage = {
      scope: "observed_requests", source_summary_present: true,
      request_count: 0, coverage_unknown: true,
    };
    const props = { open: true, onClose: vi.fn(), rowData: { session_id: "session-1" } };
    const view = render(<TracesDrawer {...props} />);
    expect(screen.getByText("Observed Cost: $0.00", { exact: true })).toBeVisible();
    expect(screen.queryByText("Total Cost: $0.00", { exact: true })).not.toBeInTheDocument();
    expect(screen.getByRole("note", { name: "Capture coverage" })).toHaveTextContent("We haven't received any model calls");
    state.captureCoverage = { ...state.captureCoverage, request_count: 3 };
    state.totalCost = null;
    view.rerender(<TracesDrawer {...props} />);
    expect(screen.getByText("Observed Cost: N/A", { exact: true })).toBeVisible();
    const note = screen.getByRole("note", { name: "Capture coverage" });
    expect(note).toHaveTextContent("Usage counts only the 3 model calls we received");
    expect(note).toHaveTextContent("Some calls may not have been sent");
    expect(note).toHaveTextContent("the agent's own run summary isn't added");
  });
  it.each(["project-1", null])(
    "loads the same-workspace %s session using the provider contract",
    async (projectId) => {
      state.realQuery = true;
      const client = new QueryClient({
        defaultOptions: {
          queries: {
            retry: false,
            gcTime: Infinity,
          },
        },
      });
      const navigationContext = { ...context, project_id: projectId };
      state.get.mockResolvedValue({
        data: {
          result: {
            response: [{ id: "same-workspace-row" }],
            session_metadata: { next_session_id: "session-2" },
          },
        },
      });
      const view = render(
        <QueryClientProvider client={client}>
          <TracesDrawer
            open
            onClose={vi.fn()}
            rowData={{ session_id: "session-1" }}
            navigationContext={navigationContext}
          />
        </QueryClientProvider>,
      );
      try {
        expect(state.options.enabled).toBe(true);
        expect(state.options.queryKey).toContain("workspace-1");
        await waitFor(() =>
          expect(screen.getByTestId("session-history")).toHaveTextContent(
            "same-workspace-row",
          ),
        );
        expect(state.get).toHaveBeenCalledTimes(1);
        expect(state.get).toHaveBeenCalledWith("/sessions/session-1/query/", {
          params: {
            page_number: 0,
            page_size: 10,
            navigation_context: JSON.stringify(navigationContext),
          },
        });
        expect(state.header.hasNextTrace).toBe(true);
      } finally {
        view.unmount();
        client.clear();
      }
    },
  );
  it("keeps the originating context across next/previous requests and cache keys", async () => {
    render(
      <TracesDrawer
        open
        onClose={vi.fn()}
        rowData={{ session_id: "session-1" }}
        navigationContext={context}
      />,
    );
    expect(state.options.queryKey).toContainEqual(context);
    await state.options.queryFn({ pageParam: 0 });
    expect(
      JSON.parse(state.get.mock.calls[0][1].params.navigation_context),
    ).toEqual(context);
    await act(async () => state.header.handleNextTrace());
    await state.options.queryFn({ pageParam: 1 });
    expect(state.get.mock.calls[1][0]).toBe("/sessions/session-2/query/");
    expect(
      JSON.parse(state.get.mock.calls[1][1].params.navigation_context),
    ).toEqual(context);
    await act(async () => state.header.handlePrevTrace());
    expect(state.options.queryKey).toContain("session-0");
  });
  it("steps through the opener's own list, and says why it is open", () => {
    const onNext = vi.fn();
    render(
      <TracesDrawer
        open
        onClose={vi.fn()}
        rowData={{ session_id: "session-1" }}
        onNext={onNext}
        hasNext
        notice={<p>Asha and Ben differ</p>}
      />,
    );
    expect(screen.getByText("Asha and Ben differ")).toBeVisible();
    // The first of the list: nothing before it, whatever the server names.
    expect(state.header).toMatchObject({
      hasPrevTrace: false,
      hasNextTrace: true,
    });
    state.header.handleNextTrace();
    expect(onNext).toHaveBeenCalledTimes(1);
    expect(state.options.queryKey).toContain("session-1");
  });
  it("preserves the request contract without list context", async () => {
    render(
      <TracesDrawer
        open
        onClose={vi.fn()}
        rowData={{ session_id: "session-1" }}
        userIdForUserMode="old-user"
      />,
    );
    await state.options.queryFn({ pageParam: 0 });
    expect(state.get.mock.calls[0][1].params).toEqual({
      page_number: 0,
      page_size: 10,
      user_id: "old-user",
    });
  });
  it("does not send a captured list into a different active workspace", () => {
    state.workspace = "workspace-2";
    render(
      <TracesDrawer
        open
        onClose={vi.fn()}
        rowData={{ session_id: "session-1" }}
        navigationContext={context}
      />,
    );
    expect(state.options.enabled).toBe(false);
    expect(state.header.hasNextTrace).toBe(false);
    expect(state.header.hasPrevTrace).toBe(false);
    expect(state.history.traces).toEqual([]);
    expect(() => state.options.queryFn({ pageParam: 0 })).toThrow(
      "Session list workspace changed",
    );
    expect(state.get).not.toHaveBeenCalled();
    state.scroll();
    expect(state.fetchNext).not.toHaveBeenCalled();
  });
  it("fails closed when a grid row has no originating context", () => {
    render(
      <TracesDrawer
        open
        onClose={vi.fn()}
        rowData={{ session_id: "session-1" }}
        navigationContext={null}
      />,
    );
    expect(state.options.enabled).toBe(false);
    expect(() => state.options.queryFn({ pageParam: 0 })).toThrow(
      "Session list workspace changed",
    );
    expect(state.get).not.toHaveBeenCalled();
    expect(state.history.traces).toEqual([]);
  });

  it.each([
    ["missing authority", undefined, context],
    [
      "missing context workspace",
      "workspace-1",
      { ...context, workspace_id: undefined },
    ],
    [
      "missing project choice",
      "workspace-1",
      { ...context, project_id: undefined },
    ],
    ["invalid filters", "workspace-1", { ...context, filters: null }],
    ["invalid sort", "workspace-1", { ...context, sort_params: null }],
  ])("hides cached rows with %s", (_name, workspace, navigationContext) => {
    state.workspace = workspace;
    render(
      <TracesDrawer
        open
        onClose={vi.fn()}
        rowData={{ session_id: "session-1" }}
        navigationContext={navigationContext}
      />,
    );
    expect(state.options.enabled).toBe(false);
    expect(state.header.hasNextTrace).toBe(false);
    expect(state.header.hasPrevTrace).toBe(false);
    expect(state.history.traces).toEqual([]);
    expect(() => state.options.queryFn({ pageParam: 0 })).toThrow();
    expect(state.get).not.toHaveBeenCalled();
    state.scroll();
    expect(state.fetchNext).not.toHaveBeenCalled();
  });

  it("preserves no-context cached/placeholder rendering without workspace authority", () => {
    state.workspace = undefined;
    state.placeholder = true;
    render(
      <TracesDrawer
        open
        onClose={vi.fn()}
        rowData={{ session_id: "session-1" }}
      />,
    );
    expect(state.options.enabled).toBe(true);
    expect(state.history.traces).toEqual([{ id: "cached-row" }]);
    expect(state.header.hasNextTrace).toBe(true);
    state.scroll();
    expect(state.fetchNext).toHaveBeenCalledTimes(1);
  });

  it.each(["filters", "workspace"])(
    "hides real keepPreviousData on a %s switch without refetch loops",
    async (change) => {
      state.realQuery = true;
      const client = new QueryClient({
        defaultOptions: {
          queries: {
            placeholderData: keepPreviousData,
            staleTime: Infinity,
            retry: false,
            gcTime: Infinity,
          },
        },
      });
      state.get.mockResolvedValueOnce({
        data: {
          result: {
            response: [{ id: "old-context-row" }],
            session_metadata: { next_session_id: "session-2" },
          },
        },
      });
      const ui = (navigationContext) => (
        <QueryClientProvider client={client}>
          <TracesDrawer
            open
            onClose={vi.fn()}
            rowData={{ session_id: "session-1" }}
            navigationContext={navigationContext}
          />
        </QueryClientProvider>
      );
      const view = render(ui(context));
      try {
        await waitFor(() =>
          expect(screen.getByTestId("session-history")).toHaveTextContent(
            "old-context-row",
          ),
        );
        const initialKey = state.options.queryKey;
        view.rerender(ui(JSON.parse(JSON.stringify(context))));
        expect(state.options.queryKey).toEqual(initialKey);
        expect(state.get).toHaveBeenCalledTimes(1);
        expect(client.getQueryCache().getAll()).toHaveLength(1);
        // Pending new data: QueryObserver really supplies old data as placeholder.
        let resolveNext;
        state.get.mockImplementation(
          () =>
            new Promise((resolve) => {
              resolveNext = resolve;
            }),
        );
        if (change === "workspace") state.workspace = "workspace-2";
        view.rerender(
          ui(change === "filters" ? { ...context, filters: [] } : context),
        );
        await waitFor(() => expect(state.history.traces).toEqual([]));
        expect(state.header.hasNextTrace).toBe(false);
        expect(screen.getByTestId("session-history")).not.toHaveTextContent(
          "old-context-row",
        );
        expect(state.options.enabled).toBe(change === "filters");
        state.scroll();
        expect(state.get).toHaveBeenCalledTimes(change === "filters" ? 2 : 1);
        if (change === "filters") {
          await act(async () =>
            resolveNext({
              data: {
                result: {
                  response: [{ id: "new-context-row" }],
                  session_metadata: { next_session_id: "session-3" },
                },
              },
            }),
          );
          await waitFor(() =>
            expect(screen.getByTestId("session-history")).toHaveTextContent(
              "new-context-row",
            ),
          );
          expect(state.header.hasNextTrace).toBe(true);
        }
      } finally {
        view.unmount();
        client.clear();
      }
    },
  );
});

const rowsPage = (count, offset = 0) => ({
  data: {
    result: {
      response: Array.from({ length: count }, (_, i) => ({
        id: `row-${offset + i}`,
      })),
    },
  },
});

const renderSession = (props = {}) =>
  render(
    <TracesDrawer
      open
      onClose={vi.fn()}
      rowData={{ session_id: "session-1" }}
      {...props}
    />,
  );

describe("Session conversation paging", () => {
  beforeEach(() => {
    state.get.mockReset();
    state.workspace = "workspace-1";
    state.realQuery = false;
    state.placeholder = false;
    state.history = null;
    state.annotator = null;
    state.header = null;
    state.fetchNext.mockReset();
    state.hasNext = false;
    state.isError = false;
    state.loading = false;
    state.fetchingNext = false;
    state.noData = false;
    state.pages = null;
    state.refetch.mockReset();
    state.params = {};
    state.totalCost = undefined;
    state.captureCoverage = undefined;
  });

  it("forwards more pages and load errors only while the session is in scope", async () => {
    state.hasNext = true;
    state.isError = true;
    const view = renderSession();
    expect(state.history.hasNextPage).toBe(true);
    expect(state.history.error).toBe(true);
    state.history.onRetry();
    // A later page failed with rows loaded: retry that page, not refetch.
    expect(state.fetchNext).toHaveBeenCalledWith({ cancelRefetch: false });
    expect(state.refetch).not.toHaveBeenCalled();
    view.unmount();
    state.fetchNext.mockClear();

    state.workspace = "workspace-2";
    renderSession({ navigationContext: context });
    expect(state.history.hasNextPage).toBe(false);
    expect(state.history.error).toBe(false);
    await act(async () => {
      await state.history.onLoadAll();
    });
    expect(state.fetchNext).not.toHaveBeenCalled();
  });

  it("refetches on retry when the first page failed and nothing is loaded", () => {
    state.hasNext = true;
    state.isError = true;
    state.noData = true;
    renderSession();
    expect(state.history.error).toBe(true);
    state.history.onRetry();
    expect(state.refetch).toHaveBeenCalledTimes(1);
    expect(state.fetchNext).not.toHaveBeenCalled();
  });

  it("refetches on retry when rows are loaded and no next page remains", () => {
    state.hasNext = false;
    state.isError = true;
    renderSession();
    expect(state.history.traces).toEqual([{ id: "cached-row" }]);
    expect(state.history.hasNextPage).toBe(false);
    expect(state.history.error).toBe(true);
    state.history.onRetry();
    expect(state.refetch).toHaveBeenCalledTimes(1);
    expect(state.fetchNext).not.toHaveBeenCalled();
  });

  it("marks the conversation loaded only once the first page is in", () => {
    const ui = () => (
      <TracesDrawer
        open
        onClose={vi.fn()}
        rowData={{ session_id: "session-1" }}
      />
    );
    state.loading = true;
    state.noData = true;
    const view = render(ui());
    expect(state.history.loaded).toBe(false);

    state.loading = false;
    state.noData = false;
    view.rerender(ui());
    expect(state.history.loaded).toBe(true);
    view.unmount();

    // Pages hidden as out of scope are not a loaded first page.
    state.workspace = "workspace-2";
    renderSession({ navigationContext: context });
    expect(state.history.loaded).toBe(false);
  });

  it("never offers or loads more pages from another context's placeholder rows", async () => {
    state.hasNext = true;
    // Control: the same in-scope context with settled data offers more pages.
    const view = renderSession({ navigationContext: context });
    expect(state.history.hasNextPage).toBe(true);
    view.unmount();

    state.placeholder = true;
    renderSession({ navigationContext: context });
    expect(state.history.traces).toEqual([]);
    expect(state.history.hasNextPage).toBe(false);
    await act(async () => {
      await state.history.onLoadAll();
    });
    expect(state.fetchNext).not.toHaveBeenCalled();
    expect(state.history.loadingAll).toBe(false);
  });

  it("loads all remaining pages, joining any running fetch", async () => {
    state.hasNext = true;
    state.fetchNext
      .mockResolvedValueOnce({
        hasNextPage: true,
        isError: false,
        data: { pages: [rowsPage(10), rowsPage(10, 10)] },
      })
      .mockResolvedValueOnce({
        hasNextPage: false,
        isError: false,
        data: { pages: [rowsPage(10), rowsPage(10, 10), rowsPage(4, 20)] },
      });
    renderSession();
    await act(async () => {
      await state.history.onLoadAll();
    });
    expect(state.fetchNext).toHaveBeenCalledTimes(2);
    expect(state.fetchNext).toHaveBeenNthCalledWith(1, { cancelRefetch: false });
    expect(state.fetchNext).toHaveBeenNthCalledWith(2, { cancelRefetch: false });
    expect(state.history.loadingAll).toBe(false);
  });

  it("stops loading all after a failed page", async () => {
    state.hasNext = true;
    state.fetchNext.mockResolvedValue({
      hasNextPage: true,
      isError: true,
      data: { pages: [rowsPage(10)] },
    });
    renderSession();
    await act(async () => {
      await state.history.onLoadAll();
    });
    expect(state.fetchNext).toHaveBeenCalledTimes(1);
    expect(state.history.loadingAll).toBe(false);
  });

  it("stops loading all once 200 traces are loaded", async () => {
    state.hasNext = true;
    let pages = [rowsPage(10)];
    state.fetchNext.mockImplementation(async () => {
      pages = [...pages, rowsPage(10, pages.length * 10)];
      return { hasNextPage: true, isError: false, data: { pages } };
    });
    renderSession();
    await act(async () => {
      await state.history.onLoadAll();
    });
    // 10 loaded, then 10 per page: the 19th page reaches 200 rows.
    expect(state.fetchNext).toHaveBeenCalledTimes(19);
    expect(pages).toHaveLength(20);
    expect(state.history.loadingAll).toBe(false);
  });

  it("stops loading all when the user moves to another session", async () => {
    state.hasNext = true;
    let resolveFetch;
    state.fetchNext.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveFetch = resolve;
        }),
    );
    renderSession();
    let loading;
    await act(async () => {
      loading = state.history.onLoadAll();
    });
    expect(state.history.loadingAll).toBe(true);
    await act(async () => state.header.handleNextTrace());
    expect(state.history.activeSessionId).toBe("session-2");
    expect(state.history.loadingAll).toBe(false);
    await act(async () => {
      resolveFetch({
        hasNextPage: true,
        isError: false,
        data: { pages: [rowsPage(10), rowsPage(10, 10)] },
      });
      await loading;
    });
    expect(state.fetchNext).toHaveBeenCalledTimes(1);
    expect(state.history.loadingAll).toBe(false);
  });

  it("stops loading all when the drawer closes", async () => {
    state.hasNext = true;
    let resolveFetch;
    state.fetchNext.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveFetch = resolve;
        }),
    );
    const onClose = vi.fn();
    renderSession({ onClose });
    let loading;
    await act(async () => {
      loading = state.history.onLoadAll();
    });
    await act(async () => state.header.onClose());
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(state.history.loadingAll).toBe(false);
    await act(async () => {
      resolveFetch({
        hasNextPage: true,
        isError: false,
        data: { pages: [rowsPage(10), rowsPage(10, 10)] },
      });
      await loading;
    });
    expect(state.fetchNext).toHaveBeenCalledTimes(1);
  });

  // The parent can close the drawer or swap the session through props alone,
  // without handleClose or the arrows. Either must stop a running load-all,
  // and the stopped run must not leave the indicator stuck.
  const pendingThenDone = () => {
    let resolveFetch;
    state.fetchNext
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveFetch = resolve;
          }),
      )
      .mockResolvedValue({
        hasNextPage: false,
        isError: false,
        data: { pages: [rowsPage(10)] },
      });
    return (result) => resolveFetch(result);
  };
  const morePages = {
    hasNextPage: true,
    isError: false,
    data: { pages: [rowsPage(10), rowsPage(10, 10)] },
  };

  it("stops loading all when the parent closes the drawer", async () => {
    state.hasNext = true;
    const resolveFetch = pendingThenDone();
    const ui = (open) => (
      <TracesDrawer
        open={open}
        onClose={vi.fn()}
        rowData={{ session_id: "session-1" }}
      />
    );
    const view = render(ui(true));
    let loading;
    await act(async () => {
      loading = state.history.onLoadAll();
    });
    expect(state.history.loadingAll).toBe(true);
    view.rerender(ui(false));
    await act(async () => {
      resolveFetch(morePages);
      await loading;
    });
    // The page in flight finished; no further page was requested.
    expect(state.fetchNext).toHaveBeenCalledTimes(1);

    view.rerender(ui(true));
    await waitFor(() =>
      expect(screen.getByTestId("session-history")).toBeInTheDocument(),
    );
    expect(state.history.loadingAll).toBe(false);
    await act(async () => {
      await state.history.onLoadAll();
    });
    expect(state.fetchNext).toHaveBeenCalledTimes(2);
    expect(state.history.loadingAll).toBe(false);
  });

  it("stops loading all when the parent swaps the session", async () => {
    state.hasNext = true;
    const resolveFetch = pendingThenDone();
    const ui = (sessionId) => (
      <TracesDrawer
        open
        onClose={vi.fn()}
        rowData={{ session_id: sessionId }}
      />
    );
    const view = render(ui("session-1"));
    let loading;
    await act(async () => {
      loading = state.history.onLoadAll();
    });
    expect(state.history.loadingAll).toBe(true);
    view.rerender(ui("session-9"));
    expect(state.history.activeSessionId).toBe("session-9");
    expect(state.history.loadingAll).toBe(false);
    await act(async () => {
      resolveFetch(morePages);
      await loading;
    });
    expect(state.fetchNext).toHaveBeenCalledTimes(1);
    expect(state.history.loadingAll).toBe(false);

    // The new session can load all on its own.
    await act(async () => {
      await state.history.onLoadAll();
    });
    expect(state.fetchNext).toHaveBeenCalledTimes(2);
  });

  it("does not page on scroll while loading all", async () => {
    state.hasNext = true;
    let resolveFetch;
    state.fetchNext.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveFetch = resolve;
        }),
    );
    renderSession();
    let loading;
    await act(async () => {
      loading = state.history.onLoadAll();
    });
    expect(state.fetchNext).toHaveBeenCalledTimes(1);
    state.scroll();
    expect(state.fetchNext).toHaveBeenCalledTimes(1);
    await act(async () => {
      resolveFetch({
        hasNextPage: false,
        isError: false,
        data: { pages: [rowsPage(10), rowsPage(10, 10)] },
      });
      await loading;
    });
    expect(state.history.loadingAll).toBe(false);
    state.scroll();
    expect(state.fetchNext).toHaveBeenCalledTimes(2);
  });

  // Real scroll events on real nodes: the listener must follow the node and
  // call the latest callback across load-all, a session change and a tab.
  it("pages on scroll from the bound node across load-all, session and tab changes", async () => {
    state.hasNext = true;
    const resolveFetch = pendingThenDone();
    renderSession();
    let loading;
    await act(async () => {
      loading = state.history.onLoadAll();
    });
    expect(state.history.loadingAll).toBe(true);
    expect(state.fetchNext).toHaveBeenCalledTimes(1);
    // While loading all, scrolling does not page.
    fireEvent.scroll(screen.getByTestId("session-history"));
    expect(state.fetchNext).toHaveBeenCalledTimes(1);
    await act(async () => {
      resolveFetch({
        hasNextPage: false,
        isError: false,
        data: { pages: [rowsPage(10), rowsPage(10, 10)] },
      });
      await loading;
    });
    expect(state.history.loadingAll).toBe(false);
    // The listener sees the settled callback without any rebind.
    fireEvent.scroll(screen.getByTestId("session-history"));
    expect(state.fetchNext).toHaveBeenCalledTimes(2);

    // Session change: SessionConversation remounts with a new stream node.
    const before = screen.getByTestId("session-history");
    await act(async () => state.header.handleNextTrace());
    expect(state.history.activeSessionId).toBe("session-2");
    const after = screen.getByTestId("session-history");
    expect(after).not.toBe(before);
    fireEvent.scroll(after);
    expect(state.fetchNext).toHaveBeenCalledTimes(3);
    // The old node is no longer bound.
    fireEvent.scroll(before);
    expect(state.fetchNext).toHaveBeenCalledTimes(3);

    // Tab change: the ref moves to the Evals scroll box.
    fireEvent.click(screen.getByRole("tab", { name: "Evals" }));
    expect(screen.queryByTestId("session-history")).not.toBeInTheDocument();
    const evalsBox = state.history.scrollRef.current;
    expect(evalsBox).toBeInstanceOf(HTMLElement);
    fireEvent.scroll(evalsBox);
    expect(state.fetchNext).toHaveBeenCalledTimes(4);
  });

  it("re-binds scroll paging when the same session row is closed and reopened", async () => {
    state.hasNext = true;
    const ui = (open) => (
      <TracesDrawer
        open={open}
        onClose={vi.fn()}
        rowData={{ session_id: "session-1" }}
      />
    );
    const view = render(ui(true));
    const first = screen.getByTestId("session-history");
    fireEvent.scroll(first);
    expect(state.fetchNext).toHaveBeenCalledTimes(1);

    view.rerender(ui(false));
    // Wait out the exit transition so the closed drawer drops its content.
    await waitFor(() =>
      expect(screen.queryByTestId("session-history")).not.toBeInTheDocument(),
    );
    fireEvent.scroll(first);
    expect(state.fetchNext).toHaveBeenCalledTimes(1);

    // Same row, nothing else changed: only the node is new.
    view.rerender(ui(true));
    const reopened = await screen.findByTestId("session-history");
    expect(reopened).not.toBe(first);
    expect(state.history.activeSessionId).toBe("session-1");
    fireEvent.scroll(reopened);
    expect(state.fetchNext).toHaveBeenCalledTimes(2);
  });

  it("forwards the initial and next-page loading flags", () => {
    const ui = () => (
      <TracesDrawer
        open
        onClose={vi.fn()}
        rowData={{ session_id: "session-1" }}
      />
    );
    state.loading = true;
    state.noData = true;
    const view = render(ui());
    expect(state.history.loading).toBe(true);
    expect(state.history.isFetchingNextPage).toBe(false);

    // Data present: not an initial load, but a next page is in flight.
    state.noData = false;
    state.loading = false;
    state.fetchingNext = true;
    view.rerender(ui());
    expect(state.history.loading).toBe(false);
    expect(state.history.isFetchingNextPage).toBe(true);
  });

  it.each([
    [{ observeId: "p-1" }, undefined, undefined, "p-1"],
    [{ projectId: "p-2", observeId: "p-1" }, undefined, undefined, "p-2"],
    [{ metricId: "m1" }, "p1", undefined, "p1"],
    [{}, undefined, { ...context, project_id: "p1" }, undefined],
  ])(
    "resolves projectId from explicit prop or route params (%o, prop=%s)",
    (params, propProjectId, navCtx, expected) => {
      state.params = params;
      render(
        <TracesDrawer
          open
          onClose={vi.fn()}
          projectId={propProjectId}
          rowData={{ session_id: "session-1" }}
          navigationContext={navCtx}
        />,
      );
      expect(state.history.projectId).toBe(expected);
      expect(state.annotator.projectId).toBe(expected);
    },
  );

  it("passes explicit projectId to InlineAnnotator even when navigationContext is out of workspace scope", () => {
    state.params = { metricId: "m1" };
    render(
      <TracesDrawer
        open
        onClose={vi.fn()}
        projectId="p1"
        rowData={{ session_id: "session-1" }}
        navigationContext={{
          ...context,
          workspace_id: "other-workspace",
          project_id: "p1",
        }}
      />,
    );
    expect(state.annotator.projectId).toBe("p1");
    expect(state.history.traces).toEqual([]);
  });

  it.each([false, true])(
    "passes canEdit=%s from useObserveProjectPermissions to InlineAnnotator",
    (canEdit) => {
      state.canEdit = canEdit;
      render(
        <TracesDrawer
          open
          onClose={vi.fn()}
          projectId="p1"
          rowData={{ session_id: "session-1" }}
        />,
      );
      expect(state.annotator.canEdit).toBe(canEdit);
    },
  );

  it("disables window-focus refetching on the infinite session query", () => {
    render(
      <TracesDrawer
        open
        onClose={vi.fn()}
        projectId="p1"
        rowData={{ session_id: "session-1" }}
      />,
    );
    expect(state.options.refetchOnWindowFocus).toBe(false);
  });

  it("caps scroll-end and load-all paging at 200 loaded traces", async () => {
    state.hasNext = true;
    state.pages = Array.from({ length: 20 }, (_, pageIndex) => ({
      data: {
        result: {
          response: Array.from({ length: 10 }, (_, rowIndex) => ({
            id: `row-${pageIndex}-${rowIndex}`,
          })),
          next: true,
        },
      },
    }));
    render(
      <TracesDrawer
        open
        onClose={vi.fn()}
        projectId="p1"
        rowData={{ session_id: "session-1" }}
      />,
    );
    state.scroll();
    await act(async () => {
      await state.history.onLoadAll();
    });
    expect(state.fetchNext).not.toHaveBeenCalled();
  });

  it("passes projectId and active sessionId to Header so session Comments render", () => {
    render(
      <TracesDrawer
        open
        onClose={vi.fn()}
        projectId="p1"
        rowData={{ session_id: "session-1" }}
      />,
    );
    expect(state.header.projectId).toBe("p1");
    expect(state.header.sessionId).toBe("session-1");

    act(() => {
      state.header.handleNextTrace();
    });
    expect(state.header.projectId).toBe("p1");
    expect(state.header.sessionId).toBe("session-2");
  });

  it("uses caller-supplied onPrev/onNext and hasPrev/hasNext instead of session_metadata neighbors", () => {
    const onPrev = vi.fn();
    const onNext = vi.fn();
    render(
      <TracesDrawer
        open
        onClose={vi.fn()}
        projectId="p1"
        rowData={{ session_id: "session-1" }}
        onPrev={onPrev}
        onNext={onNext}
        hasPrev
        hasNext
      />,
    );

    expect(state.header.hasPrevTrace).toBe(true);
    expect(state.header.hasNextTrace).toBe(true);

    act(() => {
      state.header.handleNextTrace();
    });
    expect(onNext).toHaveBeenCalledTimes(1);
    expect(onPrev).not.toHaveBeenCalled();
    expect(state.header.sessionId).toBe("session-1");

    act(() => {
      state.header.handlePrevTrace();
    });
    expect(onPrev).toHaveBeenCalledTimes(1);
    expect(state.header.sessionId).toBe("session-1");
  });

  it("respects caller boundary flags even when session_metadata has neighbors", () => {
    const onPrev = vi.fn();
    const onNext = vi.fn();
    render(
      <TracesDrawer
        open
        onClose={vi.fn()}
        projectId="p1"
        rowData={{ session_id: "session-1" }}
        onPrev={onPrev}
        onNext={onNext}
        hasPrev={false}
        hasNext={false}
      />,
    );

    expect(state.header.hasPrevTrace).toBe(false);
    expect(state.header.hasNextTrace).toBe(false);

    act(() => {
      state.header.handleNextTrace();
      state.header.handlePrevTrace();
    });
    expect(onNext).not.toHaveBeenCalled();
    expect(onPrev).not.toHaveBeenCalled();
    expect(state.header.sessionId).toBe("session-1");
  });

  it("falls back to session_metadata neighbors when no caller stepping props are passed", () => {
    render(
      <TracesDrawer
        open
        onClose={vi.fn()}
        projectId="p1"
        rowData={{ session_id: "session-1" }}
      />,
    );

    expect(state.header.hasNextTrace).toBe(true);
    expect(state.header.hasPrevTrace).toBe(true);

    act(() => {
      state.header.handlePrevTrace();
    });
    expect(state.header.sessionId).toBe("session-0");
  });
});
