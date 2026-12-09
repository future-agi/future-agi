// DSX-WALK-GRID-11 (n7): the dataset grid's 5 s processing refresh and the
// "Same on every row" sample read no live rows under a `?version=` link that
// is resolving or unavailable. With no version, or one that resolves, the
// refresh keeps reading live pages as before.
// Renders the real versioned grid (AG Grid server-side row model) against a
// scripted transport, as DevelopDataV2.assignments and the processing test do.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AllCommunityModule, ModuleRegistry } from "ag-grid-community";
import { AllEnterpriseModule } from "ag-grid-enterprise";

const { grid, Null, Passthrough } = vi.hoisted(() => ({
  grid: { api: null },
  Null: () => null,
  Passthrough: ({ children }) => children,
}));

vi.mock("src/sections/develop/realBackendCaps", async (importOriginal) => {
  const real = await importOriginal();
  return {
    ...real,
    datasetCaps: () => ({ ...real.datasetCaps(), saveVersion: true }),
  };
});
vi.mock("src/sections/develop-detail/Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({
    setGridApi: (api) => {
      grid.api = api;
    },
    setRefetchTable: () => {},
  }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/sections/common/Access/useDatasetAccess", () => ({
  default: () => ({
    can: { view: true, edit: true },
    reason: () => "",
    isLoading: false,
  }),
}));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => undefined }));
vi.mock("src/sections/develop-detail/DataTab/developDataGrid.css", () => ({}));
vi.mock("src/api/develop/develop-detail", async (importOriginal) => ({
  ...(await importOriginal()),
  useDevelopDatasetList: () => ({ data: [] }),
}));
vi.mock("src/sections/common/EvaluationDrawer/getEvalsList", () => ({
  useEvalsList: () => ({ data: undefined }),
}));
vi.mock("src/api/develop/dataset-splits", () => ({
  useDatasetSplits: () => ({ data: undefined }),
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));
vi.mock(
  "src/sections/develop-detail/DataTab/common",
  async (importOriginal) => {
    const original = await importOriginal();
    return {
      ...original,
      getColumnConfig: (params) => ({
        ...original.getColumnConfig(params),
        headerComponent: undefined,
        cellRenderer: undefined,
        headerGroupComponent: undefined,
      }),
    };
  },
);
vi.mock("src/sections/develop-detail/DataTab/DataTabStatusBar", () => ({
  default: Null,
}));
vi.mock(
  "src/sections/develop-detail/DataTab/Splits/ManageSplitsDialog",
  () => ({ default: Null }),
);
vi.mock(
  "src/sections/develop-detail/DataTab/DevelopFilters/DevelopFilterBox",
  () => ({ default: Null }),
);
// Held on BASE already (as-of-link-live-rows covers it).
vi.mock(
  "src/sections/develop-detail/DataTab/DataGrid/SystemFilterPills",
  () => ({ default: Null }),
);
vi.mock("src/sections/develop-detail/DataTab/TopBanner", () => ({
  default: Null,
}));
vi.mock("src/sections/develop-detail/DataTab/AddRowData", () => ({
  default: Null,
}));
vi.mock("src/sections/develop-detail/DataTab/EditColumnName", () => ({
  default: Null,
}));
vi.mock("src/sections/develop-detail/DataTab/EditColumnType", () => ({
  default: Null,
}));
vi.mock("src/sections/develop-detail/DataTab/DeleteColumn", () => ({
  default: Null,
}));
vi.mock(
  "src/sections/develop-detail/DataTab/AddEvaluationFeeback/AddEvaluationFeeback",
  () => ({ default: Null }),
);
vi.mock(
  "src/sections/develop-detail/DataTab/ImprovePrompt/ImprovePrompt",
  () => ({ default: Null }),
);
vi.mock(
  "src/sections/develop-detail/DataTab/DoubleClickEditCell/DoubleClickEditCell",
  () => ({ default: Null }),
);
vi.mock("src/components/PdfPreviewDrawer", () => ({ default: Null }));
vi.mock(
  "src/sections/common/DevelopCellRenderer/EvaluateCellRenderer/CompositeEvalDialog",
  () => ({ default: Null }),
);
vi.mock(
  "src/components/custom-audio/context-provider/AudioPlaybackContext",
  () => ({ AudioPlaybackProvider: Passthrough }),
);
vi.mock(
  "src/sections/develop-detail/Common/SingleImageViewer/SingleImageViewerProvider",
  () => ({ default: Passthrough }),
);
vi.mock("src/sections/develop-detail/Common/MultiImageViewer", () => ({
  MultiImageViewerProvider: Passthrough,
}));
vi.mock(
  "src/sections/common/DevelopCellRenderer/CellRenderers/RunningSkeletonRenderer",
  () => ({ default: Null }),
);

import axios, { endpoints } from "src/utils/axios";
import DevelopDataV2 from "src/sections/develop-detail/DataTab/DevelopDataV2";

ModuleRegistry.registerModules([AllCommunityModule, AllEnterpriseModule]);

const DATASET = "11111111-1111-4111-8111-111111111111";
const VERSIONS_URL = endpoints.develop.versions.list(DATASET);
const COLUMNS = [
  {
    id: "col-a",
    name: "Question",
    data_type: "text",
    origin_type: "dataset",
    status: "Completed",
  },
];
// Every row read answers "still processing", so the 5 s refresh stays on.
const PROCESSING = {
  data: {
    status: true,
    result: {
      column_config: COLUMNS,
      table: [],
      metadata: { total_rows: 0 },
      is_processing_data: true,
    },
  },
};
const versionsAnswer = (versions) => ({
  data: {
    status: true,
    result: { versions, offset: 0, limit: 100, has_more: false },
  },
});
// v5 exists (not latest); the second list has no v5 (unavailable).
const VERSIONS = versionsAnswer([
  { id: "v6", number: 6, is_latest: true },
  { id: "v5", number: 5, is_latest: false },
]);
const VERSIONS_WITHOUT_LINK = versionsAnswer([
  { id: "v6", number: 6, is_latest: true },
]);

const clients = [];
let answerVersions = () => Promise.resolve(VERSIONS);
let get;

// Every get-dataset-table read except the column_config_only probe.
const liveRowReads = () =>
  get.mock.calls
    .filter(([url]) => String(url).includes("/get-dataset-table/"))
    .map(([url, config]) => ({
      ...Object.fromEntries(new URL(url, "http://test").searchParams),
      ...(config?.params ?? {}),
    }))
    .filter((params) => String(params.column_config_only) !== "true");
// The walk's shape: a page read keyed by filters, sort, size and index.
const pageShapedReads = () =>
  liveRowReads().filter((p) =>
    ["current_page_index", "filters", "sort", "page_size"].every(
      (key) => key in p,
    ),
  );
// The processing refresh and the grid read 30-row pages; the sample 200.
const pageReads = () =>
  liveRowReads().filter((p) => Number(p.page_size) === 30);
const sampleReads = () =>
  liveRowReads().filter((p) => Number(p.page_size) === 200);

// Step in small slices so React renders and runs effects between timers.
const advance = async (ms) => {
  for (let elapsed = 0; elapsed < ms; elapsed += 250) {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(250);
    });
  }
};

