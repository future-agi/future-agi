import { useMutation } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import axios, { endpoints } from "src/utils/axios";
import { Events, PropertyName, trackEvent } from "src/utils/Mixpanel";

// Fields sent with the alert saved event: the alert's kind, frequency and
// notification channel. Webhook URLs, notes, names and filters are not part
// of the event.
export const alertEventFields = (variables = {}, metricType) => {
  const fields = {
    metricType,
    thresholdType: variables?.threshold_type,
    metric_type: variables?.metric_type,
    alert_frequency: variables?.alert_frequency,
    threshold_operator: variables?.threshold_operator,
    notification_method: variables?.slack_webhook_url
      ? "slack"
      : variables?.webhook_url
        ? "webhook"
        : "email",
    notification_email_count: Array.isArray(variables?.notification_emails)
      ? variables.notification_emails.length
      : 0,
  };
  return Object.fromEntries(
    Object.entries(fields).filter(([, value]) => value !== undefined),
  );
};

const SERVER_TO_FORM_FIELD = Object.freeze({
  name: "name",
  metric_type: "metric_type",
  metric: "metric",
  alert_frequency: "alert_frequency",
  threshold_type: "threshold_type",
  threshold_operator: "threshold_operator",
  warning_threshold_value: "warning_threshold_value",
  critical_threshold_value: "critical_threshold_value",
  threshold_metric_value: "threshold_metric_value",
  auto_threshold_time_window: "auto_threshold_time_window",
  notification_emails: "notification.emails",
  slack_webhook_url: "notification.slack.webhookUrl",
  webhook_url: "notification.webhook.url",
});

function formatErrorValue(value) {
  if (typeof value === "string") return value;
  if (Array.isArray(value)) {
    return value
      .map((item) => (typeof item === "string" ? item : item?.message || String(item)))
      .filter(Boolean)
      .join(" ");
  }
  if (value && typeof value === "object") {
    return Object.values(value).map(formatErrorValue).filter(Boolean).join(" ");
  }
  return "";
}

/**
 * Map a 400 DRF serializer.errors response to react-hook-form field errors via
 * `setError`, and surface any non-field or non-400 server error in a persistent
 * in-form banner via `setServerError`.
 */
export const applyAlertServerError = (
  error,
  { setError, setServerError } = {},
) => {
  const status = error?.statusCode ?? error?.response?.status ?? null;
  const payload = error?.response?.data ?? error;

  const candidateErrorObj =
    (payload &&
      typeof payload === "object" &&
      !Array.isArray(payload) &&
      (typeof payload.errors === "object" && payload.errors !== null
        ? payload.errors
        : typeof payload.result === "object" &&
            payload.result !== null &&
            !Array.isArray(payload.result)
          ? payload.result
          : typeof payload.message === "object" &&
              payload.message !== null &&
              !Array.isArray(payload.message)
            ? payload.message
            : payload)) ||
    null;

  const bannerMessages = [];
  let mappedAnyField = false;

  if (status === 400 && candidateErrorObj) {
    for (const [key, rawVal] of Object.entries(candidateErrorObj)) {
      if (["status", "statusCode", "transportCode", "code"].includes(key)) {
        continue;
      }
      const message = formatErrorValue(rawVal);
      if (!message) continue;

      const formField = SERVER_TO_FORM_FIELD[key];
      if (formField && typeof setError === "function") {
        setError(formField, { type: "server", message });
        mappedAnyField = true;
      } else {
        bannerMessages.push(message);
      }
    }
  }

  if (bannerMessages.length > 0) {
    if (typeof setServerError === "function") {
      setServerError(bannerMessages.join(" "));
    }
    return;
  }

  if (!mappedAnyField) {
    const fallback =
      (typeof payload?.message === "string" && payload.message) ||
      (typeof payload?.detail === "string" && payload.detail) ||
      (typeof payload?.result === "string" && payload.result) ||
      (typeof error?.message === "string" && error.message) ||
      "Failed to save alert. Please try again.";
    if (typeof setServerError === "function") {
      setServerError(fallback);
    }
  } else if (typeof setServerError === "function") {
    setServerError(null);
  }
};

export const useCreateAlertMutation = ({
  metricType,
  onSuccessCallback,
  onErrorCallback,
  reset,
  handleClose,
}) => {
  return useMutation({
    mutationFn: (data) => axios.post(endpoints.project.createMonitor, data),

    onSuccess: (data, variables) => {
      enqueueSnackbar("Alert created successfully", { variant: "success" });

      trackEvent(Events.createAlertConfirmed, {
        [PropertyName.formFields]: alertEventFields(variables, metricType),
      });

      if (typeof handleClose === "function") handleClose();
      if (typeof reset === "function") reset();

      if (typeof onSuccessCallback === "function") {
        onSuccessCallback(data, variables);
      }
    },

    onError: (error, variables) => {
      if (typeof onErrorCallback === "function") {
        onErrorCallback(error, variables);
      }
    },
  });
};
