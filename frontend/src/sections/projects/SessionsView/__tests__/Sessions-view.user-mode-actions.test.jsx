import React from "react";
import { act, render, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import SessionsView from "../Sessions-view";
import { REPLAY_ACTION_ID } from "../ReplaySessions/constants";
import { EVIDENCE_COPY } from "src/sections/simulate/environments/evidence/evidence.constants";

const harness = vi.hoisted(() => ({
  toolbarProps: [],
  bannerProps: [],
  queueDialogProps: [],
  createReplaySessions: vi.fn(),
  navigate: vi.fn(),
  grid: { toggledNodes: [], selectAll: false },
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
  default: (props) => {
    harness.bannerProps.push(props);
    return null;
  },
}));
vi.mock("src/sections/projects/LLMTracing/CustomColumnDialog", () => ({
  default: () => null,
}));
vi.mock(
  "src/sections/annotations/queues/components/add-to-queue-dialog",
  () => ({
    default: (props) => {
      harness.queueDialogProps.push(props);
      return null;
    },
  }),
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
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    isReady: true,
    currentOrganizationId: "org-1",
    currentOrganizationRole: "Admin",
  }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    isReady: true,
    currentWorkspaceId: "workspace-1",
    currentWorkspaceRole: "workspace_admin",
  }),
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
    selector({ ...harness.grid, setToggledNodes: vi.fn() }),
}));
vi.mock("src/sections/simulate/environments/evidence/ObserveHandoff", () => ({
  default: () => null,
}));
vi.mock("src/sections/simulate/environments/hooks/useSimulationAccess", () => ({
  default: () => ({ canEdit: true }),
}));
vi.mock("src/api/project/replay-sessions", () => ({
  useCreateReplaySessions: () => ({
    mutate: harness.createReplaySessions,
    isPending: false,
  }),
}));
vi.mock("src/api/project/saved-views", async (importOriginal) => ({
  ...(await importOriginal()),
  useCreateSavedView: () => ({ mutate: vi.fn() }),
  useUpdateSavedView: () => ({ mutate: vi.fn() }),
  useUpdateWorkspaceSavedView: () => ({ mutate: vi.fn() }),
  useGetSavedViews: () => ({ data: { custom_views: [] } }),
}));

const renderView = (props = {}) =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <React.Suspense fallback={null}>
        <SessionsView {...props} />
      </React.Suspense>
    </QueryClientProvider>,
  );

describe("SessionsView cross-project user mode bulk action guards", () => {
  beforeEach(() => {
    harness.toolbarProps = [];
    harness.bannerProps = [];
    harness.queueDialogProps = [];
    harness.createReplaySessions.mockReset();
    harness.grid = { toggledNodes: [], selectAll: false };
  });

  it("disables Replay Sessions in user mode while keeping manual Add to annotation queue enabled", async () => {
    harness.grid = { toggledNodes: ["session-1"], selectAll: false };
    renderView({ mode: "user", userIdForUserMode: "user-1" });

    await waitFor(() => expect(harness.toolbarProps.length).toBeGreaterThan(0));
    const toolbar = harness.toolbarProps.at(-1);
    const replayAction = toolbar.bulkActions.find(
      (a) => a.id === REPLAY_ACTION_ID,
    );
    const queueAction = toolbar.bulkActions.find(
      (a) => a.id === "annotation-queue",
    );

    expect(replayAction?.disabled).toBe(true);
    expect(replayAction?.disabledReason).toBe(EVIDENCE_COPY.actionNoProject);
    expect(queueAction?.disabled).toBe(false);
    expect(queueAction?.disabledReason).toBeNull();

    // Invoking Replay directly must not submit project_id: null.
    act(() => {
      toolbar.onBulkAction(REPLAY_ACTION_ID, {});
    });
    expect(harness.createReplaySessions).not.toHaveBeenCalled();

    // Invoking manual Add to annotation queue opens dialog in manual mode.
    const anchor = document.createElement("button");
    act(() => {
      toolbar.onBulkAction("annotation-queue", { currentTarget: anchor });
    });
    await waitFor(() =>
      expect(harness.queueDialogProps.at(-1)?.anchorEl).toBe(anchor),
    );
    expect(harness.queueDialogProps.at(-1)?.selectionMode).toBe("manual");
    expect(harness.queueDialogProps.at(-1)?.projectId).toBeNull();
  });

  it("disables select-all Add to annotation queue and hides SelectAllBanner in user mode", async () => {
    harness.grid = { toggledNodes: [], selectAll: true };
    renderView({ mode: "user", userIdForUserMode: "user-1" });

    await waitFor(() => expect(harness.toolbarProps.length).toBeGreaterThan(0));
    const toolbar = harness.toolbarProps.at(-1);
    const queueAction = toolbar.bulkActions.find(
      (a) => a.id === "annotation-queue",
    );

    expect(queueAction?.disabled).toBe(true);
    expect(queueAction?.disabledReason).toBe(EVIDENCE_COPY.actionNoProject);
    expect(harness.bannerProps.at(-1)?.visible).toBe(false);

    // Invoking select-all queue add in user mode must not enter filter mode or open dialog.
    const anchor = document.createElement("button");
    act(() => {
      toolbar.onBulkAction("annotation-queue", { currentTarget: anchor });
    });
    expect(harness.queueDialogProps.at(-1)?.anchorEl ?? null).toBeNull();
    expect(harness.queueDialogProps.at(-1)?.selectionMode).toBe("manual");
  });

  it("keeps Replay Sessions and select-all Add to annotation queue enabled in project mode", async () => {
    harness.grid = { toggledNodes: [], selectAll: true };
    renderView();

    await waitFor(() => expect(harness.toolbarProps.length).toBeGreaterThan(0));
    const toolbar = harness.toolbarProps.at(-1);
    const replayAction = toolbar.bulkActions.find(
      (a) => a.id === REPLAY_ACTION_ID,
    );
    const queueAction = toolbar.bulkActions.find(
      (a) => a.id === "annotation-queue",
    );

    expect(replayAction?.disabled).toBe(false);
    expect(queueAction?.disabled).toBe(false);
    expect(harness.bannerProps.at(-1)?.visible).toBe(true);

    const anchor = document.createElement("button");
    act(() => {
      toolbar.onBulkAction("annotation-queue", { currentTarget: anchor });
    });
    await waitFor(() =>
      expect(harness.queueDialogProps.at(-1)?.selectionMode).toBe("filter"),
    );
    expect(harness.queueDialogProps.at(-1)?.projectId).toBe("project-1");
  });
});

