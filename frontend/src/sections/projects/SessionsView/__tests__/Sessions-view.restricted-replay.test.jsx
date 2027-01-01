import React from "react";
import { act, render, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import SessionsView from "../Sessions-view";
import { OBSERVE_WRITE_NOTICE } from "../../LLMTracing/bulkActionPermissions";
import { EVIDENCE_ACTION_ID } from "src/sections/simulate/environments/evidence/evidence.constants";
import { HANDOFF_COPY } from "src/sections/simulate/environments/evidence/reviewCopy";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";

// Replaying sessions creates scenarios and a Run Simulation run, which an org
// restricted to Environments cannot open, so Sessions drops "Replay Sessions"
// from its bulk actions for such an org. "Create environment test" builds a
// test through an environment, so every org keeps it.

const harness = vi.hoisted(() => ({
  toolbarProps: [],
  user: {},
  grid: { toggledNodes: [], selectAll: false },
  validatedFilters: [],
  gridProps: null,
  gridSetState: vi.fn(),
  createReplay: vi.fn(),
  enqueueSnackbar: vi.fn(),
  observeHeader: {
    activeViewConfig: null,
    registerGetViewConfig: vi.fn(),
    setActiveViewConfig: vi.fn(),
    setHeaderConfig: vi.fn(),
  },
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Admin", user: harness.user }),
}));
vi.mock("react-helmet-async", () => ({ Helmet: () => null }));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: (...args) => harness.enqueueSnackbar(...args),
}));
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
        validatedFilters: harness.validatedFilters,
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
vi.mock("../Session-grid", () => ({
  default: (props) => {
    harness.gridProps = props;
    return null;
  },
}));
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
    currentOrganizationRole: harness.orgRole ?? "Admin",
  }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    isReady: true,
    currentWorkspaceId: "workspace-1",
    currentWorkspaceRole: harness.wsRole ?? "workspace_admin",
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
    {
      getState: () => ({ setToggledNodes: vi.fn() }),
      setState: (...args) => harness.gridSetState(...args),
    },
  ),
  useSessionsGridStoreShallow: (selector) =>
    selector({ ...harness.grid, setToggledNodes: vi.fn() }),
}));
vi.mock("src/sections/simulate/environments/evidence/ObserveHandoff", () => ({
  default: (props) => {
    harness.handoffProps = props;
    return null;
  },
}));
vi.mock("src/api/project/replay-sessions", () => ({
  useCreateReplaySessions: () => ({
    mutate: (...args) => harness.createReplay(...args),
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

const lastBulkActions = async () => {
  await waitFor(() => expect(harness.toolbarProps.length).toBeGreaterThan(0));
  return harness.toolbarProps.at(-1).bulkActions;
};
const lastBulkActionIds = async () =>
  (await lastBulkActions()).map((action) => action.id);
const evidenceAction = async () =>
  (await lastBulkActions()).find((action) => action.id === EVIDENCE_ACTION_ID);

describe("Sessions replay for an org restricted to Environments", () => {
  beforeEach(() => {
    harness.toolbarProps = [];
    harness.grid = { toggledNodes: [], selectAll: false };
  });

  it("drops Replay Sessions from a restricted org's bulk actions", async () => {
    harness.user = { restrict_simulate_to_environments: true };
    renderView();
    // The environment test comes first (Vel's Add scenarios flow).
    expect(await lastBulkActionIds()).toEqual([
      EVIDENCE_ACTION_ID,
      "annotation-queue",
    ]);
  });

  it("keeps Replay Sessions for other orgs", async () => {
    harness.user = { restrict_simulate_to_environments: false };
    renderView();
    expect(await lastBulkActionIds()).toEqual([
      EVIDENCE_ACTION_ID,
      "replay",
      "annotation-queue",
    ]);
  });
});

describe("Sessions create environment test", () => {
  beforeEach(() => {
    harness.toolbarProps = [];
    harness.user = { restrict_simulate_to_environments: true };
  });

  it("takes picked sessions", async () => {
    harness.grid = { toggledNodes: ["s1", "s2"], selectAll: false };
    renderView();
    expect(await evidenceAction()).toMatchObject({
      disabled: false,
      disabledReason: null,
    });
  });

  // Drafting runs 20 at a time, so any selection goes.
  it.each([
    ["select-all", { toggledNodes: ["s1"], selectAll: true }],
    [
      "more than 20",
      {
        toggledNodes: Array.from({ length: 21 }, (_, i) => `s${i}`),
        selectAll: false,
      },
    ],
  ])("takes %s", async (_, grid) => {
    harness.grid = grid;
    renderView();
    expect(await evidenceAction()).toMatchObject({
      disabled: false,
      disabledReason: null,
    });
  });

  it("is locked for a Viewer, with the reason", async () => {
    vi.mocked(useSimulationAccess).mockReturnValue({
      canEdit: false,
      canRun: false,
    });
    harness.grid = { toggledNodes: ["s1"], selectAll: false };
    renderView();
    expect(await evidenceAction()).toMatchObject({
      disabled: true,
      disabledReason: HANDOFF_COPY.viewer,
    });
    vi.mocked(useSimulationAccess).mockReturnValue({
      canEdit: true,
      canRun: true,
    });
  });

  it("hands this project's picked sessions to the environment, on the action", async () => {
    harness.grid = { toggledNodes: ["s1", null, "s2"], selectAll: false };
    harness.handoffProps = null;
    renderView();
    await evidenceAction();
    const anchor = document.createElement("button");
    act(() =>
      harness.toolbarProps
        .at(-1)
        .onBulkAction(EVIDENCE_ACTION_ID, { currentTarget: anchor }),
    );
    await waitFor(() =>
      expect(harness.handoffProps).toMatchObject({
        anchorEl: anchor,
        projectId: "project-1",
        kind: "session",
        ids: ["s1", "s2"],
      }),
    );
    expect(harness.handoffProps.selection).toBeUndefined();
  });

  // Community tables mark loaded rows as selected during select-all. The
  // server-side selection state remains authoritative for exclusions.
  it.each([
    ["Community", [{ data: { session_id: "s1" } }], []],
    ["Enterprise", [], []],
    ["Community, s2 unticked", [{ data: { session_id: "s1" } }], ["s2"]],
  ])(
    "leaves out of a select-all only the rows unticked: %s",
    async (_, selectedNodes, toggledNodes) => {
      renderView();
      await lastBulkActions();
      act(() =>
        harness.gridProps.onSelectionChanged({
          api: {
            getServerSideSelectionState: () => ({
              selectAll: true,
              toggledNodes,
            }),
            getSelectedNodes: () => selectedNodes,
          },
        }),
      );
      expect(harness.gridSetState).toHaveBeenLastCalledWith(
        expect.objectContaining({ selectAll: true, toggledNodes }),
      );
    },
  );

  it("hands a select-all over as the grid's filter, minus the rows left out", async () => {
    harness.grid = { toggledNodes: ["s7"], selectAll: true };
    harness.handoffProps = null;
    renderView();
    await evidenceAction();
    act(() =>
      harness.toolbarProps.at(-1).onBulkAction(EVIDENCE_ACTION_ID, {
        currentTarget: document.createElement("button"),
      }),
    );
    await waitFor(() =>
      expect(harness.handoffProps).toMatchObject({
        projectId: "project-1",
        kind: "session",
        selection: {
          mode: "filter",
          source_type: "trace_session",
          project_id: "project-1",
          exclude_ids: ["s7"],
          filter: expect.any(Array),
        },
      }),
    );
    expect(harness.handoffProps.ids).toBeUndefined();
  });

  it("disables Replay Sessions and Add to annotation queue for a workspace viewer and enables them for a member", async () => {
    harness.user = { restrict_simulate_to_environments: false };
    harness.orgRole = "Member";
    harness.wsRole = "workspace_viewer";
    try {
      const viewerRender = renderView();
      const viewerActions = await lastBulkActions();
      for (const id of ["replay", "annotation-queue"]) {
        expect(viewerActions.find((a) => a.id === id)).toMatchObject({
          disabled: true,
          disabledReason: OBSERVE_WRITE_NOTICE,
        });
      }
      viewerRender.unmount();

      harness.toolbarProps = [];
      harness.wsRole = "workspace_member";
      const memberRender = renderView();
      const memberActions = await lastBulkActions();
      for (const id of ["replay", "annotation-queue"]) {
        expect(memberActions.find((a) => a.id === id)?.disabled).toBe(false);
      }
      memberRender.unmount();
    } finally {
      harness.orgRole = "Admin";
      harness.wsRole = "workspace_admin";
    }
  });
});

describe("Sessions Replay selection", () => {
  beforeEach(() => {
    harness.toolbarProps = [];
    harness.user = { restrict_simulate_to_environments: false };
    harness.createReplay = vi.fn();
    harness.gridSetState = vi.fn();
    harness.handoffProps = null;
    harness.validatedFilters = [];
  });
  afterEach(() => {
    harness.validatedFilters = [];
  });

  const runReplay = async () => {
    await lastBulkActions();
    act(() => harness.toolbarProps.at(-1).onBulkAction("replay", {}));
    await waitFor(() => expect(harness.createReplay).toHaveBeenCalled());
    return harness.createReplay.mock.calls.at(-1)[0];
  };

  const evidenceFilter = async () => {
    act(() =>
      harness.toolbarProps.at(-1).onBulkAction(EVIDENCE_ACTION_ID, {
        currentTarget: document.createElement("button"),
      }),
    );
    await waitFor(() => expect(harness.handoffProps).toBeTruthy());
    return harness.handoffProps.selection.filter;
  };

  it("posts a select-all as the grid's filters minus the rows left out", async () => {
    harness.grid = { toggledNodes: ["s7"], selectAll: true };
    // Grid filters as the filter panel holds them, UI-only keys included.
    harness.validatedFilters = [
      {
        id: "chip-1",
        column_id: "created_at",
        filter_config: {
          filter_type: "datetime",
          filter_op: "between",
          filter_value: ["2026-12-21T00:00:00Z", "2026-12-28T00:00:00Z"],
        },
      },
      {
        id: "chip-2",
        registryId: "session.total_cost",
        col_type: "SYSTEM_METRIC",
        column_id: "total_cost",
        filter_config: {
          col_type: "SYSTEM_METRIC",
          filter_type: "number",
          filter_op: "in",
          filter_value: [0.5, 1],
        },
      },
    ];
    renderView();
    const payload = await runReplay();
    expect(payload).toEqual({
      project_id: "project-1",
      replay_type: "session",
      select_all: true,
      ids: ["s7"],
      filters: [
        {
          column_id: "created_at",
          filter_config: {
            filter_type: "datetime",
            filter_op: "between",
            filter_value: ["2026-12-21T00:00:00Z", "2026-12-28T00:00:00Z"],
          },
        },
        {
          property_id: "session.total_cost",
          column_id: "total_cost",
          filter_config: {
            col_type: "SYSTEM_METRIC",
            filter_type: "number",
            filter_op: "in",
            filter_value: [0.5, 1],
          },
        },
      ],
    });
    // Same filter serialisation the evidence handoff sends for a select-all.
    expect(payload.filters).toEqual(await evidenceFilter());
  });

  it("posts no exclusions for a select-all with nothing unticked", async () => {
    harness.grid = { toggledNodes: [], selectAll: true };
    renderView();
    const payload = await runReplay();
    expect(payload).toMatchObject({ select_all: true, ids: [] });
    expect(payload.filters).toEqual(expect.any(Array));
  });

  it("shows the server's refusal when a select-all replay is refused", async () => {
    harness.grid = { toggledNodes: [], selectAll: true };
    harness.enqueueSnackbar = vi.fn();
    renderView();
    await runReplay();
    const { onError } = harness.createReplay.mock.calls.at(-1)[1];
    // The rejection as the axios interceptor flattens a 400 body.
    act(() =>
      onError({
        status: false,
        result: "A replay takes up to 10,000 sessions. Narrow the filters.",
        statusCode: 400,
      }),
    );
    expect(harness.enqueueSnackbar).toHaveBeenCalledWith(
      "A replay takes up to 10,000 sessions. Narrow the filters.",
      { variant: "error" },
    );
  });

  it("posts picked sessions without filters", async () => {
    harness.grid = { toggledNodes: ["s1", "s2"], selectAll: false };
    renderView();
    const payload = await runReplay();
    expect(payload).toEqual({
      project_id: "project-1",
      replay_type: "session",
      select_all: false,
      ids: ["s1", "s2"],
    });
  });

  it("stores an empty exclusion list for a select-all, not the loaded rows", async () => {
    harness.grid = { toggledNodes: [], selectAll: false };
    renderView();
    await waitFor(() => expect(harness.gridProps).toBeTruthy());
    act(() =>
      harness.gridProps.onSelectionChanged({
        api: {
          getServerSideSelectionState: () => ({
            selectAll: true,
            toggledNodes: [],
          }),
          getSelectedNodes: () => [{ data: { session_id: "s1" } }],
          totalRowCount: 5,
        },
      }),
    );
    expect(harness.gridSetState).toHaveBeenCalledWith(
      expect.objectContaining({ toggledNodes: [], selectAll: true }),
    );
  });
});
