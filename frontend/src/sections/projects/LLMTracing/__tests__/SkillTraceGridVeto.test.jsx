import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { act, render, screen, within } from "src/utils/test-utils";
import axios from "src/utils/axios";
import { buildSkillTraceLink } from "../../../skills/utils/traces";
import { setSkillTracesOverride } from "../../../skills/runtime/skillTracesFlag";
import { OBSERVE_LINK_FILTER_PARAM, toBackendFilters } from "../common";
import { hydrateFiltersWithSkills, isSkillFilterItem } from "../skillFilters";
import {
  RAN_AFTER_LOADING_COLUMN_ID,
  SKILL_AGENT_COLUMN_ID,
} from "../defaultColumns";
import BookmarkCell from "../Renderers/BookmarkCell";
import { SKILL_FILTER_PAUSED } from "../SkillFilterPausedState";
import SpanGrid, { RanAfterLoadingCell, SkillLoadNameCell } from "../SpanGrid";
import TraceGrid from "../TraceGrid";

// AG Grid is replaced by a spy, so each test reads the props the grid was
// last rendered with (column defs, datasource, context) and drives the
// datasource itself. The real flag module is switched with its override.
const auth = vi.hoisted(() => ({ role: "viewer" }));
const mocks = vi.hoisted(() => ({
  projectId: "p1",
  grid: vi.fn(() => null),
  readQuery: vi.fn(),
  authModule: {
    useAuthContext: () => ({
      authenticated: true,
      role: auth.role,
      user: { id: "user-1" },
    }),
  },
  organizationModule: {
    useOrganization: () => ({ currentOrganizationId: "org-1", isReady: true }),
  },
  workspaceModule: {
    useWorkspace: () => ({ currentWorkspaceId: "ws-1", isReady: true }),
  },
  urlStateModule: { useUrlState: () => ["day", vi.fn(), vi.fn()] },
  emptyComponentModule: { default: () => null },
}));

vi.mock("ag-grid-react", () => ({ AgGridReact: mocks.grid }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  readQuery: mocks.readQuery,
}));
vi.mock("src/routes/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useParams: () => ({ observeId: mocks.projectId }),
}));
vi.mock("src/routes/hooks/use-url-state", () => mocks.urlStateModule);
vi.mock("src/auth/hooks", () => mocks.authModule);
vi.mock("src/contexts/OrganizationContext", () => mocks.organizationModule);
vi.mock("src/contexts/WorkspaceContext", () => mocks.workspaceModule);
vi.mock(
  "src/components/ComplexFilter/QuickFilterComponents/NumberQuickFilterPopover/NumberQuickFilterPopover",
  () => mocks.emptyComponentModule,
);

const VERSION_ID = "7c9e6679-7425-40de-944b-e07fc1f90ae7";
const AGENT_NAME = "support";
// A built-in column (no group): it is laid out flat, keyed by `field`.
const SPAN_NAME_COLUMN = {
  id: "span_name",
  name: "Span name",
  isVisible: true,
};
const LIST_ROW = {
  project_id: "p1",
  trace_id: "trace-1",
  span_id: "span-1",
  start_time: "2026-08-08T00:00:00Z",
};
const ONE_ROW_PAGE = {
  data: {
    status: true,
    result: {
      config: [],
      table: [LIST_ROW],
      metadata: {
        has_more: false,
        next_cursor: null,
        total_rows: 1,
        total_rows_is_lower_bound: false,
      },
      query_complete: true,
      query_status: "complete",
    },
  },
};

const customColumn = (id, name) => ({
  id,
  name,
  isVisible: true,
  groupBy: "Custom Columns",
});

const listProps = (columns, overrides = {}) => ({
  columns,
  filters: [],
  setColumns: vi.fn(),
  setLoading: vi.fn(),
  hideDetailDrawer: true,
  enabled: false,
  ...overrides,
});

const lastGridProps = () => mocks.grid.mock.lastCall[0];
const sentParams = () => mocks.readQuery.mock.lastCall[1].params;
const flipSkillTraces = (value) => act(() => setSkillTracesOverride(value));

// Asks a datasource for the first page the way AG Grid does.
const loadFirstPage = async (datasource) => {
  const success = vi.fn();
  const fail = vi.fn();
  await act(async () => {
    await datasource.getRows({
      api: { forEachNode: vi.fn() },
      request: { startRow: 0, endRow: 25 },
      success,
      fail,
    });
  });
  return { success, fail };
};

// The filter rows a Skills page link opens Observe with.
const skillLinkFilters = () => {
  const link = buildSkillTraceLink({
    projectId: mocks.projectId,
    versionId: VERSION_ID,
    skillTraces: true,
  });
  const url = new URL(link, window.location.origin);
  return JSON.parse(url.searchParams.get(OBSERVE_LINK_FILTER_PARAM));
};

