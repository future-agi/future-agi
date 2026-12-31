import React from "react";
import PropTypes from "prop-types";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import axios, { endpoints } from "src/utils/axios";
import Alerts from "src/sections/alerts/Alerts";
import ProjectAlerts from "../Alerts";
import { resetAlertStoreState, useAlertStore } from "../store/useAlertStore";
import { resetAlertSheetStoreState } from "../store/useAlertSheetStore";
import { resetAlertFilterStoreState } from "../store/useAlertFilterStore";
import { resetAlertSheetFilterStoreState } from "../store/useAlertSheetFilterStore";

vi.mock("react-helmet-async", () => ({
  Helmet: () => null,
}));

vi.mock("src/components/page-header", () => {
  const MockPageHeader = ({ title }) => <h1>{title}</h1>;
  MockPageHeader.propTypes = { title: PropTypes.string };
  return { default: MockPageHeader };
});

vi.mock("src/components/data-table", () => {
  const MockDataTable = ({ data }) => (
    <div data-testid="alerts-table">{data?.length ?? 0} alerts</div>
  );
  MockDataTable.propTypes = { data: PropTypes.array };
  return { DataTable: MockDataTable, DataTablePagination: () => null };
});

vi.mock("../components/AlertsListView/Actions", () => ({
  default: () => null,
}));

vi.mock("../components/AlertsSheetView/AlertsSheetView", () => ({
  default: () => null,
}));

vi.mock("../components/CreateAlertsDrawer", () => ({
  default: () => null,
}));

vi.mock("../components/ConfirmAlertsDialog", () => ({
  default: () => null,
}));

vi.mock("src/sections/alerts/component/SelectProject", () => ({
  default: () => null,
}));

const LIST_RESPONSE = {
  data: {
    result: {
      table: [{ id: "alert-1", name: "High latency" }],
      metadata: { total_rows: 1, total_pages: 1 },
      column_config: [],
    },
  },
};

describe("Alerts page single list_monitors fetch on open", () => {
  let client;

  beforeEach(() => {
    resetAlertStoreState();
    resetAlertSheetStoreState();
    resetAlertFilterStoreState();
    resetAlertSheetFilterStoreState();
    client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
  });

  afterEach(() => {
    cleanup();
    client.clear();
    vi.restoreAllMocks();
    resetAlertStoreState();
    resetAlertSheetStoreState();
    resetAlertFilterStoreState();
    resetAlertSheetFilterStoreState();
  });

  it("fetches list_monitors once on standalone alerts open", async () => {
    const getSpy = vi.spyOn(axios, "get").mockResolvedValue(LIST_RESPONSE);

    render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={["/dashboard/alerts"]}>
          <Routes>
            <Route path="/dashboard/alerts" element={<Alerts />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    await waitFor(() =>
      expect(screen.getByTestId("alerts-table")).toHaveTextContent("1 alerts"),
    );
    await waitFor(() => expect(useAlertStore.getState().mainPage).toBe(true));

    expect(screen.getByRole("heading", { name: "Alerts" })).toBeInTheDocument();
    expect(getSpy).toHaveBeenCalledTimes(1);
    const [url, config] = getSpy.mock.calls[0];
    expect(url).toBe(endpoints.project.getMonitorList());
    expect(config.params).toEqual({
      page_number: 0,
      page_size: 25,
      search_text: undefined,
    });
    expect(config.signal).toBeInstanceOf(AbortSignal);
  });

  it("fetches list_monitors once on a project alerts tab", async () => {
    const getSpy = vi.spyOn(axios, "get").mockResolvedValue(LIST_RESPONSE);

    render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={["/dashboard/observe/proj-42/alerts"]}>
          <Routes>
            <Route
              path="/dashboard/observe/:observeId/alerts"
              element={<ProjectAlerts />}
            />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    await waitFor(() =>
      expect(screen.getByTestId("alerts-table")).toHaveTextContent("1 alerts"),
    );
    await waitFor(() =>
      expect(useAlertStore.getState().selectedProject).toBe("proj-42"),
    );

    expect(getSpy).toHaveBeenCalledTimes(1);
    const [url, config] = getSpy.mock.calls[0];
    expect(url).toBe(endpoints.project.getMonitorList());
    expect(config.params).toEqual({
      page_number: 0,
      page_size: 25,
      search_text: undefined,
      project_id: "proj-42",
    });
    expect(config.signal).toBeInstanceOf(AbortSignal);
  });

  it("aborts an in-flight list_monitors request on unmount", async () => {
    let capturedSignal;
    vi.spyOn(axios, "get").mockImplementation((_url, config) => {
      capturedSignal = config.signal;
      return new Promise(() => {});
    });

    const view = render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={["/dashboard/alerts"]}>
          <Routes>
            <Route path="/dashboard/alerts" element={<Alerts />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    await waitFor(() => expect(capturedSignal).toBeInstanceOf(AbortSignal));
    expect(capturedSignal.aborted).toBe(false);

    view.unmount();

    await waitFor(() => expect(capturedSignal.aborted).toBe(true));
  });
});
