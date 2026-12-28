import React from "react";
import { act, render, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import SessionsView from "../Sessions-view";

const harness = vi.hoisted(() => ({
  navigate: vi.fn(),
  toolbarProps: [],
  observeHeader: {
    activeViewConfig: null,
    registerGetViewConfig: vi.fn(),
    setActiveViewConfig: vi.fn(),
    setHeaderConfig: vi.fn(),
  },
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Admin", user: {} }),
}));
vi.mock("react-helmet-async", () => ({ Helmet: () => null }));
vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => harness.navigate,
  useParams: () => ({ userId: "alice" }),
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
  const EMPTY_VALIDATED_FILTERS = [];
  return {
    useLLMTracingFilters: (defaultFilters, defaultDateFilter) => {
      const [filters, setFilters] = ReactModule.useState(defaultFilters);
      const [dateFilter, setDateFilter] =
        ReactModule.useState(defaultDateFilter);
      return {
        filters,
        setFilters,
        validatedFilters: EMPTY_VALIDATED_FILTERS,
        dateFilter,
        setDateFilter,
      };
    },
  };
});
vi.mock("src/sections/projects/LLMTracing/ObserveToolbar", () => ({
  default: (props) => {
    harness.toolbarProps.push(props);
    return null;
  },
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
vi.mock(
  "src/sections/annotations/queues/components/add-to-queue-dialog",
  () => ({ default: () => null }),
);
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
    { getState: () => ({ setToggledNodes: vi.fn() }), setState: vi.fn() },
  ),
  useSessionsGridStoreShallow: (selector) =>
    selector({ toggledNodes: [], selectAll: false, setToggledNodes: vi.fn() }),
}));
vi.mock("src/sections/simulate/environments/evidence/ObserveHandoff", () => ({
  default: () => null,
}));
vi.mock("src/sections/simulate/environments/hooks/useSimulationAccess", () => ({
  default: () => ({ canEdit: true }),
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

const SEVEN_DAY_WINDOW = JSON.stringify({
  dateFilter: ["2026-11-02 00:00:00", "2026-11-09 23:59:59"],
  dateOption: "7D",
});

const renderUserSessions = () =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <React.Suspense fallback={null}>
        <SessionsView mode="user" userIdForUserMode="alice" />
      </React.Suspense>
    </QueryClientProvider>,
  );

describe("SessionsView user-mode Group-by navigation keeps the date window", () => {
  beforeEach(() => {
    harness.navigate.mockReset();
    harness.toolbarProps = [];
    const params = new URLSearchParams({
      userTab: "sessions",
      sessionDateFilter: SEVEN_DAY_WINDOW,
      primaryTraceDateFilter: SEVEN_DAY_WINDOW,
    });
    window.history.replaceState({}, "", `/dashboard/users/alice?${params}`);
  });

  afterEach(() => {
    window.history.replaceState({}, "", "/");
  });

  it("carries date filters when switching Group-by to Trace", async () => {
    renderUserSessions();
    await waitFor(() => expect(harness.toolbarProps.length).toBeGreaterThan(0));

    act(() => {
      harness.toolbarProps.at(-1).onGroupByChange("trace");
    });

    expect(harness.navigate).toHaveBeenCalledTimes(1);
    const dest = harness.navigate.mock.calls[0][0];
    expect(dest.pathname).toBe("/dashboard/users/alice");
    const next = new URLSearchParams(dest.search);
    expect(next.get("userTab")).toBe("traces");
    expect(next.get("sessionDateFilter")).toBe(SEVEN_DAY_WINDOW);
    expect(next.get("primaryTraceDateFilter")).toBe(SEVEN_DAY_WINDOW);
  });

  it("carries and seeds primarySpanDateFilter when switching Group-by to Span", async () => {
    renderUserSessions();
    await waitFor(() => expect(harness.toolbarProps.length).toBeGreaterThan(0));

    act(() => {
      harness.toolbarProps.at(-1).onGroupByChange("span");
    });

    expect(harness.navigate).toHaveBeenCalledTimes(1);
    const dest = harness.navigate.mock.calls[0][0];
    expect(dest.pathname).toBe("/dashboard/users/alice");
    const next = new URLSearchParams(dest.search);
    expect(next.get("userTab")).toBe("traces");
    expect(next.get("selectedTab")).toBe("spans");
    expect(next.get("sessionDateFilter")).toBe(SEVEN_DAY_WINDOW);
    expect(next.get("primaryTraceDateFilter")).toBe(SEVEN_DAY_WINDOW);
    expect(next.get("primarySpanDateFilter")).toBe(SEVEN_DAY_WINDOW);
  });
});
