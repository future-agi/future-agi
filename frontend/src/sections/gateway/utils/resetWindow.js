// Usage windows, limits and reset times, worded the same for connected
// accounts, API keys and budgets.

function toMs(value) {
  if (value == null || value === "") return null;
  let ms;
  if (typeof value === "number") ms = value > 1e12 ? value : value * 1000;
  else ms = Date.parse(String(value));
  return Number.isFinite(ms) ? ms : null;
}

const pair = (big, bigUnit, small, smallUnit) =>
  small > 0
    ? `Resets in ${big}${bigUnit} ${small}${smallUnit}`
    : `Resets in ${big}${bigUnit}`;

/** "Resets in 3h 12m" for an ISO time or epoch; null when it is unknown. */
export function formatResetCountdown(isoOrEpoch, nowMs = Date.now()) {
  const targetMs = toMs(isoOrEpoch);
  if (targetMs === null) return null;
  const seconds = Math.max(0, Math.ceil((targetMs - nowMs) / 1000));
  if (seconds === 0) return "Resetting now";
  if (seconds < 60) return `Resets in ${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return pair(minutes, "m", seconds % 60, "s");
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return pair(hours, "h", minutes % 60, "m");
  return pair(Math.floor(hours / 24), "d", hours % 24, "h");
}

/** The reset time in the viewer's own zone; null when it is unknown. */
export function formatAbsoluteReset(isoOrEpoch) {
  const ms = toMs(isoOrEpoch);
  if (ms === null) return null;
  return new Date(ms).toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    timeZoneName: "short",
  });
}

/**
 * When a budget period starts again, as the gateway counts it (internal/budget
 * PeriodStart): the next day, Monday or 1st at 00:00 UTC. null for a total,
 * which never resets.
 */
export function nextUtcPeriodResetIso(period, nowMs = Date.now()) {
  const now = new Date(nowMs);
  const year = now.getUTCFullYear();
  const month = now.getUTCMonth();
  const day = now.getUTCDate();
  switch (String(period || "").toLowerCase()) {
    case "daily":
      return new Date(Date.UTC(year, month, day + 1)).toISOString();
    case "weekly": {
      const weekday = now.getUTCDay(); // 0 is Sunday
      const untilMonday = weekday === 0 ? 1 : 8 - weekday;
      return new Date(Date.UTC(year, month, day + untilMonday)).toISOString();
    }
    case "monthly":
      return new Date(Date.UTC(year, month + 1, 1)).toISOString();
    default:
      return null;
  }
}

const LIMITED_WINDOW_STATUSES = new Set([
  "limited",
  "rate_limited",
  "rejected",
  "exceeded",
]);

export function isLimitedWindowStatus(status) {
  return LIMITED_WINDOW_STATUSES.has(
    String(status || "")
      .trim()
      .toLowerCase(),
  );
}

/** The bar colour of a usage window. */
export function windowTone({ usedPct, status }) {
  if (usedPct >= 90 || isLimitedWindowStatus(status)) return "error";
  return usedPct >= 70 ? "warning" : "success";
}

const clampPct = (value) =>
  Math.max(0, Math.min(100, Math.round(Number(value) || 0)));

const WINDOW_LABELS = { primary: "Primary", secondary: "Secondary" };

function toWindow(raw, id, fallbackLabel) {
  return {
    id,
    label:
      raw.label ||
      WINDOW_LABELS[raw.name] ||
      raw.name ||
      raw.id ||
      fallbackLabel,
    usedPct: clampPct(raw.used_pct ?? raw.utilization_pct),
    // The gateway's windows carry reset_at; the older pair carries resets_at.
    resetsAt: raw.resets_at ?? raw.reset_at ?? null,
    status: raw.status || "allowed",
  };
}

const isObject = (value) =>
  value !== null && typeof value === "object" && !Array.isArray(value);

/**
 * The rolling subscription windows of an account's quota: `windows`, else the
 * primary_window / secondary_window pair. Callers read only the shape built
 * here, never the wire fields.
 */
export function extractQuotaWindows(quota) {
  if (!isObject(quota)) return [];
  if (Array.isArray(quota.windows) && quota.windows.length > 0) {
    return quota.windows
      .filter(isObject)
      .map((raw, index) =>
        toWindow(raw, raw.name || raw.id || `window-${index}`, "Window"),
      );
  }
  return [
    ["primary_window", "5h"],
    ["secondary_window", "7d"],
  ]
    .filter(([key]) => isObject(quota[key]))
    .map(([key, label]) => toWindow(quota[key], key, label));
}
