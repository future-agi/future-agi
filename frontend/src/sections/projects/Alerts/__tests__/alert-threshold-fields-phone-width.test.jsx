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

// On a 390px phone the Critical and Warning cards used to keep the Threshold
// direction picker and the Value field side by side. The Value field took the
// whole row, so the direction picker shrank to a sliver with no label and its
// icons sat on top of the value. Below sm each card stacks the picker above
// the value, both at full width; from sm up they stay side by side.

for (const name of [
  "solar:alt-arrow-up-linear",
  "solar:close-linear",
  "solar:add-linear",
]) {
  registerOfflineIcon(name, bundled[name]);
}

// MUI's down("sm") query: what a 390px phone gets and a desktop does not.
const PHONE = "@media(max-width:599.95px)";
const SM_UP = "@media(min-width:600px)";

let queryClient;

const fieldRoot = (name) =>
  document
    .querySelector(`[data-alert-field="${name}"]`)
    ?.closest(".MuiFormControl-root");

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

describe("Critical and Warning threshold fields on a phone", () => {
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

  it.each(["critical", "warning"])(
    "stacks the %s Threshold picker above its Value below sm and keeps them side by side from sm up",
    async (level) => {
      renderNewAlert();
      await waitFor(() =>
        expect(fieldRoot(`${level}-threshold-operator`)).toBeTruthy(),
      );
      const operator = fieldRoot(`${level}-threshold-operator`);
      const value = fieldRoot(`${level}-threshold-value`);
      const row = operator.parentElement;
      expect(row.contains(value)).toBe(true);

      const phoneRow = rulesOf(row)[PHONE] ?? {};
      expect(phoneRow["flex-direction"]).toBe("column");
      expect(phoneRow["align-items"]).toBe("stretch");

      // The picker no longer shares a zero-width flex basis with the value.
      const phoneOperator = rulesOf(operator)[PHONE] ?? {};
      expect(phoneOperator.flex).toBe("none");
      expect(phoneOperator.width).toBe("100%");

      // From sm up: one row, the picker sharing it with the value as before.
      const rowRules = rulesOf(row);
      expect(rowRules.base.display).toBe("flex");
      expect(rowRules.base["align-items"]).toBe("flex-start");
      expect(rowRules.base["flex-direction"]).toBeUndefined();
      expect(rowRules[SM_UP]).toBeUndefined();
      const operatorRules = rulesOf(operator);
      expect(operatorRules.base.flex).toBe("1");
      expect(operatorRules.base["max-width"]).toBe("400px");
      expect(operatorRules[SM_UP]).toBeUndefined();
    },
  );

  it("stacks Metric above Interval below sm so neither is cut short", async () => {
    renderNewAlert();
    await waitFor(() => expect(fieldRoot("metric-type")).toBeTruthy());
    const row = fieldRoot("metric-type").parentElement;

    const phoneRow = rulesOf(row)[PHONE] ?? {};
    expect(phoneRow["flex-direction"]).toBe("column");
    expect(phoneRow["align-items"]).toBe("stretch");
    expect(rulesOf(row).base["align-items"]).toBe("center");
  });
});