const mountGrid = (search) => {
  const url = `/dashboard/develop/${DATASET}${search}`;
  // versionParamNow (the grid datasource) reads window.location.
  window.history.replaceState({}, "", url);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: 5000 } },
  });
  clients.push(client);
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[url]}>
        <DevelopDataV2 datasetId={DATASET} versioned />
      </MemoryRouter>
    </QueryClientProvider>,
  );
};

beforeEach(() => {
  vi.useFakeTimers();
  // restoreAllMocks() in afterEach also resets setupTests' matchMedia mock,
  // and MUI's useMediaQuery then reads undefined; give each test its own.
  window.matchMedia = vi.fn().mockImplementation((query) => ({
    matches: false,
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  }));
  grid.api = null;
  answerVersions = () => Promise.resolve(VERSIONS);
  // The N1 list only; the N3 table (`versions/<id>/table/`) is a row read.
  get = vi.spyOn(axios, "get").mockImplementation((url) => {
    if (String(url) === VERSIONS_URL) return answerVersions();
    return Promise.resolve(PROCESSING);
  });
});

afterEach(() => {
  clients.splice(0).forEach((client) => client.clear());
  vi.restoreAllMocks();
  vi.useRealTimers();
  window.history.replaceState({}, "", "/");
});

describe("dataset grid under a held version link while processing", () => {
  it("reads no live rows while the version is still resolving", async () => {
    answerVersions = () => new Promise(() => {});
    mountGrid("?tab=data&version=5");
    await advance(6500);

    expect(grid.api).not.toBeNull();
    expect.soft(pageReads()).toEqual([]);
    expect.soft(sampleReads()).toEqual([]);
    expect(liveRowReads()).toEqual([]);
  });

  it("sends no page-shaped read while resolving or once unavailable", async () => {
    let resolveVersions;
    answerVersions = () =>
      new Promise((resolve) => {
        resolveVersions = resolve;
      });
    mountGrid("?tab=data&version=5");
    await advance(1000);

    // The as-of resolve is still pending: nothing keyed like a page read.
    expect(resolveVersions).toBeTypeOf("function");
    expect.soft(pageShapedReads()).toEqual([]);
    expect(liveRowReads()).toEqual([]);

    await act(async () => {
      resolveVersions(VERSIONS_WITHOUT_LINK);
    });
    await advance(6500);

    expect.soft(pageShapedReads()).toEqual([]);
    expect(liveRowReads()).toEqual([]);
  });
});

// As on BASE: with no version, or one that resolves, the refresh polls.
describe.each([
  { name: "no version in the URL", search: "?tab=data" },
  { name: "an available version", search: "?tab=data&version=5" },
])("dataset grid with $name while the dataset processes", ({ search }) => {
  it("keeps refreshing live pages every 5 s", async () => {
    mountGrid(search);
    await advance(1000);
    const before = pageReads().length;

    await advance(5500);

    expect(pageReads().length).toBeGreaterThan(before);
    expect(pageReads().at(-1)).toMatchObject({
      current_page_index: 0,
      page_size: 30,
    });
  });
});
