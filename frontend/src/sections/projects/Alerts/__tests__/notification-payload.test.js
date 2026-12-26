import { describe, expect, it } from "vitest";
import { notificationPayload } from "../common";

const email = (emails) => ({ method: "email", emails });

describe("notificationPayload", () => {
  it("leaves out unchanged recipients on an edit, so an unsubscribe sticks", () => {
    const loaded = email(["oncall@example.com", "lead@example.com"]);
    const payload = notificationPayload(
      email(["Lead@example.com", "oncall@example.com"]),
      loaded,
      true,
    );

    expect(payload).not.toHaveProperty("notification_emails");
    expect(payload.webhook_url).toBe("");
  });

  it("sends recipients the editor changed", () => {
    const payload = notificationPayload(
      email(["oncall@example.com", "new@example.com"]),
      email(["oncall@example.com"]),
      true,
    );

    expect(payload.notification_emails).toEqual([
      "oncall@example.com",
      "new@example.com",
    ]);
  });

  it("always sends recipients when creating an alert", () => {
    const payload = notificationPayload(
      email(["oncall@example.com"]),
      email(["oncall@example.com"]),
      false,
    );

    expect(payload.notification_emails).toEqual(["oncall@example.com"]);
  });

  it("clears recipients when the alert moves to Slack", () => {
    const payload = notificationPayload(
      { method: "slack", slack: { webhookUrl: "https://hooks.example" } },
      email(["oncall@example.com"]),
      true,
    );

    expect(payload.notification_emails).toEqual([]);
    expect(payload.slack_webhook_url).toBe("https://hooks.example");
  });

  it("clears recipients and keeps the webhook when the alert moves to a webhook", () => {
    const payload = notificationPayload(
      { method: "webhook", webhook: { url: "https://hooks.example/alerts" } },
      email(["oncall@example.com"]),
      true,
    );

    expect(payload.notification_emails).toEqual([]);
    expect(payload.webhook_url).toBe("https://hooks.example/alerts");
    expect(payload.slack_webhook_url).toBe("");
  });

  // An alert made through the API can send to several places; the form opens
  // one of them.
  const slack = { webhookUrl: "https://hooks.example/****abcd", notes: "" };
  const several = {
    emails: ["oncall@example.com"],
    slack,
    webhook: { url: "https://hooks.example/alerts" },
    pagerduty: { routingKey: "", configured: true },
    dynatrace: {
      environmentUrl: "https://abc12345.live.dynatrace.com",
      apiToken: "",
      configured: true,
    },
  };
  it.each([
    [
      "slack",
      { slack_webhook_url: "https://hooks.example/****abcd", slack_notes: "" },
    ],
    ["webhook", { webhook_url: "https://hooks.example/alerts" }],
    ["pagerduty", {}],
    [
      "dynatrace",
      { dynatrace_environment_url: "https://abc12345.live.dynatrace.com" },
    ],
  ])(
    "leaves the other destinations alone on an edit that keeps %s",
    (method, sent) => {
      const loaded = { ...several, method };
      expect(notificationPayload({ ...loaded }, loaded, true)).toEqual(sent);
    },
  );

  it("sends a new key of the kept channel and nothing about the others", () => {
    const loaded = { ...several, method: "pagerduty" };
    expect(
      notificationPayload(
        { ...loaded, pagerduty: { routingKey: "new-key", configured: true } },
        loaded,
        true,
      ),
    ).toEqual({ pagerduty_routing_key: "new-key" });
  });
});