describe("SessionsView Add evaluators scope", () => {
  const storedDrafts = new Map();
  const testStorage = {
    clear: () => storedDrafts.clear(),
    getItem: (key) => storedDrafts.get(key) ?? null,
    setItem: (key, value) => storedDrafts.set(key, String(value)),
  };
  const openAddEvals = async () => {
    await waitFor(() => expect(harness.toolbarProps.length).toBeGreaterThan(0));
    act(() => {
      harness.toolbarProps.at(-1).onAddEvals();
    });
    const url = harness.navigate.mock.calls.at(-1)[0];
    const params = new URLSearchParams(url.split("?")[1]);
    const draft = JSON.parse(
      testStorage.getItem(`task-draft-${params.get("draft")}`),
    );
    return { url, params, values: draft.values };
  };

  beforeEach(() => {
    harness.toolbarProps = [];
    harness.navigate.mockReset();
    testStorage.clear();
    vi.stubGlobal("localStorage", testStorage);
  });
  afterEach(() => vi.unstubAllGlobals());

  it("scopes the draft to the user and never writes project=null in user mode", async () => {
    renderView({ mode: "user", userIdForUserMode: "user-1" });
    const { url, params, values } = await openAddEvals();

    expect(url).not.toContain("null");
    expect(params.has("project")).toBe(false);
    expect(values.project).toBe("");
    expect(values.rowType).toBe("sessions");
    expect(values.filters).toEqual([
      expect.objectContaining({
        propertyId: "user_id",
        fieldCategory: "system",
        filterConfig: expect.objectContaining({
          filterOp: "equals",
          filterValue: "user-1",
        }),
      }),
    ]);
  });

  it("fills the project from a single Project filter in user mode", async () => {
    renderView({ mode: "user", userIdForUserMode: "user-1" });
    await waitFor(() => expect(harness.toolbarProps.length).toBeGreaterThan(0));
    act(() => {
      harness.toolbarProps.at(-1).onApplyExtraFilters([
        {
          column_id: "project_id",
          filter_config: {
            filter_type: "text",
            filter_op: "equals",
            filter_value: "project-9",
          },
        },
      ]);
    });
    const { params, values } = await openAddEvals();

    expect(params.get("project")).toBe("project-9");
    expect(values.project).toBe("project-9");
    expect(values.filters.map((f) => f.propertyId)).toEqual(["user_id"]);
  });

  it("keeps the route project and adds no user row in project mode", async () => {
    renderView();
    const { params, values } = await openAddEvals();

    expect(params.get("project")).toBe("project-1");
    expect(values.project).toBe("project-1");
    expect(values.filters).toEqual([]);
  });
});
