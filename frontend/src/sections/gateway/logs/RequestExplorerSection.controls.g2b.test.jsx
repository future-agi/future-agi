import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { customShadows } from "src/theme/custom-shadows";
import { dsShape } from "src/theme/ds-tokens";
import { componentsOverrides } from "src/theme/overrides";
import axiosInstance from "src/utils/axios";
import { BUILTIN_COLUMNS } from "./columns/columnModel";
import RequestExplorerSection from "./RequestExplorerSection";
import { GatewayContext } from "../context/GatewayContext";

// Controls ruling A3/A4: the Logs page's toolbar buttons are 28px high with a
// 6px radius; compact 28px is for dense table cells only.

const columnsState = {
  columns: BUILTIN_COLUMNS,
  pickerEntries: { builtin: [], custom: [] },
  stale: [],
  visibleCount: 10,
  totalCount: 10,
  atCap: false,
  storageKey: "agentcc.requestLogs.columns.v1:user-a:org-1:requests",
  declarationStatus: "success",
  declarationsAvailable: true,
  declarationsFetching: false,
  reservedDeclared: false,
  unavailableCustomCount: 0,
  toggle: vi.fn(),
  move: vi.fn(),
  remove: vi.fn(),
  reset: vi.fn(),
  retryDeclarations: vi.fn(),
};
vi.mock("./columns/useRequestColumns", () => ({ default: () => columnsState }));
vi.mock("ag-grid-react", () => import("./__tests__/fakeAgGrid"));
vi.mock("../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("../hooks/useAvailableModels", () => ({
  useAvailableModels: () => [],
}));
vi.mock("./hooks/useMetadataValues", () => ({ default: () => ({ data: {} }) }));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn() },
  endpoints: {
    gateway: {
      requestLogExport: "/export",
      requestLogs: "/logs",
      requestLogSearch: "/search",
      requestLogVolume: "/volume",
      requestLogDetail: (id) => `/details/${id}`,
    },
  },
}));

const theme = createTheme({
  palette: palette("light"),
  typography,
  customShadows: customShadows("light"),
  shape: dsShape,
});
theme.components = componentsOverrides(theme);

beforeEach(() => {
  window.localStorage.clear();
  axiosInstance.get.mockReset();
  axiosInstance.get.mockImplementation(async (url) =>
    url === "/volume"
      ? { data: { result: { series: [] } } }
      : { data: { result: { results: [], count: 0 } } },
  );
  window.history.pushState({}, "", "/dashboard/gateway/logs?status=error");
});

describe("Logs toolbar buttons are 28px, radius 6 (G2b)", () => {
  it.each([
    "Saved filters",
    "Filters",
    "Columns",
    "Export",
    "Copy view link",
    "Custom",
    "Clear all",
  ])("%s", async (name) => {
    render(
      <HelmetProvider>
        <QueryClientProvider client={new QueryClient()}>
          <MemoryRouter
            initialEntries={["/dashboard/gateway/logs?status=error"]}
          >
            <ThemeProvider theme={theme}>
              <GatewayContext.Provider value={{ gatewayId: null }}>
                <RequestExplorerSection />
              </GatewayContext.Provider>
            </ThemeProvider>
          </MemoryRouter>
        </QueryClientProvider>
      </HelmetProvider>,
    );
    await screen.findByTestId("ag-grid");
    const style = getComputedStyle(screen.getByRole("button", { name }));
    expect([name, style.height]).toEqual([name, "28px"]);
    expect([name, style.borderRadius]).toEqual([name, "6px"]);
  });
});
