import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SnackbarProvider } from "notistack";
import { afterEach, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  renderWithRouter,
  screen,
  waitFor,
} from "src/utils/test-utils";
import axios from "src/utils/axios";
import AlertSettingsForm from "../components/AlertSettingsForm";
import {
  AlertConfigValidationSchema,
  getDefaultAlertConfigValues,
} from "../components/validation";
import { alertEventFields } from "../useCreateAlertMutation";
import { normalizeAlertDetail } from "../common";
import { resetAlertStoreState, useAlertStore } from "../store/useAlertStore";
import {
  resetAlertSheetStoreState,
  useAlertSheetStore,
} from "../store/useAlertSheetStore";

afterEach(() => {
  vi.restoreAllMocks();
  resetAlertStoreState();
  resetAlertSheetStoreState();
});

const saved = {
  id: "alert-1",
  name: "Latency",
  project: "project-1",
  metric_type: "count_of_errors",
  threshold_type: "static",
  threshold_operator: "greater_than",
  critical_threshold_value: 10,
  warning_threshold_value: 5,
  alert_frequency: 60,
  notification_emails: ["alerts@example.test"],
  dynatrace_environment_url: "https://tenant.example.test",
  filters: {},
};
const renderForm = () =>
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

it.each([false, true])(
  "handles the saved secret when switching channel is %s",
  async (switchChannel) => {
    vi.spyOn(axios, "get").mockResolvedValue({ data: { result: [] } });
    const patch = vi
      .spyOn(axios, "patch")
      .mockResolvedValue({ data: { result: "ok" } });
    useAlertStore.setState({
      openSheetView: saved.id,
      selectedProject: saved.project,
    });
    renderForm();
    act(() =>
      useAlertSheetStore.setState({
        alertRuleDetails: normalizeAlertDetail(saved),
      }),
    );
    const token = await screen.findByLabelText(/Dynatrace API token/);
    expect(token).toHaveValue("");
    fireEvent.change(document.querySelector('[data-alert-field="name"]'), {
      target: { value: "Updated latency" },
    });
    if (switchChannel)
      fireEvent.click(screen.getByRole("radio", { name: "Email" }));
    fireEvent.click(
      document.querySelector('[data-alert-form-submit="update"]'),
    );
    await waitFor(() => expect(patch).toHaveBeenCalled());
    if (switchChannel) {
      expect(patch.mock.calls[0][1]).toMatchObject({
        dynatrace_api_token: "",
        dynatrace_environment_url: "",
      });
    } else {
      expect(patch.mock.calls[0][1]).not.toHaveProperty("dynatrace_api_token");
    }
  },
);

it("requires a new token when copying an alert and validates HTTPS", () => {
  const values = getDefaultAlertConfigValues(normalizeAlertDetail(saved), {
    keepSavedDynatraceToken: false,
  });
  expect(AlertConfigValidationSchema.safeParse(values).success).toBe(false);
  values.notification.dynatrace.apiToken = "test-secret";
  expect(AlertConfigValidationSchema.safeParse(values).success).toBe(true);
  values.notification.dynatrace.environmentUrl = "http://tenant.example.test";
  expect(AlertConfigValidationSchema.safeParse(values).success).toBe(false);
});

it.each([saved, normalizeAlertDetail(saved)])(
  "requires a new token only while a saved alert's destination is changed (%j)",
  (config) => {
    const values = getDefaultAlertConfigValues(config);
    expect(AlertConfigValidationSchema.safeParse(values).success).toBe(true);

    values.notification.dynatrace.environmentUrl = "https://other.example.test";
    values.notification.dynatrace.apiToken = "   ";
    const changed = AlertConfigValidationSchema.safeParse(values);
    expect(changed.success).toBe(false);
    expect(changed.error.issues).toContainEqual(expect.objectContaining({
      path: ["notification", "dynatrace", "apiToken"],
      message: "Enter a new Dynatrace API token when changing the environment URL",
    }));

    values.notification.dynatrace.apiToken = "new-test-token";
    expect(AlertConfigValidationSchema.safeParse(values).success).toBe(true);

    values.notification.dynatrace.environmentUrl = saved.dynatrace_environment_url;
    values.notification.dynatrace.apiToken = "";
    expect(AlertConfigValidationSchema.safeParse(values).success).toBe(true);
  },
);

it("records only the channel name in analytics", () => {
  const event = alertEventFields({
    ...saved,
    dynatrace_api_token: "test-secret",
  });
  expect(event.notification_method).toBe("dynatrace");
  expect(JSON.stringify(event)).not.toContain("test-secret");
  expect(JSON.stringify(event)).not.toContain("tenant.example.test");
});

it("hydrates the channel without ever hydrating a saved token", () => {
  const values = getDefaultAlertConfigValues(
    normalizeAlertDetail({
      dynatrace_environment_url: "https://tenant.example.test",
      dynatrace_api_token: "must-not-hydrate",
    }),
  );
  expect(values.notification.method).toBe("dynatrace");
  expect(values.notification.dynatrace.environmentUrl).toBe(
    "https://tenant.example.test",
  );
  expect(values.notification.dynatrace.apiToken).toBe("");
});

it("creates a Dynatrace alert with a password-only token input", async () => {
  vi.spyOn(axios, "get").mockResolvedValue({ data: { result: [] } });
  const post = vi
    .spyOn(axios, "post")
    .mockResolvedValue({ data: { result: "ok" } });
  useAlertStore.setState({
    openSheetView: null,
    selectedProject: "test-project",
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
  fireEvent.change(document.querySelector('[data-alert-field="name"]'), {
    target: { value: "Dynatrace alert" },
  });
  fireEvent.click(screen.getByRole("radio", { name: "Dynatrace" }));
  fireEvent.change(await screen.findByLabelText(/Dynatrace environment URL/), {
    target: { value: "https://tenant.example.test" },
  });
  const token = screen.getByLabelText(/Dynatrace API token/);
  expect(token).toHaveAttribute("type", "password");
  expect(token).toHaveValue("");
  fireEvent.change(token, { target: { value: "test-only-secret" } });
  fireEvent.click(document.querySelector('[data-alert-form-submit="create"]'));
  await waitFor(() =>
    expect(post).toHaveBeenCalledWith(
      expect.any(String),
      expect.objectContaining({
        dynatrace_environment_url: "https://tenant.example.test",
        dynatrace_api_token: "test-only-secret",
      }),
    ),
  );
});
