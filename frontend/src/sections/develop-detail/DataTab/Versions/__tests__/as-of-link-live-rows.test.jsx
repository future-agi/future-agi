// DSX-WALK-GRID-11: a `?version=` link reads no live rows from
// get-dataset-table while the version resolves or once it is unavailable.
// Once it resolves to an existing version the page reads as on BASE.
// The grid itself reads as of the version (versionedSource); these are the
// other readers on the dataset page: the filter box's column read, the
// status counts, the scenarios line, the "Same on every row" sample and
// refreshGrid's refetch.
// The column_config_only existence probe returns no rows and stays allowed.
import React, { useEffect } from "react";
import {
  QueryClient,
  QueryClientProvider,
  useQuery,
} from "@tanstack/react-query";
import { Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen, waitFor } from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";
import { getDatasetQueryOptions } from "src/api/develop/develop-detail";
import { useAsOfVersion } from "src/api/develop/dataset-versions";
import { useDevelopFilterStore } from "src/sections/develop-detail/states";
import { useDevelopDetailContext } from "src/sections/develop-detail/Context/DevelopDetailContext";
import DevelopDetailProvider from "src/sections/develop-detail/DevelopDetailProvider";
import ScenariosLine from "src/sections/develop-detail/DevelopBar/ScenariosLine";
import DevelopFilterBox from "../../DevelopFilters/DevelopFilterBox";
import SystemFilterPills from "../../DataGrid/SystemFilterPills";
import SameOnEveryRowLine from "src/sections/common/Preview/SameOnEveryRowLine";
import { useDataGridViewStore } from "../../DataGrid/useDataGridView";

