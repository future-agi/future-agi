import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { integrationKeys } from "src/api/integrations";
import IntegrationSyncHistory from "../IntegrationSyncHistory";
import { IntegrationsScopeContext } from "../scope";

const h = vi.hoisted(() => ({
  get: vi.fn(),
  rows: [],
}));

vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { get: (...args) => h.get(...args) },
}));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgTheme: () => undefined }));
vi.mock("src/components/ag-grid/AgGridReact", () => ({
  AgGridReact: ({ rowData = [] }) => (
    <div data-testid="sync-history-rows">
      {rowData.map((row) => (
        <div key={row.id} data-testid={`sync-row-${row.id}`}>
          <span>{row.started_at}</span>
          {row.error_message && <span>{row.error_message}</span>}
        </div>
      ))}
    </div>
  ),
}));

const CONNECTION_ID = "conn-paging-1";

function buildRows(count) {
  return Array.from({ length: count }, (_, idx) => ({
    id: `log-${idx}`,
    started_at: `2026-10-27T00:${String(count - idx).padStart(2, "0")}:00Z`,
    status: idx === count - 1 ? "error" : "success",
    traces_fetched: 10,
    spans_synced: 20,
    scores_synced: 0,
    error_message: idx === count - 1 ? "Oldest backfill failure" : null,
  }));
}

let client;

function renderHistory() {
  return render(
    <QueryClientProvider client={client}>
      <IntegrationsScopeContext.Provider
        value={{ workspaceId: "workspace-local" }}
      >
        <IntegrationSyncHistory connectionId={CONNECTION_ID} />
      </IntegrationsScopeContext.Provider>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  h.rows = buildRows(25);
  client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: Infinity },
    },
  });
  h.get.mockImplementation((_url, config) => {
    const pageNumber = config?.params?.page_number ?? 0;
    const pageSize = config?.params?.page_size ?? 10;
    const start = pageNumber * pageSize;
    const slice = h.rows.slice(start, start + pageSize);
    return Promise.resolve({
      data: {
        result: {
          sync_logs: slice,
          metadata: {
            total_count: h.rows.length,
            page_number: pageNumber,
            page_size: pageSize,
            next_page:
              start + pageSize < h.rows.length ? pageNumber + 1 : null,
          },
        },
      },
    });
  });
});

afterEach(() => {
  client.clear();
});

describe("IntegrationSyncHistory server-side pagination", () => {
  it("pages through all 25 rows, shows the oldest error on page 2, avoids background loading flash, and clamps when total shrinks", async () => {
    renderHistory();

    await waitFor(() =>
      expect(screen.getByText("1–10 of 25")).toBeInTheDocument(),
    );
    expect(h.get).toHaveBeenCalledWith(
      expect.any(String),
      expect.objectContaining({
        params: {
          connection_id: CONNECTION_ID,
          page_number: 0,
          page_size: 10,
        },
      }),
    );

    // Background refetch on page 0 must not display "Loading page…".
    let resolveBackground;
    h.get.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveBackground = resolve;
        }),
    );
    act(() => {
      client.invalidateQueries({
        queryKey: integrationKeys.syncLogs(CONNECTION_ID),
      });
    });
    expect(screen.queryByText("Loading page…")).not.toBeInTheDocument();
    await act(async () => {
      resolveBackground({
        data: {
          result: {
            sync_logs: h.rows.slice(0, 10),
            metadata: { total_count: 25, page_number: 0, page_size: 10 },
          },
        },
      });
      await Promise.resolve();
    });

    // Advance twice to page 2 (rows 21-25, including oldest failure).
    fireEvent.click(screen.getByRole("button", { name: "Next page" }));
    await waitFor(() =>
      expect(screen.getByText("11–20 of 25")).toBeInTheDocument(),
    );

    fireEvent.click(screen.getByRole("button", { name: "Next page" }));
    await waitFor(() =>
      expect(screen.getByText("21–25 of 25")).toBeInTheDocument(),
    );
    expect(screen.getByText("Oldest backfill failure")).toBeInTheDocument();
    expect(h.get).toHaveBeenLastCalledWith(
      expect.any(String),
      expect.objectContaining({
        params: {
          connection_id: CONNECTION_ID,
          page_number: 2,
          page_size: 10,
        },
      }),
    );

    // Total shrinks from 25 to 5 while on page 2 -> clamps back to page 0.
    h.rows = buildRows(5);
    await act(async () => {
      await client.invalidateQueries({
        queryKey: integrationKeys.syncLogs(CONNECTION_ID),
      });
    });
    await waitFor(() =>
      expect(screen.getByText("1–5 of 5")).toBeInTheDocument(),
    );
  });
});
