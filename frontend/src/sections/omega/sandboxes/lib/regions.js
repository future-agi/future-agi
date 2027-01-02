/**
 * Region catalog and local request-state helpers for Multi-Region Sandboxes.
 *
 * Only the current deployment's primary region is selectable today; all other
 * regions are displayed as "Coming soon" and open the PostHog-tracked access
 * request dialog without altering the POST /workspace/sandboxes payload.
 */

export const SANDBOX_REGION_CATALOG = Object.freeze([
  Object.freeze({
    id: "us-east",
    name: "US East",
    location: "Virginia, USA",
    cloudZoneHint: "us-east",
  }),
  Object.freeze({
    id: "us-west",
    name: "US West",
    location: "Oregon, USA",
    cloudZoneHint: "us-west",
  }),
  Object.freeze({
    id: "eu-central",
    name: "EU Central",
    location: "Frankfurt, Germany",
    cloudZoneHint: "eu-central",
  }),
  Object.freeze({
    id: "eu-west",
    name: "EU West",
    location: "London, UK",
    cloudZoneHint: "eu-west",
  }),
  Object.freeze({
    id: "ap-south",
    name: "Asia Pacific South",
    location: "Mumbai, India",
    cloudZoneHint: "ap-south",
  }),
  Object.freeze({
    id: "ap-southeast",
    name: "Asia Pacific Southeast",
    location: "Singapore",
    cloudZoneHint: "ap-southeast",
  }),
  Object.freeze({
    id: "ap-northeast",
    name: "Asia Pacific Northeast",
    location: "Tokyo, Japan",
    cloudZoneHint: "ap-northeast",
  }),
  Object.freeze({
    id: "me-central",
    name: "Middle East Central",
    location: "UAE",
    cloudZoneHint: "me-central",
  }),
  Object.freeze({
    id: "byoc",
    name: "Private VPC / BYOC",
    location: "Your cloud account",
    cloudZoneHint: "customer-vpc",
  }),
]);

export const CONCURRENCY_TIERS = Object.freeze([
  Object.freeze({ value: "<25", label: "Under 25 concurrent" }),
  Object.freeze({ value: "25-100", label: "25–100 concurrent" }),
  Object.freeze({ value: "100-1000", label: "100–1,000 concurrent" }),
  Object.freeze({ value: "1000+", label: "1,000+ concurrent" }),
]);

export const WORKLOAD_OPTIONS = Object.freeze([
  Object.freeze({ value: "ai_coding_agents", label: "AI coding agents" }),
  Object.freeze({ value: "code_execution", label: "Code execution" }),
  Object.freeze({
    value: "browser_computer_use",
    label: "Browser & computer use",
  }),
  Object.freeze({ value: "data_residency", label: "Data residency & compliance" }),
  Object.freeze({ value: "low_latency", label: "Low-latency regional edge" }),
]);

const STORAGE_PREFIX = "fi_sbx_region_requests_v1:";

/** Detect the active primary region from the current deployment host. */
export function detectActiveRegionId(hostname = globalThis.location?.hostname) {
  const host = String(hostname || "").toLowerCase();
  if (
    host === "eu.futureagi.com" ||
    host.startsWith("eu.") ||
    host.includes(".eu.") ||
    host.startsWith("eu-")
  ) {
    return "eu-central";
  }
  return "us-east";
}

/** Return the region catalog tagged with active vs coming_soon status. */
export function getSandboxRegions(hostname) {
  const activeId = detectActiveRegionId(hostname);
  return SANDBOX_REGION_CATALOG.map((region) => ({
    ...region,
    status: region.id === activeId ? "active" : "coming_soon",
  }));
}

export function getActiveRegion(hostname) {
  const regions = getSandboxRegions(hostname);
  return regions.find((r) => r.status === "active") || regions[0];
}

export function getComingSoonRegions(hostname) {
  return getSandboxRegions(hostname).filter((r) => r.status === "coming_soon");
}

function storageKey(organizationId, workspaceId) {
  return `${STORAGE_PREFIX}${organizationId || "default"}:${workspaceId || "default"}`;
}

/** Read locally persisted region IDs that this user already requested. */
export function loadRequestedRegions(organizationId, workspaceId) {
  try {
    const raw = globalThis.localStorage?.getItem(
      storageKey(organizationId, workspaceId),
    );
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    const known = new Set(SANDBOX_REGION_CATALOG.map((r) => r.id));
    return parsed.filter((id) => typeof id === "string" && known.has(id));
  } catch {
    return [];
  }
}

/** Merge and persist newly requested region IDs locally (best-effort). */
export function saveRequestedRegions(organizationId, workspaceId, regionIds) {
  const existing = loadRequestedRegions(organizationId, workspaceId);
  const known = new Set(SANDBOX_REGION_CATALOG.map((r) => r.id));
  const merged = Array.from(
    new Set([
      ...existing,
      ...(Array.isArray(regionIds)
        ? regionIds.filter((id) => typeof id === "string" && known.has(id))
        : []),
    ]),
  );
  try {
    globalThis.localStorage?.setItem(
      storageKey(organizationId, workspaceId),
      JSON.stringify(merged),
    );
  } catch {
    // Ignore storage quota/privacy mode failures; PostHog capture still ran.
  }
  return merged;
}
