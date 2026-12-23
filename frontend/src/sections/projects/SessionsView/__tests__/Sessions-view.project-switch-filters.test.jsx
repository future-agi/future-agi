import React from "react";
import { render, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import SessionsView from "../Sessions-view";

const harness = vi.hoisted(() => ({
  observeId: "project-a",
  toolbar: [],
  chips: [],
  headerConfig: {},
  toast: vi.fn(),
  observeHeader: {
    activeViewConfig: null,
    registerGetViewConfig: vi.fn(),
    setActiveViewConfig: vi.fn(),
    setHeaderConfig: vi.fn((updater) => {
      harness.headerConfig =
        typeof updater === "function" ? updater(harness.headerConfig) : updater;
    }),
  },
}));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: harness.toast,
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Admin", user: {} }),
}));
vi.mock("react-helmet-async", () => ({ Helmet: () => null }));
vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => vi.fn(),
  useParams: () => ({ observeId: harness.observeId }),
}));
vi.mock("src/routes/hooks/use-url-state", async () => {
  const ReactModule = await import("react");
  return {
    useUrlState: (_key, defaultValue) => ReactModule.useState(defaultValue),
  };
});
vi.mock("src/sections/project/context/ObserveHeaderContext", () => ({
  useObserveHeader: () => harness.observeHeader,
}));
vi.mock("src/sections/projects/LLMTracing/useLLMTracingFilters", async () => {
  const ReactModule = await import("react");
  return {
    useLLMTracingFilters: (defaultFilters, defaultDateFilter) => {
      const [filters, setFilters] = ReactModule.useState(defaultFilters);
      const [dateFilter, setDateFilter] =
        ReactModule.useState(defaultDateFilter);
      return {
        filters,
        setFilters,
        validatedFilters: [],
        dateFilter,
        setDateFilter,
      };
    },
  };
});
vi.mock("src/sections/projects/LLMTracing/ObserveToolbar", () => ({
  default: (props) => {
    harness.toolbar.push(props);
    return null;
  },
}));
vi.mock("src/sections/projects/LLMTracing/FilterChips", () => ({
  default: (props) => {
    harness.chips.push(props);
    return null;
  },
}));
vi.mock("src/sections/projects/LLMTracing/SelectAllBanner", () => ({
  default: () => null,
}));
vi.mock("src/sections/projects/LLMTracing/CustomColumnDialog", () => ({
  default: () => null,
}));
vi.mock("../Session-grid", () => ({ default: () => null }));
vi.mock(
  "src/sections/project-detail/ColumnDropdown/ColumnConfigureDropDown",
  () => ({ default: () => null }),
);
vi.mock("src/sections/projects/UsersView/useProjectFilterField", () => ({
  default: () => null,
}));
vi.mock("src/sections/projects/LLMTracing/useCursorAttributeInventory", () => ({
  useCursorAttributeInventory: () => ({ data: [] }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "workspace-1" }),
}));
vi.mock("src/sections/projects/SessionsView/ReplaySessions/store", () => ({
  useReplaySessionsStoreShallow: (selector) =>
    selector({
      openReplaySessionDrawer: {},
      setIsReplayDrawerCollapsed: vi.fn(),
      setCreatedReplay: vi.fn(),
      setReplayType: vi.fn(),
      setOpenReplaySessionDrawer: vi.fn(),
    }),
  useSessionsGridStore: Object.assign(
    (selector) => selector({ toggledNodes: [], setToggledNodes: vi.fn() }),
    { getState: () => ({ setToggledNodes: vi.fn() }) },
  ),
  useSessionsGridStoreShallow: (selector) =>
    selector({ toggledNodes: [], selectAll: false, setToggledNodes: vi.fn() }),
}));
vi.mock("src/sections/simulate/environments/evidence/ObserveHandoff", () => ({
  default: () => null,
}));
vi.mock("src/sections/annotations/queues/components/add-to-queue-dialog", () => ({
  default: () => null,
}));
vi.mock("src/api/project/project-detail", () => ({
  useGetProjectDetails: () => ({ data: { source: "traces" } }),
}));
vi.mock("src/api/project/saved-views", () => ({
  useUpdateSavedView: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("src/sections/projects/LLMTracing/common", () => ({
  useGetFilterColumns: () => ({ data: { result: [] } }),
  useGetEvalTagList: () => ({ data: { result: [] } }),
}));
vi.mock("src/sections/projects/LLMTracing/hooks/useTopicList", () => ({
  useTopicList: () => ({ topics: [] }),
}));
vi.mock("src/sections/projects/LLMTracing/hooks/useSessionColumns", () => ({
  useSessionColumns: () => ({ columns: [], isLoading: false }),
}));
vi.mock("src/hooks/use-simulation-access", () => ({
  useSimulationAccess: () => ({ canEdit: true }),
}));
vi.mock("src/utils/local-storage", () => ({
  getStorage: () => null,
  setStorage: vi.fn(),
}));

const aliceFilter = {
  column_id: "user_id",
  filter_config: {
    filter_type: "text",
    filter_op: "equals",
    filter_value: "alice",
  },
};

const bobFilter = {
  column_id: "user_id",
  filter_config: {
    filter_type: "text",
    filter_op: "equals",
    filter_value: "bob",
  },
};

describe("SessionsView project switch resets filters", () => {
  beforeEach(() => {
    localStorage.clear();
    harness.observeId = "project-a";
    harness.toolbar = [];
    harness.chips = [];
    harness.headerConfig = {};
    vi.clearAllMocks();
  });

  it("clears project A saved filters when switching to project B with no saved filters, and loads project C saved filters", async () => {
    localStorage.setItem(
      "observe-sessions-filters-project-a",
      JSON.stringify({ extra_filters: [aliceFilter] }),
    );
    localStorage.setItem(
      "observe-sessions-filters-project-c",
      JSON.stringify({ extra_filters: [bobFilter] }),
    );

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const ui = () => (
      <QueryClientProvider client={queryClient}>
        <SessionsView />
      </QueryClientProvider>
    );

    const { rerender } = render(ui());

    await waitFor(() => {
      expect(harness.headerConfig.filterSession).toEqual([aliceFilter]);
    });
    expect(typeof harness.headerConfig.resetFilters).toBe("function");

    // Switch to project B (no saved filters): project A's filter must not carry over.
    harness.observeId = "project-b";
    rerender(ui());

    await waitFor(() => {
      expect(harness.headerConfig.filterSession).toEqual([]);
    });

    // Switch to project C: project C's own saved filter loads cleanly.
    harness.observeId = "project-c";
    rerender(ui());

    await waitFor(() => {
      expect(harness.headerConfig.filterSession).toEqual([bobFilter]);
    });
  });
});