const h = vi.hoisted(() => ({
  context: null,
  catalog: {
    metrics: [],
    legacyFallbackRequired: false,
    queryReadState: "complete",
    isLoading: false,
    isFetching: false,
    isError: false,
    isSuccess: true,
    error: null,
    hasNextPage: false,
    data: { pages: [] },
  },
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const real = await importOriginal();
  return {
    ...real,
    default: { ...real.default, get: vi.fn(), post: vi.fn() },
  };
});
vi.mock("src/sections/develop/realBackendCaps", async (importOriginal) => {
  const real = await importOriginal();
  return {
    ...real,
    datasetCaps: () => ({ ...real.datasetCaps(), saveVersion: true }),
  };
});
vi.mock("src/sections/common/AddData/useProductionImportRefresh", () => ({
  default: () => {},
}));
vi.mock("src/sections/develop-detail/DataTab/common", () => ({
  getColumnConfig: vi.fn(),
}));
vi.mock("src/api/develop/develop-detail", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetJsonColumnSchema: () => ({ data: {} }),
}));
vi.mock("src/api/develop/row-collab", () => ({
  useAssignments: () => ({ data: null }),
  useTranslateInfo: () => ({ data: null }),
}));
vi.mock("src/hooks/useDashboards", async (importOriginal) => ({
  ...(await importOriginal()),
  useDatasetColumnValues: () => ({ data: [], isLoading: false }),
  useDashboardFilterValues: () => ({ data: [], isLoading: false }),
  usePropertyCatalog: () => h.catalog,
}));
vi.mock("src/hooks/use-ai-filter", () => ({
  useAIFilter: () => ({ parseQuery: vi.fn(), loading: false, error: null }),
}));
vi.mock("src/utils/prototype", async (importOriginal) => ({
  ...(await importOriginal()),
  isPrototypeMode: () => false,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const DATASET = "11111111-1111-4111-8111-111111111111";
const VERSIONS_URL = endpoints.develop.versions.list(DATASET);
const LIVE_TABLE = {
  data: {
    status: true,
    result: {
      table: [{ row_id: "live-row" }],
      column_config: [],
      metadata: { total_rows: 1, version: { number: 6 } },
    },
  },
};
const VERSIONS_WITHOUT_LINK = {
  data: {
    status: true,
    result: {
      versions: [{ id: "v6", number: 6, is_latest: true }],
      offset: 0,
      limit: 100,
      has_more: false,
    },
  },
};

const VERSIONS_WITH_LINK = {
  data: {
    status: true,
    result: {
      versions: [
        { id: "v6", number: 6, is_latest: true },
        { id: "v5", number: 5, is_latest: false },
      ],
      offset: 0,
      limit: 100,
      has_more: false,
    },
  },
};

let queryClient;

// Every get-dataset-table read that is not the column_config_only probe,
// with its params (axios config or the generated client's query string).
const liveRowReads = () =>
  axios.get.mock.calls
    .filter(([url]) => String(url).includes("/get-dataset-table/"))
    .map(([url, config]) => ({
      ...Object.fromEntries(new URL(url, "http://test").searchParams),
      ...(config?.params ?? {}),
    }))
    .filter((params) => String(params.column_config_only) !== "true");
const filterBoxReads = () =>
  liveRowReads().filter((p) => "filters" in p && Number(p.page_size) === 30);
const countReads = () =>
  liveRowReads().filter((p) => Number(p.page_size) === 1);
const scenarioReads = () =>
  liveRowReads().filter((p) => Number(p.page_size) === 500);
const sampleReads = () =>
  liveRowReads().filter((p) => Number(p.page_size) === 200);
// The walk's shape (GRID-11 r9): keyed by filters, sort, size and index.
const pageShapedReads = () =>
  liveRowReads().filter((p) =>
    ["current_page_index", "filters", "sort", "page_size"].every(
      (key) => key in p,
    ),
  );

// What DevelopDataV2 hands refreshGrid: the disabled page-0 query's refetch.
const Probe = () => {
  const context = useDevelopDetailContext();
  const { refetch } = useQuery(
    getDatasetQueryOptions(DATASET, 0, [], [], "", { enabled: false }),
  );
  const { isUnavailable, isLoading } = useAsOfVersion(DATASET);
  useEffect(() => {
    context.setRefetchTable(refetch);
    h.context = context;
  }, [context, refetch]);
  return (
    <div data-testid="version-state">
      {isUnavailable ? "unavailable" : isLoading ? "resolving" : "resolved"}
    </div>
  );
};

const renderPage = (search, { readers = true } = {}) => {
  // test-utils renders inside a BrowserRouter, which reads this URL; the
  // provider's refreshGrid reads window.location too.
  window.history.replaceState({}, "", `/dashboard/develop/${DATASET}${search}`);
  render(
    <QueryClientProvider client={queryClient}>
      <Routes>
        <Route
          path="/dashboard/develop/:dataset"
          element={
            <DevelopDetailProvider>
              <Probe />
              {readers && (
                <>
                  <DevelopFilterBox />
                  <SystemFilterPills datasetId={DATASET} />
                  <ScenariosLine datasetId={DATASET} />
                  <SameOnEveryRowLine datasetId={DATASET} columns={[]} />
                </>
              )}
            </DevelopDetailProvider>
          }
        />
      </Routes>
    </QueryClientProvider>,
  );
};

const settle = () =>
  act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 20));
  });

const answerVersions = (versionsAnswer) =>
  axios.get.mockImplementation((url) => {
    if (String(url).startsWith(VERSIONS_URL)) return versionsAnswer();
    if (String(url).includes("/get-dataset-table/"))
      return Promise.resolve(LIVE_TABLE);
    return Promise.resolve({ data: { status: true, result: {} } });
  });

const LINKS = [
  {
    name: "an unavailable version",
    search: "?tab=data&version=1006",
    versions: () => Promise.resolve(VERSIONS_WITHOUT_LINK),
    state: "unavailable",
  },
  {
    name: "a version still resolving",
    search: "?tab=data&version=5",
    versions: () => new Promise(() => {}),
    state: "resolving",
  },
];

