import { describe, expect, it } from "vitest";
import { normalizeAlertDetail } from "../common";
import {
  AlertConfigValidationSchema,
  getDefaultAlertConfigValues,
} from "../components/validation";
import { buildNotificationPayload } from "../useCreateAlertMutation";

// Sol 6.2 lens #3482 P2: clearing the only destination must not make the next
// unrelated edit unsavable. An explicitly chosen destination still validates.
const detail = (fields) =>
  normalizeAlertDetail({
    id: "alert-1",
    name: "Alert",
    metric_type: "count_of_errors",
    notification_emails: [],
    slack_configured: false,
    webhook_configured: false,
    pagerduty_configured: false,
    ...fields,
  });

const reopen = (fields) => getDefaultAlertConfigValues(detail(fields));

describe("a saved alert with no destination", () => {
  it.each([
    ["slack", "slack_configured", "slack_webhook_url"],
    ["webhook", "webhook_configured", "webhook_url"],
    ["pagerduty", "pagerduty_configured", "pagerduty_routing_key"],
  ])(
    "clear %s -> reopen -> rename saves unchanged destinations",
    (method, flag, field) => {
      // Clear the only destination.
      const configured = reopen({ [flag]: true });
      configured.notification[method].clear = true;
      const cleared = buildNotificationPayload(
        AlertConfigValidationSchema.parse(configured).notification,
        { saved: true },
      );
      expect(cleared[field]).toBe("");
      expect(cleared.notification_emails).toEqual([]);

      // Reopen the now unconfigured alert and make an unrelated edit.
      const values = reopen({ [flag]: false });
      values.name = "Renamed alert";
      const parsed = AlertConfigValidationSchema.safeParse(values);
      expect(parsed.success, JSON.stringify(parsed.error?.issues)).toBe(true);
      const payload = buildNotificationPayload(parsed.data.notification, {
        saved: true,
      });
      expect(payload.notification_emails).toEqual([]);
      for (const credential of [
        "slack_webhook_url",
        "webhook_url",
        "pagerduty_routing_key",
      ])
        expect(payload).not.toHaveProperty(credential);
    },
  );

  it("still requires emails once Email is explicitly selected", () => {
    const values = reopen({});
    // The form clears the hydrated marker on an explicit method choice.
    values.notification.unconfigured = false;
    const parsed = AlertConfigValidationSchema.safeParse(values);
    expect(parsed.success).toBe(false);
    expect(parsed.error.issues.map((i) => i.message)).toContain(
      "Emails are required",
    );
  });

  it("still requires a URL for an explicitly selected Slack destination", () => {
    const values = reopen({});
    values.notification.method = "slack";
    values.notification.unconfigured = false;
    expect(AlertConfigValidationSchema.safeParse(values).success).toBe(false);
  });

  it("keeps requiring a destination for a new alert", () => {
    const values = getDefaultAlertConfigValues({
      metricType: "count_of_errors",
    });
    const parsed = AlertConfigValidationSchema.safeParse(values);
    expect(parsed.success).toBe(false);
    expect(parsed.error.issues.map((i) => i.message)).toContain(
      "Emails are required",
    );
  });

  it("keeps requiring emails for a saved alert that had email recipients", () => {
    const values = reopen({ notification_emails: ["oncall@example.test"] });
    values.notification.emails = [];
    expect(AlertConfigValidationSchema.safeParse(values).success).toBe(false);
  });
});
