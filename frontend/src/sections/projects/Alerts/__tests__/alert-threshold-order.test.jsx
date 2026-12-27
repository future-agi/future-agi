import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SnackbarProvider } from "notistack";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  renderWithRouter,
  waitFor,
} from "src/utils/test-utils";
import axios from "src/utils/axios";
import { registerOfflineIcon } from "src/components/iconify/registry";
import bundled from "src/components/iconify/offline-icons.json";
import {
  AlertConfigValidationSchema,
  criticalMustExceedWarning,
} from "../components/validation";
import AlertSettingsForm from "../components/AlertSettingsForm";
import { resetAlertStoreState, useAlertStore } from "../store/useAlertStore";
import {
  resetAlertSheetStoreState,
  useAlertSheetStore,
} from "../store/useAlertSheetStore";

for (const name of [
  "solar:alt-arrow-up-linear",
  "solar:close-linear",
  "solar:add-linear",
]) {
  registerOfflineIcon(name, bundled[name]);
}

const PCT_CRITICAL_MSG =
  "Critical threshold must be greater than warning threshold for percentage change: critical is the larger change.";
const PCT_WARNING_MSG =
  "Warning threshold must be less than critical threshold for percentage change: critical is the larger change.";

const baseFormValues = (overrides = {}) => ({
  name: "Drop Alert",
  metric_type: "span_response_time",
  alert_frequency: 60,
  threshold_type: "percentage_change",
  threshold_operator: "less_than",
  auto_threshold_time_window: 1440,
  critical_threshold_value: 50,
  warning_threshold_value: 20,
  notification: {
    method: "email",
    emails: ["alerts@example.test"],
  },
  ...overrides,
});

describe("criticalMustExceedWarning and AlertConfigValidationSchema", () => {
  it("requires critical > warning for percentage_change regardless of operator, and preserves static semantics", () => {
    expect(criticalMustExceedWarning("less_than", "percentage_change")).toBe(
      true,
    );
    expect(criticalMustExceedWarning("greater_than", "percentage_change")).toBe(
      true,
    );
    expect(criticalMustExceedWarning("greater_than", "static")).toBe(true);
    expect(criticalMustExceedWarning("less_than", "static")).toBe(false);
  });

  it("accepts percentage_change Below with critical > warning and rejects critical <= warning", () => {
    const valid = AlertConfigValidationSchema.safeParse(baseFormValues());
    expect(valid.success).toBe(true);

    const invalid = AlertConfigValidationSchema.safeParse(
      baseFormValues({
        critical_threshold_value: 20,
        warning_threshold_value: 50,
      }),
    );
    expect(invalid.success).toBe(false);
    const messages = invalid.error.issues.map((issue) => ({
      path: issue.path[0],
      message: issue.message,
    }));
    expect(messages).toContainEqual({
      path: "critical_threshold_value",
      message: PCT_CRITICAL_MSG,
    });
    expect(messages).toContainEqual({
      path: "warning_threshold_value",
      message: PCT_WARNING_MSG,
    });
  });

  it("keeps static Above and Below validation messages unchanged", () => {
    const staticBelowValid = AlertConfigValidationSchema.safeParse(
      baseFormValues({
        threshold_type: "static",
        threshold_operator: "less_than",
        critical_threshold_value: 20,
        warning_threshold_value: 50,
      }),
    );
    expect(staticBelowValid.success).toBe(true);

    const staticBelowInvalid = AlertConfigValidationSchema.safeParse(
      baseFormValues({
        threshold_type: "static",
        threshold_operator: "less_than",
        critical_threshold_value: 50,
        warning_threshold_value: 20,
      }),
    );
    expect(staticBelowInvalid.success).toBe(false);
    expect(staticBelowInvalid.error.issues.map((i) => i.message)).toEqual(
      expect.arrayContaining([
        "Warning threshold must be greater than critical threshold for Below",
        "Critical threshold must be less than warning threshold for Below",
      ]),
    );
  });
});

describe("AlertSettingsForm threshold swap on type switch", () => {
  let queryClient;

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

  it("swaps static Below thresholds when switching to percentage_change", async () => {
    vi.spyOn(axios, "get").mockResolvedValue({ data: { result: [] } });
    const setCriticalValue = vi.fn();
    const setWarningValue = vi.fn();

    useAlertStore.setState({
      openSheetView: "alert-1",
      selectedProject: "project-1",
      alertType: "count_of_errors",
    });
    useAlertSheetStore.setState({
      alertRuleDetails: {
        id: "alert-1",
        name: "Static Below Rule",
        metric_type: "count_of_errors",
        alert_frequency: 60,
        threshold_type: "static",
        threshold_operator: "less_than",
        critical_threshold_value: 20,
        warning_threshold_value: 50,
        notification_emails: ["alerts@example.test"],
      },
      gridRef: { current: null },
    });

    queryClient = new QueryClient({
      defaultOptions: {
        queries: { retry: false },
        mutations: { retry: false },
      },
    });
    renderWithRouter(
      <QueryClientProvider client={queryClient}>
        <SnackbarProvider>
          <AlertSettingsForm
            onThresholdTypeChange={vi.fn()}
            setThresholdOperator={vi.fn()}
            setWarningValue={setWarningValue}
            setCriticalValue={setCriticalValue}
            setFormIsDirty={vi.fn()}
            onPayloadChange={vi.fn()}
          />
        </SnackbarProvider>
      </QueryClientProvider>,
    );

    const pctRadio = await waitFor(() => {
      const el = document.querySelector(
        'input[name="threshold_type"][value="percentage_change"]',
      );
      expect(el).not.toBeNull();
      return el;
    });

    await waitFor(() => {
      expect(
        document.querySelector('[data-alert-field="critical-threshold-value"]')?.value,
      ).toBe("20");
      expect(
        document.querySelector('[data-alert-field="warning-threshold-value"]')?.value,
      ).toBe("50");
    });

    fireEvent.click(pctRadio);

    await waitFor(() => {
      expect(
        document.querySelector('[data-alert-field="critical-threshold-value"]')?.value,
      ).toBe("50");
      expect(
        document.querySelector('[data-alert-field="warning-threshold-value"]')?.value,
      ).toBe("20");
    });
    expect(setCriticalValue).toHaveBeenCalledWith(50);
    expect(setWarningValue).toHaveBeenCalledWith(20);
  });
});
