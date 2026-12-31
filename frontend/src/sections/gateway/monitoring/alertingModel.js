import { enqueueSnackbar } from "notistack";

import {
  ALERT_CHANNEL_TYPE_OPTIONS,
  ALERT_METRIC_OPTIONS,
} from "../constants/alerting";
import { isMaskedSecret } from "../components/SecretField";
import { describeFilters } from "../notification-filters/filterModel";
import { EMPTY } from "../utils/formatters";

// Alert rules and channels as the gateway reads them. Two writers store two
// shapes (Settings > Alerting saves arrays; older configs keyed objects by
// name), so both are read. A rule's severity is pushed and the gateway sends
// it with every alert. A channel's `severity_filter` is a console-only key
// that config_push drops before the gateway sees it, so nothing here shows
// it. `enabled: false` keeps an entry out of the push.

function entries(config, keys) {
  const alerting = config?.alerting || config?.alerts || {};
  const raw = keys.map((k) => alerting[k]).find((v) => v != null) || [];
  if (Array.isArray(raw)) return raw;
  if (typeof raw === "object") {
    return Object.entries(raw).map(([name, cfg]) => ({
      name,
      ...(typeof cfg === "object" ? cfg : {}),
    }));
  }
  return [];
}

export const extractAlertRules = (config) =>
  entries(config, ["rules", "alert_rules"]);

export const extractChannels = (config) =>
  entries(config, ["channels", "notification_channels"]);

export const isOn = (entry) => entry?.enabled !== false;

const metricLabel = (metric) =>
  ALERT_METRIC_OPTIONS.find((m) => m.value === metric)?.label ||
  metric ||
  EMPTY;

export const channelTypeLabel = (type) =>
  ALERT_CHANNEL_TYPE_OPTIONS.find((t) => t.value === type)?.label ||
  type ||
  EMPTY;

/** "Error Count >= 5 over 5m", then the requests it counts when filtered:
 * "· application checkout · Status 5xx". */
export function describeRule(rule, keyLabel) {
  const parts = [
    metricLabel(rule?.metric),
    rule?.condition || ">",
    rule?.threshold ?? EMPTY,
  ];
  const text = parts.join(" ");
  const when = rule?.window ? `${text} over ${rule.window}` : text;
  const filtered = describeFilters(rule?.filters, keyLabel);
  return filtered ? `${when} · ${filtered}` : when;
}

/**
 * Scheme and host only: a webhook URL can carry its secret in the path. A
 * URL stored as a credential reads back as a mask: it says it is stored,
 * never shows the mask.
 */
export function maskUrl(url) {
  if (!url) return EMPTY;
  if (isMaskedSecret(url)) return "Stored, hidden";
  try {
    const u = new URL(url);
    return `${u.protocol}//${u.host}/…`;
  } catch {
    return "(hidden)";
  }
}

// The sentinel an org-config read puts where a credential was. A channel's
// header value reads back as the bare sentinel and its URL keeps scheme and
// host with the secret part replaced in place
// (agentcc/services/org_config_secrets.py), so a value holds a stored secret
// when it is a SecretField mask or contains the sentinel. Sent back
// unchanged, it keeps the stored value.
const STORED_SECRET_SENTINEL = "__encrypted__";

export const holdsStoredSecret = (value) =>
  typeof value === "string" &&
  (isMaskedSecret(value) || value.includes(STORED_SECRET_SENTINEL));

// The API names a channel's address by its place in the stored settings
// ("alerting.channels[0].url must be an https URL"), or by its name in a map.
// Every save checks all channels, so it can be another one than the form's.
const CHANNEL_URL_PATH = /\balerting\.channels(?:\[(\d+)\]|\.(.+?))\.url\b/g;

// The message of a refused request: the API's own, else the request's. The
// address of the channel in the form (`names`) reads "The URL"; that of
// another of the stored `channels` says whose it is.
export function requestErrorMessage(
  error,
  fallback,
  { channels = [], names = [] } = {},
) {
  const text = [error?.result, error?.message].find(
    (value) => typeof value === "string" && value,
  );
  if (!text) return fallback;
  return text.replace(CHANNEL_URL_PATH, (_path, index, key) => {
    const name = key ?? channels[Number(index)]?.name;
    return name && !names.includes(name)
      ? `The URL of channel "${name}"`
      : "The URL";
  });
}

/**
 * Report an alerting save honestly: Django answers 200 with
 * gateway_synced:false when the push to the gateway failed, which is
 * a warning, never a success.
 */
export function reportAlertingSaved(result, successMessage) {
  if (result?.gateway_synced === false) {
    enqueueSnackbar(
      result.gateway_warning ||
        "Saved, but the gateway did not take the change yet.",
      { variant: "warning" },
    );
    return;
  }
  enqueueSnackbar(successMessage, { variant: "success" });
}
