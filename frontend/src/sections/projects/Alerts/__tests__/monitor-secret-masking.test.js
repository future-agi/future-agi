import { describe, expect, it } from "vitest";
import { normalizeAlertDetail } from "../common";
import {
  AlertConfigValidationSchema,
  getDefaultAlertConfigValues,
} from "../components/validation";
import { buildNotificationPayload } from "../useCreateAlertMutation";

const channels = [
  [
    "slack",
    "slack_configured",
    "slack_webhook_url",
    "webhookUrl",
    "https://hooks.example.test/new",
  ],
  [
    "webhook",
    "webhook_configured",
    "webhook_url",
    "url",
    "https://receiver.example.test/new",
  ],
  [
    "pagerduty",
    "pagerduty_configured",
    "pagerduty_routing_key",
    "routingKey",
    "replacement-key",
  ],
];
const saved = (flag) =>
  getDefaultAlertConfigValues(
    normalizeAlertDetail({
      id: "alert-1",
      name: "Alert",
      metric_type: "count_of_errors",
      [flag]: true,
    }),
  );

describe("write-only alert delivery credentials", () => {
  it.each(channels)(
    "hydrates %s from its flag and omits the untouched credential",
    (method, flag, secret, input) => {
      const values = saved(flag);
      expect(values.notification.method).toBe(method);
      expect(values.notification[method][input]).toBe("");
      expect(values.notification[method].configured).toBe(true);
      const parsed = AlertConfigValidationSchema.parse(values);
      const payload = buildNotificationPayload(parsed.notification, {
        saved: true,
      });
      for (const [, , field] of channels)
        expect(payload).not.toHaveProperty(field);
    },
  );

  it.each(channels)(
    "clears %s only by an explicit clear and replaces with new input",
    (method, flag, secret, input, replacement) => {
      const values = saved(flag);
      values.notification[method].clear = true;
      const parsed = AlertConfigValidationSchema.parse(values);
      expect(
        buildNotificationPayload(parsed.notification, { saved: true })[secret],
      ).toBe("");
      values.notification[method][input] = replacement;
      expect(
        buildNotificationPayload(values.notification, { saved: true })[secret],
      ).toBe(replacement);
    },
  );

  it.each(channels)(
    "clears the saved %s channel when switching to email but not when switching back",
    (method, flag, secret) => {
      const values = saved(flag);
      values.notification.method = "email";
      values.notification.emails = ["oncall@example.test"];
      expect(
        buildNotificationPayload(values.notification, { saved: true })[secret],
      ).toBe("");
      values.notification.method = method;
      expect(
        buildNotificationPayload(values.notification, { saved: true }),
      ).not.toHaveProperty(secret);
    },
  );

  it("preserves all untouched destinations on a legacy multi-channel alert", () => {
    const values = getDefaultAlertConfigValues({
      slack_configured: true,
      webhook_configured: true,
      pagerduty_configured: true,
    });
    const payload = buildNotificationPayload(values.notification, {
      saved: true,
    });
    for (const [, , field] of channels)
      expect(payload).not.toHaveProperty(field);
  });

  it("does not hydrate plaintext even if a stale response contains it", () => {
    const values = getDefaultAlertConfigValues({
      slack_configured: true,
      slack_webhook_url: "https://example.test/old-secret",
    });
    expect(values.notification.slack.webhookUrl).toBe("");
  });
});
