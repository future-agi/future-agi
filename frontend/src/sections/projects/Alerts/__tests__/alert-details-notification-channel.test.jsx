import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { afterEach, describe, expect, it, vi } from "vitest";

import { palette } from "src/theme/palette";
import { normalizeAlertDetail } from "../common";
import AlertDetails from "../components/AlertsSheetView/AlertDetails";

const mocks = vi.hoisted(() => ({ alertRuleDetails: null }));

vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("../store/useAlertSheetView", () => ({
  useAlertSheetView: () => ({ alertRuleDetails: mocks.alertRuleDetails }),
}));

const rule = (overrides = {}) => ({
  id: "monitor-ch",
  metric_type: "count_of_errors",
  metric_name: "Count of errors",
  threshold_type: "static",
  threshold_operator: "greater_than",
  threshold_rule: "current",
  critical_threshold_value: 10,
  warning_threshold_value: 5,
  notification_emails: [],
  slack_configured: false,
  webhook_configured: false,
  pagerduty_configured: false,
  dynatrace_configured: false,
  ...overrides,
});

const renderRule = (detail) => {
  mocks.alertRuleDetails = normalizeAlertDetail(detail);
  render(
    <ThemeProvider theme={createTheme({ palette: palette("light") })}>
      <AlertDetails />
    </ThemeProvider>,
  );
};

afterEach(() => {
  cleanup();
  mocks.alertRuleDetails = null;
});

describe("AlertDetails notification channel display", () => {
  it.each([
    ["slack_configured", "Then send a notification to Slack"],
    ["webhook_configured", "Then send a notification to the webhook"],
    ["pagerduty_configured", "Then send a notification to PagerDuty"],
    ["dynatrace_configured", "Then send a notification to Dynatrace"],
  ])("shows configured %s channel and hides empty Emails sent to", (flag, expected) => {
    renderRule(rule({ [flag]: true, notification_emails: [] }));

    expect(screen.getAllByText(expected)).toHaveLength(2);
    expect(screen.queryByText(/these emails/i)).not.toBeInTheDocument();
    expect(screen.queryByText("Emails sent to")).not.toBeInTheDocument();
  });

  it("shows email wording and recipient list for email-only alerts", () => {
    renderRule(rule({ notification_emails: ["a@x.com"] }));

    expect(
      screen.getAllByText("Then send a notification to these emails"),
    ).toHaveLength(2);
    expect(screen.getByText("Emails sent to")).toBeInTheDocument();
    expect(screen.getByText("a@x.com")).toBeInTheDocument();
  });

  it("lists both Slack and emails when both are configured", () => {
    renderRule(
      rule({ slack_configured: true, notification_emails: ["a@x.com"] }),
    );

    expect(
      screen.getAllByText("Then send a notification to Slack and these emails"),
    ).toHaveLength(2);
    expect(screen.getByText("Emails sent to")).toBeInTheDocument();
  });

  it("shows fallback copy and hides Emails sent to when no channel is set", () => {
    renderRule(rule());

    expect(
      screen.getAllByText("No notification channel is set"),
    ).toHaveLength(2);
    expect(screen.queryByText("Emails sent to")).not.toBeInTheDocument();
  });
});
