import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  renderWithRouter,
  screen,
  waitFor,
} from "src/utils/test-utils";

import { SnackbarProvider } from "notistack";
import axios, { endpoints } from "src/utils/axios";
import { normalizeAlertDetail } from "../common";
import AlertSettingsForm, {
  buildAlertPreviewPayload,
} from "../components/AlertSettingsForm";
import {
  AlertConfigValidationSchema,
  getDefaultAlertConfigValues,
  isEmptyThreshold,
} from "../components/validation";
import { resetAlertStoreState, useAlertStore } from "../store/useAlertStore";
import {
  resetAlertSheetStoreState,
  useAlertSheetStore,
} from "../store/useAlertSheetStore";

// The platform's default token monitor is stored with no Warning level.
const noWarning = {
  id: "alert-9",
  name: "Daily tokens over 1,000,000",
  project: "project-1",
  metric_type: "daily_tokens_spent",
  threshold_type: "static",
  threshold_operator: "greater_than",
  critical_threshold_value: 1000000,
  warning_threshold_value: null,
  alert_frequency: 60,
  notification_emails: ["oncall@example.com"],
  filters: {},
};

const evalNoWarning = {
  ...noWarning,
  metric_type: "evaluation_metrics",
  metric: "eval-1",
  threshold_operator: "less_than",
  critical_threshold_value: 0.5,
};

const errorsOf = (values) => {
  const result = AlertConfigValidationSchema.safeParse(values);
  return result.success
    ? []
    : result.error.issues.map((issue) => issue.message);
};

describe("an alert stored without a Warning level", () => {
  it("opens with Warning empty instead of a placeholder", () => {
    expect(getDefaultAlertConfigValues(noWarning).warning_threshold_value).toBe(
      "",
    );
    expect(
      getDefaultAlertConfigValues(evalNoWarning).warning_threshold_value,
    ).toBe("");
  });

  it("still gets the placeholder when the alert is new", () => {
    const { id: _id, ...fresh } = noWarning;
    const { id: _evalId, ...freshEval } = evalNoWarning;

    expect(getDefaultAlertConfigValues(fresh).warning_threshold_value).toBe(
      300,
    );
    expect(getDefaultAlertConfigValues(freshEval).warning_threshold_value).toBe(
      0.3,
    );
  });

  it("validates with Warning empty, in either direction", () => {
    const values = getDefaultAlertConfigValues(evalNoWarning);
    const result = AlertConfigValidationSchema.safeParse(values);

    expect(errorsOf(values)).toEqual([]);
    expect(result.data.warning_threshold_value).toBeUndefined();
    expect(errorsOf(getDefaultAlertConfigValues(noWarning))).toEqual([]);
  });

  it("still requires Critical", () => {
    const values = {
      ...getDefaultAlertConfigValues(noWarning),
      critical_threshold_value: "",
    };

    expect(errorsOf(values)).toContain("Critical value is required");
  });

  it("previews with Warning as null", () => {
    const payload = buildAlertPreviewPayload({
      name: "n",
      observeId: "project-1",
      metricType: "daily_tokens_spent",
      thresholdOperator: "greater_than",
      thresholdType: "static",
      criticalThresholdValue: 1000000,
      warningThresholdValue: "",
      alertFrequency: 60,
      filters: [],
    });

    expect(payload.warning_threshold_value).toBeNull();
  });

  it("treats only missing values as empty", () => {
    expect(isEmptyThreshold("")).toBe(true);
    expect(isEmptyThreshold(null)).toBe(true);
    expect(isEmptyThreshold(undefined)).toBe(true);
    expect(isEmptyThreshold(0)).toBe(false);
  });
});

const fieldValue = (field) =>
  document.querySelector(`[data-alert-field="${field}"]`)?.value;

