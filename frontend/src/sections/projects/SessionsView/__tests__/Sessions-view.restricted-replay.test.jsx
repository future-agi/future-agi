import React from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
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
  setGrid: vi.fn(),
  replay: vi.fn(),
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
    harness.toolbarProps.push(props);
    return null;
  },
}));
vi.mock("src/sections/projects/LLMTracing/FilterChips", () => ({
  default: () => null,
}));
vi.mock("src/sections/projects/LLMTracing/SelectAllBanner", () => ({
  default: (props) => {
    harness.bannerProps = props;
    return null;
  },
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
      setState: harness.setGrid,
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
  useCreateReplaySessions: () => ({ mutate: harness.replay, isPending: false }),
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

describe("Sessions replay", () => {
  const replay = async () => {
    await lastBulkActions();
    act(() => harness.toolbarProps.at(-1).onBulkAction("replay", {}));
  };

  beforeEach(() => {
    harness.toolbarProps = [];
    harness.user = { restrict_simulate_to_environments: false };
    harness.replay.mockClear();
  });

  it("starts at once for picked sessions", async () => {
    harness.grid = { toggledNodes: ["s1"], selectAll: false };
    renderView();
    await replay();
    expect(harness.replay.mock.calls[0][0]).toMatchObject({
      ids: ["s1"],
      select_all: false,
    });
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  // The server (_build_trace_query) takes the whole project for a select-all.
  it("asks before it replays the whole project", async () => {
    harness.grid = { toggledNodes: ["s7"], selectAll: true };
    renderView();
    await replay();
    expect(
      await screen.findByText(/every session of the project/),
    ).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(harness.replay).not.toHaveBeenCalled();

    await replay();
    fireEvent.click(
      await screen.findByRole("button", { name: "Replay all sessions" }),
    );
    expect(harness.replay).toHaveBeenCalledTimes(1);
    expect(harness.replay.mock.calls[0][0]).toMatchObject({ select_all: true });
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

  // Community tables (communityCompat.js) mark the loaded rows as selected
  // during a select-all; Enterprise reports none. Neither was unticked.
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
      expect(harness.setGrid).toHaveBeenLastCalledWith(
        expect.objectContaining({ selectAll: true, toggledNodes }),
      );
    },
  );

  it("hands a select-all over as the grid's filter, minus the rows left out", async () => {
    harness.grid = { toggledNodes: ["s7"], selectAll: true };
    harness.handoffProps = null;
    renderView();
    await evidenceAction();
    // The banner says so too, not "on this page selected".
    expect(harness.bannerProps).toMatchObject({
      visible: true,
      everyPageSelected: true,
      noun: "session",
    });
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
