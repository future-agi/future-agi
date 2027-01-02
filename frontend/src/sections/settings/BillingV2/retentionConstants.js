import { endpoints } from "src/utils/axios";
import { isRealBackend } from "src/sections/develop/realBackendCaps";
import { formatUsdCents } from "src/sections/common/format/money";

// Pending OpenAPI paths for endpoints whose backends land in ee#319, ee#320,
// and the custom-billing slice. Once registered via apiPath(...) in
// src/utils/axios.js (under endpoints.settings.v2.*), getBillingV2Endpoint
// resolves those keys directly without component changes.
const PENDING_BILLING_V2_PATHS = Object.freeze({
  retention: "/usage/v2/retention/",
  retentionPreview: "/usage/v2/retention/preview/",
  retentionUpdate: "/usage/v2/retention/update/",
  customBilling: "/usage/custom-billing/",
  planPreview: "/usage/v2/plan/preview/",
  addonPreview: "/usage/v2/addon/preview/",
  autoReload: "/usage/v2/auto-reload/",
  spendLimit: "/usage/v2/spend-limit/",
});

export function getBillingV2Endpoint(key) {
  return (
    endpoints?.settings?.v2?.[key] || PENDING_BILLING_V2_PATHS[key] || null
  );
}

export const PLAN_INCLUDED_DAYS = Object.freeze({
  developer: 14,
  team: 30,
  business: 90,
  enterprise: 365,
});

export const PLAN_ALLOWED_WINDOWS = Object.freeze({
  developer: Object.freeze([14]),
  team: Object.freeze([30, 90]),
  business: Object.freeze([90, 180, 365]),
  enterprise: Object.freeze([90, 180, 365, 730]),
});

export const PLAN_UPGRADE_WINDOW_HINTS = Object.freeze({
  team: Object.freeze([
    Object.freeze({ days: 180, label: "180d", hint: "Business" }),
    Object.freeze({ days: 365, label: "365d", hint: "Business" }),
  ]),
});

export const PLAN_LABELS = Object.freeze({
  developer: "Developer",
  team: "Team",
  business: "Business",
  enterprise: "Enterprise",
});

export const DEFAULT_RETENTION_ROWS = Object.freeze([
  Object.freeze({ data_type: "traces", label: "Traces & spans" }),
  Object.freeze({ data_type: "gateway_logs", label: "Gateway logs" }),
  Object.freeze({ data_type: "eval_results", label: "Eval results" }),
  Object.freeze({
    data_type: "simulation_recordings",
    label: "Simulation recordings",
  }),
]);

export const RETENTION_ROW_LABELS = Object.freeze({
  traces: "Traces & spans",
  gateway_logs: "Gateway logs",
  eval_results: "Eval results",
  sim_recordings: "Simulation recordings",
  simulation_recordings: "Simulation recordings",
});

export const DEFAULT_GATEWAY_LOG_STORAGE_OPTIONS = Object.freeze([
  Object.freeze({
    key: "off",
    aliases: Object.freeze(["off"]),
    label: "Off",
    usdPerGb: 0,
    rateLabel: "$0",
    description:
      "Requests and responses are not stored, only usage counters. Webhooks and email alerts you set up still send request details, without prompts or answers.",
  }),
  Object.freeze({
    key: "raw_050",
    aliases: Object.freeze(["raw_050", "raw"]),
    label: "Raw gateway logs",
    usdPerGb: 0.5,
    rateLabel: "$0.50/GB",
    description:
      "Request and response payloads kept for your selected retention window.",
  }),
  Object.freeze({
    key: "observe_100",
    aliases: Object.freeze(["observe_100", "indexed"]),
    label: "Full Observe traces",
    usdPerGb: 1.0,
    rateLabel: "$1.00/GB",
    // Only who has this mode sees it, and it does nothing more yet.
    description:
      "Stores the same as Raw gateway logs at the moment. Requests are not in Observe yet.",
  }),
]);