const openForEditing = async (detail, onPayloadChange = vi.fn()) => {
  useAlertStore.setState({
    openSheetView: detail.id,
    selectedProject: detail.project,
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
          onPayloadChange={onPayloadChange}
        />
      </SnackbarProvider>
    </QueryClientProvider>,
  );
  act(() => {
    useAlertSheetStore.setState({
      alertRuleDetails: normalizeAlertDetail(detail),
    });
  });
  await waitFor(() => expect(fieldValue("name")).toBe(detail.name));
};

const submitUpdate = async (patch) => {
  await act(async () => {
    fireEvent.click(
      document.querySelector('[data-alert-form-submit="update"]'),
    );
  });
  await waitFor(() => expect(patch).toHaveBeenCalled());
  return patch.mock.calls[0][1];
};

describe("editing an alert stored without a Warning level", () => {
  let patch;

  beforeEach(() => {
    vi.spyOn(axios, "get").mockResolvedValue({ data: { result: [] } });
    patch = vi
      .spyOn(axios, "patch")
      .mockResolvedValue({ data: { result: "ok" } });
    useAlertSheetStore.setState({
      alertRuleDetails: null,
      gridRef: { current: null },
    });
  });

  afterEach(() => {
    vi.restoreAllMocks();
    resetAlertStoreState();
    resetAlertSheetStoreState();
  });

  it("saves a rename without sending a Warning level", async () => {
    await openForEditing(noWarning);
    expect(fieldValue("warning-threshold-value")).toBe("");

    fireEvent.change(document.querySelector('[data-alert-field="name"]'), {
      target: { value: "no-warn-2" },
    });
    const body = await submitUpdate(patch);

    expect(patch.mock.calls[0][0]).toBe(
      `${endpoints.project.createMonitor}${noWarning.id}/`,
    );
    expect(body.name).toBe("no-warn-2");
    expect(body.critical_threshold_value).toBe(1000000);
    expect(body).not.toHaveProperty("warning_threshold_value");
  });

  it("keeps a stored infinite Warning level out of the update", async () => {
    await openForEditing({ ...noWarning, warning_threshold_label: "Infinity" });

    fireEvent.change(document.querySelector('[data-alert-field="name"]'), {
      target: { value: "no-warn-3" },
    });
    const body = await submitUpdate(patch);

    expect(body).not.toHaveProperty("warning_threshold_value");
  });

  it("keeps a stored infinite Warning level out when Critical changes", async () => {
    await openForEditing({ ...noWarning, warning_threshold_label: "Infinity" });

    await act(async () => {
      fireEvent.change(
        document.querySelector('[data-alert-field="critical-threshold-value"]'),
        { target: { value: "2000000" } },
      );
    });
    const body = await submitUpdate(patch);

    expect(Number(body.critical_threshold_value)).toBe(2000000);
    expect(body).not.toHaveProperty("warning_threshold_value");
  });

  it("previews a Below alert with Warning empty", async () => {
    const onPayloadChange = vi.fn();
    await openForEditing(
      {
        ...noWarning,
        threshold_operator: "less_than",
        critical_threshold_value: 5,
      },
      onPayloadChange,
    );

    fireEvent.change(document.querySelector('[data-alert-field="name"]'), {
      target: { value: "no-warn-4" },
    });

    await waitFor(() =>
      expect(onPayloadChange).toHaveBeenCalledWith(
        expect.objectContaining({
          threshold_operator: "less_than",
          critical_threshold_value: 5,
          warning_threshold_value: null,
        }),
        true,
        false,
      ),
    );
  });

  it("leaves Warning empty when a switch moves Critical onto another scale", async () => {
    await openForEditing(evalNoWarning);
    expect(fieldValue("warning-threshold-value")).toBe("");

    await act(async () => {
      fireEvent.click(
        document.querySelector(
          'input[name="threshold_type"][value="percentage_change"]',
        ),
      );
    });

    await waitFor(() =>
      expect(fieldValue("critical-threshold-value")).toBe("400"),
    );
    expect(fieldValue("warning-threshold-value")).toBe("");
  });

  it("leaves Warning empty when a metric switch moves Critical onto another scale", async () => {
    await openForEditing(evalNoWarning);
    expect(fieldValue("warning-threshold-value")).toBe("");

    await act(async () => {
      fireEvent.click(
        document.querySelector('[data-alert-field="metric-type"]'),
      );
    });
    const option = await screen.findByRole("menuitem", {
      name: "Daily tokens spent",
    });
    await act(async () => {
      fireEvent.click(option);
    });

    await waitFor(() =>
      expect(fieldValue("critical-threshold-value")).toBe("400"),
    );
    expect(fieldValue("warning-threshold-value")).toBe("");
  });

  it("sends null when a stored Warning level is cleared", async () => {
    await openForEditing({ ...noWarning, warning_threshold_value: 300 });
    expect(fieldValue("warning-threshold-value")).toBe("300");

    await act(async () => {
      fireEvent.change(
        document.querySelector('[data-alert-field="warning-threshold-value"]'),
        { target: { value: "" } },
      );
    });
    const body = await submitUpdate(patch);

    expect(body).toHaveProperty("warning_threshold_value", null);
  });
});

describe("creating an alert with Warning cleared", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    resetAlertStoreState();
    resetAlertSheetStoreState();
  });

  it("sends Warning as null and keeps Critical", async () => {
    vi.spyOn(axios, "get").mockResolvedValue({ data: { result: [] } });
    const post = vi
      .spyOn(axios, "post")
      .mockResolvedValue({ data: { result: "ok" } });
    useAlertStore.setState({
      selectedProject: "project-1",
      alertType: "daily_tokens_spent",
      prefillName: "new-no-warn",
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
    expect(fieldValue("warning-threshold-value")).toBe("300");

    const emails = document.querySelector('input[name="notification.emails"]');
    fireEvent.change(emails, { target: { value: "oncall@example.com" } });
    fireEvent.keyDown(emails, { key: "Enter" });
    await act(async () => {
      fireEvent.change(
        document.querySelector('[data-alert-field="warning-threshold-value"]'),
        { target: { value: "" } },
      );
    });
    await act(async () => {
      fireEvent.click(
        document.querySelector('[data-alert-form-submit="create"]'),
      );
    });

    const createCall = () =>
      post.mock.calls.find(
        ([url]) => url === endpoints.project.createMonitor,
      );
    await waitFor(() => expect(createCall()).toBeDefined());
    const body = createCall()[1];

    expect(body.name).toBe("new-no-warn");
    expect(Number(body.critical_threshold_value)).toBe(400);
    expect(body).toHaveProperty("warning_threshold_value", null);
  });
});