describe("the trace list's bookmark star by role", () => {
  afterEach(() => {
    auth.role = "viewer";
    mocks.grid.mockClear();
  });

  // The server answers a Viewer's bookmark with 403, as it does a tag edit.
  it.each([
    ["Viewer", false],
    ["workspace_viewer", false],
    ["Member", true],
    ["Owner", true],
  ])("offers the star to %s: %s", (role, offered) => {
    auth.role = role;
    render(<TraceGrid {...listProps([])} />);
    expect(lastGridProps().context.canBookmark).toBe(offered);

    render(
      <BookmarkCell
        data={LIST_ROW}
        node={{ data: LIST_ROW, setData: vi.fn() }}
        context={lastGridProps().context}
      />,
    );
    const star = screen.getByRole("button", { name: "Bookmark trace" });
    expect(star.disabled).toBe(!offered);
    expect(
      Boolean(screen.queryByLabelText("Viewers can't bookmark traces.")),
    ).toBe(!offered);
  });
});

describe("Observe grids while skill traces are off", () => {
  // Set only by the test that spies on the agent read.
  let agentRead;

  beforeEach(() => {
    setSkillTracesOverride(true);
    mocks.readQuery.mockReset();
  });

  afterEach(() => {
    flipSkillTraces(null);
    mocks.grid.mockClear();
    agentRead?.mockRestore();
    agentRead = undefined;
  });

  it.each([
    ["trace", TraceGrid],
    ["span", SpanGrid],
  ])(
    "pauses a %s list that has a skill filter, then reads the same filters again",
    async (_kind, Grid) => {
      const linked = skillLinkFilters();
      expect(linked).toEqual([
        expect.objectContaining({
          filter_config: expect.objectContaining({
            col_type: "SKILL",
            filter_value: VERSION_ID,
          }),
        }),
      ]);
      const { rows } = hydrateFiltersWithSkills(linked, {
        createId: () => "link-row",
        strict: true,
      });
      expect(rows).toHaveLength(1);
      expect(rows.every(isSkillFilterItem)).toBe(true);
      mocks.readQuery.mockResolvedValue(ONE_ROW_PAGE);

      render(
        <Grid
          {...listProps([customColumn("status", "Status")], { enabled: true })}
          projectId={mocks.projectId}
          extraFilters={rows}
        />,
      );
      const firstSource = lastGridProps().serverSideDatasource;
      expect((await loadFirstPage(firstSource)).success).toHaveBeenCalled();
      expect(mocks.readQuery).toHaveBeenCalledTimes(1);
      expect(sentParams().project_id).toBe(mocks.projectId);
      expect(JSON.parse(sentParams().filters)).toEqual(linked);
      expect(JSON.parse(sentParams().filters)).toEqual(toBackendFilters(rows));

      const gridRenders = mocks.grid.mock.calls.length;
      flipSkillTraces(false);
      const pausedState = screen.getByRole("status");
      expect(pausedState).toBeVisible();
      expect(pausedState).toHaveTextContent(SKILL_FILTER_PAUSED.title);
      expect(pausedState).toHaveTextContent(SKILL_FILTER_PAUSED.description);
      expect(mocks.grid).toHaveBeenCalledTimes(gridRenders);
      // AG Grid may still ask the datasource it already holds. That read
      // fails without a request, rather than going out without the filter.
      expect((await loadFirstPage(firstSource)).fail).toHaveBeenCalled();
      expect(mocks.readQuery).toHaveBeenCalledTimes(1);

      flipSkillTraces(true);
      const nextSource = lastGridProps().serverSideDatasource;
      expect((await loadFirstPage(nextSource)).success).toHaveBeenCalled();
      expect(mocks.readQuery).toHaveBeenCalledTimes(2);
      expect(JSON.parse(sentParams().filters)).toEqual(linked);
    },
  );

  it.each([
    ["trace", TraceGrid],
    ["span", SpanGrid],
  ])(
    "keeps the %s list's root element, which its fit height measures, through a pause and back",
    (_kind, Grid) => {
      const { rows } = hydrateFiltersWithSkills(skillLinkFilters(), {
        createId: () => "link-row",
        strict: true,
      });
      // Mounted paused: the height hook reads its ref once, on mount.
      flipSkillTraces(false);
      const { container } = render(
        <Grid
          {...listProps([customColumn("status", "Status")])}
          projectId={mocks.projectId}
          extraFilters={rows}
        />,
      );
      const root = container.firstElementChild;
      expect(within(root).getByRole("status")).toHaveTextContent(
        SKILL_FILTER_PAUSED.title,
      );
      expect(mocks.grid).not.toHaveBeenCalled();

      flipSkillTraces(true);
      expect(container.firstElementChild).toBe(root);
      expect(within(root).queryByText(SKILL_FILTER_PAUSED.title)).toBeNull();
      expect(
        within(root).getByRole("button", { name: "Next page" }),
      ).toBeInTheDocument();

      flipSkillTraces(false);
      expect(container.firstElementChild).toBe(root);
      expect(within(root).getByRole("status")).toHaveTextContent(
        SKILL_FILTER_PAUSED.title,
      );
      expect(
        within(root).queryByRole("button", { name: "Next page" }),
      ).toBeNull();

      flipSkillTraces(true);
      const shownRoot = container.firstElementChild;
      expect(shownRoot).toBe(root);
      expect(mocks.grid).toHaveBeenCalled();
      expect(
        within(shownRoot).getByRole("button", { name: "Next page" }),
      ).toBeInTheDocument();

      // A resize refits the height from the element the hook holds, which
      // must be the root in the document now.
      const measure = vi.spyOn(shownRoot, "getBoundingClientRect");
      act(() => {
        window.dispatchEvent(new Event("resize"));
      });
      expect(measure).toHaveBeenCalled();
      measure.mockRestore();
    },
  );

  it("leaves a filled Ran after loading column out of the grid without changing the saved columns", () => {
    const spanProps = listProps([
      customColumn(RAN_AFTER_LOADING_COLUMN_ID, "Ran after loading"),
    ]);
    render(<SpanGrid {...spanProps} />);
    const ranAfterLoading = () =>
      lastGridProps().columnDefs.find(
        (def) => def.colId === RAN_AFTER_LOADING_COLUMN_ID,
      );

    const shown = ranAfterLoading();
    expect(shown.hide).toBe(false);
    const refs = ["tone-guide@v2"];
    const data = { [RAN_AFTER_LOADING_COLUMN_ID]: refs };
    const value = shown.valueGetter({ data });
    expect(JSON.parse(value)).toEqual(refs);
    const renderer = shown.cellRendererSelector({ colDef: shown, data, value });
    expect(renderer.component).toBe(RanAfterLoadingCell);

    flipSkillTraces(false);
    expect(ranAfterLoading()).toBeUndefined();
    flipSkillTraces(true);
    expect(ranAfterLoading().hide).toBe(false);
    expect(spanProps.setColumns).not.toHaveBeenCalled();
  });

  it("gives a skill.load span the skill name cell only while skill traces are on", () => {
    render(<SpanGrid {...listProps([SPAN_NAME_COLUMN])} />);
    const nameCell = () => {
      const def = lastGridProps().columnDefs.find(
        (column) => column.field === SPAN_NAME_COLUMN.id,
      );
      const value = "skill.load";
      const data = { span_name: value, status: "OK" };
      return def.cellRendererSelector({ colDef: def, data, value }).component;
    };

    expect(nameCell()).toBe(SkillLoadNameCell);
    flipSkillTraces(false);
    expect(nameCell()).not.toBe(SkillLoadNameCell);
  });

  it("closes the agent panel and drops its query, and keeps it closed when skill traces come back", async () => {
    const queryCache = new QueryCache();
    const queryClient = new QueryClient({
      queryCache,
      defaultOptions: { queries: { retry: false } },
    });
    const emptyAgentPage = { data: { result: { rows: [] } } };
    agentRead = vi.spyOn(axios, "get").mockResolvedValue(emptyAgentPage);
    render(
      <QueryClientProvider client={queryClient}>
        <TraceGrid
          {...listProps([customColumn(SKILL_AGENT_COLUMN_ID, "Agent")])}
        />
      </QueryClientProvider>,
    );

    act(() =>
      lastGridProps().context.onOpenAgent({
        agent_key: [mocks.projectId, "worker", AGENT_NAME],
        agent: AGENT_NAME,
      }),
    );
    const panel = await screen.findByRole("dialog", { name: AGENT_NAME });
    expect(panel).toBeVisible();
    const agentQuery = queryCache.find({
      predicate: (entry) => entry.queryKey.includes("runtimeAgent"),
    });
    expect(agentQuery.isActive()).toBe(true);

    flipSkillTraces(false);
    expect(screen.queryAllByRole("dialog")).toHaveLength(0);
    expect(agentQuery.getObserversCount()).toBe(0);

    flipSkillTraces(true);
    expect(screen.queryAllByRole("dialog")).toHaveLength(0);
    expect(agentQuery.getObserversCount()).toBe(0);
  });
});
