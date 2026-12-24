import { describe, it, expect, vi, beforeEach } from "vitest";
import { screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "src/utils/test-utils";
import PagedScenarioViews from "../PagedScenarioViews";
import { SCENARIO_BATCH_SOURCE } from "../scenarioBatchUtils";

vi.mock("src/api/simulate-environments/versions", async (importOriginal) => ({
  ...((await importOriginal()) as object),
  useEnvironmentVersions: () => ({
    data: {
      suite: [
        {
          id: "v-1",
          label: "v1",
          isDefault: true,
          origin: "authoring",
          summary: "Initial suite",
          createdBy: null,
          createdAt: "2026-12-08T08:00:00Z",
        },
      ],
    },
  }),
}));

const ENV = {
  id: "env-1",
  name: "Refund agent",
  versioning: { enabled: true },
};

const AUTHORED_ROW = {
  id: "s-authored",
  scenarioKey: "authored-1",
  name: "Authored refund flow",
  useCase: "Refund",
  situation: "Customer asks for refund",
  expected: "Agent processes refund",
  keywords: ["refund"],
  tags: [],
  subTasks: [],
  callActors: [],
  faults: [],
  recentRuns: [],
  namedSuites: [],
  batch: {
    id: "batch-derived",
    label: "Initial build",
    source: SCENARIO_BATCH_SOURCE.DERIVED,
    version_label: "v1",
    added_by: null,
    added_at: "2026-12-08T08:00:00Z",
  },
  lifecycle: { state: "active" },
};

const IMPORTED_ROW = {
  id: "s-imported",
  scenarioKey: "imported-1",
  name: "Transcript edge case",
  useCase: "Refund",
  situation: "Caller disputes charge",
  expected: "Agent escalates",
  keywords: ["from:transcript"],
  provenanceSource: "transcript",
  tags: [],
  subTasks: [],
  callActors: [],
  faults: [],
  recentRuns: [],
  namedSuites: [],
  batch: null,
  lifecycle: { state: "active" },
};

const makeSelection = () => ({
  mode: "some",
  picked: new Set<string>(),
  excluded: new Set<string>(),
  count: 0,
  isSelected: () => false,
  toggle: vi.fn(),
  setPage: vi.fn(),
  clear: vi.fn(),
  payload: () => ({}),
  pageState: () => ({ allChecked: false, someChecked: false }),
});

const makePageData = (rows: (typeof AUTHORED_ROW | typeof IMPORTED_ROW)[]) => ({
  rows,
  total: rows.length,
  pageCount: 1,
  limit: 25,
  pageGroups: [{ id: "all", label: null, rows }],
  pageIds: rows.map((row) => row.id),
  groupings: [{ value: "batch", label: "Batch" }],
  loading: false,
});

const renderViews = (
  props: Partial<React.ComponentProps<typeof PagedScenarioViews>> = {},
) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return {
    client,
    ...render(
      <QueryClientProvider client={client}>
        <PagedScenarioViews
          pageData={makePageData([IMPORTED_ROW])}
          selection={makeSelection()}
          env={ENV}
          view="table"
          hiddenGroupIds={[]}
          onHideGroup={vi.fn()}
          onEdit={vi.fn()}
          onRemove={vi.fn()}
          page={0}
          onPageChange={vi.fn()}
          query=""
          filters={{ keywords: ["from:transcript"] }}
          {...props}
        />
      </QueryClientProvider>,
    ),
  };
};

beforeEach(() => {
  vi.clearAllMocks();
});

