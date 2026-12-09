import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SnackbarProvider } from "notistack";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  renderWithRouter,
  screen,
  waitFor,
} from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";
import AlertSettingsForm from "../components/AlertSettingsForm";
import { normalizeAlertDetail } from "../common";
import { resetAlertStoreState, useAlertStore } from "../store/useAlertStore";
import {
  resetAlertSheetStoreState,
  useAlertSheetStore,
} from "../store/useAlertSheetStore";

// Sol 6.2 lens #3482 P2: a saved alert whose only destination was cleared.
const savedAlert = {
  id: "unconfigured-alert",
  name: "Cleared destination alert",
  project: "test-project",
  metric_type: "count_of_errors",
  threshold_type: "static",
  threshold_operator: "greater_than",
  critical_threshold_value: 10,
  warning_threshold_value: 5,
  alert_frequency: 60,
  notification_emails: [],
  slack_configured: false,
  webhook_configured: false,
  pagerduty_configured: false,
  filters: {},
};

const openSavedAlert = async () => {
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
  act(() => {
    useAlertSheetStore.setState({
      alertRuleDetails: normalizeAlertDetail(savedAlert),
    });
  });
  return screen.findByRole("radio", { name: "Email" });
};

const submitUpdate = async () => {
  await act(async () => {
    fireEvent.click(
      document.querySelector('[data-alert-form-submit="update"]'),
    );
  });
};

describe("editing a saved alert with no destination", () => {
  beforeEach(() => {
    vi.spyOn(axios, "get").mockResolvedValue({ data: { result: [] } });
    useAlertStore.setState({
      openSheetView: savedAlert.id,
      selectedProject: savedAlert.project,
    });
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

  it("saves an unrelated edit without choosing a destination", async () => {
    const patch = vi
      .spyOn(axios, "patch")
      .mockResolvedValue({ data: { result: "ok" } });
    await openSavedAlert();
    await submitUpdate();
    await waitFor(() =>
      expect(patch).toHaveBeenCalledWith(
        `${endpoints.project.createMonitor}${savedAlert.id}/`,
        expect.objectContaining({ notification_emails: [] }),
      ),
    );
    const body = patch.mock.calls[0][1];
    for (const credential of [
      "slack_webhook_url",
      "webhook_url",
      "pagerduty_routing_key",
    ])
      expect(body).not.toHaveProperty(credential);
  });

  it("validates a destination once one is explicitly chosen", async () => {
    const patch = vi
      .spyOn(axios, "patch")
      .mockResolvedValue({ data: { result: "ok" } });
    await openSavedAlert();
    fireEvent.click(screen.getByRole("radio", { name: "Slack" }));
    fireEvent.click(screen.getByRole("radio", { name: "Email" }));
    await submitUpdate();
    expect(await screen.findByText("Emails are required")).toBeInTheDocument();
    expect(patch).not.toHaveBeenCalled();
  });

  it("requires a destination when duplicating it as a new alert", async () => {
    const post = vi
      .spyOn(axios, "post")
      .mockResolvedValue({ data: { result: { id: "copied-alert" } } });
    useAlertStore.setState({ duplicateAlertName: "Copied alert" });
    await openSavedAlert();
    await act(async () => {
      fireEvent.click(
        document.querySelector('[data-alert-form-submit="duplicate"]'),
      );
    });
    expect(await screen.findByText("Emails are required")).toBeInTheDocument();
    expect(post).not.toHaveBeenCalled();
  });
});
