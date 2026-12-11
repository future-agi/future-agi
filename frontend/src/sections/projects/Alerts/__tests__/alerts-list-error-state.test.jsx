/* eslint-disable react/prop-types */
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { render } from "src/utils/test-utils";
import axios from "src/utils/axios";
import AlertsListView from "../components/AlertsListView/AlertsListView";
import { resetAlertStoreState } from "../store/useAlertStore";
import { resetAlertFilterStoreState } from "../store/useAlertFilterStore";

vi.mock("src/components/data-table", () => ({
  DataTable: ({ emptyMessage, data }) => (
    <div data-testid="alerts-table">
      {data?.length ? `${data.length} alerts` : emptyMessage}
    </div>
  ),
  DataTablePagination: () => null,
}));
vi.mock("../components/AlertsListView/Actions", () => ({
  default: () => null,
}));
vi.mock("../components/AlertsSheetView/AlertsSheetView", () => ({
  default: () => null,
}));

describe("AlertsListView error state (qa-1210 ux-audit)", () => {
  let client;

  beforeEach(() => {
    resetAlertStoreState();
    resetAlertFilterStoreState();
    client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
  });

  afterEach(() => {
    cleanup();
    client.clear();
    vi.restoreAllMocks();
    resetAlertStoreState();
    resetAlertFilterStoreState();
  });

  it("renders the DS ErrorState with Retry instead of 'No alerts found' on 500", async () => {
    const getSpy = vi
      .spyOn(axios, "get")
      .mockRejectedValueOnce(new Error("HTTP 500"))
      .mockResolvedValueOnce({
        data: {
          result: {
            table: [{ id: "alert-1", name: "Latency spike" }],
            metadata: { total_rows: 1 },
            column_config: [],
          },
        },
      });

    render(
      <QueryClientProvider client={client}>
        <AlertsListView />
      </QueryClientProvider>,
    );

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Couldn't load alerts");
    expect(screen.queryByText("No alerts found")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: /Retry/i }));

    await waitFor(() =>
      expect(screen.getByTestId("alerts-table")).toHaveTextContent("1 alerts"),
    );
    expect(getSpy).toHaveBeenCalledTimes(2);
  });
});
