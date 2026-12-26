import React from "react";
import { act, render, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import SessionsView from "../Sessions-view";

// A saved view sorted by a column the backend no longer flags sortable
// (e.g. user_id) must not restore that sort: it would be sent as
// sort_params and rejected with a 400 on every request.

const harness = vi.hoisted(() => ({
  api: null,
  gridReady: false,
  gridProps: null,
  observeHeader: {
    activeViewConfig: null,
    registerGetViewConfig: () => {},
    setActiveViewConfig: () => {},
    setHeaderConfig: () => {},
  },
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Admin", user: {} }),
}));
vi.mock("react-helmet-async", () => ({ Helmet: () => null }));
vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => vi.fn(),
  useParams: () => ({ observeId: "project-1" }),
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
  default: () => null,
}));
vi.mock("src/sections/projects/LLMTracing/FilterChips", () => ({
  default: () => null,
}));
vi.mock("src/sections/projects/LLMTracing/SelectAllBanner", () => ({
  default: () => null,
}));
vi.mock("src/sections/projects/LLMTracing/CustomColumnDialog", () => ({
  default: () => null,
}));
// The grid's api exists only once the grid is ready; the backend columns
// arrive later through setColumns (the grid's first fetch).
vi.mock("../Session-grid", async () => {
  const ReactModule = await import("react");
  return {
    default: ReactModule.forwardRef(function SessionGridStub(props, ref) {
      harness.gridProps = props;
      ReactModule.useImperativeHandle(ref, () => ({
        get api() {
          return harness.gridReady ? harness.api : undefined;
        },
      }));
      return null;
    }),
  };
});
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
vi.mock("src/api/project/replay-sessions", () => ({
  useCreateReplaySessions: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("src/api/project/saved-views", async (importOriginal) => ({
  ...(await importOriginal()),
  useCreateSavedView: () => ({ mutate: vi.fn() }),
  useUpdateSavedView: () => ({ mutate: vi.fn() }),
  useUpdateWorkspaceSavedView: () => ({ mutate: vi.fn() }),
  useGetSavedViews: () => ({ data: { custom_views: [] } }),
}));

const queryClient = () =>
  new QueryClient({ defaultOptions: { queries: { retry: false } } });
const tree = (client) => (
  <QueryClientProvider client={client}>
    <React.Suspense fallback={null}>
      <SessionsView />
    </React.Suspense>
  </QueryClientProvider>
);

// Backend column config: `sortable` comes from the session list API.
const BACKEND_COLUMNS = [
  { id: "user_id", name: "User Id", isVisible: true, sortable: false },
  { id: "duration", name: "Duration", isVisible: true, sortable: true },
];
const savedView = (columnState) => ({
  display: { columnState },
  extra_filters: [],
});
const USER_ID_SORTED = [
  { colId: "user_id", width: 180, sort: "asc", sortIndex: 0 },
  { colId: "duration", width: 120, sort: null, sortIndex: null },
];
const DURATION_SORTED = [
  { colId: "duration", width: 120, sort: "desc", sortIndex: 0 },
];
const USER_ID_SORT_DROPPED = [
  { colId: "user_id", width: 180, sort: null, sortIndex: null },
  { colId: "duration", width: 120, sort: null, sortIndex: null },
];

const gridReady = () =>
  act(() => {
    harness.gridReady = true;
    harness.gridProps.onGridReady({ api: harness.api });
  });
const backendColumnsLand = () =>
  act(() => harness.gridProps.setColumns(BACKEND_COLUMNS));
const applied = () => expect(harness.api.applyColumnState).toHaveBeenCalled();
const appliedState = () => harness.api.applyColumnState.mock.calls.at(-1)[0];
const CASES = [
  [
    "drops a sort on a column the backend does not sort",
    USER_ID_SORTED,
    USER_ID_SORT_DROPPED,
  ],
  ["keeps a sort on a sortable column", DURATION_SORTED, DURATION_SORTED],
];

beforeEach(() => {
  harness.api = { applyColumnState: vi.fn() };
  harness.gridReady = false;
  harness.gridProps = null;
  harness.observeHeader.activeViewConfig = null;
  localStorage.clear();
});

describe("Sessions saved view sort restore", () => {
  it.each(CASES)(
    "on a hard refresh into a saved view, %s once the columns land",
    async (_label, saved, expected) => {
      harness.observeHeader.activeViewConfig = savedView(saved);
      render(tree(queryClient()));
      await waitFor(() => expect(harness.gridProps).not.toBeNull());

      // Grid ready before its first fetch: nothing to judge sortability by.
      gridReady();
      expect(harness.api.applyColumnState).not.toHaveBeenCalled();

      backendColumnsLand();
      await waitFor(applied);
      expect(appliedState()).toEqual({ state: expected, applyOrder: true });
    },
  );

  it.each(CASES)(
    "opening a saved view on a loaded grid %s",
    async (_label, saved, expected) => {
      const client = queryClient();
      const { rerender } = render(tree(client));
      await waitFor(() => expect(harness.gridProps).not.toBeNull());
      gridReady();
      backendColumnsLand();

      harness.observeHeader.activeViewConfig = savedView(saved);
      rerender(tree(client));

      await waitFor(applied);
      expect(appliedState()).toEqual({ state: expected, applyOrder: true });
    },
  );
});
