/** Shared usage, limit, and reset-window formatters for gateway surfaces. */
export function formatResetCountdown(isoOrEpoch, nowMs = Date.now()) {
  if (isoOrEpoch == null || isoOrEpoch === "") return null;
  const targetMs = typeof isoOrEpoch === "number" ? (isoOrEpoch > 1e12 ? isoOrEpoch : isoOrEpoch * 1000) : Date.parse(String(isoOrEpoch));
  if (!Number.isFinite(targetMs)) return null;
  const diffSec = Math.max(0, Math.ceil((targetMs - nowMs) / 1000));
  if (diffSec === 0) return "Resetting now";
  if (diffSec < 60) return `Resets in ${diffSec}s`;
  const mins = Math.floor(diffSec / 60);
  if (mins < 60) { const rem = diffSec % 60; return rem ? `Resets in ${mins}m ${rem}s` : `Resets in ${mins}m`; }
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) { const rem = mins % 60; return rem ? `Resets in ${hrs}h ${rem}m` : `Resets in ${hrs}h`; }
  const days = Math.floor(hrs / 24); const rem = hrs % 24;
  return rem ? `Resets in ${days}d ${rem}h` : `Resets in ${days}d`;
}

export function formatAbsoluteReset(isoOrEpoch) {
  if (isoOrEpoch == null || isoOrEpoch === "") return null;
  const ms = typeof isoOrEpoch === "number" ? (isoOrEpoch > 1e12 ? isoOrEpoch : isoOrEpoch * 1000) : Date.parse(String(isoOrEpoch));
  if (!Number.isFinite(ms)) return null;
  return new Date(ms).toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", timeZoneName: "short" });
}

export function nextUtcPeriodResetIso(period, nowMs = Date.now()) {
  const now = new Date(nowMs); const y = now.getUTCFullYear(); const m = now.getUTCMonth(); const d = now.getUTCDate();
  switch (String(period || "").toLowerCase()) {
    case "daily": return new Date(Date.UTC(y, m, d + 1)).toISOString();
    case "weekly": { const dow = now.getUTCDay(); return new Date(Date.UTC(y, m, d + (dow === 0 ? 1 : 8 - dow))).toISOString(); }
    case "monthly": return new Date(Date.UTC(y, m + 1, 1)).toISOString();
    default: return null;
  }
}

const LIMITED = new Set(["limited", "rate_limited", "rejected", "exceeded"]);
export function isLimitedWindowStatus(status) { return LIMITED.has(String(status || "").trim().toLowerCase()); }

export function extractQuotaWindows(quota) {
  if (!quota || typeof quota !== "object") return [];
  const source = Array.isArray(quota.windows) && quota.windows.length ? quota.windows.map((w, idx) => ({ w, fallback: `Window ${idx + 1}` })) : ["primary_window", "secondary_window"].map((key) => ({ w: quota[key], fallback: key === "primary_window" ? "5h window" : "7d window" })).filter(({ w }) => w && typeof w === "object");
  return source.filter(({ w }) => w && typeof w === "object").map(({ w, fallback }, idx) => ({
    id: w.name || w.id || w.label || `window-${idx}`, label: w.label || w.name || w.id || fallback,
    usedPct: Math.max(0, Math.min(100, Number(w.used_pct ?? w.utilization_pct ?? 0))),
    resetsAt: w.resets_at || null, resetAfterSeconds: w.reset_after_seconds ?? null, status: w.status || "allowed",
  }));
}