describe("PagedScenarioViews filtered batch grouping", () => {
  it("keeps filtered imported rows under Earlier scenarios · Imported instead of falling back to System built the environment", () => {
    renderViews();

    expect(screen.getByText("Earlier scenarios")).toBeInTheDocument();
    expect(screen.getByText(/Imported/)).toBeInTheDocument();
    expect(screen.getByText("Transcript edge case")).toBeInTheDocument();
    expect(
      screen.queryByText("System built the environment"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(/Written from the agent/),
    ).not.toBeInTheDocument();
  });

  it("preserves per-scenario batching after filtering from an unfiltered suite to unbatched rows", () => {
    const plainUnbatchedRow = {
      ...IMPORTED_ROW,
      id: "s-plain",
      name: "Plain unbatched scenario",
      keywords: [],
      provenanceSource: null,
    };
    const { rerender, client } = renderViews({
      pageData: makePageData([AUTHORED_ROW, plainUnbatchedRow]),
      filters: {},
    });

    expect(
      screen.getByText("System built the environment"),
    ).toBeInTheDocument();
    expect(screen.getByText("Earlier scenarios")).toBeInTheDocument();

    rerender(
      <QueryClientProvider client={client}>
        <PagedScenarioViews
          pageData={makePageData([plainUnbatchedRow])}
          selection={makeSelection()}
          env={ENV}
          view="table"
          hiddenGroupIds={[]}
          onHideGroup={vi.fn()}
          onEdit={vi.fn()}
          onRemove={vi.fn()}
          page={0}
          onPageChange={vi.fn()}
          query="Plain"
          filters={{}}
        />
      </QueryClientProvider>,
    );

    expect(screen.getByText("Earlier scenarios")).toBeInTheDocument();
    expect(screen.getByText("Plain unbatched scenario")).toBeInTheDocument();
    expect(
      screen.queryByText("System built the environment"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(/Written from the agent/),
    ).not.toBeInTheDocument();
  });

  it("keeps legacy unbatched suites on the version-level header when filtered or holding manually added drafts", () => {
    const legacyRow = {
      ...IMPORTED_ROW,
      id: "s-legacy",
      name: "Manual legacy scenario",
      keywords: [],
      provenanceSource: null,
      draftChange: "added",
      batch: null,
    };
    renderViews({
      pageData: makePageData([legacyRow]),
      filters: { use_case: ["Refund"] },
      suiteHasBatches: false,
    });

    expect(
      screen.getByText("System built the environment"),
    ).toBeInTheDocument();
    expect(screen.getByText(/Written from the agent/)).toBeInTheDocument();
    expect(screen.queryByText("Earlier scenarios")).not.toBeInTheDocument();
  });

  it("shows no version header with a 0 count while the page has no rows yet", () => {
    renderViews({
      pageData: { ...makePageData([]), loading: true },
      filters: {},
    });

    expect(
      screen.queryByText("System built the environment"),
    ).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Hide 0/ })).toBeNull();
  });

  it("never shows added 0 scenarios or Hide 0 when server batch count lags behind rendered rows", () => {
    const manualRow = {
      ...AUTHORED_ROW,
      id: "s-manual-1",
      scenarioKey: "manual-1",
      name: "Manual edge case",
      batch: {
        id: "batch-manual-1",
        label: "1 scenario added",
        source: SCENARIO_BATCH_SOURCE.MANUAL,
        version_label: "v2",
        added_by: { id: "u-1", name: "Alex" },
        added_at: "2026-12-09T10:00:00Z",
      },
    };
    renderViews({
      pageData: {
        ...makePageData([manualRow]),
        groupBy: "batch",
        groupCountsByKey: { "batch-manual-1": 0 },
      },
      filters: {},
    });

    expect(screen.getByText("Alex added 1 scenario")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Hide 1" })).toBeInTheDocument();
    expect(screen.queryByText(/added 0 scenarios/)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Hide 0" })).toBeNull();
  });

  it("uses at least the rendered row count on the version-level header when total is 0", () => {
    const legacyRow = {
      ...IMPORTED_ROW,
      id: "s-legacy-zero-total",
      keywords: [],
      provenanceSource: null,
      batch: null,
    };
    renderViews({
      pageData: {
        ...makePageData([legacyRow]),
        total: 0,
      },
      filters: {},
      suiteHasBatches: false,
    });

    expect(screen.getByRole("button", { name: "Hide 1" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Hide 0" })).toBeNull();
  });
});
