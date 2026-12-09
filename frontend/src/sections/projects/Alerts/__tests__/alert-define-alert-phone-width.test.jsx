import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SnackbarProvider } from "notistack";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, renderWithRouter, waitFor } from "src/utils/test-utils";
import axios from "src/utils/axios";
import { registerOfflineIcon } from "src/components/iconify/registry";
import bundled from "src/components/iconify/offline-icons.json";
import { rulesOf } from "src/utils/__tests__/styleRules";
import AlertSettingsForm from "../components/AlertSettingsForm";
import { resetAlertStoreState, useAlertStore } from "../store/useAlertStore";
import {
  resetAlertSheetStoreState,
  useAlertSheetStore,
} from "../store/useAlertSheetStore";

// On a 390px phone the three "Define Alert" choices wrap to two or three
// lines each. Every choice row used to pull in 3px above and below, so the
// last line of one choice ran into the first line of the next. From sm up the
// choices fit on one line and keep their tight desktop spacing.

for (const name of [
  "solar:alt-arrow-up-linear",
  "solar:close-linear",
  "solar:add-linear",
]) {
  registerOfflineIcon(name, bundled[name]);
}

const SM_UP = "@media(min-width:600px)";

let queryClient;

const choiceRow = (value) =>
  document
    .querySelector(`input[name="threshold_type"][value="${value}"]`)
    ?.closest("label");

const px = (v) => (v === undefined ? 0 : parseFloat(v));

const renderNewAlert = () => {
  vi.spyOn(axios, "get").mockResolvedValue({ data: { result: [] } });
  useAlertStore.setState({
    openSheetView: null,
    selectedProject: "project-new",
    alertType: "count_of_errors",
  });
  useAlertSheetStore.setState({
    alertRuleDetails: null,
    gridRef: { current: null },
  });
  queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  renderWithRouter(
    <QueryClientProvider client={queryClient}>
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
};

describe("Define Alert choices on a phone", () => {
  beforeEach(() => {
    resetAlertStoreState();
    resetAlertSheetStoreState();
  });

  afterEach(() => {
    cleanup();
    queryClient?.clear();
    vi.restoreAllMocks();
    resetAlertStoreState();
    resetAlertSheetStoreState();
  });

  it("keeps a gap between wrapped choices instead of pulling them into each other", async () => {
    renderNewAlert();
    await waitFor(() => expect(choiceRow("static")).toBeTruthy());

    for (const value of ["static", "percentage_change", "anomaly_detection"]) {
      const base = rulesOf(choiceRow(value)).base ?? {};
      expect(px(base["margin-top"])).toBeGreaterThanOrEqual(0);
      expect(px(base["margin-bottom"])).toBeGreaterThanOrEqual(0);
    }
  });

  it("keeps the one-line desktop spacing from sm up", async () => {
    renderNewAlert();
    await waitFor(() => expect(choiceRow("static")).toBeTruthy());

    const smUp = rulesOf(choiceRow("static"))[SM_UP] ?? {};
    expect(smUp["margin-top"]).toBe("-3px");
    expect(smUp["margin-bottom"]).toBe("-3px");
  });
});
