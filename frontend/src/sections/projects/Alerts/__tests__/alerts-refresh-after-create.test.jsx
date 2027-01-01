import React from "react";
import PropTypes from "prop-types";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { enqueueSnackbar } from "notistack";

import { palette } from "src/theme/palette";
import axios, { endpoints } from "src/utils/axios";
import Alerts from "src/sections/alerts/Alerts";
import ProjectAlerts from "../Alerts";
import { useCreateAlertMutation } from "../useCreateAlertMutation";
import { resetAlertStoreState, useAlertStore } from "../store/useAlertStore";
import { resetAlertSheetStoreState } from "../store/useAlertSheetStore";
import { resetAlertFilterStoreState } from "../store/useAlertFilterStore";
import { resetAlertSheetFilterStoreState } from "../store/useAlertSheetFilterStore";

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: vi.fn(),
  Events: {
    createAlertConfirmed: "createAlertConfirmed",
    alertClicked: "alertClicked",
  },
  PropertyName: {
    formFields: "formFields",
    id: "id",
  },
}));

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
    <div data-testid="alerts-table">
      {data?.map((row) => row.name).join(", ") || "empty"}
    </div>
  );
  MockDataTable.propTypes = { data: PropTypes.array };
  return { DataTable: MockDataTable, DataTablePagination: () => null };
});

vi.mock("../components/EmptyAlerts", () => {
  const MockEmptyAlerts = ({ onStartCreatingAlerts }) => (
    <div data-testid="empty-alerts">
      <span>No alerts yet</span>
      <button type="button" onClick={onStartCreatingAlerts}>
        Create alert
      </button>
    </div>
  );
  MockEmptyAlerts.propTypes = {
    onStartCreatingAlerts: PropTypes.func,
  };
  return { default: MockEmptyAlerts };
});

