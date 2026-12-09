import React from "react";
import { HelmetProvider } from "react-helmet-async";
import { Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { renderWithRouter, waitFor } from "src/utils/test-utils";

// With an environment picked in the Observe header, the Users tab's export,
// grid request filters and aggregate graphs all carry the environment filter.
// The real UsersView runs; the graph, grid, toolbar, transport and page
// chrome are replaced.
const storedValues = new Map();
vi.stubGlobal("localStorage", {
  clear: () => storedValues.clear(),
  getItem: (key) => storedValues.get(key) ?? null,
  removeItem: (key) => storedValues.delete(key),
  setItem: (key, value) => storedValues.set(key, String(value)),
});

const h = vi.hoisted(() => {
  const iso = (range) => range.map((value) => new Date(value).toISOString());
  // Save view and Share with project hand the open view a refreshed
  // baseline: its config, here with a new row height to show it landed.
  const refreshed = (config) => ({
    ...config,
    display: { ...config.display, cellHeight: "Large" },
  });
  return {
    saveView: vi.fn(({ config }, { onSuccess }) =>
      onSuccess({ data: { result: { config: refreshed(config) } } }),
    ),
    share: vi.fn(({ config, onSaved }) =>
      onSaved({ id: "saved", config: refreshed(config) }, { created: false }),
    ),
    // The URL the page opens with, by useUrlState key.
    url: {},
    // Latest props of each graph, by its label.
    graphs: {},
    toolbar: null,
    // Opens a saved view (or null, the default) through the header context.
    openView: null,
    header: {
      setHeaderConfig: vi.fn(),
      setActiveViewConfig: () => {},
      registerGetViewConfig: () => {},
    },
    iso,
    // The created_at window useLLMTracingFilters puts in validatedFilters.
    windowItem: (range) => ({
      column_id: "created_at",
      filter_config: {
        filter_type: "datetime",
        filter_op: "between",
        filter_value: iso(range),
      },
    }),
  };
});

vi.mock("src/utils/axios", () => ({
  readQuery: vi.fn(),
  default: { get: vi.fn(), post: vi.fn() },
  endpoints: {
    project: {
      getUsersList: () => "/tracer/users/",
      getUsersAggregateGraphData: () => "/tracer/users/graph/",
    },
  },
}));
vi.mock("../../LLMTracing/GraphSection/PrimaryGraph", () => ({
  default: (props) => {
    h.graphs[props.graphLabel] = props;
    return <div data-testid="users-graph">{props.graphLabel}</div>;
  },
}));
vi.mock("../UsersGrid", () => ({
  default: () => <div data-testid="users-grid" />,
}));
vi.mock("../UsersEmptyScreen", () => ({ default: () => null }));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "test-workspace" }),
}));
vi.mock("src/sections/project/context/ObserveHeaderContext", async () => {
  const { useState } = await import("react");
  return {
    // Holds the open saved view (none at first); h.openView switches it, as
    // picking a view tab does.
    useObserveHeader: () => {
      const [activeViewConfig, setActiveViewConfig] = useState(null);
      h.openView = setActiveViewConfig;
      return { ...h.header, activeViewConfig, setActiveViewConfig };
    },
  };
});
vi.mock("src/routes/hooks/use-url-state", async () => {
  const { useState } = await import("react");
  return {
    useUrlState: (key, initial) =>
      useState(key in h.url ? h.url[key] : initial),
  };
});
vi.mock("src/api/project/saved-views", () => ({
  useUpdateSavedView: () => ({ mutate: h.saveView }),
  useUpdateWorkspaceSavedView: () => ({ mutate: vi.fn() }),
  useSetProjectDefaultView: () => h.share,
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
// Keyed on the hook's URL keys, like the real one: each date key holds its
// own window and carries it in validatedFilters as a created_at item.
vi.mock("../../LLMTracing/useLLMTracingFilters", async () => {
  const { useMemo, useState } = await import("react");
  return {
    useLLMTracingFilters: (defaultFilter, defaultDate, filterKey, dateKey) => {
      const [filters, setFilters] = useState(
        filterKey in h.url ? h.url[filterKey] : defaultFilter,
      );
      const [dateFilter, setDateFilter] = useState(
        dateKey in h.url ? h.url[dateKey] : defaultDate,
      );
      const validatedFilters = useMemo(
        () => [h.windowItem(dateFilter.dateFilter)],
        [dateFilter],
      );
      return {
        filters,
        setFilters,
        validatedFilters,
        dateFilter,
        setDateFilter,
      };
    },
  };
});
vi.mock("../../LLMTracing/useCursorAttributeInventory", () => ({
  useCursorAttributeInventory: () => ({
    attributes: [],
    inventoryControlProps: {},
  }),
}));
vi.mock("../../LLMTracing/ObserveToolbar", () => ({
  default: (props) => {
    h.toolbar = props;
    return null;
  },
}));
vi.mock("../../LLMTracing/FilterChips", () => ({ default: () => null }));
vi.mock("../../LLMTracing/CustomColumnDialog", () => ({
  default: () => null,
}));
vi.mock(
  "src/sections/project-detail/ColumnDropdown/ColumnConfigureDropDown",
  () => ({ default: () => null }),
);

import UsersView from "../UsersView";
import useUsersStore from "../Store/usersStore";
import {
  ALL_ENVIRONMENTS,
  ENVIRONMENT_COLUMN_ID,
  environmentFilter,
  useObserveEnvironmentStore,
} from "../../observeEnvironment";

const PROJECT = "11111111-1111-4111-8111-111111111111";
const PROJECT_USERS = `/dashboard/observe/${PROJECT}/users`;
const renderAt = (route) =>
  renderWithRouter(
    <HelmetProvider>
      <Routes>
        <Route
          path="/dashboard/observe/:observeId/users"
          element={<UsersView />}
        />
        <Route path="/dashboard/users" element={<UsersView />} />
      </Routes>
    </HelmetProvider>,
    { route },
  );

const primaryGraph = () => h.graphs["User Metrics"];
const compareGraph = () => h.graphs["Compare Graph"];

const STAGING = environmentFilter("staging");
const environmentFilters = (filters) =>
  (filters || []).filter(
    (filter) => filter?.column_id === ENVIRONMENT_COLUMN_ID,
  );

// The header config the view last handed to the Observe header.
const lastHeaderConfig = () => {
  const calls = h.header.setHeaderConfig.mock.calls;
  const update = calls.at(-1)?.[0];
  return typeof update === "function" ? update({}) : update;
};

describe("Users tab under an environment pick", () => {
  beforeEach(() => {
    h.url = {};
    h.graphs = {};
    h.toolbar = null;
    h.header.setHeaderConfig.mockClear();
    storedValues.clear();
    useUsersStore.setState({ filters: [] });
    useObserveEnvironmentStore.setState({ environment: "staging" });
  });
  afterEach(() => {
    useObserveEnvironmentStore.setState({ environment: ALL_ENVIRONMENTS });
  });

  it("exports the users within the picked environment", async () => {
    renderAt(PROJECT_USERS);
    await waitFor(() => expect(lastHeaderConfig()?.text).toBe("Users"));
    const { filterUsers } = lastHeaderConfig();
    expect(filterUsers).toContainEqual(
      expect.objectContaining({ column_id: "created_at" }),
    );
    expect(environmentFilters(filterUsers)).toEqual([STAGING]);
  });

  it("hands the users grid the picked environment", async () => {
    renderAt(PROJECT_USERS);
    await waitFor(() =>
      expect(environmentFilters(useUsersStore.getState().filters)).toEqual([
        STAGING,
      ]),
    );
  });

  it("draws the aggregate graphs within the picked environment", async () => {
    h.url = { userShowCompare: true };
    renderAt(PROJECT_USERS);
    await waitFor(() => expect(primaryGraph()).toBeTruthy());
    await waitFor(() => expect(compareGraph()).toBeTruthy());
    expect(environmentFilters(primaryGraph().filters)).toEqual([STAGING]);
    expect(environmentFilters(compareGraph().filters)).toEqual([STAGING]);
  });

  it("exports unnarrowed filters when every environment is picked", async () => {
    useObserveEnvironmentStore.setState({ environment: ALL_ENVIRONMENTS });
    renderAt(PROJECT_USERS);
    await waitFor(() => expect(lastHeaderConfig()?.text).toBe("Users"));
    expect(environmentFilters(lastHeaderConfig().filterUsers)).toEqual([]);
  });
});
