/* eslint-disable react/prop-types */
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { render } from "src/utils/test-utils";
import axios from "src/utils/axios";
import AlertsListView from "../components/AlertsListView/AlertsListView";
import { resetAlertStoreState, useAlertStore } from "../store/useAlertStore";
import { resetAlertFilterStoreState } from "../store/useAlertFilterStore";

vi.mock("src/components/data-table", () => ({
  DataTable: ({ emptyMessage, data }) => (
    <div data-testid="alerts-table">
      {data?.length ? `${data.length} alerts` : emptyMessage}
    </div>
  ),
  DataTablePagination: ({ onPageChange }) => (
    <button type="button" onClick={() => onPageChange(1)}>
      next page
    </button>
  ),
}));
vi.mock("../components/AlertsListView/Actions", () => ({
  default: () => null,
}));
vi.mock("../components/AlertsSheetView/AlertsSheetView", () => ({
  default: () => null,
}));

const PAGE_SIZE = 25;

describe("AlertsListView page clamp when the total shrinks", () => {
  let client;
  let totalRows;
  let getSpy;
  let hasDataValues;
  let unsubscribe;

  const pageOf = (page) => {
    const start = page * PAGE_SIZE;
    const count = Math.max(0, Math.min(PAGE_SIZE, totalRows - start));
    return Array.from({ length: count }, (_, i) => ({
      id: `alert-${start + i}`,
      name: `Alert ${start + i}`,
    }));
  };

  const lastRequestedPage = () =>
    getSpy.mock.calls[getSpy.mock.calls.length - 1][1].params.page_number;

  const renderOnSecondPage = async () => {
    render(
      <QueryClientProvider client={client}>
        <AlertsListView />
      </QueryClientProvider>,
    );
    await waitFor(() =>
      expect(screen.getByTestId("alerts-table")).toHaveTextContent("25 alerts"),
    );
    fireEvent.click(screen.getByRole("button", { name: "next page" }));
    await waitFor(() =>
      expect(screen.getByTestId("alerts-table")).toHaveTextContent("1 alerts"),
    );
    expect(lastRequestedPage()).toBe(1);
  };

  beforeEach(() => {
    resetAlertStoreState();
    resetAlertFilterStoreState();
    client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    totalRows = 26;
    getSpy = vi.spyOn(axios, "get").mockImplementation((_url, config) => {
      const page = config.params.page_number;
      return Promise.resolve({
        data: {
          result: {
            table: pageOf(page),
            metadata: {
              total_rows: totalRows,
              total_pages: Math.ceil(totalRows / PAGE_SIZE),
            },
            column_config: [],
          },
        },
      });
    });
    hasDataValues = [];
    unsubscribe = useAlertStore.subscribe((state) =>
      hasDataValues.push(state.hasData),
    );
  });

  afterEach(() => {
    unsubscribe();
    cleanup();
    client.clear();
    vi.useRealTimers();
    vi.restoreAllMocks();
    resetAlertStoreState();
    resetAlertFilterStoreState();
  });

  it("moves back to the last page after a delete empties the current one", async () => {
    await renderOnSecondPage();
    hasDataValues = [];

    totalRows = 25;
    await act(async () => {
      useAlertStore.getState().refreshGrid();
    });

    await waitFor(() =>
      expect(screen.getByTestId("alerts-table")).toHaveTextContent("25 alerts"),
    );
    expect(lastRequestedPage()).toBe(0);
    expect(hasDataValues).not.toContain(false);
    expect(useAlertStore.getState().hasData).toBe(true);
  });

  it("still reports no data when nothing is left", async () => {
    await renderOnSecondPage();

    totalRows = 0;
    await act(async () => {
      useAlertStore.getState().refreshGrid();
    });

    await waitFor(() => expect(useAlertStore.getState().hasData).toBe(false));
  });

  it("moves back when the poll sees the rows deleted elsewhere", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    await renderOnSecondPage();
    hasDataValues = [];

    totalRows = 25;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10000);
    });

    await waitFor(() =>
      expect(screen.getByTestId("alerts-table")).toHaveTextContent("25 alerts"),
    );
    expect(lastRequestedPage()).toBe(0);
    expect(hasDataValues).not.toContain(false);
  });
});
