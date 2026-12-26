import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  renderWithRouter,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { SnackbarProvider } from "notistack";
import axios, { endpoints } from "src/utils/axios";
import {
  normalizeAlertDetail,
  notificationOptions,
  notificationPayload,
} from "../common";
import AlertDetails from "../components/AlertsSheetView/AlertDetails";
import AlertSettingsForm from "../components/AlertSettingsForm";
import {
  AlertConfigValidationSchema,
  getDefaultAlertConfigValues,
} from "../components/validation";
import { resetAlertStoreState, useAlertStore } from "../store/useAlertStore";
import {
  resetAlertSheetStoreState,
  useAlertSheetStore,
} from "../store/useAlertSheetStore";

// The two kinds of alert channel and the metric that the form offered without
// a way to fill them in, from what a person types to what is sent.

const LABELS = [
  {
    id: "label-thumbs",
    name: "Helpful",
    metric_type: "annotation_score",
    output_type: "thumbs_up_down",
    choices: [],
  },
  {
    id: "label-topic",
    name: "Topic",
    metric_type: "annotation_score",
    output_type: "categorical",
    choices: ["Good", "Bad"],
  },
];
// GET metric-options: every metric an alert of the project can watch.
const METRIC_OPTIONS = [
  {
    id: "count_of_errors",
    name: "Count of errors",
    metric_type: "count_of_errors",
    output_type: "system_metric",
  },
  ...LABELS,
];

// GET details of a saved alert, with secrets as the server masks them.
const savedAlert = (fields) => ({
  id: "alert-1",
  name: "Night shift",
  project: "project-1",
  metric_type: "count_of_errors",
  metric: null,
  metric_name: "Count of errors",
  threshold_type: "static",
  threshold_operator: "greater_than",
  threshold_metric_value: null,
  critical_threshold_value: 10,
  warning_threshold_value: 5,
  alert_frequency: 60,
  auto_threshold_time_window: 1440,
  slack_webhook_url: null,
  webhook_url: null,
  pagerduty_routing_key: null,
  dynatrace_environment_url: null,
  dynatrace_api_token: null,
  slack_configured: false,
  webhook_configured: false,
  pagerduty_configured: false,
  dynatrace_configured: false,
  notification_emails: [],
  filters: {},
  created_at: "2026-05-24T00:00:00Z",
  created_by: { name: "Sam" },
  is_mute: false,
  ...fields,
});

const pagerdutyAlert = savedAlert({
  pagerduty_routing_key: "****cdef",
  pagerduty_configured: true,
});
const dynatraceAlert = savedAlert({
  dynatrace_environment_url: "https://abc12345.live.dynatrace.com",
  dynatrace_api_token: "****CRET",
  dynatrace_configured: true,
});

const spies = { payload: vi.fn() };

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
          onPayloadChange={spies.payload}
        />
      </SnackbarProvider>
    </QueryClientProvider>,
  );

const newAlert = (alertType) => {
  useAlertStore.setState({
    selectedProject: "project-1",
    alertType,
    openSheetView: null,
  });
  renderForm();
  fireEvent.change(field("name"), { target: { value: "Night shift" } });
};

const openAlert = (detail, { copyName = "" } = {}) => {
  useAlertStore.setState({
    openSheetView: detail.id,
    selectedProject: detail.project,
    duplicateAlertName: copyName,
  });
  useAlertSheetStore.setState({
    alertRuleDetails: normalizeAlertDetail(detail),
    gridRef: { current: null },
  });
  renderForm();
};

const field = (name) => document.querySelector(`[data-alert-field="${name}"]`);

const pick = async (input, optionName) => {
  fireEvent.click(input);
  const option = await screen.findByText(optionName, {
    selector: "[role='option'] *, [role='menuitem'] *, li *, li",
  });
  fireEvent.click(option);
};

const submit = async () => {
  await act(async () => {
    fireEvent.click(document.querySelector("[data-alert-form-submit]"));
  });
};

