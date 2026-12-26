import { describe, expect, it } from "vitest";

import { alertNotificationAction } from "../common";

describe("alertNotificationAction", () => {
  it.each([
    [{ slackConfigured: true, notificationEmails: [] }, "Then send a notification to Slack"],
    [{ webhookConfigured: true, notificationEmails: [] }, "Then send a notification to the webhook"],
    [{ pagerdutyConfigured: true, notificationEmails: [] }, "Then send a notification to PagerDuty"],
    [{ dynatraceConfigured: true, notificationEmails: [] }, "Then send a notification to Dynatrace"],
    [{ notificationEmails: ["a@x.com"] }, "Then send a notification to these emails"],
  ])("formats single channel %o -> %s", (alertObj, expected) => {
    expect(alertNotificationAction(alertObj)).toBe(expected);
  });

  it("joins two configured channels with 'and'", () => {
    expect(
      alertNotificationAction({
        slackConfigured: true,
        notificationEmails: ["a@x.com"],
      }),
    ).toBe("Then send a notification to Slack and these emails");
  });

  it("joins three or more channels with commas and 'and'", () => {
    expect(
      alertNotificationAction({
        slackConfigured: true,
        webhookConfigured: true,
        pagerdutyConfigured: true,
        notificationEmails: [],
      }),
    ).toBe("Then send a notification to Slack, the webhook and PagerDuty");
  });

  it("returns fallback copy when no notification channel is configured", () => {
    expect(alertNotificationAction({ notificationEmails: [] })).toBe(
      "No notification channel is set",
    );
    expect(alertNotificationAction(null)).toBe("No notification channel is set");
  });
});