// Stores the same as "Raw gateway logs" until its requests reach Observe. Who has
// it keeps it, and the server refuses it as a new choice.
const LOG_MODES_NOT_OFFERED = new Set(["observe_100"]);

/** The options somebody can choose. The mode that is saved is always among them. */
export function offeredLogStorageOptions(options, savedMode) {
  return options.filter(
    ({ key }) => key === savedMode || !LOG_MODES_NOT_OFFERED.has(key),
  );
}

/** Whether a change away from the saved mode is for good, as nobody can choose it. */
export const leavesLogModeForGood = (savedMode, nextMode) =>
  LOG_MODES_NOT_OFFERED.has(savedMode) && nextMode !== savedMode;

const LOG_MODE_METADATA_BY_KEY = Object.freeze(
  Object.fromEntries(
    DEFAULT_GATEWAY_LOG_STORAGE_OPTIONS.map((opt) => [opt.key, opt]),
  ),
);

export function canonicalDataType(dataType) {
  return dataType === "sim_recordings" ? "simulation_recordings" : dataType;
}

export function normalizeLogStorageMode(mode) {
  if (!mode) return "off";
  const found = DEFAULT_GATEWAY_LOG_STORAGE_OPTIONS.find(
    (opt) => opt.key === mode || opt.aliases.includes(mode),
  );
  return found ? found.key : String(mode);
}

function formatModeRateLabel(usdPerGb, fallbackRateLabel) {
  if (usdPerGb == null || usdPerGb === "") return fallbackRateLabel || "$0";
  const n = Number(usdPerGb);
  if (!Number.isFinite(n)) return fallbackRateLabel || "$0";
  if (n === 0) return "$0";
  return `${formatUsdCents(usdPerGb, { grouping: true })}/GB`;
}

/**
 * Builds gateway log storage options from the server-returned
 * `gateway_log_storage_modes` list when present, preserving server labels and
 * rates. Falls back to the default option set only when the server omits it.
 */
export function resolveGatewayLogStorageOptions(serverModes) {
  if (!Array.isArray(serverModes) || serverModes.length === 0) {
    return DEFAULT_GATEWAY_LOG_STORAGE_OPTIONS;
  }
  const resolved = [];
  for (const entry of serverModes) {
    if (typeof entry === "string") {
      const key = normalizeLogStorageMode(entry);
      const fallback = LOG_MODE_METADATA_BY_KEY[key];
      resolved.push(
        fallback || {
          key,
          aliases: [key],
          label: key,
          usdPerGb: null,
          rateLabel: "",
          description: "",
        },
      );
      continue;
    }
    if (!entry || typeof entry !== "object") continue;
    const rawKey = entry.key ?? entry.mode;
    if (!rawKey) continue;
    const key = normalizeLogStorageMode(rawKey);
    const fallback = LOG_MODE_METADATA_BY_KEY[key];
    const usdPerGb =
      entry.usd_per_gb !== undefined ? entry.usd_per_gb : fallback?.usdPerGb;
    resolved.push({
      key,
      aliases: fallback?.aliases || [key],
      label: entry.display_name || entry.label || fallback?.label || key,
      usdPerGb,
      rateLabel: formatModeRateLabel(usdPerGb, fallback?.rateLabel),
      description: entry.description || fallback?.description || "",
    });
  }
  return resolved.length > 0 ? resolved : DEFAULT_GATEWAY_LOG_STORAGE_OPTIONS;
}

export function getHttpStatus(error) {
  // The shared axios interceptor rejects with ``{...body, statusCode}``; a raw
  // Axios error carries ``response.status``. API bodies often include a
  // boolean ``status`` envelope flag, so only numeric values count.
  for (const value of [
    error?.statusCode,
    error?.response?.status,
    error?.status,
  ]) {
    if (typeof value === "number") return value;
  }
  return null;
}

export function hasBillingV2DetailsWriteSupport() {
  return !isRealBackend() || Boolean(endpoints?.settings?.v2?.spendLimit);
}
