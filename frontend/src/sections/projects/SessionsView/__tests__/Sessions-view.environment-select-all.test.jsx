import React from "react";
import { act, render, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import SessionsView from "../Sessions-view";
import {
  ALL_ENVIRONMENTS,
  ENVIRONMENT_COLUMN_ID,
  environmentFilter,
  useObserveEnvironmentStore,
} from "../../observeEnvironment";

// With an environment picked in the Observe header, the select-all bulk
// actions (replay, add to dataset, add to queue) and the header export act on
// the same rows the grid lists: each payload carries the environment filter.

const harness = vi.hoisted(() => ({
  toolbarProps: [],
  datasetProps: [],
  queueProps: [],
  // Stable across renders, as the real hook's memoized value is.
  validatedFilters: [
    {
      column_id: "session_name",
      filter_config: {
        filter_type: "text",
        filter_op: "contains",
        filter_value: "checkout",
      },
    },
  ],
  user: {},
  routeParams: {},
  selection: {},
  createReplaySessions: vi.fn(),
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
  useParams: () => harness.routeParams,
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
vi.mock("../Session-grid", () => ({ default: () => null }));
vi.mock("src/components/traceDetailDrawer/addToDataset/add-dataset", () => ({
  default: (props) => {
    harness.datasetProps.push(props);
    return null;
  },
}));
vi.mock(
  "src/sections/annotations/queues/components/add-to-queue-dialog",
  () => ({
    default: (props) => {
      harness.queueProps.push(props);
      return null;
    },
  }),
);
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
    selector({ ...harness.selection, setToggledNodes: vi.fn() }),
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

const STAGING = environmentFilter("staging");
const environmentFilters = (filters) =>
  (filters || []).filter(
    (filter) => filter?.column_id === ENVIRONMENT_COLUMN_ID,
  );

const latestToolbar = async () => {
  await waitFor(() => expect(harness.toolbarProps.length).toBeGreaterThan(0));
  return harness.toolbarProps.at(-1);
};

describe("Sessions select-all actions under an environment pick", () => {
  beforeEach(() => {
    harness.toolbarProps = [];
    harness.datasetProps = [];
    harness.queueProps = [];
    harness.user = { restrict_simulate_to_environments: false };
    harness.routeParams = {
      observeId: "11111111-1111-4111-8111-111111111111",
    };
    harness.selection = {
      toggledNodes: ["22222222-2222-4222-8222-222222222222"],
      selectAll: true,
      totalRowCount: 2,
    };
    harness.createReplaySessions.mockClear();
    harness.observeHeader.setHeaderConfig.mockClear();
    useObserveEnvironmentStore.setState({ environment: "staging" });
  });
  afterEach(() => {
    useObserveEnvironmentStore.setState({ environment: ALL_ENVIRONMENTS });
  });

  it("replays every matching session within the picked environment", async () => {
    renderView();
    const toolbar = await latestToolbar();
    act(() => toolbar.onBulkAction("replay"));

    expect(harness.createReplaySessions).toHaveBeenCalledOnce();
    const payload = harness.createReplaySessions.mock.calls[0][0];
    expect(payload).toMatchObject({
      project_id: harness.routeParams.observeId,
      replay_type: "session",
      select_all: true,
      exclude_ids: harness.selection.toggledNodes,
    });
    expect(payload.filters).toContainEqual(harness.validatedFilters[0]);
    expect(environmentFilters(payload.filters)).toEqual([STAGING]);
  });

  it("hands the dataset dialog the picked environment for a select-all add", async () => {
    renderView();
    const toolbar = await latestToolbar();
    await act(async () => toolbar.onBulkAction("dataset"));

    await waitFor(() =>
      expect(harness.datasetProps.at(-1)).toMatchObject({ selectAll: true }),
    );
    const { sessionFilters } = harness.datasetProps.at(-1);
    expect(sessionFilters).toContainEqual(harness.validatedFilters[0]);
    expect(environmentFilters(sessionFilters)).toEqual([STAGING]);
  });

  it("queues every matching session within the picked environment", async () => {
    renderView();
    const toolbar = await latestToolbar();
    const anchor = document.createElement("button");
    act(() =>
      toolbar.onBulkAction("annotation-queue", { currentTarget: anchor }),
    );

    await waitFor(() =>
      expect(harness.queueProps.at(-1)).toMatchObject({
        anchorEl: anchor,
        selectionMode: "filter",
        projectId: harness.routeParams.observeId,
      }),
    );
    const { filter } = harness.queueProps.at(-1);
    expect(filter).toContainEqual(harness.validatedFilters[0]);
    expect(environmentFilters(filter)).toEqual([STAGING]);
  });

  it("gives the header export the picked environment", async () => {
    renderView();
    await latestToolbar();
    await waitFor(() =>
      expect(harness.observeHeader.setHeaderConfig).toHaveBeenCalled(),
    );
    const update = harness.observeHeader.setHeaderConfig.mock.calls.at(-1)[0];
    const config = typeof update === "function" ? update({}) : update;
    expect(config.text).toBe("Sessions");
    expect(environmentFilters(config.filterSession)).toEqual([STAGING]);
  });

  it("sends the unnarrowed filters when every environment is picked", async () => {
    useObserveEnvironmentStore.setState({ environment: ALL_ENVIRONMENTS });
    renderView();
    const toolbar = await latestToolbar();
    act(() => toolbar.onBulkAction("replay"));

    const payload = harness.createReplaySessions.mock.calls[0][0];
    expect(payload.filters).toContainEqual(harness.validatedFilters[0]);
    expect(environmentFilters(payload.filters)).toEqual([]);
  });
});