describe("Alert form: feedback score, PagerDuty and Dynatrace", () => {
  let post;
  let patch;

  beforeEach(() => {
    spies.payload.mockClear();
    resetAlertStoreState();
    resetAlertSheetStoreState();
    vi.spyOn(axios, "get").mockImplementation((url) =>
      Promise.resolve({
        data: {
          status: true,
          result:
            url === endpoints.project.getMonitorMetricOptions
              ? METRIC_OPTIONS
              : [],
        },
      }),
    );
    post = vi.spyOn(axios, "post").mockResolvedValue({
      data: { status: true, result: "ok" },
    });
    patch = vi.spyOn(axios, "patch").mockResolvedValue({
      data: { status: true, result: {} },
    });
  });

  afterEach(() => {
    vi.restoreAllMocks();
    resetAlertStoreState();
    resetAlertSheetStoreState();
  });

  it("creates a PagerDuty alert with the key that was typed", async () => {
    newAlert("count_of_errors");
    fireEvent.click(screen.getByRole("radio", { name: "PagerDuty" }));

    await submit();
    expect(
      await screen.findByText("Integration key is required"),
    ).toBeVisible();
    expect(post).not.toHaveBeenCalled();

    fireEvent.change(screen.getByLabelText(/Integration key/), {
      target: { value: " 0123456789abcdef " },
    });
    await submit();
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    const [url, body] = post.mock.calls[0];
    expect(url).toBe(endpoints.project.createMonitor);
    expect(body).toMatchObject({
      pagerduty_routing_key: "0123456789abcdef",
      notification_emails: [],
      webhook_url: "",
      slack_webhook_url: "",
      dynatrace_environment_url: "",
      dynatrace_api_token: "",
    });
  });

  it("takes the PagerDuty key and the Dynatrace token as passwords", () => {
    newAlert("count_of_errors");
    fireEvent.click(screen.getByRole("radio", { name: "PagerDuty" }));
    const key = screen.getByLabelText(/Integration key/);
    expect(key).toHaveAttribute("type", "password");
    expect(key).toHaveAttribute("autocomplete", "new-password");

    fireEvent.click(screen.getByRole("radio", { name: "Dynatrace" }));
    expect(screen.getByLabelText(/API token/)).toHaveAttribute(
      "type",
      "password",
    );
  });

  it("creates a Dynatrace alert with its address and token", async () => {
    newAlert("count_of_errors");
    fireEvent.click(screen.getByRole("radio", { name: "Dynatrace" }));
    const address = screen.getByLabelText(/Environment URL/);
    fireEvent.change(address, {
      target: { value: "http://abc12345.live.dynatrace.com" },
    });
    await submit();
    expect(
      await screen.findByText("Enter an address that starts with https://"),
    ).toBeVisible();
    expect(screen.getByText("API token is required")).toBeVisible();
    expect(post).not.toHaveBeenCalled();

    fireEvent.change(address, {
      target: { value: "https://abc12345.live.dynatrace.com" },
    });
    fireEvent.change(screen.getByLabelText(/API token/), {
      target: { value: "dt0c01.PUBLIC.SECRET" },
    });
    await submit();
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    expect(post.mock.calls[0][1]).toMatchObject({
      dynatrace_environment_url: "https://abc12345.live.dynatrace.com",
      dynatrace_api_token: "dt0c01.PUBLIC.SECRET",
      pagerduty_routing_key: "",
    });
  });

  it("keeps the saved PagerDuty key on an edit that leaves its field empty", async () => {
    openAlert(pagerdutyAlert);
    expect(screen.getByRole("radio", { name: "PagerDuty" })).toBeChecked();
    expect(screen.getByLabelText(/Integration key/)).toHaveValue("");

    await submit();
    await waitFor(() => expect(patch).toHaveBeenCalledTimes(1));
    const body = patch.mock.calls[0][1];
    expect(body).not.toHaveProperty("pagerduty_routing_key");
    expect(JSON.stringify(body)).not.toContain("****");
  });

  // Made through the API: the form opens one of its three destinations.
  const severalPlaces = savedAlert({
    pagerduty_routing_key: "****cdef",
    pagerduty_configured: true,
    dynatrace_environment_url: "https://abc12345.live.dynatrace.com",
    dynatrace_api_token: "****CRET",
    dynatrace_configured: true,
    notification_emails: ["oncall@example.com"],
  });

  it("names the destinations it does not show, and an edit keeps them", async () => {
    openAlert(severalPlaces);
    expect(screen.getByRole("radio", { name: "PagerDuty" })).toBeChecked();
    expect(screen.getByTestId("other-destinations")).toHaveTextContent(
      "This alert also sends to oncall@example.com and Dynatrace.",
    );

    fireEvent.change(field("name"), { target: { value: "Renamed" } });
    await submit();
    await waitFor(() => expect(patch).toHaveBeenCalledTimes(1));
    const renamed = patch.mock.calls[0][1];
    expect(renamed.name).toBe("Renamed");
    for (const destination of [
      "notification_emails",
      "slack_webhook_url",
      "webhook_url",
      "pagerduty_routing_key",
      "dynatrace_environment_url",
      "dynatrace_api_token",
    ]) {
      expect(renamed).not.toHaveProperty(destination);
    }
  });

  it("ends every other destination when another channel is chosen", async () => {
    openAlert(severalPlaces);
    fireEvent.click(screen.getByRole("radio", { name: "Email" }));
    expect(screen.queryByTestId("other-destinations")).toBeNull();
    await submit();
    await waitFor(() => expect(patch).toHaveBeenCalledTimes(1));
    expect(patch.mock.calls[0][1]).toMatchObject({
      notification_emails: ["oncall@example.com"],
      slack_webhook_url: "",
      webhook_url: "",
      pagerduty_routing_key: "",
      dynatrace_environment_url: "",
      dynatrace_api_token: "",
    });
  });

  it("says nothing of other destinations for an alert that has one", () => {
    openAlert(pagerdutyAlert);
    expect(screen.queryByTestId("other-destinations")).toBeNull();
  });

  it("asks for the Dynatrace token again only when the address changes", async () => {
    openAlert(dynatraceAlert);
    const address = screen.getByLabelText(/Environment URL/);
    fireEvent.change(address, {
      target: { value: "https://other.live.dynatrace.com" },
    });
    await submit();
    expect(
      await screen.findByText("Enter the API token again for the new address"),
    ).toBeVisible();
    expect(patch).not.toHaveBeenCalled();

    fireEvent.change(address, {
      target: { value: "https://abc12345.live.dynatrace.com/" },
    });
    await submit();
    await waitFor(() => expect(patch).toHaveBeenCalledTimes(1));
    expect(patch.mock.calls[0][1]).not.toHaveProperty("dynatrace_api_token");
  });

  it("has the server copy an alert, so its saved destination comes along", async () => {
    openAlert(pagerdutyAlert, { copyName: "Day shift" });
    await submit();
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    const [url, body] = post.mock.calls[0];
    expect(url).toBe(endpoints.project.duplicateMonitorList());
    expect(body).toMatchObject({
      id: "alert-1",
      name: "Day shift",
      definition: { metric_type: "count_of_errors", webhook_url: "" },
    });
    expect(body.definition).not.toHaveProperty("pagerduty_routing_key");
  });

  it("shows a refusal of the server beside the field it is about", async () => {
    post.mockRejectedValue({
      statusCode: 400,
      result: {
        dynatrace_environment_url: [
          "Enter the https:// address of a public Dynatrace environment.",
        ],
      },
    });
    newAlert("count_of_errors");
    fireEvent.click(screen.getByRole("radio", { name: "Dynatrace" }));
    fireEvent.change(screen.getByLabelText(/Environment URL/), {
      target: { value: "https://internal.example.com" },
    });
    fireEvent.change(screen.getByLabelText(/API token/), {
      target: { value: "dt0c01.PUBLIC.SECRET" },
    });
    await submit();
    expect(
      await screen.findByText(
        "Enter the https:// address of a public Dynatrace environment.",
      ),
    ).toBeVisible();
  });

  it("opens a saved feedback alert with its label, choice and source and saves them", async () => {
    openAlert(
      savedAlert({
        metric_type: "annotation_score",
        metric: "label-topic",
        metric_name: "Topic (Good)",
        threshold_metric_value: "Good",
        threshold_operator: "less_than",
        critical_threshold_value: 60,
        warning_threshold_value: 75,
        notification_emails: ["oncall@example.com"],
        filters: { score_source: "human" },
      }),
    );
    await waitFor(() => expect(field("feedback-label")).toHaveValue("Topic"));
    expect(screen.getAllByLabelText("Choice")[0]).toHaveValue("Good");
    expect(field("score-source")).toHaveValue("Human annotators");
    expect(
      screen.getAllByText(
        "Share of the scores that picked this choice, from 0 to 100",
      ),
    ).toHaveLength(2);

    await submit();
    await waitFor(() => expect(patch).toHaveBeenCalledTimes(1));
    expect(patch.mock.calls[0][1]).toMatchObject({
      metric_type: "annotation_score",
      metric: "label-topic",
      threshold_metric_value: "Good",
      critical_threshold_value: 60,
      filters: { score_source: "human" },
    });
  });

  it("sends no label or choice once a feedback alert moves to an ordinary metric", async () => {
    openAlert(
      savedAlert({
        metric_type: "annotation_score",
        metric: "label-topic",
        metric_name: "Topic (Good)",
        threshold_metric_value: "Good",
        critical_threshold_value: 80,
        warning_threshold_value: 70,
        notification_emails: ["oncall@example.com"],
        filters: { score_source: "human" },
      }),
    );
    await waitFor(() => expect(field("feedback-label")).toHaveValue("Topic"));
    await pick(field("metric-type"), "Token usage");
    await waitFor(() => expect(field("feedback-label")).toBeNull());

    await submit();
    await waitFor(() => expect(patch).toHaveBeenCalledTimes(1));
    const body = patch.mock.calls[0][1];
    // The server drops the saved label and choice when the type changes.
    expect(body).toMatchObject({ metric_type: "token_usage", filters: {} });
    expect(body).not.toHaveProperty("metric");
    expect(body).not.toHaveProperty("threshold_metric_value");
  });

  it("does not create a feedback alert without a label, which could never fire", async () => {
    newAlert("annotation_score");
    await submit();
    expect(await screen.findByText("Choose a feedback label")).toBeVisible();
    expect(post).not.toHaveBeenCalled();
    // The levels start on the scale of a share.
    expect(field("critical-threshold-value")).toHaveValue(80);
  });

  it("creates a feedback alert on the picked label and previews it first", async () => {
    newAlert("annotation_score");
    await waitFor(() => expect(axios.get).toHaveBeenCalled());
    await pick(field("feedback-label"), "Helpful");
    await waitFor(() => expect(field("feedback-label")).toHaveValue("Helpful"));
    expect(screen.queryAllByLabelText("Choice")).toHaveLength(0);
    expect(
      screen.getAllByText("Share of thumbs up, from 0 to 100"),
    ).toHaveLength(2);

    await waitFor(() => {
      const [payload, enabled] = spies.payload.mock.lastCall;
      expect(enabled).toBeTruthy();
      expect(payload).toMatchObject({
        metric_type: "annotation_score",
        metric: "label-thumbs",
        filters: {},
      });
      expect(payload).not.toHaveProperty("threshold_metric_value");
    });
  });

  it("says so when the project has no label to watch", async () => {
    axios.get.mockResolvedValue({ data: { status: true, result: [] } });
    newAlert("annotation_score");
    const note = await screen.findByTestId("no-feedback-labels");
    expect(within(note).getByText(/has no thumbs, star/)).toBeVisible();
  });
});

