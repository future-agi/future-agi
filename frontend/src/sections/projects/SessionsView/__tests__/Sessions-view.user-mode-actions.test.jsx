import React from "react";
import { act, render, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import SessionsView from "../Sessions-view";
import { REPLAY_ACTION_ID } from "../ReplaySessions/constants";
import { EVIDENCE_COPY } from "src/sections/simulate/environments/evidence/evidence.constants";

const harness = vi.hoisted(() => ({
  toolbarProps: [],
  bannerProps: [],
  queueDialogProps: [],
  createReplaySessions: vi.fn(),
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
