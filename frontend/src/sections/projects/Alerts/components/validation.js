import { z } from "zod";
import { v4 as uuidv4 } from "uuid";

export const criticalMustExceedWarning = (operator, thresholdType) =>
  thresholdType === "percentage_change" || operator === "greater_than";

const withoutTrailingSlash = (url) => (url ?? "").trim().replace(/\/+$/, "");

export const AlertConfigValidationSchema = z
  .object({
    name: z.string().min(1, {
      message: "Name is required",
    }),
    metric_type: z.string().min(1, "Metric is required"),
    metric: z.string().optional(),
    // Feedback score only: who gave the scores that count.
    score_source: z.string().optional(),
    alert_frequency: z.coerce.number().min(1, "Interval is required"),
    filters: z
      .array(
        z.object({
          id: z.string().optional(),
          propertyId: z.string().optional(),
          property: z.string().optional(),
          filterConfig: z
            .object({
              filterType: z.string().optional(),
              filterOp: z.any().optional(),
              filterValue: z.any().optional(),
            })
            .optional(),
        }),
      )
      .optional(),
    threshold_type: z.enum(
      ["static", "percentage_change", "anomaly_detection"],
      {
        error: "Select an alert type",
      },
    ),
    auto_threshold_time_window: z.union([z.string(), z.number()]).optional(),
    threshold_operator: z.enum(["greater_than", "less_than"], {
      message: "Select a critical threshold",
    }),
    threshold_metric_value: z.string().optional(),
    critical_threshold_value: z.preprocess(
      (val) =>
        val === "" || val === null || val === undefined
          ? undefined
          : Number(val),
      z
        .number({
          error: (iss) =>
            iss.input === undefined
              ? "Critical value is required"
              : "Critical value must be a number",
        })
        .optional(),
    ),
    warning_threshold_value: z.preprocess(
      (val) =>
        val === "" || val === null || val === undefined
          ? undefined
          : Number(val),
      z
        .number({
          error: (iss) =>
            iss.input === undefined
              ? "Warning value is required"
              : "Warning value must be a number",
        })
        .optional(),
    ),
    notification: z
      .object({
        method: z.enum(
          ["email", "slack", "webhook", "pagerduty", "dynatrace"],
          {
            error: "Select notification method",
          },
        ),
        emails: z
          .array(z.string().email("Invalid email address"))
          .max(5, "To add more email id's contact sales")
          .optional(),
        // Set by allowStoredNoEmails for an edit of an alert stored without
        // recipients.
        keepNoEmails: z.boolean().optional(),
        slack: z
          .object({
            webhookUrl: z.string().optional(),
            notes: z.string().optional(),
          })
          .optional(),
        webhook: z
          .object({
            url: z.string().optional(),
          })
          .optional(),
        // `configured`: the server holds a key or token for this alert, which
        // it never sends, so its field may stay empty.
        pagerduty: z
          .object({
            routingKey: z.string().optional(),
            configured: z.boolean().optional(),
          })
          .optional(),
        dynatrace: z
          .object({
            environmentUrl: z.string().optional(),
            savedEnvironmentUrl: z.string().optional(),
            apiToken: z.string().optional(),
            configured: z.boolean().optional(),
          })
          .optional(),
      })
      .superRefine((notif, ctx) => {
        const urlPattern = /^(https?:\/\/)[^\s/$.?#].[^\s]*$/i;

        if (
          notif.method === "pagerduty" &&
          !notif.pagerduty?.routingKey?.trim() &&
          !notif.pagerduty?.configured
        ) {
          ctx.addIssue({
            path: ["pagerduty", "routingKey"],
            code: "custom",
            message: "Integration key is required",
          });
        }

        if (notif.method === "dynatrace") {
          const url = notif.dynatrace?.environmentUrl?.trim() ?? "";
          if (!/^https:\/\/[^\s/$.?#].[^\s]*$/i.test(url)) {
            ctx.addIssue({
              path: ["dynatrace", "environmentUrl"],
              code: "custom",
              message: url
                ? "Enter an address that starts with https://"
                : "Environment URL is required",
            });
          }
          if (!notif.dynatrace?.apiToken?.trim()) {
            const sameAddress =
              withoutTrailingSlash(url) ===
              withoutTrailingSlash(notif.dynatrace?.savedEnvironmentUrl);
            if (!notif.dynatrace?.configured || !sameAddress) {
              ctx.addIssue({
                path: ["dynatrace", "apiToken"],
                code: "custom",
                message: notif.dynatrace?.configured
                  ? "Enter the API token again for the new address"
                  : "API token is required",
              });
            }
          }
        }

        if (notif.method === "email" && !notif.keepNoEmails) {
          if (!notif.emails || notif.emails.length === 0) {
            ctx.addIssue({
              path: ["emails"],
              code: "custom",
              message: "Emails are required",
            });
          }
        }

        if (notif.method === "slack") {
          if (!notif.slack || !notif.slack.webhookUrl) {
            ctx.addIssue({
              path: ["slack", "webhookUrl"],
              code: "custom",
              message: "Webhook URL is required",
            });
          } else if (!urlPattern.test(notif.slack.webhookUrl)) {
            ctx.addIssue({
              path: ["slack", "webhookUrl"],
              code: "custom",
              message: "Invalid Slack webhook URL",
            });
          }
        }

        if (notif.method === "webhook") {
          if (!notif.webhook || !notif.webhook.url) {
            ctx.addIssue({
              path: ["webhook", "url"],
              code: "custom",
              message: "Webhook URL is required",
            });
          } else if (!urlPattern.test(notif.webhook.url)) {
            ctx.addIssue({
              path: ["webhook", "url"],
              code: "custom",
              message: "Invalid webhook URL",
            });
          }
        }
      }),
  })
  .superRefine((data, ctx) => {
    const {
      warning_threshold_value,
      critical_threshold_value,
      threshold_operator,
      threshold_type,
      metric_type,
      metric,
    } = data;

    // `metric` is conditionally required, and the condition is inverted:
    // the backend requires it for evaluation_metrics ("Metric is required
    // for evaluation metrics.") and rejects it for every other metric type
    // ("Metric and threshold_metric_value are not allowed..."). The payload
    // builder already omits it for non-eval types, so only the required
    // half needs enforcing here — without it an eval alert submits with
    // metric:"" and fails server-side instead of inline.
    // See tracer/serializers/monitor.py::_validate_metric_type.
    if (metric_type === "evaluation_metrics" && !metric) {
      ctx.addIssue({
        path: ["metric"],
        code: "custom",
        message: "Metric is required for evaluation metrics",
      });
    }

    // A feedback score alert watches one label; its id is the metric.
    if (metric_type === "annotation_score" && !metric) {
      ctx.addIssue({
        path: ["metric"],
        code: "custom",
        message: "Choose a feedback label",
      });
    }

    // Threshold values are NOT required for anomaly_detection
    const needsThresholds = threshold_type !== "anomaly_detection";

    if (needsThresholds) {
      // Check presence
      if (critical_threshold_value === undefined) {
        ctx.addIssue({
          path: ["critical_threshold_value"],
          code: "custom",
          message: "Critical value is required",
        });
      }

      if (warning_threshold_value === undefined) {
        ctx.addIssue({
          path: ["warning_threshold_value"],
          code: "custom",
          message: "Warning value is required",
        });
      }

      // Logical comparison - Add validation errors to BOTH fields
      if (
        typeof warning_threshold_value === "number" &&
        typeof critical_threshold_value === "number" &&
        (threshold_operator === "greater_than" ||
          threshold_operator === "less_than")
      ) {
        const isPercentageChange = threshold_type === "percentage_change";
        if (criticalMustExceedWarning(threshold_operator, threshold_type)) {
          if (warning_threshold_value >= critical_threshold_value) {
            ctx.addIssue({
              path: ["warning_threshold_value"],
              code: "custom",
              message: isPercentageChange
                ? "Warning threshold must be less than critical threshold for percentage change: critical is the larger change."
                : "Warning threshold must be less than critical threshold for Above",
            });
            ctx.addIssue({
              path: ["critical_threshold_value"],
              code: "custom",
              message: isPercentageChange
                ? "Critical threshold must be greater than warning threshold for percentage change: critical is the larger change."
                : "Critical threshold must be greater than warning threshold for Above",
            });
          }
        } else if (warning_threshold_value <= critical_threshold_value) {
          ctx.addIssue({
            path: ["warning_threshold_value"],
            code: "custom",
            message:
              "Warning threshold must be greater than critical threshold for Below",
          });
          ctx.addIssue({
            path: ["critical_threshold_value"],
            code: "custom",
            message:
              "Critical threshold must be less than warning threshold for Below",
          });
        }
      }
    }

    // Time window required for percentage change
    if (
      threshold_type === "percentage_change" &&
      !data.auto_threshold_time_window
    ) {
      ctx.addIssue({
        path: ["auto_threshold_time_window"],
        code: "custom",
        message: "Compare percentage is required for percentage alerts",
      });
    }
  });

// The same blank-or-number rule the schema's threshold preprocessors apply on
// Save, for callers that read raw form values (Historical Preview): a blank
// level is not sent, a typed level is sent as a number.
const toThresholdNumber = (value) =>
  value === "" || value === null || value === undefined
    ? undefined
    : Number(value);

export function previewThresholdValues(values = {}) {
  return {
    ...values,
    critical_threshold_value: toThresholdNumber(
      values.critical_threshold_value,
    ),
    warning_threshold_value: toThresholdNumber(values.warning_threshold_value),
  };
}

export function transformFilterResponse(rawFilter) {
  if (!rawFilter) return [];

  const filters = [];

  // Observation types → multiple filters
  const observationTypes =
    rawFilter?.observationType || rawFilter?.observation_type;
  if (Array.isArray(observationTypes)) {
    observationTypes.forEach((type) => {
      filters.push({
        id: uuidv4(),
        propertyId: "",
        property: "observationType",
        filterConfig: {
          filterType: "text",
          filterOp: "equals",
          filterValue: type,
        },
      });
    });
  }

  const spanAttributeFilters =
    rawFilter?.spanAttributesFilters || rawFilter?.span_attributes_filters;
  if (Array.isArray(spanAttributeFilters)) {
    spanAttributeFilters.forEach((filter) => {
      const filterConfig = filter?.filterConfig || filter?.filter_config || {};
      filters.push({
        id: uuidv4(),
        propertyId: filter.columnId || filter.column_id,
        property: "attributes",
        filterConfig: {
          filterType: filterConfig.filterType || filterConfig.filter_type,
          filterOp: filterConfig.filterOp || filterConfig.filter_op,
          filterValue:
            "filterValue" in filterConfig
              ? filterConfig.filterValue
              : filterConfig.filter_value,
        },
      });
    });
  }

  return filters;
}

export const ALERT_CONFIG_DEFAULTS = Object.freeze({
  alert_frequency: 5,
  threshold_type: "static",
  auto_threshold_time_window: 5,
  threshold_operator: "greater_than",
  threshold_metric_value: "",
  critical_threshold_value: 400,
  warning_threshold_value: 300,
});

const readAlertField = (config, camelKey, snakeKey) =>
  config?.[camelKey] ?? config?.[snakeKey];

// A saved 0 is a value, not an absence, so validity beats truthiness here.
const numberOr = (value, fallback) => {
  const parsed =
    typeof value === "number"
      ? value
      : typeof value === "string" && value.trim() !== ""
        ? Number(value)
        : NaN;
  return Number.isFinite(parsed) ? parsed : fallback;
};

// Eval metrics compare on a 0-1 fraction, but only under a static threshold —
// percentage_change divides the same field by 100, so it wants a percent
// like a system metric does. Reusing one number across scales is exactly
// the TH-7789 bug (a value typed for one scale silently means something
// else once the field's scale changes), so callers should re-derive these
// on every metric_type/threshold_type change rather than leaving a stale
// value in place.
export function getThresholdValueDefaults(metricType, thresholdType) {
  if (metricType === "evaluation_metrics" && thresholdType === "static") {
    return { critical: 0.4, warning: 0.3 };
  }
  // A share of thumbs up or of one option, from 0 to 100.
  if (metricType === "annotation_score" && thresholdType === "static") {
    return { critical: 80, warning: 70 };
  }
  // Every other combination keeps the pre-existing placeholder rather than
  // going blank — the form validates on change and AlertSettingsForm
  // re-triggers these two fields after a mode switch, so an empty value
  // shows a red "required" error before the user has had a chance to type
  // anything. A wrong-but-present placeholder is less jarring than that,
  // even though it's still a guess for these modes.
  return {
    critical: ALERT_CONFIG_DEFAULTS.critical_threshold_value,
    warning: ALERT_CONFIG_DEFAULTS.warning_threshold_value,
  };
}

export function getDefaultAlertConfigValues(existingConfig = {}) {
  const webhookUrl = readAlertField(
    existingConfig,
    "webhookUrl",
    "webhook_url",
  );
  const slackWebhookUrl = readAlertField(
    existingConfig,
    "slackWebhookUrl",
    "slack_webhook_url",
  );
  const notificationEmails = readAlertField(
    existingConfig,
    "notificationEmails",
    "notification_emails",
  );
  const pagerdutyConfigured = Boolean(
    readAlertField(
      existingConfig,
      "pagerdutyConfigured",
      "pagerduty_configured",
    ),
  );
  const dynatraceUrl =
    readAlertField(
      existingConfig,
      "dynatraceEnvironmentUrl",
      "dynatrace_environment_url",
    ) || "";
  const dynatraceConfigured = Boolean(
    readAlertField(
      existingConfig,
      "dynatraceConfigured",
      "dynatrace_configured",
    ),
  );
  const method = webhookUrl
    ? "webhook"
    : slackWebhookUrl
      ? "slack"
      : pagerdutyConfigured
        ? "pagerduty"
        : dynatraceUrl || dynatraceConfigured
          ? "dynatrace"
          : "email";
  const metricType =
    readAlertField(existingConfig, "metricType", "metric_type") || "";
  const thresholdType =
    readAlertField(existingConfig, "thresholdType", "threshold_type") ||
    ALERT_CONFIG_DEFAULTS.threshold_type;
  // metricType often arrives pre-selected here (e.g. from the "Select Alert
  // Type" step, before AlertSettingsForm even mounts), so the threshold
  // fields must start on the right scale from the first render — the
  // onChange-time re-derivation in AlertSettingsForm never fires for a
  // value that was never "changed" from the user's perspective.
  const scaleDefaults = getThresholdValueDefaults(metricType, thresholdType);

  return {
    name: existingConfig?.name || "",
    metric_type: metricType,
    metric: existingConfig?.metric || "",
    score_source:
      readAlertField(existingConfig?.filters, "scoreSource", "score_source") ||
      "all",
    alert_frequency: numberOr(
      readAlertField(existingConfig, "alertFrequency", "alert_frequency"),
      ALERT_CONFIG_DEFAULTS.alert_frequency,
    ),
    filters: transformFilterResponse(existingConfig?.filters),
    threshold_type: thresholdType,
    auto_threshold_time_window: numberOr(
      readAlertField(
        existingConfig,
        "autoThresholdTimeWindow",
        "auto_threshold_time_window",
      ),
      ALERT_CONFIG_DEFAULTS.auto_threshold_time_window,
    ),
    threshold_operator:
      readAlertField(
        existingConfig,
        "thresholdOperator",
        "threshold_operator",
      ) || ALERT_CONFIG_DEFAULTS.threshold_operator,
    threshold_metric_value:
      readAlertField(
        existingConfig,
        "thresholdMetricValue",
        "threshold_metric_value",
      ) ?? ALERT_CONFIG_DEFAULTS.threshold_metric_value,
    critical_threshold_value: numberOr(
      readAlertField(
        existingConfig,
        "criticalThresholdValue",
        "critical_threshold_value",
      ),
      scaleDefaults.critical,
    ),
    warning_threshold_value: numberOr(
      readAlertField(
        existingConfig,
        "warningThresholdValue",
        "warning_threshold_value",
      ),
      scaleDefaults.warning,
    ),
    notification: {
      method,
      emails: notificationEmails || [],
      slack: {
        webhookUrl: slackWebhookUrl || "",
        notes:
          readAlertField(existingConfig, "slackNotes", "slack_notes") || "",
      },
      webhook: {
        url: webhookUrl || "",
      },
      pagerduty: { routingKey: "", configured: pagerdutyConfigured },
      dynatrace: {
        environmentUrl: dynatraceUrl,
        savedEnvironmentUrl: dynatraceUrl,
        apiToken: "",
        configured: dynatraceConfigured,
      },
    },
  };
}
