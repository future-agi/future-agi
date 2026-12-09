import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SnackbarProvider } from "notistack";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  renderWithRouter,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";
import { registerOfflineIcon } from "src/components/iconify/registry";
import bundled from "src/components/iconify/offline-icons.json";
import AlertSettingsForm from "../components/AlertSettingsForm";
import {
  AlertConfigValidationSchema,
  feedbackLabelThresholds,
} from "../components/validation";
import { resetAlertStoreState, useAlertStore } from "../store/useAlertStore";
import {
  resetAlertSheetStoreState,
  useAlertSheetStore,
} from "../store/useAlertSheetStore";

// A new Feedback score alert must open with levels that can fire. A thumbs or
// categorical label reads a share from 0 to 100 that falls as feedback sours,
// so it starts Below 50 and 70. A numeric or star label reads the average
// score, whose range the form cannot know: its levels start empty, must be
// entered, and a hint says what they compare with. Levels a person typed are
// never replaced.

for (const name of [
  "solar:alt-arrow-up-linear",
  "solar:close-linear",
  "solar:add-linear",
]) {
  registerOfflineIcon(name, bundled[name]);
}

const LABELS = [
  {
    id: "label-thumbs",
    name: "Helpfulness",
    metric_type: "annotation_score",
    output_type: "thumbs_up_down",
  },
  {
    id: "label-categorical",
    name: "Tone",
    metric_type: "annotation_score",
    output_type: "categorical",
    choices: ["Good", "Bad"],
  },
  {
    id: "label-numeric",
    name: "Accuracy",
    metric_type: "annotation_score",
    output_type: "numeric",
  },
  {
    id: "label-star",
    name: "Stars",
    metric_type: "annotation_score",
    output_type: "star",
  },
];
const AVERAGE_HINT = "The value is the average score of the label.";

let queryClient;

const field = (name) => document.querySelector(`[data-alert-field="${name}"]`);

const renderNewAlert = (metricType = "count_of_errors") => {
  vi.spyOn(axios, "get").mockImplementation((url) =>
    Promise.resolve({
      data: {
        result: url === endpoints.project.getMonitorMetricOptions ? LABELS : [],
      },
    }),
  );
  useAlertStore.setState({
    openSheetView: null,
    selectedProject: "project-new",
    alertType: metricType,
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

const pick = async (fieldName, label) => {
  fireEvent.click(field(fieldName));
  const option = await screen.findByRole("menuitem", { name: label });
  await act(async () => {
    fireEvent.click(within(option).getByText(label));
  });
  await waitFor(() => expect(field(fieldName)).toHaveValue(label));
};

const typeValue = async (name, value) => {
  await act(async () => {
    fireEvent.change(field(name), { target: { value } });
  });
};

const levels = () => ({
  direction: field("critical-threshold-operator").value,
  critical: field("critical-threshold-value").value,
  warning: field("warning-threshold-value").value,
});

describe("the levels a new Feedback score alert opens with", () => {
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

  it.each([
    ["thumbs", "Helpfulness"],
    ["categorical", "Tone"],
  ])("a %s label starts Below 50 and 70", async (_kind, labelName) => {
    renderNewAlert();
    await pick("metric-type", "Feedback score");
    await pick("feedback-label", labelName);

    await waitFor(() =>
      expect(levels()).toEqual({
        direction: "Below",
        critical: "50",
        warning: "70",
      }),
    );
    expect(screen.queryByText(AVERAGE_HINT)).toBeNull();
  });

  it.each([
    ["numeric", "Accuracy"],
    ["star", "Stars"],
  ])(
    "a %s label starts with no levels and says they compare the average",
    async (_kind, labelName) => {
      renderNewAlert();
      await pick("metric-type", "Feedback score");
      await pick("feedback-label", labelName);

      await waitFor(() =>
        expect(field("critical-threshold-value").value).toBe(""),
      );
      expect(field("warning-threshold-value").value).toBe("");
      expect(screen.getByText(AVERAGE_HINT)).toBeInTheDocument();
    },
  );

  it("keeps levels the person entered when switching to Feedback score", async () => {
    renderNewAlert();
    await waitFor(() =>
      expect(field("critical-threshold-value")).toBeInTheDocument(),
    );
    await typeValue("critical-threshold-value", "900");
    await typeValue("warning-threshold-value", "800");

    await pick("metric-type", "Feedback score");
    await pick("feedback-label", "Helpfulness");

    expect(levels()).toEqual({
      direction: "Above",
      critical: "900",
      warning: "800",
    });
  });
});

describe("the starting levels by label type", () => {
  it.each(["thumbs_up_down", "categorical"])(
    "%s: Below, critical 50 and warning 70",
    (outputType) => {
      expect(feedbackLabelThresholds(outputType, "static")).toEqual({
        threshold_operator: "less_than",
        critical_threshold_value: 50,
        warning_threshold_value: 70,
      });
    },
  );

  it.each(["numeric", "star"])("%s: empty levels", (outputType) => {
    expect(feedbackLabelThresholds(outputType, "static")).toEqual({
      critical_threshold_value: "",
      warning_threshold_value: "",
    });
  });

  it("leaves a percentage change alone", () => {
    expect(
      feedbackLabelThresholds("thumbs_up_down", "percentage_change"),
    ).toBeNull();
  });

  it("refuses to save an average label alert until both levels are entered", () => {
    const result = AlertConfigValidationSchema.safeParse({
      name: "Accuracy drop",
      metric_type: "annotation_score",
      metric: "label-numeric",
      alert_frequency: 60,
      threshold_type: "static",
      threshold_operator: "greater_than",
      critical_threshold_value: "",
      warning_threshold_value: "",
      notification: { method: "email", emails: ["oncall@example.test"] },
    });
    const paths = result.success
      ? []
      : result.error.issues.map((issue) => issue.path.join("."));
    expect(paths).toEqual(
      expect.arrayContaining([
        "critical_threshold_value",
        "warning_threshold_value",
      ]),
    );
  });
});