describe("Alert channels", () => {
  it("offers only channels that the form can fill in and save", () => {
    const filled = {
      email: { emails: ["oncall@example.com"] },
      slack: {
        slack: { webhookUrl: "https://hooks.slack.com/services/T/B/x" },
      },
      webhook: { webhook: { url: "https://example.com/hook" } },
      pagerduty: { pagerduty: { routingKey: "0123456789abcdef" } },
      dynatrace: {
        dynatrace: {
          environmentUrl: "https://abc12345.live.dynatrace.com",
          apiToken: "dt0c01.PUBLIC.SECRET",
        },
      },
    };
    for (const { value: method } of notificationOptions) {
      const notification = { method, ...filled[method] };
      const parsed = AlertConfigValidationSchema.safeParse({
        ...getDefaultAlertConfigValues({ metricType: "count_of_errors" }),
        name: "Night shift",
        notification,
      });
      expect(parsed.success, `${method}: ${parsed.error}`).toBe(true);
      const sent = notificationPayload(parsed.data.notification, null, false);
      expect(
        Object.values(sent).filter((value) => value.length > 0).length,
        method,
      ).toBeGreaterThan(0);
    }
  });

  it("clears every other channel when an alert moves to a new one", () => {
    const loaded = getDefaultAlertConfigValues(dynatraceAlert).notification;
    expect(loaded.method).toBe("dynatrace");
    expect(
      notificationPayload(
        { ...loaded, method: "email", emails: ["a@example.com"] },
        loaded,
        true,
      ),
    ).toEqual({
      notification_emails: ["a@example.com"],
      slack_webhook_url: "",
      slack_notes: "",
      webhook_url: "",
      pagerduty_routing_key: "",
      dynatrace_environment_url: "",
      dynatrace_api_token: "",
    });
  });

  it.each([
    [
      "both channels and the recipients",
      { notification_emails: ["oncall@example.com"] },
      "these emails and PagerDuty",
      1,
    ],
    ["one channel and no empty list of emails", {}, "PagerDuty", 0],
  ])("shows %s in the details of an alert", (_, fields, places, lists) => {
    useAlertSheetStore.setState({
      alertRuleDetails: normalizeAlertDetail({ ...pagerdutyAlert, ...fields }),
    });
    renderWithRouter(<AlertDetails />);
    // One line for the critical level and one for the warning.
    expect(
      screen.getAllByText(`Then send a notification to ${places}`),
    ).toHaveLength(2);
    expect(screen.queryAllByText("Emails sent to")).toHaveLength(lists);
    expect(screen.queryAllByText("oncall@example.com")).toHaveLength(lists);
    resetAlertSheetStoreState();
  });
});
