import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Route, Routes } from "react-router-dom";
import { act, cleanup, render, screen } from "src/utils/test-utils";
import axios, { readQuery } from "src/utils/axios";
import { buildSkillTraceLink } from "src/sections/skills/utils/traces";
import { OBSERVE_LINK_FILTER_PARAM } from "../common";
import { hydrateFiltersWithSkills } from "../skillFilters";
import { setSkillTracesOverride } from "src/sections/skills/runtime/skillTracesFlag";
import { RAN_AFTER_LOADING_COLUMN_ID, SKILL_AGENT_COLUMN_ID } from "../defaultColumns";
import { SKILL_FILTER_PAUSED } from "../SkillFilterPausedState";
import SpanGrid, { RanAfterLoadingCell } from "../SpanGrid";
import TraceGrid from "../TraceGrid";

const grid = vi.hoisted(() => vi.fn(() => null));
vi.mock("ag-grid-react", () => ({ AgGridReact: grid }));
vi.mock("src/utils/axios", async (load) => ({ ...(await load()), readQuery: vi.fn() }));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ authenticated: true, role: "viewer", user: { id: "user-a" } }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org-a", isReady: true }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "ws-a", isReady: true }),
}));
vi.mock("src/routes/hooks/use-url-state", () => ({ useUrlState: () => ["day", vi.fn(), vi.fn()] }));
vi.mock("src/components/ComplexFilter/QuickFilterComponents/NumberQuickFilterPopover/NumberQuickFilterPopover", () => ({ default: () => null }));

const gridProps = (id, name) => ({
  columns: [{ id, name, isVisible: true, groupBy: "Custom Columns" }],
  setColumns: vi.fn(), filters: [], setLoading: vi.fn(), enabled: false, hideDetailDrawer: true,
});

beforeEach(() => setSkillTracesOverride(true));
afterEach(() => {
  cleanup();
  window.history.replaceState({}, "", "/");
  setSkillTracesOverride(null);
  grid.mockClear();
  vi.restoreAllMocks();
});

it.each([["trace", TraceGrid], ["span", SpanGrid]])("pauses a skill-linked %s list without widening the next request", async (kind, Grid) => {
  const versionId = "44444444-4444-4444-8444-444444444444";
  const link = buildSkillTraceLink({ projectId: "p1", versionId });
  window.history.replaceState({}, "", link);
  const linked = JSON.parse(new URLSearchParams(window.location.search).get(OBSERVE_LINK_FILTER_PARAM));
  const { rows } = hydrateFiltersWithSkills(linked, { createId: () => "link-row", strict: true });
  expect(linked).toEqual([expect.objectContaining({ filter_config: expect.objectContaining({ col_type: "SKILL", filter_value: versionId }) })]);
  const row = { project_id: "p1", trace_id: "trace-1", span_id: "span-1", start_time: "2026-08-08T00:00:00Z" };
  vi.mocked(readQuery).mockReset().mockResolvedValue({ data: { status: true, result: {
    config: [], table: [row], metadata: { has_more: false, next_cursor: null, total_rows: 1, total_rows_is_lower_bound: false },
    query_complete: true, query_status: "complete",
  } } });
  render(
    <Routes>
      <Route path="/dashboard/observe/:observeId/llm-tracing" element={
        <Grid {...gridProps("status", "Status")} projectId="p1" extraFilters={rows} enabled />
      } />
    </Routes>,
  );
  const source = () => grid.mock.lastCall[0].serverSideDatasource;
  const first = source();
  const read = async (datasource) => {
    const params = { api: { forEachNode: vi.fn() }, request: { startRow: 0, endRow: 25 }, success: vi.fn(), fail: vi.fn() };
    await act(async () => { await datasource.getRows(params); });
    return params;
  };
  expect((await read(first)).success).toHaveBeenCalled();
  expect(readQuery).toHaveBeenCalledTimes(1);
  expect(readQuery.mock.lastCall[1].params.project_id).toBe("p1");
  expect(JSON.parse(readQuery.mock.lastCall[1].params.filters)).toEqual(linked);

  const gridRenders = grid.mock.calls.length;
  act(() => setSkillTracesOverride(false));
  const paused = screen.getByText(SKILL_FILTER_PAUSED.title).closest("[role='status']");
  expect(paused).toBeVisible();
  expect(paused).toHaveTextContent(SKILL_FILTER_PAUSED.description);
  expect(grid.mock.calls.length).toBe(gridRenders);
  // AG Grid can still call the retired datasource after the flag change.
  expect((await read(first)).fail).toHaveBeenCalled();
  expect(readQuery).toHaveBeenCalledTimes(1);

  act(() => setSkillTracesOverride(true));
  expect((await read(source())).success).toHaveBeenCalled();
  expect(readQuery).toHaveBeenCalledTimes(2);
  expect(JSON.parse(readQuery.mock.lastCall[1].params.filters)).toEqual(linked);
});

it("removes a populated Ran after loading column without changing the saved preference", () => {
  const props = gridProps(RAN_AFTER_LOADING_COLUMN_ID, "Ran after loading");
  render(<SpanGrid {...props} />);
  const column = () => grid.mock.lastCall[0].columnDefs.find((col) => col.colId === RAN_AFTER_LOADING_COLUMN_ID);
  const colDef = column();
  expect(colDef.hide).toBe(false);
  const data = { [RAN_AFTER_LOADING_COLUMN_ID]: ["refund-policy@v3"] };
  const value = colDef.valueGetter({ data });
  expect(JSON.parse(value)).toEqual(data[RAN_AFTER_LOADING_COLUMN_ID]);
  expect(colDef.cellRendererSelector({ colDef, data, value }).component).toBe(RanAfterLoadingCell);

  act(() => setSkillTracesOverride(false));
  expect(column()).toBeUndefined();
  act(() => setSkillTracesOverride(true));
  expect(column().hide).toBe(false);
  expect(props.setColumns).not.toHaveBeenCalled();
});

it("unmounts the open agent drawer and its query observer until the user opens it again", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  vi.spyOn(axios, "get").mockResolvedValue({ data: { result: { rows: [] } } });
  render(
    <QueryClientProvider client={client}>
      <TraceGrid {...gridProps(SKILL_AGENT_COLUMN_ID, "Agent")} />
    </QueryClientProvider>,
  );
  act(() => grid.mock.lastCall[0].context.onOpenAgent({ agent_key: ["p1", "worker", "support"], agent: "support" }));
  expect(await screen.findByRole("dialog", { name: "support" })).toBeVisible();
  const query = client.getQueryCache().find({ predicate: (item) => item.queryKey.includes("runtimeAgent") });
  expect(query.isActive()).toBe(true);

  act(() => setSkillTracesOverride(false));
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(query.getObserversCount()).toBe(0);
  act(() => setSkillTracesOverride(true));
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(query.getObserversCount()).toBe(0);
});
