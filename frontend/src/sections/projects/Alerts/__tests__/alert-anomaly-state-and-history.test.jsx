// Anomaly monitors: the length of a baseline period is shown, the history is
// capped at 90 days, the last evaluation state is visible in the alert's
// details, and the preview says it does not cover anomaly detection.
import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { afterEach, describe, expect, it, vi } from "vitest";

import { palette } from "src/theme/palette";
import { normalizeAlertDetail } from "../common";
import {
  anomalyHistorySentence,
  anomalyStateNote,
  maxHistoryPeriods,
  periodLengthLabel,
} from "../anomalyModel";
import { AlertConfigValidationSchema } from "../components/validation";
import AlertDetails from "../components/AlertsSheetView/AlertDetails";

const mocks = vi.hoisted(() => ({ alertRuleDetails: null }));

vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("../store/useAlertSheetView", () => ({
  useAlertSheetView: () => ({ alertRuleDetails: mocks.alertRuleDetails }),
}));

afterEach(() => {
  cleanup();
  mocks.alertRuleDetails = null;
});

const DAY = 24 * 60;

describe("the length of one baseline period", () => {
  it.each([
    [{ metricType: "span_response_time", alertFrequency: 5 }, "5 minutes"],
    [{ metricType: "span_response_time", alertFrequency: 60 }, "1 hour"],
    [{ metricType: "span_response_time", alertFrequency: 120 }, "2 hours"],
    [{ metricType: "span_response_time", alertFrequency: 90 }, "90 minutes"],
    [{ metricType: "count_of_errors", alertFrequency: DAY }, "1 day"],
    [{ metricType: "daily_cost", alertFrequency: 60 }, "1 day"],
    [{ metricType: "daily_tokens_spent", alertFrequency: 15 }, "1 day"],
    [{ metricType: "monthly_tokens_spent", alertFrequency: 60 }, "30 days"],
  ])("reads %o as %s", (monitor, label) => {
    expect(periodLengthLabel(monitor)).toBe(label);
  });

  it("says what the history covers", () => {
    expect(
      anomalyHistorySentence({
        metricType: "span_response_time",
        alertFrequency: 60,
        periods: 7,
      }),
    ).toBe("Each period is 1 hour, so the baseline covers the last 7 hours.");
    expect(
      anomalyHistorySentence({
        metricType: "daily_cost",
        alertFrequency: 60,
        periods: 7,
      }),
    ).toBe("Each period is 1 day, so the baseline covers the last 7 days.");
    expect(
      anomalyHistorySentence({
        metricType: "span_response_time",
        alertFrequency: 5,
        periods: 6,
      }),
    ).toBe(
      "Each period is 5 minutes, so the baseline covers the last 30 minutes.",
    );
  });

  it("says nothing without a number of periods", () => {
    expect(
      anomalyHistorySentence({
        metricType: "daily_cost",
        alertFrequency: 60,
        periods: "",
      }),
    ).toBe("");
  });
});

describe("the history cap", () => {
  it.each([
    [{ metricType: "monthly_tokens_spent", alertFrequency: 60 }, 3],
    [{ metricType: "daily_cost", alertFrequency: 60 }, 90],
    [{ metricType: "span_response_time", alertFrequency: 60 }, 90],
    [{ metricType: "span_response_time", alertFrequency: 7 * DAY }, 12],
  ])("allows %o up to %s periods", (monitor, periods) => {
    expect(maxHistoryPeriods(monitor)).toBe(periods);
  });

  const values = (overrides) => ({
    name: "Spike",
    metric_type: "monthly_tokens_spent",
    alert_frequency: 60,
    threshold_type: "anomaly_detection",
    threshold_operator: "greater_than",
    anomaly_std_multiplier: 3,
    anomaly_history_periods: 3,
    notification: { method: "email", emails: ["oncall@example.test"] },
    ...overrides,
  });
  const paths = (input) => {
    const result = AlertConfigValidationSchema.safeParse(input);
    return result.success
      ? []
      : result.error.issues.map((i) => i.path.join("."));
  };

  it("refuses more than 90 days of history, naming the cap", () => {
    expect(paths(values())).toEqual([]);
    const input = values({ anomaly_history_periods: 4 });
    expect(paths(input)).toContain("anomaly_history_periods");
    const result = AlertConfigValidationSchema.safeParse(input);
    const message = result.error.issues.find(
      (i) => i.path[0] === "anomaly_history_periods",
    ).message;
    expect(message).toMatch(/90 days/);
  });

  it("applies the cap to a slow check frequency too", () => {
    const weekly = {
      metric_type: "span_response_time",
      alert_frequency: 7 * DAY,
    };
    expect(paths(values({ ...weekly, anomaly_history_periods: 12 }))).toEqual(
      [],
    );
    expect(paths(values({ ...weekly, anomaly_history_periods: 13 }))).toContain(
      "anomaly_history_periods",
    );
  });
});

describe("the last evaluation of an anomaly monitor", () => {
  const monitor = (state) => ({
    id: "monitor-1",
    metric_type: "daily_cost",
    metric_name: "Daily cost (USD)",
    threshold_type: "anomaly_detection",
    threshold_operator: "greater_than",
    notification_emails: [],
    last_evaluation_state: state,
    last_evaluation_at: "2026-11-19T10:00:00Z",
  });

  it("is kept by the normalised detail", () => {
    const detail = normalizeAlertDetail(monitor("insufficient_history"));

    expect(detail.lastEvaluationState).toBe("insufficient_history");
    expect(detail.lastEvaluationAt).toBe("2026-11-19T10:00:00Z");
  });

  it.each([
    ["insufficient_history", /not enough history/i],
    ["normal", /inside the expected range/i],
    ["anomaly", /outside the expected range/i],
  ])("says %s", (state, words) => {
    expect(anomalyStateNote(normalizeAlertDetail(monitor(state)))).toMatch(
      words,
    );
  });

  it("says what is needed when there is not enough history", () => {
    const note = anomalyStateNote(
      normalizeAlertDetail(monitor("insufficient_history")),
    );

    expect(note).toMatch(/at least 3/i);
    expect(note).toMatch(/no alert/i);
  });

  it("says nothing before the first check, or for another method", () => {
    expect(anomalyStateNote(normalizeAlertDetail(monitor("")))).toBe("");
    expect(
      anomalyStateNote(
        normalizeAlertDetail({
          ...monitor("normal"),
          threshold_type: "static",
        }),
      ),
    ).toBe("");
  });

  it("is shown in the alert's details", () => {
    mocks.alertRuleDetails = normalizeAlertDetail(
      monitor("insufficient_history"),
    );
    render(
      <ThemeProvider theme={createTheme({ palette: palette("light") })}>
        <AlertDetails />
      </ThemeProvider>,
    );

    const note = document.querySelector("[data-alert-anomaly-state]");
    expect(note).not.toBeNull();
    expect(note.textContent).toMatch(/not enough history/i);
    expect(screen.queryByText(/inside the expected range/i)).toBeNull();
  });

  it("is not shown for a monitor with another method", () => {
    mocks.alertRuleDetails = normalizeAlertDetail({
      ...monitor("normal"),
      threshold_type: "static",
      critical_threshold_value: 5,
    });
    render(
      <ThemeProvider theme={createTheme({ palette: palette("light") })}>
        <AlertDetails />
      </ThemeProvider>,
    );

    expect(document.querySelector("[data-alert-anomaly-state]")).toBeNull();
  });
});
