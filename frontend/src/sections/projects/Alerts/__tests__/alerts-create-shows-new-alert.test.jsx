import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SnackbarProvider } from "notistack";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  renderWithRouter,
  screen,
  waitFor,
} from "src/utils/test-utils";

import axios, { endpoints } from "src/utils/axios";
import AlertsView from "../AlertsView";
import AlertSettingsForm from "../components/AlertSettingsForm";
import { resetAlertStoreState, useAlertStore } from "../store/useAlertStore";
import {
  resetAlertSheetStoreState,
  useAlertSheetStore,
} from "../store/useAlertSheetStore";
import { resetAlertFilterStoreState } from "../store/useAlertFilterStore";

// jsdom has no layout: the table lists its rows' names as plain text.
vi.mock("src/components/data-table", async (importOriginal) => ({
  ...(await importOriginal()),
  // eslint-disable-next-line react/prop-types
  DataTable: ({ data }) => (
    <ul data-testid="alerts-table">
      {(data ?? []).map((row) => (
        <li key={row.id}>{row.name}</li>
      ))}
    </ul>
  ),
  DataTablePagination: () => null,
}));
vi.mock("../components/AlertsListView/Actions", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));
vi.mock(
  "../components/AlertsSheetView/AlertsSheetView",
  async (importOriginal) => ({
    ...(await importOriginal()),
    default: () => null,
  }),
);
vi.mock("../components/CreateAlertsDrawer", () => ({ default: () => null }));
vi.mock("../components/ConfirmAlertsDialog", () => ({ default: () => null }));

const PROJECT_ID = "project-1";
const NEW_ALERT = { id: "alert-new", name: "Slow LLM replies" };

const listResponse = (rows) => ({
  data: {
    result: {
      table: rows,
      metadata: { total_rows: rows.length },
      column_config: [],
    },
  },
});

let saved;

beforeEach(() => {
  saved = false;
  // restoreAllMocks clears the shared matchMedia mock after the first test.
  window.matchMedia = (query) => ({
    matches: false,
    media: query,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
  });
  resetAlertStoreState();
  resetAlertSheetStoreState();
  resetAlertFilterStoreState();
  vi.spyOn(axios, "get").mockImplementation((url) =>
    url === endpoints.project.getMonitorList()
      ? Promise.resolve(listResponse(saved ? [NEW_ALERT] : []))
      : Promise.resolve({ data: { result: [] } }),
  );
  vi.spyOn(axios, "post").mockImplementation(() => {
    saved = true;
    return Promise.resolve({ data: { result: { id: NEW_ALERT.id } } });
  });
});

afterEach(() => {
  vi.restoreAllMocks();
  resetAlertStoreState();
  resetAlertSheetStoreState();
  resetAlertFilterStoreState();
});

// Renders the empty Alerts page with the create form, fills a valid alert
// and clicks Create Alert.
const createFirstAlert = async () => {
  useAlertStore.setState({
    mainPage: true,
    openSheetView: null,
    selectedProject: PROJECT_ID,
    alertType: "count_of_errors",
  });
  useAlertSheetStore.setState({
    alertRuleDetails: null,
    gridRef: { current: null },
  });

  renderWithRouter(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <SnackbarProvider>
        <AlertsView />
        <AlertSettingsForm
          onThresholdTypeChange={vi.fn()}
          setThresholdOperator={vi.fn()}
          setWarningValue={vi.fn()}
          setCriticalValue={vi.fn()}
          setFormIsDirty={vi.fn()}
          onPayloadChange={vi.fn()}
        />
      </SnackbarProvider>
    </QueryClientProvider>,
  );

  expect(await screen.findByText("No alerts yet")).toBeInTheDocument();

  fireEvent.change(document.querySelector('[data-alert-field="name"]'), {
    target: { value: NEW_ALERT.name },
  });
  fireEvent.click(screen.getByRole("radio", { name: "Dynatrace" }));
  fireEvent.change(await screen.findByLabelText(/Dynatrace environment URL/), {
    target: { value: "https://tenant.example.test" },
  });
  fireEvent.change(screen.getByLabelText(/Dynatrace API token/), {
    target: { value: "test-only-token" },
  });
  fireEvent.click(document.querySelector('[data-alert-form-submit="create"]'));
  await waitFor(() => expect(axios.post).toHaveBeenCalled());
};

describe("Alerts page after creating the first alert", () => {
  it("lists the new alert at once instead of keeping the empty state", async () => {
    await createFirstAlert();

    const table = await screen.findByTestId("alerts-table", undefined, {
      timeout: 3000,
    });
    expect(table).toHaveTextContent(NEW_ALERT.name);
    // Give the list a moment: it must not fall back to the empty state.
    await new Promise((resolve) => setTimeout(resolve, 300));
    expect(screen.queryByText("No alerts yet")).toBeNull();
    expect(screen.getByTestId("alerts-table")).toHaveTextContent(
      NEW_ALERT.name,
    );
  });

  it("shows the success toast only once the list behind it has the new alert", async () => {
    // The list answers slowly after the save, as on a real server.
    axios.get.mockImplementation((url) =>
      url === endpoints.project.getMonitorList()
        ? new Promise((resolve) =>
            setTimeout(
              () => resolve(listResponse(saved ? [NEW_ALERT] : [])),
              saved ? 2000 : 0,
            ),
          )
        : Promise.resolve({ data: { result: [] } }),
    );
    await createFirstAlert();

    expect(
      await screen.findByText("Alert created successfully", undefined, {
        timeout: 6000,
      }),
    ).toBeInTheDocument();
    // When the toast appears, the page behind it is no longer empty.
    expect(screen.queryByText("No alerts yet")).toBeNull();
    expect(screen.getByTestId("alerts-table")).toHaveTextContent(
      NEW_ALERT.name,
    );
  });
});

// Every CSS rule emotion inserted, as text.
const cssText = () =>
  Array.from(document.styleSheets)
    .flatMap((sheet) => Array.from(sheet.cssRules ?? []))
    .map((rule) => rule.cssText.replace(/\s+/g, ""))
    .join("\n");

const mediaRulesFor = (el) => {
  const classes = Array.from(el.classList).map((c) => `.${c}`);
  return cssText()
    .split("\n")
    .filter(
      (line) =>
        line.startsWith("@media") &&
        classes.some((c) => line.includes(`${c}{`)),
    )
    .join("");
};

describe("Alert settings step at phone width", () => {
  it("lets Cancel and Create Alert share the row instead of two 191px buttons", () => {
    useAlertStore.setState({
      openSheetView: null,
      selectedProject: PROJECT_ID,
      alertType: "count_of_errors",
    });
    renderWithRouter(
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <SnackbarProvider>
          <AlertSettingsForm
            onThresholdTypeChange={vi.fn()}
            setThresholdOperator={vi.fn()}
            setWarningValue={vi.fn()}
            setCriticalValue={vi.fn()}
            setFormIsDirty={vi.fn()}
            onPayloadChange={vi.fn()}
          />
        </SnackbarProvider>
      </QueryClientProvider>,
    );
    const submit = document.querySelector('[data-alert-form-submit="create"]');
    const cancel = screen.getByRole("button", { name: "Cancel" });
    for (const button of [submit, cancel]) {
      const media = mediaRulesFor(button);
      expect(media).toMatch(/@media\(min-width:0px\)\{[^}]*min-width:0/);
      expect(media).toMatch(/@media\(min-width:600px\)\{[^}]*min-width:191px/);
    }
  });
});
