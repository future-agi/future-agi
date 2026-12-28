import React from "react";
import { act, render, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import SessionsView from "../Sessions-view";

const harness = vi.hoisted(() => ({
  toolbar: [],
  observeHeader: {
    activeViewConfig: null,
    registerGetViewConfig: vi.fn(),
    setActiveViewConfig: vi.fn(),
    setHeaderConfig: vi.fn(),
  },
}));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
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
  default: (props) => {
    harness.toolbar.push(props);
    return null;
  },
}));
vi.mock("src/sections/projects/LLMTracing/FilterChips", () => ({
  default: () => null,
}));
vi.mock(
  "src/sections/projects/LLMTracing/GraphSection/CompareGraphPair",
  () => ({ default: () => null }),
);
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

const DEC_1_5 = {
  dateOption: "Custom",
  dateFilter: ["2026-12-01 00:00:00", "2026-12-05 23:59:59"],
};
const DEC_10_15 = {
  dateOption: "Custom",
  dateFilter: ["2026-12-10 00:00:00", "2026-12-15 23:59:59"],
};

const lastToolbar = () => harness.toolbar.at(-1);

const renderView = () =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <React.Suspense fallback={null}>
        <SessionsView />
      </React.Suspense>
    </QueryClientProvider>,
  );

beforeEach(() => {
  harness.toolbar = [];
  harness.observeHeader.activeViewConfig = null;
  localStorage.clear();
});

describe("Sessions saved view custom date range dirty check", () => {
  it("marks view modified when switching custom date bounds and resets when restored", async () => {
    harness.observeHeader.activeViewConfig = {
      display: { dateFilter: DEC_1_5 },
      extra_filters: [],
    };
    renderView();
    await waitFor(() =>
      expect(lastToolbar()?.dateFilter?.dateFilter).toEqual(DEC_1_5.dateFilter),
    );
    await waitFor(() => expect(lastToolbar().canSaveView).toBe(false));

    act(() => lastToolbar().setDateFilter(DEC_10_15));
    await waitFor(() => expect(lastToolbar().canSaveView).toBe(true));

    act(() => lastToolbar().setDateFilter(DEC_1_5));
    await waitFor(() =>
      expect(lastToolbar()?.dateFilter?.dateFilter).toEqual(DEC_1_5.dateFilter),
    );
    await waitFor(() => expect(lastToolbar().canSaveView).toBe(false));
  });

  it("keeps legacy option-only Custom baseline clean", async () => {
    harness.observeHeader.activeViewConfig = {
      display: { dateFilter: { dateOption: "Custom" } },
      extra_filters: [],
    };
    renderView();
    await waitFor(() =>
      expect(lastToolbar()?.dateFilter?.dateOption).toBe("Custom"),
    );
    await waitFor(() => expect(lastToolbar().canSaveView).toBe(false));

    act(() => lastToolbar().setDateFilter(DEC_10_15));
    await waitFor(() =>
      expect(lastToolbar()?.dateFilter?.dateFilter).toEqual(
        DEC_10_15.dateFilter,
      ),
    );
    await waitFor(() => expect(lastToolbar().canSaveView).toBe(false));
  });
});
