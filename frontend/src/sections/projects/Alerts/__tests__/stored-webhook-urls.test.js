import { describe, expect, it } from "vitest";
import { allowStoredWebhooks, notificationPayload } from "../common";
import {
  AlertConfigValidationSchema,
  getDefaultAlertConfigValues,
} from "../components/validation";

// A read of a saved alert says a URL is set, never the URL itself.
const savedWebhook = {
  name: "Checkout errors",
  metric_type: "count_of_errors",
  webhook_configured: true,
  slack_webhook_configured: false,
};
const savedSlack = {
  name: "Checkout errors",
  metric_type: "count_of_errors",
  webhook_configured: false,
  slack_webhook_configured: true,
  slack_notes: "#oncall",
};

const urlErrorsOf = (values) => {
  const result = AlertConfigValidationSchema.safeParse(values);
  return result.success
    ? []
    : result.error.issues
        .map((issue) => issue.message)
        .filter((message) => message.includes("URL"));
};

describe("an alert with a saved webhook URL", () => {
  it("opens on its saved method with an empty field", () => {
    const values = getDefaultAlertConfigValues(savedWebhook);

    expect(values.notification.method).toBe("webhook");
    expect(values.notification.webhook).toEqual({ url: "", configured: true });
    expect(getDefaultAlertConfigValues(savedSlack).notification.method).toBe(
      "slack",
    );
  });

  it("saves an edit that leaves the field empty, keeping the saved URL", () => {
    const values = allowStoredWebhooks(
      getDefaultAlertConfigValues(savedWebhook),
      true,
    );

    expect(urlErrorsOf(values)).toEqual([]);
    const payload = notificationPayload(
      values.notification,
      values.notification,
      true,
    );
    expect(payload).not.toHaveProperty("webhook_url");
    expect(payload.slack_webhook_url).toBe("");
  });

  it("sends a URL the editor typed", () => {
    const values = getDefaultAlertConfigValues(savedWebhook);
    const edited = {
      ...values.notification,
      webhook: { url: "https://hooks.example/new", configured: true },
    };

    const payload = notificationPayload(edited, values.notification, true);

    expect(payload.webhook_url).toBe("https://hooks.example/new");
  });

  it("keeps a saved Slack URL on an edit, with its notes", () => {
    const values = getDefaultAlertConfigValues(savedSlack);

    const payload = notificationPayload(
      values.notification,
      values.notification,
      true,
    );

    expect(payload).not.toHaveProperty("slack_webhook_url");
    expect(payload.slack_notes).toBe("#oncall");
    expect(payload.webhook_url).toBe("");
  });

  it("needs the URL again when duplicated", () => {
    const values = allowStoredWebhooks(
      getDefaultAlertConfigValues(savedWebhook),
      false,
    );

    expect(values.notification.webhook.configured).toBe(false);
    expect(urlErrorsOf(values)).toContain("Webhook URL is required");
    const payload = notificationPayload(values.notification, undefined, false);
    expect(payload.webhook_url).toBe("");
  });

  it("clears the saved URL when the alert moves to email", () => {
    const values = getDefaultAlertConfigValues(savedWebhook);
    const moved = {
      ...values.notification,
      method: "email",
      emails: ["oncall@example.com"],
    };

    const payload = notificationPayload(moved, values.notification, true);

    expect(payload.webhook_url).toBe("");
    expect(payload.slack_webhook_url).toBe("");
  });
});
