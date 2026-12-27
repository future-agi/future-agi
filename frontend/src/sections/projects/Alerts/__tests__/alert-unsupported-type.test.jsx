import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  renderWithRouter,
  screen,
  waitFor,
} from "src/utils/test-utils";
import { SnackbarProvider } from "notistack";
import axios from "src/utils/axios";
import { normalizeAlertDetail } from "../common";
import AlertSettingsForm from "../components/AlertSettingsForm";
import AlertTypeSelector from "../components/AlertTypeSelector";
import { savedAlert as baseSavedAlert } from "./fixtures";
import {
  resetAlertFilterStoreState,
  useAlertFilterFields,
} from "../store/useAlertFilterStore";
import { resetAlertStoreState, useAlertStore } from "../store/useAlertStore";
import {
  resetAlertSheetStoreState,
  useAlertSheetStore,
} from "../store/useAlertSheetStore";

const renderSettingsForm = () =>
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

describe("Unsupported annotation_score alert type visibility", () => {
  beforeEach(() => {
    resetAlertStoreState();
    resetAlertSheetStoreState();
    resetAlertFilterStoreState();
    vi.spyOn(axios, "get").mockResolvedValue({ data: { result: [] } });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("hides Feedback score from the new-alert type selector", () => {
    render(<AlertTypeSelector selectedAlert="" onChange={vi.fn()} />);

    expect(
      document.querySelector('[data-alert-type-option="annotation_score"]'),
    ).toBeNull();
    expect(screen.queryByText("Feedback score")).toBeNull();
  });

  it("does not offer Feedback score in AlertSettingsForm create mode", async () => {
    useAlertStore.setState({
      openCreateAlerts: true,
      openSheetView: null,
      selectedProject: "project-1",
      alertType: "span_response_time",
    });

    renderSettingsForm();

    const metricTypeInput = document.querySelector(
      '[data-alert-field="metric-type"]',
    );
    expect(metricTypeInput).not.toBeNull();
    fireEvent.click(metricTypeInput);

    await waitFor(() => {
      expect(screen.getByText("Evaluation Metrics")).toBeInTheDocument();
    });
    expect(screen.queryByText("Feedback score")).toBeNull();
  });

  it("keeps Feedback score visible when editing an existing annotation_score alert", async () => {
    const legacyAlert = {
      ...baseSavedAlert,
      metric_type: "annotation_score",
      metric: null,
      threshold_type: "static",
      threshold_operator: "less_than",
      critical_threshold_value: 0.7,
      filters: {},
    };

    useAlertStore.setState({
      openSheetView: legacyAlert.id,
      selectedProject: legacyAlert.project,
      alertType: "annotation_score",
    });
    useAlertSheetStore.setState({
      alertRuleDetails: null,
      gridRef: { current: null },
    });

    renderSettingsForm();

    act(() => {
      useAlertSheetStore.setState({
        alertRuleDetails: normalizeAlertDetail(legacyAlert),
      });
    });

    await waitFor(() => {
      expect(screen.getByDisplayValue("Feedback score")).toBeInTheDocument();
    });
  });

  it("keeps annotation_score in the alerts list Alert Type filter", () => {
    let capturedFields = null;
    function Probe() {
      capturedFields = useAlertFilterFields(true);
      return null;
    }

    render(<Probe />);

    const typeField = capturedFields.find(
      (field) => field.value === "metric_type",
    );
    expect(typeField).toBeDefined();
    expect(typeField.choices).toContain("annotation_score");
    expect(typeField.choiceLabels.annotation_score).toBe("Feedback score");
  });
});