vi.mock("src/sections/alerts/component/SelectProject", () => {
  const MockSelectProject = ({ open, onChange, onAction }) =>
    open ? (
      <div data-testid="select-project-modal">
        <button type="button" onClick={() => onChange("proj-1")}>
          Choose project
        </button>
        <button type="button" onClick={onAction}>
          Continue
        </button>
      </div>
    ) : null;
  MockSelectProject.propTypes = {
    open: PropTypes.bool,
    onChange: PropTypes.func,
    onAction: PropTypes.func,
  };
  return { default: MockSelectProject };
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

const testTheme = createTheme({
  palette: palette("light"),
  spacing: (factor) => `${0.25 * factor}rem`,
});

function CreateAlertTrigger({ alertName }) {
  const { openCreateAlerts, handleCloseCreateAlert, refreshGrid, setHasData } =
    useAlertStore();
  const { mutate: createAlert } = useCreateAlertMutation({
    metricType: "span_response_time",
    handleClose: handleCloseCreateAlert,
    onSuccessCallback: () => {
      refreshGrid();
      setHasData(true);
    },
  });

  if (!openCreateAlerts) return null;
  return (
    <button type="button" onClick={() => createAlert({ name: alertName })}>
      Submit alert
    </button>
  );
}

CreateAlertTrigger.propTypes = {
  alertName: PropTypes.string.isRequired,
};

function makeAbortableListGet(getAlerts, signals, shouldFail = () => false) {
  return vi.spyOn(axios, "get").mockImplementation((_url, config) => {
    const signal = config?.signal;
    if (signal) {
      signals.push(signal);
    }
    return new Promise((resolve, reject) => {
      const onAbort = () => {
        clearTimeout(timer);
        const err = new Error("canceled");
        err.name = "CanceledError";
        reject(err);
      };
      const timer = setTimeout(() => {
        if (signal) {
          signal.removeEventListener("abort", onAbort);
        }
        if (shouldFail()) {
          const err = new Error("HTTP 500");
          err.statusCode = 500;
          reject(err);
          return;
        }
        const rows = getAlerts();
        resolve({
          data: {
            result: {
              table: rows,
              metadata: {
                total_rows: rows.length,
                total_pages: rows.length ? 1 : 0,
              },
              column_config: [],
            },
          },
        });
      }, 15);

      if (signal) {
        if (signal.aborted) {
          onAbort();
          return;
        }
        signal.addEventListener("abort", onAbort, { once: true });
      }
    });
  });
}

describe("Alerts list refreshes immediately after mutations", () => {
  let client;

  beforeEach(() => {
    resetAlertStoreState();
    resetAlertSheetStoreState();
    resetAlertFilterStoreState();
    resetAlertSheetFilterStoreState();
    vi.clearAllMocks();
    client = new QueryClient({
      defaultOptions: {
        queries: {
          retry: false,
          staleTime: 5000,
          gcTime: 60000,
        },
        mutations: { retry: false },
      },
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

  it("shows first created alert on standalone alerts page", async () => {
    let serverAlerts = [];
    const signals = [];
    const getSpy = makeAbortableListGet(() => serverAlerts, signals);
    vi.spyOn(axios, "post").mockImplementation((_url, payload) => {
      const created = { id: "alert-1", name: payload.name };
      serverAlerts = [...serverAlerts, created];
      return Promise.resolve({ data: { result: created } });
    });

    render(
      <ThemeProvider theme={testTheme}>
        <QueryClientProvider client={client}>
          <MemoryRouter initialEntries={["/dashboard/alerts"]}>
            <Routes>
              <Route path="/dashboard/alerts" element={<Alerts />} />
            </Routes>
            <CreateAlertTrigger alertName="Latency spike" />
          </MemoryRouter>
        </QueryClientProvider>
      </ThemeProvider>,
    );

    await waitFor(() =>
      expect(screen.getByTestId("empty-alerts")).toHaveTextContent(
        "No alerts yet",
      ),
    );
    expect(getSpy).toHaveBeenCalledTimes(1);
    expect(signals).toHaveLength(1);
    expect(signals[0]).toBeInstanceOf(AbortSignal);

    fireEvent.click(screen.getByRole("button", { name: "Create alert" }));
    await screen.findByTestId("select-project-modal");

    fireEvent.click(screen.getByRole("button", { name: "Choose project" }));
    expect(screen.getByTestId("empty-alerts")).toBeInTheDocument();
    expect(getSpy).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    const submitButton = await screen.findByRole("button", {
      name: "Submit alert",
    });
    fireEvent.click(submitButton);

    await waitFor(() =>
      expect(screen.getByTestId("alerts-table")).toHaveTextContent(
        "Latency spike",
      ),
    );
    expect(screen.queryByTestId("empty-alerts")).toBeNull();
    expect(enqueueSnackbar).toHaveBeenCalledWith("Alert created successfully", {
      variant: "success",
    });
    expect(getSpy).toHaveBeenCalledTimes(2);
    expect(signals).toHaveLength(2);
    expect(signals.every((signal) => !signal.aborted)).toBe(true);
  });

  it("shows error state with Retry on cached-empty 500 refetch", async () => {
    let serverAlerts = [];
    let failListFetch = false;
    const signals = [];
    makeAbortableListGet(
      () => serverAlerts,
      signals,
      () => failListFetch,
    );
    vi.spyOn(axios, "post").mockImplementation((_url, payload) => {
      const created = { id: "alert-1", name: payload.name };
      serverAlerts = [...serverAlerts, created];
      failListFetch = true;
      return Promise.resolve({ data: { result: created } });
    });

    render(
      <ThemeProvider theme={testTheme}>
        <QueryClientProvider client={client}>
          <MemoryRouter initialEntries={["/dashboard/alerts"]}>
            <Routes>
              <Route path="/dashboard/alerts" element={<Alerts />} />
            </Routes>
            <CreateAlertTrigger alertName="Recovered alert" />
          </MemoryRouter>
        </QueryClientProvider>
      </ThemeProvider>,
    );

    await waitFor(() =>
      expect(screen.getByTestId("empty-alerts")).toHaveTextContent(
        "No alerts yet",
      ),
    );

    fireEvent.click(screen.getByRole("button", { name: "Create alert" }));
    await screen.findByTestId("select-project-modal");
    fireEvent.click(screen.getByRole("button", { name: "Choose project" }));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    const submitButton = await screen.findByRole("button", {
      name: "Submit alert",
    });
    fireEvent.click(submitButton);

    const errorAlert = await screen.findByRole("alert");
    expect(errorAlert).toHaveTextContent("Couldn't load alerts");
    const retryButton = await screen.findByRole("button", { name: "Retry" });
    expect(screen.queryByTestId("empty-alerts")).toBeNull();
    expect(screen.queryByTestId("alerts-table")).toBeNull();

    failListFetch = false;
    fireEvent.click(retryButton);

    await waitFor(() =>
      expect(screen.getByTestId("alerts-table")).toHaveTextContent(
        "Recovered alert",
      ),
    );
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByTestId("empty-alerts")).toBeNull();
    expect(signals.every((signal) => !signal.aborted)).toBe(true);
  });

  it("keeps list mounted on stale cached empty remount", async () => {
    let serverAlerts = [];
    const signals = [];
    makeAbortableListGet(() => serverAlerts, signals);

    render(
      <ThemeProvider theme={testTheme}>
        <QueryClientProvider client={client}>
          <MemoryRouter initialEntries={["/dashboard/alerts"]}>
            <Routes>
              <Route path="/dashboard/alerts" element={<Alerts />} />
            </Routes>
          </MemoryRouter>
        </QueryClientProvider>
      </ThemeProvider>,
    );

    await waitFor(() =>
      expect(screen.getByTestId("empty-alerts")).toHaveTextContent(
        "No alerts yet",
      ),
    );

    serverAlerts = [{ id: "alert-1", name: "Stale cache recovery" }];
    client.invalidateQueries({
      queryKey: ["alerts-list"],
      refetchType: "none",
    });

    act(() => {
      useAlertStore.getState().setHasData(true);
    });

    await waitFor(() =>
      expect(screen.getByTestId("alerts-table")).toHaveTextContent(
        "Stale cache recovery",
      ),
    );
    expect(screen.queryByTestId("empty-alerts")).toBeNull();
    expect(signals).toHaveLength(2);
    expect(signals.every((signal) => !signal.aborted)).toBe(true);
  });

  it("returns to empty state when stale remount stays empty", async () => {
    const signals = [];
    makeAbortableListGet(() => [], signals);

    render(
      <ThemeProvider theme={testTheme}>
        <QueryClientProvider client={client}>
          <MemoryRouter initialEntries={["/dashboard/alerts"]}>
            <Routes>
              <Route path="/dashboard/alerts" element={<Alerts />} />
            </Routes>
          </MemoryRouter>
        </QueryClientProvider>
      </ThemeProvider>,
    );

    await waitFor(() =>
      expect(screen.getByTestId("empty-alerts")).toHaveTextContent(
        "No alerts yet",
      ),
    );

    client.invalidateQueries({
      queryKey: ["alerts-list"],
      refetchType: "none",
    });

    act(() => {
      useAlertStore.getState().setHasData(true);
    });

    await waitFor(() => expect(signals).toHaveLength(2));
    await waitFor(() =>
      expect(screen.getByTestId("empty-alerts")).toHaveTextContent(
        "No alerts yet",
      ),
    );
    expect(signals.every((signal) => !signal.aborted)).toBe(true);
  });

  it("shows first created alert after cache eviction", async () => {
    let serverAlerts = [];
    const signals = [];
    makeAbortableListGet(() => serverAlerts, signals);
    vi.spyOn(axios, "post").mockImplementation((_url, payload) => {
      const created = { id: "alert-1", name: payload.name };
      serverAlerts = [...serverAlerts, created];
      return Promise.resolve({ data: { result: created } });
    });

    render(
      <ThemeProvider theme={testTheme}>
        <QueryClientProvider client={client}>
          <MemoryRouter initialEntries={["/dashboard/alerts"]}>
            <Routes>
              <Route path="/dashboard/alerts" element={<Alerts />} />
            </Routes>
            <CreateAlertTrigger alertName="After eviction" />
          </MemoryRouter>
        </QueryClientProvider>
      </ThemeProvider>,
    );

    await waitFor(() =>
      expect(screen.getByTestId("empty-alerts")).toHaveTextContent(
        "No alerts yet",
      ),
    );

    client.removeQueries({ queryKey: ["alerts-list"] });

    fireEvent.click(screen.getByRole("button", { name: "Create alert" }));
    await screen.findByTestId("select-project-modal");
    fireEvent.click(screen.getByRole("button", { name: "Choose project" }));
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    const submitButton = await screen.findByRole("button", {
      name: "Submit alert",
    });
    fireEvent.click(submitButton);

    await waitFor(() =>
      expect(screen.getByTestId("alerts-table")).toHaveTextContent(
        "After eviction",
      ),
    );
    expect(screen.queryByTestId("empty-alerts")).toBeNull();
    expect(signals).toHaveLength(2);
    expect(signals.every((signal) => !signal.aborted)).toBe(true);
  });

  it("shows first created alert on a project alerts tab", async () => {
    let serverAlerts = [];
    const signals = [];
    const getSpy = makeAbortableListGet(() => serverAlerts, signals);
    vi.spyOn(axios, "post").mockImplementation((_url, payload) => {
      const created = { id: "alert-1", name: payload.name };
      serverAlerts = [...serverAlerts, created];
      return Promise.resolve({ data: { result: created } });
    });

    render(
      <ThemeProvider theme={testTheme}>
        <QueryClientProvider client={client}>
          <MemoryRouter initialEntries={["/dashboard/observe/proj-42/alerts"]}>
            <Routes>
              <Route
                path="/dashboard/observe/:observeId/alerts"
                element={<ProjectAlerts />}
              />
            </Routes>
            <CreateAlertTrigger alertName="Project alert" />
          </MemoryRouter>
        </QueryClientProvider>
      </ThemeProvider>,
    );

    await waitFor(() =>
      expect(screen.getByTestId("empty-alerts")).toHaveTextContent(
        "No alerts yet",
      ),
    );
    expect(getSpy).toHaveBeenCalledTimes(1);
    expect(getSpy.mock.calls[0][1].params.project_id).toBe("proj-42");

    fireEvent.click(screen.getByRole("button", { name: "Create alert" }));
    const submitButton = await screen.findByRole("button", {
      name: "Submit alert",
    });
    fireEvent.click(submitButton);

    await waitFor(() =>
      expect(screen.getByTestId("alerts-table")).toHaveTextContent(
        "Project alert",
      ),
    );
    expect(screen.queryByTestId("empty-alerts")).toBeNull();
    expect(getSpy).toHaveBeenCalledTimes(2);
    expect(signals.every((signal) => !signal.aborted)).toBe(true);
  });

  it("refreshes immediately on second alert create and mute", async () => {
    let serverAlerts = [{ id: "alert-1", name: "First alert" }];
    const signals = [];
    makeAbortableListGet(() => serverAlerts, signals);
    vi.spyOn(axios, "post").mockImplementation((url, payload) => {
      if (url === endpoints.project.muteAlerts) {
        serverAlerts = serverAlerts.map((row) =>
          row.id === "alert-1" ? { ...row, name: "First alert (muted)" } : row,
        );
        return Promise.resolve({
          data: { result: "Alerts muted successfully" },
        });
      }
      const created = { id: "alert-2", name: payload.name };
      serverAlerts = [...serverAlerts, created];
      return Promise.resolve({ data: { result: created } });
    });

    render(
      <ThemeProvider theme={testTheme}>
        <QueryClientProvider client={client}>
          <MemoryRouter initialEntries={["/dashboard/alerts"]}>
            <Routes>
              <Route path="/dashboard/alerts" element={<Alerts />} />
            </Routes>
            <CreateAlertTrigger alertName="Second alert" />
          </MemoryRouter>
        </QueryClientProvider>
      </ThemeProvider>,
    );

    await waitFor(() =>
      expect(screen.getByTestId("alerts-table")).toHaveTextContent(
        "First alert",
      ),
    );

    act(() => {
      useAlertStore.getState().handleProjectChange("proj-1");
      useAlertStore.getState().handleStartCreatingAlerts();
    });

    const submitButton = await screen.findByRole("button", {
      name: "Submit alert",
    });
    fireEvent.click(submitButton);

    await waitFor(() =>
      expect(screen.getByTestId("alerts-table")).toHaveTextContent(
        "First alert, Second alert",
      ),
    );

    const { muteAlerts } = useAlertStore.getState();
    await act(async () => {
      await muteAlerts({ ids: ["alert-1"], mute: true });
    });

    await waitFor(() =>
      expect(screen.getByTestId("alerts-table")).toHaveTextContent(
        "First alert (muted), Second alert",
      ),
    );
    // Muting replaces the refresh still running after the create; only the
    // last request has to finish.
    expect(signals.at(-1).aborted).toBe(false);
  });

  it("returns to empty state after deleting the last alert", async () => {
    let serverAlerts = [{ id: "alert-1", name: "Only alert" }];
    const signals = [];
    makeAbortableListGet(() => serverAlerts, signals);
    vi.spyOn(axios, "delete").mockImplementation(() => {
      serverAlerts = [];
      return Promise.resolve({
        data: { result: "Alerts deleted successfully" },
      });
    });

    render(
      <ThemeProvider theme={testTheme}>
        <QueryClientProvider client={client}>
          <MemoryRouter initialEntries={["/dashboard/alerts"]}>
            <Routes>
              <Route path="/dashboard/alerts" element={<Alerts />} />
            </Routes>
          </MemoryRouter>
        </QueryClientProvider>
      </ThemeProvider>,
    );

    await waitFor(() =>
      expect(screen.getByTestId("alerts-table")).toHaveTextContent(
        "Only alert",
      ),
    );

    const { deleteAlerts } = useAlertStore.getState();
    await act(async () => {
      await deleteAlerts({ ids: ["alert-1"] });
    });

    await waitFor(() =>
      expect(screen.getByTestId("empty-alerts")).toHaveTextContent(
        "No alerts yet",
      ),
    );
    expect(screen.queryByTestId("alerts-table")).toBeNull();
    expect(signals).toHaveLength(2);
    expect(signals.every((signal) => !signal.aborted)).toBe(true);
  });
});
