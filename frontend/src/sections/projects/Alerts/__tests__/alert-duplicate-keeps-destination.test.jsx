import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  renderWithRouter,
  waitFor,
} from "src/utils/test-utils";

import { SnackbarProvider } from "notistack";
import axios, { endpoints } from "src/utils/axios";
import { validateContractedRequestConfig } from "src/api/contracts/openapi-contract";
import { normalizeAlertDetail } from "../common";
import AlertSettingsForm from "../components/AlertSettingsForm";
import { resetAlertStoreState, useAlertStore } from "../store/useAlertStore";
import {
  resetAlertSheetStoreState,
  useAlertSheetStore,
} from "../store/useAlertSheetStore";

// /details/ masks every delivery secret, so a duplicate must be saved by the
// server from the source alert, not as a plain create carrying the mask.
const MASKED_WEBHOOK = "https://example.com/****1234";

const detail = {
  id: "6f1c2a4e-1d2b-4c3d-9e8f-0a1b2c3d4e5f",
  name: "Error spike",
  project: "project-1",
  metric_type: "count_of_errors",
  threshold_type: "static",
  threshold_operator: "greater_than",
  critical_threshold_value: 10,
  warning_threshold_value: 5,
  alert_frequency: 60,
  notification_emails: [],
  slack_webhook_url: "",
  webhook_url: MASKED_WEBHOOK,
  webhook_configured: true,
  created_at: "2026-05-24T00:00:00Z",
  created_by: { name: "Sam" },
  is_mute: false,
  filters: {},
};

describe("duplicating an alert from its detail sheet", () => {
  beforeEach(() => {
    resetAlertStoreState();
    resetAlertSheetStoreState();
  });

  afterEach(() => {
    vi.restoreAllMocks();
    resetAlertStoreState();
    resetAlertSheetStoreState();
  });

  it("posts the copy to the duplicate endpoint with the source id", async () => {
    vi.spyOn(axios, "get").mockResolvedValue({ data: { result: [] } });
    const post = vi
      .spyOn(axios, "post")
      .mockResolvedValue({ data: { result: { id: "copy-1" } } });

    useAlertStore.setState({
      openSheetView: detail.id,
      duplicateAlertName: "Error spike copy",
      selectedProject: detail.project,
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

    act(() => {
      useAlertSheetStore.setState({
        alertRuleDetails: normalizeAlertDetail(detail),
      });
    });

    const submit = await waitFor(() => {
      const button = document.querySelector(
        '[data-alert-form-submit="duplicate"]',
      );
      expect(button).not.toBeNull();
      return button;
    });

    await act(async () => {
      fireEvent.click(submit);
    });

    const duplicateUrl = endpoints.project.duplicateMonitorList();
    await waitFor(() =>
      expect(post.mock.calls.some(([url]) => url === duplicateUrl)).toBe(true),
    );
    const [, body] = post.mock.calls.find(([url]) => url === duplicateUrl);
    expect(body.id).toBe(detail.id);
    expect(body.name).toBe("Error spike copy");
    expect(body.definition.webhook_url).toBe(MASKED_WEBHOOK);
    // The request interceptor checks this body against the API contract.
    const checked = validateContractedRequestConfig({
      method: "post",
      url: duplicateUrl,
      data: body,
    });
    expect(checked.skipped).toBeFalsy();
    expect(checked.ok, JSON.stringify(checked.error?.details)).toBe(true);
    expect(
      post.mock.calls.some(([url]) => url === endpoints.project.createMonitor),
    ).toBe(false);
  });
});
