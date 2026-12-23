import { describe, expect, it, vi } from "vitest";
import {
  OBSERVE_TRACE_LIST_FIRST_PAGE_EVENT,
  buildFirstPageTelemetryPayload,
  createFirstPageTelemetryReporter,
} from "../firstPageTelemetry";
import {
  createListCursorPagination,
  loadExactListPage,
} from "src/utils/listCursorPagination";

const ALLOWED_KEYS = [
  "datasource_restarts",
  "elapsed_ms",
  "first_rows_ms",
  "grid",
  "outcome",
  "page_size",
  "row_count",
  "transport_calls",
  "waited_for_project_detail",
];

describe("firstPageTelemetry", () => {
  it("emits only the whitelisted count and enum properties without IDs or URLs", () => {
    const payload = buildFirstPageTelemetryPayload({
      elapsedMs: 1240.6,
      firstRowsMs: 810.2,
      transportCalls: 2,
      datasourceRestarts: 1,
      waitedForProjectDetail: true,
      outcome: "rows",
      rowCount: 25,
      pageSize: 25,
      grid: "trace",
      project_id: "proj-secret",
      trace_id: "trace-secret",
      user_id: "user-secret",
      url: "https://example.invalid/observe",
      filters: [{ key: "status", value: "ERROR" }],
    });

    expect(Object.keys(payload).sort()).toEqual(ALLOWED_KEYS);
    expect(payload).toEqual({
      elapsed_ms: 1241,
      first_rows_ms: 810,
      transport_calls: 2,
      datasource_restarts: 1,
      waited_for_project_detail: true,
      outcome: "rows",
      row_count: 25,
      page_size: 25,
      grid: "trace",
    });
  });

  it("fires observe_trace_list_first_page at most once per datasource generation", () => {
    const emit = vi.fn();
    const report = createFirstPageTelemetryReporter(emit);

    expect(
      report(1, {
        elapsedMs: 500,
        firstRowsMs: 500,
        transportCalls: 1,
        outcome: "rows",
        rowCount: 25,
        pageSize: 25,
        grid: "trace",
      }),
    ).toBe(true);
    expect(
      report(1, {
        elapsedMs: 900,
        firstRowsMs: null,
        transportCalls: 2,
        outcome: "error",
        rowCount: 0,
        pageSize: 25,
        grid: "trace",
      }),
    ).toBe(false);
    expect(
      report(2, {
        elapsedMs: 320,
        firstRowsMs: null,
        transportCalls: 1,
        outcome: "empty",
        rowCount: 0,
        pageSize: 25,
        grid: "span",
      }),
    ).toBe(true);

    expect(emit).toHaveBeenCalledTimes(2);
    expect(emit).toHaveBeenNthCalledWith(
      1,
      OBSERVE_TRACE_LIST_FIRST_PAGE_EVENT,
      expect.objectContaining({ outcome: "rows", grid: "trace" }),
    );
    expect(emit).toHaveBeenNthCalledWith(
      2,
      OBSERVE_TRACE_LIST_FIRST_PAGE_EVENT,
      expect.objectContaining({
        outcome: "empty",
        grid: "span",
        first_rows_ms: null,
      }),
    );
  });

  it("tracks transportCalls in loadExactListPage across multi-hop continuations", async () => {
    const pagination = createListCursorPagination();
    const loadResponse = vi.fn().mockResolvedValue({
      data: {
        table: [{ trace_id: "t1" }, { trace_id: "t2" }],
        metadata: { has_more: true, next_cursor: "c1" },
      },
    });
    const nextResponse = vi.fn().mockResolvedValue({
      data: {
        table: [{ trace_id: "t3" }],
        metadata: { has_more: false, next_cursor: null },
      },
    });

    const page = await loadExactListPage({
      pagination,
      pageNumber: 0,
      targetRowCount: 3,
      loadResponse,
      nextResponse,
      rowsFromResponse: (r) => r.data.table,
      metadataFromResponse: (r) => r.data.metadata,
      rowIdentity: (row) => row.trace_id,
    });

    expect(page.rows).toHaveLength(3);
    expect(page.transportCalls).toBe(2);
    expect(loadResponse).toHaveBeenCalledTimes(1);
    expect(nextResponse).toHaveBeenCalledTimes(1);
  });
});
