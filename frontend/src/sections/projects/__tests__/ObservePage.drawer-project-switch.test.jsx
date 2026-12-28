import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import {
  MemoryRouter,
  Route,
  Routes,
  useNavigate,
  useParams,
} from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import axios from "src/utils/axios";
import { useGetTraceDetail } from "src/api/project/trace-detail";
import ObservePage from "../ObservePage";
import {
  resetSpanGridStore,
  resetTraceGridStore,
  useLLMTracingStore,
} from "../LLMTracing/states";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn() },
  endpoints: {
    project: {
      getTrace: (id) => `/tracer/trace/${id}/`,
    },
  },
}));

vi.mock("src/routes/hooks", () => ({ usePathname: () => "" }));
vi.mock("src/auth/hooks/use-auth-context", () => {
  const authContext = { user: { id: "user-1" } };
  return {
    useAuthContext: () => authContext,
  };
});
vi.mock("src/components/snackbar", () => {
  const snackbar = { enqueueSnackbar: vi.fn() };
  return {
    useSnackbar: () => snackbar,
  };
});
vi.mock("../../project/context/ObserveHeaderContext", () => {
  const headerContext = { headerConfig: {}, setActiveViewConfig: vi.fn() };
  return {
    useObserveHeader: () => headerContext,
  };
});
vi.mock("../utils/observeAccess", () => ({
  useIsObserveViewer: () => false,
}));
vi.mock("src/components/observe-tabs", () => ({
  ObserveTabBar: () => <div>tab bar</div>,
  ViewConfigModal: () => null,
  TabContextMenu: () => null,
}));
vi.mock("../ReplayDrawer/ReplayDrawer", () => ({ default: () => null }));
vi.mock("../LLMTracing/tabStore", () => {
  const tabState = {
    createModalOpen: false,
    editModalView: null,
    contextMenuAnchor: null,
    isDirty: false,
    openEditModal: vi.fn(),
    closeCreateModal: vi.fn(),
    closeContextMenu: vi.fn(),
    startRenaming: vi.fn(),
  };
  const useTabStore = (selector) =>
    typeof selector === "function" ? selector(tabState) : tabState;
  useTabStore.getState = () => tabState;
  const useTabStoreShallow = (selector) =>
    typeof selector === "function" ? selector(tabState) : tabState;
  return {
    useTabStore,
    useTabStoreShallow,
    resetTabStore: vi.fn(),
  };
});
vi.mock("../SessionsView/ReplaySessions/store", () => ({
  resetReplaySessionsStore: vi.fn(),
  resetSessionsGridStore: vi.fn(),
}));
vi.mock("src/api/project/project-detail", () => {
  const projectDetailResult = { data: undefined, error: null };
  return {
    useGetProjectDetails: () => projectDetailResult,
  };
});
vi.mock("src/api/project/saved-views", () => {
  const savedViewsResult = { data: undefined };
  const savedViewResult = { data: undefined, isLoading: false, isError: false };
  const mutationResult = { mutateAsync: vi.fn() };
  const refreshFn = vi.fn();
  const unavailableError = { kind: "unavailable_record" };
  return {
    useGetWorkspaceSavedViews: () => savedViewsResult,
    useRefreshSavedViews: () => refreshFn,
    classifySavedViewError: () => unavailableError,
    resolveExpectedRevision: vi.fn(),
    SAVED_VIEWS_KEY: "saved-views",
    savedViewsKey: (id) => ["saved-views", id],
    useGetSavedViews: () => savedViewsResult,
    useGetSavedView: () => savedViewResult,
    useCreateSavedView: () => mutationResult,
    useUpdateSavedView: () => mutationResult,
    useDeleteSavedView: () => mutationResult,
    removeSavedViewFromCache: vi.fn(),
  };
});

// Mirrors ObserveHeader.handleProjectChange: synchronously resets per-project
// stores (including useLLMTracingStore) before calling navigate().
vi.mock("../ObserveHeader", () => ({
  default: function MockObserveHeader() {
    const navigate = useNavigate();
    return (
      <div>
        <button
          type="button"
          onClick={() => {
            resetTraceGridStore();
            resetSpanGridStore();
            useLLMTracingStore.getState().resetStates();
            window.history.replaceState(
              null,
              "",
              "/dashboard/observe/proj-B/llm-tracing",
            );
            navigate("/dashboard/observe/proj-B/llm-tracing");
          }}
        >
          switch to B
        </button>
        <button
          type="button"
          onClick={() => {
            window.history.replaceState(
              null,
              "",
              '/dashboard/observe/proj-A/llm-tracing?traceDetailDrawerOpen={"traceId":"trace-T"}',
            );
            navigate(
              '/dashboard/observe/proj-A/llm-tracing?traceDetailDrawerOpen={"traceId":"trace-T"}',
            );
          }}
        >
          back to A with drawer param
        </button>
      </div>
    );
  },
}));

function TraceDrawerProbe() {
  const { observeId } = useParams();
  const drawer = useLLMTracingStore((s) => s.traceDetailDrawerOpen);
  const traceId = drawer?.traceId ?? null;
  const { data } = useGetTraceDetail(traceId, { projectId: observeId });
  if (!traceId) {
    return <div data-testid="drawer-closed">closed on {observeId}</div>;
  }
  return (
    <div data-testid="drawer-open">
      {observeId}:{traceId}:{data?.label ?? "loading"}
    </div>
  );
}

describe("ObservePage trace drawer across project switches", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useLLMTracingStore.getState().resetStates();
    window.history.replaceState(null, "", "/dashboard/observe/proj-A/llm-tracing");
  });

  afterEach(() => {
    useLLMTracingStore.getState().resetStates();
    window.history.replaceState(null, "", "/");
  });

  it("closes the drawer before switching projects without fetching trace T under project B, and restores on Back", async () => {
    axios.get.mockResolvedValue({
      data: { result: { label: "trace-T-from-A" } },
    });

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={["/dashboard/observe/proj-A/llm-tracing"]}>
          <Routes>
            <Route
              path="/dashboard/observe/:observeId"
              element={<ObservePage />}
            >
              <Route path="llm-tracing" element={<TraceDrawerProbe />} />
            </Route>
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    // Open trace T in project A.
    useLLMTracingStore
      .getState()
      .setTraceDetailDrawerOpen({ traceId: "trace-T" });

    await waitFor(() =>
      expect(screen.getByTestId("drawer-open")).toHaveTextContent(
        "proj-A:trace-T:trace-T-from-A",
      ),
    );
    expect(axios.get).toHaveBeenCalledWith("/tracer/trace/trace-T/", {
      params: { project_id: "proj-A" },
    });

    // Switch to project B via header picker.
    axios.get.mockClear();
    fireEvent.click(screen.getByRole("button", { name: "switch to B" }));

    await waitFor(() =>
      expect(screen.getByTestId("drawer-closed")).toHaveTextContent(
        "closed on proj-B",
      ),
    );
    expect(useLLMTracingStore.getState().traceDetailDrawerOpen).toBeNull();
    expect(axios.get).not.toHaveBeenCalledWith("/tracer/trace/trace-T/", {
      params: { project_id: "proj-B" },
    });

    // Navigate back to project A with the drawer query param present in the URL.
    fireEvent.click(
      screen.getByRole("button", { name: "back to A with drawer param" }),
    );

    await waitFor(() =>
      expect(screen.getByTestId("drawer-open")).toHaveTextContent(
        "proj-A:trace-T:trace-T-from-A",
      ),
    );
    expect(useLLMTracingStore.getState().traceDetailDrawerOpen).toEqual({
      traceId: "trace-T",
    });
  });
});