beforeEach(() => {
  queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  useDevelopFilterStore.setState({ filters: [], isDevelopFilterOpen: false });
  useDataGridViewStore.setState({ views: {} });
  axios.get.mockReset();
  axios.post.mockReset();
  h.context = null;
});

afterEach(() => {
  cleanup();
  queryClient.clear();
  window.history.replaceState({}, "", "/");
});

describe.each(LINKS)(
  "dataset page under $name",
  ({ search, versions, state }) => {
    it("reads no live rows from the filter box, status counts or scenarios line", async () => {
      answerVersions(versions);
      renderPage(search);
      await waitFor(() =>
        expect(screen.getByTestId("version-state")).toHaveTextContent(state),
      );
      await settle();
      expect.soft(filterBoxReads()).toEqual([]);
      expect.soft(countReads()).toEqual([]);
      expect.soft(scenarioReads()).toEqual([]);
      expect.soft(sampleReads()).toEqual([]);
      expect(liveRowReads()).toEqual([]);
    });

    it("keeps refreshGrid off the live table", async () => {
      answerVersions(versions);
      renderPage(search, { readers: false });
      await waitFor(() =>
        expect(screen.getByTestId("version-state")).toHaveTextContent(state),
      );
      expect(h.context).not.toBeNull();
      act(() => h.context.refreshGrid());
      await settle();
      expect(liveRowReads()).toEqual([]);
    });
  },
);

// GRID-11 r9: one page-shaped live read raced the as-of resolve. Hold the
// N1 answer until after the first assertion, then answer "unavailable".
describe("dataset page while an unavailable version link resolves", () => {
  it("sends no page-shaped live read before or after the answer", async () => {
    let resolveVersions;
    answerVersions(
      () =>
        new Promise((resolve) => {
          resolveVersions = resolve;
        }),
    );
    renderPage("?tab=data&version=1006");
    expect(screen.getByTestId("version-state")).toHaveTextContent("resolving");
    await settle();
    expect(resolveVersions).toBeTypeOf("function");
    expect.soft(sampleReads()).toEqual([]);
    expect(pageShapedReads()).toEqual([]);

    await act(async () => {
      resolveVersions(VERSIONS_WITHOUT_LINK);
    });
    await waitFor(() =>
      expect(screen.getByTestId("version-state")).toHaveTextContent(
        "unavailable",
      ),
    );
    await settle();
    expect(pageShapedReads()).toEqual([]);
  });
});

// Reads as on BASE: no version, or a version that resolves (v5 exists).
describe.each([
  { name: "no version in the URL", search: "?tab=data" },
  { name: "an available version", search: "?tab=data&version=5" },
])("dataset page with $name", ({ search }) => {
  it("still reads live rows for each reader", async () => {
    answerVersions(() => Promise.resolve(VERSIONS_WITH_LINK));
    renderPage(search);
    await waitFor(() =>
      expect(screen.getByTestId("version-state")).toHaveTextContent("resolved"),
    );
    await waitFor(() => expect(filterBoxReads().length).toBeGreaterThan(0));
    await waitFor(() => expect(countReads().length).toBeGreaterThan(0));
    await waitFor(() => expect(scenarioReads().length).toBeGreaterThan(0));
    await waitFor(() => expect(sampleReads().length).toBeGreaterThan(0));
    expect(filterBoxReads()[0]).toMatchObject({
      current_page_index: 0,
      filters: "[]",
      sort: "[]",
      page_size: 30,
    });
  });

  it("refreshGrid still refetches the live table", async () => {
    answerVersions(() => Promise.resolve(VERSIONS_WITH_LINK));
    renderPage(search, { readers: false });
    await waitFor(() =>
      expect(screen.getByTestId("version-state")).toHaveTextContent("resolved"),
    );
    expect(liveRowReads()).toEqual([]);
    act(() => h.context.refreshGrid());
    await waitFor(() => expect(filterBoxReads()).toHaveLength(1));
  });
});
