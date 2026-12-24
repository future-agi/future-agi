import { useMutation, useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import axios, { endpoints } from "src/utils/axios";
import { Events, PropertyName, trackEvent } from "src/utils/Mixpanel";

// Saved credentials stay on the server unless replaced or explicitly cleared.
export const buildNotificationPayload = (
  notification = {},
  { saved = false } = {},
) => {
  const { method, slack, webhook, pagerduty, dynatrace } = notification;
  const savedMethod = dynatrace?.configured
    ? "dynatrace"
    : pagerduty?.configured
      ? "pagerduty"
      : webhook?.configured
        ? "webhook"
        : slack?.configured
          ? "slack"
          : "email";
  const payload = {
    notification_emails: method === "email" ? notification.emails ?? [] : [],
    slack_notes: method === "slack" ? slack?.notes ?? "" : "",
    dynatrace_environment_url:
      method === "dynatrace" ? dynatrace?.environmentUrl ?? "" : "",
    // An empty edit keeps the stored token; switching channels clears it.
    ...(method !== "dynatrace"
      ? { dynatrace_api_token: "" }
      : dynatrace?.apiToken
        ? { dynatrace_api_token: dynatrace.apiToken }
        : {}),
  };
  for (const [channel, field, value] of [
    ["slack", "slack_webhook_url", slack?.webhookUrl],
    ["webhook", "webhook_url", webhook?.url],
    ["pagerduty", "pagerduty_routing_key", pagerduty?.routingKey],
  ]) {
    const state = notification[channel];
    if (method === channel && value) payload[field] = value;
    else if (
      state?.clear ||
      (method !== savedMethod && method !== channel && state?.configured)
    ) {
      // Choosing another channel explicitly disables the saved destination.
      payload[field] = "";
    } else if (!saved) payload[field] = "";
    // An untouched blank field on edit (or server-side copy) keeps its secret.
  }
  return payload;
};

// Fields sent with the alert saved event: the alert's kind, frequency and
// notification channel. Webhook URLs, notes, names and filters are not part
// of the event.
export const alertEventFields = (
  variables = {},
  metricType,
  notificationMethod,
) => {
  const fields = {
    metricType,
    thresholdType: variables?.threshold_type,
    metric_type: variables?.metric_type,
    alert_frequency: variables?.alert_frequency,
    threshold_operator: variables?.threshold_operator,
    notification_method:
      notificationMethod ??
      (variables?.dynatrace_environment_url
        ? "dynatrace"
        : variables?.pagerduty_configured || variables?.pagerduty_routing_key
          ? "pagerduty"
          : variables?.webhook_configured || variables?.webhook_url
            ? "webhook"
            : variables?.slack_configured || variables?.slack_webhook_url
              ? "slack"
              : "email"),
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
  pagerduty_routing_key: "notification.pagerduty.routingKey",
  dynatrace_environment_url: "notification.dynatrace.environmentUrl",
  dynatrace_api_token: "notification.dynatrace.apiToken",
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
  reset: _reset,
  handleClose,
  duplicateId,
  notificationMethod,
}) => {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (data) => {
      if (!duplicateId)
        return axios.post(endpoints.project.createMonitor, data);
      // Validate and create once. A fresh definition uses the current rule,
      // matching the duplicate preview; omitted secrets come from the source.
      return axios.post(endpoints.project.duplicateMonitorList(), {
        id: duplicateId,
        name: data.name,
        definition: data,
      });
    },

    onSuccess: async (data, variables) => {
      trackEvent(Events.createAlertConfirmed, {
        [PropertyName.formFields]: alertEventFields(
          variables,
          metricType,
          notificationMethod,
        ),
      });

      if (typeof handleClose === "function") handleClose();
      // The form is not reset here: the drawer keeps it on screen while it
      // slides away, and it is discarded when the drawer unmounts.

      // Behind the empty state the list is not mounted, so its cached empty
      // page would come back first and hide the new alert again. Refetch every
      // alerts list, mounted or not, before the caller shows the list.
      await queryClient.invalidateQueries({
        queryKey: ["alerts-list"],
        refetchType: "all",
      });

      if (typeof onSuccessCallback === "function") {
        onSuccessCallback(data, variables);
      }

      // Confirm only once the list behind holds the new alert, so the toast
      // never sits over a stale "No alerts yet".
      enqueueSnackbar("Alert created successfully", { variant: "success" });
    },
    onError: (error, variables) => {
      if (typeof onErrorCallback === "function") {
        onErrorCallback(error, variables);
      }
    },
  });
};
